#!/usr/bin/env python3

import json
import logging
import os
import pathlib
import shutil
import tempfile
from datetime import date, datetime
from typing import List, BinaryIO, Optional

import flask
import pynmrstar
import unidecode
from dateutil.relativedelta import relativedelta
from filelock import Timeout, FileLock, BaseFileLock
from git import Repo, CacheError

from bmrbdep.helpers.sqlite import EntryDB
from bmrbdep.common import configuration, residue_mappings, get_release, get_pynmrstar_schema, secure_full_path
from bmrbdep.exceptions import ServerError, RequestError
from bmrbdep.helpers.pubmed import update_citation_with_pubmed

if not os.path.exists(configuration['repo_path']):
    try:
        os.mkdir(configuration['repo_path'])
        logging.warning('The deposition root directory did not exist... creating it.')
    except FileExistsError:
        pass


def _determine_lock_directory() -> str:
    """ Pick a directory to hold the per-deposition advisory locks.

    This MUST be on a local filesystem with reliable file locking. The deposition
    repos themselves live on NFS, where filelock-based mutual exclusion is not
    dependable, so locking there lets concurrent git operations collide on
    .git/index.lock. /dev/shm (tmpfs) is local, fast, and cleared on reboot - so
    stale locks never survive a crash. We fall back to the system temp directory
    on platforms without /dev/shm.

    This only serializes processes that share this filesystem - i.e. the workers
    in one container. Nothing else may write to the deposition repos. """

    if os.path.isdir('/dev/shm'):
        base = '/dev/shm'
    else:
        base = tempfile.gettempdir()
    lock_directory = os.path.join(base, 'bmrbdep-locks')
    os.makedirs(lock_directory, exist_ok=True)
    return lock_directory


_LOCK_DIRECTORY = _determine_lock_directory()


class DepositionRepo:
    """ A class to interface with git repos for depositions.

    You *MUST* use the 'with' statement when using this class to ensure that
    changes are committed."""

    def __init__(self, uuid, initialize: bool = False):
        self._repo: Repo
        self._uuid = uuid
        self._initialize: bool = initialize
        self._modified_files: bool = False
        self._live_metadata: dict = {}
        self._original_metadata: dict = {}
        uuids = str(uuid)
        # The lock lives on a local filesystem (see _determine_lock_directory), NOT
        # inside the deposition's NFS repo, because NFS file locking is unreliable.
        self._lock_path: str = os.path.join(_LOCK_DIRECTORY, '%s.lock' % uuids)
        self._entry_dir: str = os.path.join(configuration['repo_path'], uuids[0], uuids[1], uuids)

        # To transition, first check the old entry path
        # TODO: Remove this after the transition to the new path structure
        if os.path.exists(os.path.join(configuration['repo_path'], uuids)):
            self._entry_dir = os.path.join(configuration['repo_path'], uuids)

        # Make sure the entry ID is valid, or throw an exception
        if not os.path.exists(self._entry_dir):
            if not self._initialize:
                raise RequestError('No deposition with that ID exists or has been released!', status_code=404)
            else:
                # Create the entry directory (and parent folders, where needed)
                first_parent = os.path.join(configuration['repo_path'], uuids[0])
                if not os.path.exists(first_parent):
                    os.mkdir(first_parent)
                second_parent = os.path.join(configuration['repo_path'], uuids[0], uuids[1])
                if not os.path.exists(second_parent):
                    os.mkdir(second_parent)
                os.mkdir(self._entry_dir)
                os.mkdir(os.path.join(self._entry_dir, '.git'))
                os.mkdir(os.path.join(self._entry_dir, 'data_files'))

                self._repo = Repo.init(self._entry_dir)
                with self._repo.config_writer() as config:
                    config.set_value("user", "name", "BMRBDep")
                    config.set_value("user", "email", "help@bmrb.io")

        # Create the lock object
        self._lock_object: BaseFileLock = FileLock(self._lock_path, timeout=360)

        if not self._initialize:
            self._repo = Repo(self._entry_dir)

    def __enter__(self):
        """ Get a session cookie to use for future requests. """

        try:
            self._lock_object.acquire()
        except Timeout:
            raise ServerError('Could not get a lock on the deposition directory. This is usually because another'
                              ' request is already in progress.')

        return self

    def __exit__(self, exc_type, exc_value, traceback):
        """ End the current session."""

        # If nothing changed the commit won't do anything
        try:
            self.commit("Repo closed with changes but without a manual commit... Potential software bug.")
            self._repo.close()
        # Catches all git-related errors
        except CacheError as err:
            raise ServerError("An exception happened while closing the entry repository: %s" % err)
        finally:
            self._lock_object.release()

    @property
    def metadata(self) -> dict:
        """ Return the metadata dictionary. """

        if not self._live_metadata:
            self._live_metadata = json.loads(self.get_file('submission_info.json').read())
            self._original_metadata = self._live_metadata.copy()
        return self._live_metadata

    @property
    def last_commit(self) -> str:
        return self._repo.head.object.hexsha

    def deposit(self, final_entry: pynmrstar.Entry) -> int:
        """ Deposits an entry into ETS. """

        self.raise_write_errors()
        if not self.metadata['email_validated']:
            raise RequestError('You must validate your e-mail before deposition.')
        contact_emails: List[str] = final_entry.get_loops_by_category("_Contact_Person")[0].get_tag(['Email_address'])
        if self.metadata['author_email'] not in contact_emails:
            raise RequestError('At least one contact person must have the email of the original deposition creator.')
        existing_entry_id = self.get_entry().entry_id

        if existing_entry_id != final_entry.entry_id:
            raise RequestError('Invalid deposited entry. The ID must match that of this deposition.')

        logging.info('Depositing deposition %s' % final_entry.entry_id)

        # Determine which schema version the entry is using
        schema: pynmrstar.Schema = get_pynmrstar_schema(self.metadata['schema_version'])

        # Add tags stripped by the deposition interface
        final_entry.add_missing_tags(schema=schema)

        # We'll use this to assign Experiment_name tags later
        experiment_names: dict = {}
        try:
            experiment_names = dict(final_entry.get_loops_by_category('_Experiment')[0].get_tag(['id', 'name']))
        except IndexError:
            pass

        # Assign the PubMed ID
        entry_pubmed_id = final_entry.get_tag('Entry.Citation_PubMed_ID')
        entry_citation_doi = final_entry.get_tag('Entry.Citation_DOI')

        if (entry_pubmed_id and entry_pubmed_id[0] not in pynmrstar.definitions.NULL_VALUES) or \
           (entry_citation_doi and entry_citation_doi[0] not in pynmrstar.definitions.NULL_VALUES):
            citation = pynmrstar.Saveframe.from_template('citations', schema=schema)
            final_entry.add_saveframe(citation)
            if entry_pubmed_id:
                citation['PubMed_ID'] = entry_pubmed_id[0]
                if citation['PubMed_ID'] not in pynmrstar.definitions.NULL_VALUES:
                    update_citation_with_pubmed(citation, schema=schema)
            if entry_citation_doi:
                citation['DOI'] = entry_citation_doi[0]

        for saveframe in final_entry:
            # Remove all unicode from the entry
            for tag in saveframe.tag_iterator():
                if isinstance(tag[1], str):
                    tag[1] = unidecode.unidecode(tag[1])
                    # In case only non-convertible unicode characters were there
                    if tag[1] == '':
                        tag[1] = None
            for loop in saveframe.loops:
                for row in loop.data:
                    for pos in range(0, len(row)):
                        if isinstance(row[pos], str):
                            row[pos] = unidecode.unidecode(row[pos])
                            # In case only non-convertible unicode characters were there
                            if row[pos] == '':
                                row[pos] = None

                # Set the "Experiment_name" tag from the "Experiment_ID" tag
                if 'Experiment_ID' in loop.tags:
                    name_tag_index = loop.tag_index('Experiment_name')
                    if name_tag_index is None:
                        loop.add_tag('Experiment_name', update_data=True)
                        name_tag_index = loop.tag_index('Experiment_name')
                    id_tag_index = loop.tag_index('Experiment_ID')
                    for row in loop.data:
                        if row[id_tag_index] in experiment_names:
                            row[name_tag_index] = experiment_names[row[id_tag_index]]

            # Calculate the tag _Assembly.Number_of_components
            if saveframe.category == 'assembly':
                saveframe.add_tag('_Assembly.Number_of_components', len(saveframe['_Entity_assembly'].data),
                                  update=True)

        # Tweak the middle initials
        for loop_cat in [final_entry.get_loops_by_category(x) for x in
                         ['_Contact_person', '_Entry_author', '_Citation_author']]:
            for loop in loop_cat:
                middle_initial_index = loop.tag_index('Middle_initials')
                first_initial_index = loop.tag_index('First_initial')
                for row in loop.data:
                    if middle_initial_index is not None and row[middle_initial_index]:
                        row[middle_initial_index] = ".".join(row[middle_initial_index].replace(".", "")) + '.'
                    if first_initial_index is not None and row[first_initial_index]:
                        row[first_initial_index] = ".".join(row[first_initial_index].replace(".", "")) + '.'

        # Delete the chemcomps if there is no ligand
        try:
            organic_count = int(final_entry.get_tag('Assembly.Organic_ligands')[0])
        except (ValueError, IndexError, TypeError):
            organic_count = 1
        try:
            metal_count = int(final_entry.get_tag('Assembly.Metal_ions')[0])
        except (ValueError, IndexError, TypeError):
            metal_count = 1
        if metal_count + organic_count == 0:
            for saveframe in final_entry.get_saveframes_by_category('chem_comp'):
                del final_entry[saveframe]

        # Insert the loops for residue sequences
        for entity in final_entry.get_saveframes_by_category('entity'):
            polymer_code: str = entity['Polymer_seq_one_letter_code'][0]
            polymer_type: str = entity['Polymer_type'][0]
            if polymer_code and polymer_code != '.':
                polymer_code = polymer_code.strip().upper().replace(' ', '').replace('\n', '')
                comp_loop = pynmrstar.Loop.from_scratch('_Entity_comp_index')
                comp_loop.add_tag(['_Entity_comp_index.ID',
                                   '_Entity_comp_index.Auth_seq_ID',
                                   '_Entity_comp_index.Comp_ID',
                                   '_Entity_comp_index.Comp_label',
                                   '_Entity_comp_index.Entry_ID',
                                   '_Entity_comp_index.Entity_ID'])

                # For simple DNA, RNA, and proteins
                if polymer_type in residue_mappings:
                    for x, residue in enumerate(polymer_code):
                        comp_loop.data.append([x+1, None, residue_mappings[polymer_type].get(residue, 'X'), None, None,
                                               None])

                # If it is something else, it needs to be manually annotated
                else:
                    for x, residue in enumerate(polymer_code):
                        comp_loop.data.append([x+1, None, 'X', None, None, None])

                entity.add_loop(comp_loop)

                polymer_loop = pynmrstar.Loop.from_scratch('_Entity_poly_seq')
                polymer_loop.add_tag(['_Entity_poly_seq.Hetero',
                                      '_Entity_poly_seq.Mon_ID',
                                      '_Entity_poly_seq.Num',
                                      '_Entity_poly_seq.Comp_index_ID',
                                      '_Entity_poly_seq.Entry_ID',
                                      '_Entity_poly_seq.Entity_ID'])
                # For simple DNA, RNA, and proteins
                if polymer_type in residue_mappings:
                    for x, residue in enumerate(polymer_code):
                        polymer_loop.data.append([None, residue_mappings[polymer_type].get(residue, 'X'), x+1, x+1,
                                                  None, None])
                # If it is something else, it needs to be manually annotated
                else:
                    for x, residue in enumerate(polymer_code):
                        polymer_loop.data.append([x + 1, None, 'X', None, None, None])
                entity.add_loop(polymer_loop)

        # Calculate the values needed to insert into ETS
        today_str: str = date.today().isoformat()

        # Set the accession and submission date
        entry_saveframe: pynmrstar.saveframe = final_entry.get_saveframes_by_category('entry_information')[0]
        entry_saveframe['Submission_date'] = today_str
        entry_saveframe['Accession_date'] = today_str

        release_status = entry_saveframe['Release_request'][0]
        release_date = date.today()
        if release_status == 'Hold for 4 weeks':
            release_date = release_date + relativedelta(weeks=4)
        elif release_status == 'Hold for 8 weeks':
            release_date = release_date + relativedelta(weeks=8)
        elif release_status == 'Hold for 6 months':
            release_date = release_date + relativedelta(months=6)
        elif release_status == 'Hold for 12 months':
            release_date = release_date + relativedelta(months=12)
        elif release_status == 'Hold for 24 months':
            release_date = release_date + relativedelta(months=24)
        entry_saveframe['Original_release_date'] = release_date.isoformat()
        entry_saveframe['Last_release_date'] = release_date.isoformat()

        # Do final entry normalization
        final_entry.normalize(schema=schema)

        # Assign our record in the db
        self.update_db(from_entry=final_entry)
        final_entry.entry_id = self.metadata['bmrbnum']

        # Write the final deposition to disk
        self.write_file('deposition.str', str(final_entry).encode(), root=True)
        self.metadata['entry_deposited'] = True
        self.metadata['deposition_date'] = datetime.utcnow().strftime("%I:%M %p on %B %d, %Y")
        self.metadata['server_version_at_deposition'] = get_release()
        self.commit('Deposition submitted!')

        # Data out
        if entry_saveframe['Release_request'][0] == 'Release now':
            self.release_entry()

        # Return the assigned BMRB ID - metadata['bmrbnum'] is set in self.update_db()
        return self.metadata['bmrbnum']

    def update_db(self, from_entry: pynmrstar.Entry = None):
        """ Update the DB record for this entry, or create one. Assigns the ID in the entry if one is provided.

            If from_entry provided, then load the parameters from the active entry rather than the disk."""

        if not from_entry:
            from_entry = pynmrstar.Entry.from_file(self.get_file('deposition.str'))

        esf: pynmrstar.saveframe = from_entry.get_saveframes_by_category('entry_information')[0]
        contact_loop: pynmrstar.Loop = from_entry.get_loops_by_category("_Contact_Person")[0]

        def provisional_get_tag(tag):
            tag = esf.get_tag(tag)
            if not tag:
                return None
            if tag[0] in pynmrstar.definitions.NULL_VALUES:
                return None
            return tag[0]

        params = {'title': esf['Title'][0],
                  'contact_person1': f"{contact_loop['Family_name'][0]}, {contact_loop['Given_name'][0]}",
                  'author_email': contact_loop['Email_address'][0],
                  'restart_id': str(self._uuid),
                  'onhold_status': esf['Release_request'][0],
                  'bmrb_id': provisional_get_tag('Selected_BMRB_ID'),
                  'pdb_id': provisional_get_tag('Selected_PDB_ID'),
                  'publication_doi': provisional_get_tag('Citation_DOI'),
                  'submission_date': datetime.strptime(esf['Submission_date'][0], "%Y-%m-%d").date(),
                  'release_date': datetime.strptime(esf['Original_release_date'][0], "%Y-%m-%d").date()
                  }

        if 'bmrbnum' in self.metadata:
            params['bmrbig_id'] = self.metadata['bmrbnum']

        with EntryDB() as entry_database:
            assigned_id = entry_database.create_or_update_entry_record(params)
            if assigned_id:
                self.metadata['bmrbnum'] = assigned_id

    def release_entry(self) -> None:
        """" Actually release the entry. """

        final_entry = pynmrstar.Entry.from_file(self.get_file('deposition.str', root=True))
        entry_information = final_entry.get_saveframes_by_category('entry_information')[0]
        contact_person = entry_information['_Contact_person']
        contact_person.remove_tag('Email_address')

        # Write out the release file
        self.write_file(f"{self.metadata['bmrbnum']}.str",
                        final_entry.format(skip_empty_tags=True, skip_empty_loops=True).encode(),
                        root=False)

        self.commit('Releasing entry.', tag=True)

    def get_entry(self) -> pynmrstar.Entry:
        """ Return the NMR-STAR entry for this entry. """

        entry_location = os.path.join(self._entry_dir, 'entry.str')

        try:
            return pynmrstar.Entry.from_file(entry_location)
        except Exception as e:
            raise ServerError('Error loading an entry!\nError: %s\nEntry location:%s' % (repr(e), entry_location))

    def write_entry(self, entry: pynmrstar.Entry) -> None:
        """ Save an entry in the standard place. """

        self.raise_write_errors()
        self.write_file('entry.str', str(entry).encode(), root=True)

    def get_file_path(self, path: str, root: bool = False) -> (str, str):
        """ Returns the path a file is in, and the file name."""

        secured_path, secured_filename = secure_full_path(path)
        if not secured_filename:
            raise RequestError('Cannot access directories, just files.')
        try:
            if root:
                return os.path.join(self._entry_dir), secured_filename
            else:
                return os.path.join(self._entry_dir, 'data_files', secured_path), secured_filename
        except IOError:
            raise RequestError('No file with that name saved for this entry.')

    def get_file(self, path: str, root: bool = True) -> BinaryIO:
        """ Returns the current version of a file from the repo. """

        path, file_name = self.get_file_path(path, root)
        return open(os.path.join(path, file_name), 'rb')

    def get_data_file_list(self) -> List[str]:
        """ Returns the list of data files associated with this deposition.

        Paths are returned relative to the data_files directory using forward
        slashes, so files uploaded inside a folder keep their relative location. """

        data_root = os.path.join(self._entry_dir, 'data_files')
        results: List[str] = []
        for dirpath, _, filenames in os.walk(data_root):
            rel_dir = os.path.relpath(dirpath, data_root)
            for filename in filenames:
                if rel_dir == '.':
                    results.append(filename)
                else:
                    results.append(os.path.join(rel_dir, filename).replace(os.sep, '/'))
        return results

    def get_disk_usage(self) -> int:
        """ Returns the bytes this deposition takes up, including the git history - which keeps the contents of
        files even after they are deleted or replaced. """

        total = 0
        for dirpath, _, filenames in os.walk(self._entry_dir):
            for filename in filenames:
                try:
                    total += os.lstat(os.path.join(dirpath, filename)).st_size
                except FileNotFoundError:
                    # Git's temporary files can vanish while another request commits
                    pass
        return total

    def delete_data_file(self, path: str) -> bool:
        """ Delete a data file by name."""

        self.raise_write_errors()

        secured_path, secured_filename = secure_full_path(path)
        data_file_path = os.path.join(self._entry_dir, 'data_files', secured_path, secured_filename)

        try:
            if os.path.isfile(data_file_path):
                os.unlink(data_file_path)
            elif os.path.isdir(data_file_path):
                os.rmdir(data_file_path)
        except FileNotFoundError:
            return False
        except OSError:
            raise RequestError('You must first remove any files in a directory before removing the directory itself.')
        self._modified_files = True
        return True

    def raise_write_errors(self):
        """ Raises an error if the entry may not be edited. This could happen if it is already deposited, or the email
        has not been validated."""

        return

        #if not self._initialize:
        #    if self.metadata['entry_deposited']:
        #        raise RequestError('Entry already deposited, no changes allowed.')

    def write_file(self, filename: str,
                   data: Optional[bytes] = None,
                   source_path: Optional[str] = None,
                   root: bool = False,
                   move: bool = False) \
            -> str:
        """ Adds (or overwrites) a file to the repo. Returns the name of the written file.

        When a source_path is given, set move=True to move it into place via an atomic
        rename instead of copying. The source must be on the same filesystem as the repo. """

        # The submission info file should always be writeable
        if filename != 'submission_info.json':
            self.raise_write_errors()

        # This ensures that no hijinks in the file names or issues with OS file names exist
        file_path, file_name = secure_full_path(filename)

        if root:
            full_path: str = os.path.join(self._entry_dir, file_name)
        else:
            full_path = os.path.join(self._entry_dir, 'data_files', file_path, file_name)

        # Make the directory if it doesn't exist
        if not os.path.exists(os.path.dirname(full_path)):
            pathlib.Path(os.path.dirname(full_path)).mkdir(parents=True, exist_ok=True)

        # Write the data, depending on how we got it
        if data and not source_path:
            with open(full_path, "wb") as fo:
                fo.write(data)
        elif source_path and not data:
            if move:
                os.replace(source_path, full_path)
            else:
                shutil.copy(source_path, full_path)
        else:
            raise ValueError('Cannot provide both data and source_path, please only provide one.')
        # Make sure the permissions of the written file are correct
        os.chmod(full_path, 0o644)

        self._modified_files = True

        if root:
            return file_name
        else:
            return os.path.join(file_path, file_name)

    def _write_metadata_if_changed(self) -> None:
        """ Writes submission_info.json if the metadata has changed since it was loaded or last written. """

        if self._live_metadata != self._original_metadata:
            self.write_file('submission_info.json',
                            json.dumps(self._live_metadata, indent=2, sort_keys=True).encode(),
                            root=True)
            self._original_metadata = self._live_metadata.copy()

    def commit(self, message: str, tag: bool = False) -> bool:
        """ Commits the changes to the repository with a message. """

        self._write_metadata_if_changed()

        # No recorded changes
        if not self._modified_files:
            return False

        # See if they wrote the same value to an existing file
        if not self._repo.untracked_files and not [item.a_path for item in self._repo.index.diff(None)]:
            return False

        # Store the IP of the user making the change - in this commit, rather than leaving it
        # as an uncommitted change for the "Repo closed with changes" safety commit to pick up
        try:
            self.metadata['last_ip'] = flask.request.environ['REMOTE_ADDR']
        except RuntimeError:
            pass
        self._write_metadata_if_changed()

        # Add the changes, commit
        self._repo.git.add(all=True)
        self._repo.git.commit(message=message)
        self._modified_files = False

        if tag:
            numeric_tags = sorted([int(x) for x in self.tags if x.isdigit()])
            next_tag = '1'
            if len(numeric_tags) > 0:
                next_tag = str(int(numeric_tags.pop()) + 1)
            self._repo.create_tag(next_tag, message='Tagging as a new upload version.')

        return True

    @property
    def tags(self):
        """ Returns a list of which tags exist for this entry. """

        return [x.name for x in self._repo.tags]
