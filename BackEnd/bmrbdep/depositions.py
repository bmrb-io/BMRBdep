#!/usr/bin/env python3
import json
import logging
import os
import pathlib
import shutil
import tempfile
from datetime import date, datetime, timezone
from typing import Dict, List, BinaryIO, Optional

import flask
import psycopg2
import pynmrstar
import unidecode
from dateutil.relativedelta import relativedelta
from filelock import Timeout, FileLock, BaseFileLock
from git import Repo, CacheError
from sqlalchemy import select

from bmrbdep.common import configuration, residue_mappings, get_release, get_schema, secure_full_path, \
    filter_null_values, format_contact_names
from bmrbdep.exceptions import ServerError, RequestError
from bmrbdep.helpers.pubmed import update_citation_with_pubmed
from bmrbdep.helpers.star_tools import upgrade_chemcomps_and_create_entities_where_needed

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
    dependable, so locking there let concurrent git operations collide on
    .git/index.lock. /dev/shm (tmpfs) is local, fast, and cleared on reboot - so
    stale locks never survive a crash. We fall back to the system temp directory
    on platforms without /dev/shm. """

    if os.path.isdir('/dev/shm'):
        base = '/dev/shm'
    else:
        base = tempfile.gettempdir()
    lock_directory = os.path.join(base, 'bmrbdep-locks')
    os.makedirs(lock_directory, exist_ok=True)
    return lock_directory


_LOCK_DIRECTORY = _determine_lock_directory()


def ets_mocked() -> bool:
    """ Whether the entry tracking system is effectively disabled (local/dev). In that case the
    deposit flow assigns a placeholder BMRB ID rather than talking to ETS, so status reads/writes
    are no-ops too. """

    return configuration['debug'] and configuration['ets']['host'] == 'CHANGE_ME'


def get_ets_connection():
    """ Open a connection to the ETS (entry tracking system) database, raising a user-facing
    ServerError if it is unreachable. """

    try:
        return psycopg2.connect(user=configuration['ets']['user'], host=configuration['ets']['host'],
                                database=configuration['ets']['database'])
    except psycopg2.OperationalError:
        logging.exception('Could not connect to ETS database. Is the server down, or the configuration wrong?')
        raise ServerError('Could not connect to entry tracking system. Please contact us.')


def get_ets_statuses(bmrbnums: List[int]) -> Dict[int, Optional[str]]:
    """ Batch-fetch ETS status codes for a collection of BMRB IDs.

    Returns a mapping of bmrbnum -> status code (stripped) for those IDs that have an entry
    tracking record. IDs without a record (or all IDs, when ETS is mocked) are simply absent from
    the returned mapping. Unlike `DepositionRepo.get_ets_status`, this never raises on an ETS
    problem: it logs and returns whatever it has (possibly empty), so callers such as the admin
    search can degrade gracefully rather than failing the whole request when ETS is unreachable. """

    unique_ids = sorted({_ for _ in bmrbnums if _})
    if ets_mocked() or not unique_ids:
        return {}
    try:
        conn = get_ets_connection()
    except ServerError:
        return {}
    try:
        cur = conn.cursor()
        cur.execute('SELECT bmrbnum, status FROM entrylog WHERE bmrbnum = ANY(%s);', [unique_ids])
        return {row[0]: (row[1].strip() if row[1] else None) for row in cur.fetchall()}
    except psycopg2.Error:
        logging.exception('Failed to batch-fetch ETS statuses for %s', unique_ids)
        return {}
    finally:
        conn.close()


class DepositionRepo:
    """ A class to interface with git repos for depositions.

    You *MUST* use the 'with' statement when using this class to ensure that
    changes are committed. Whenever making changes to the repo that are conditional on the state in the
    repository, perform all logic within a single `with` statement to ensure consistent state. Opening the
    repo multiple times to perform actions based on values from a previous opening may not longer be correct
    due to changes made in another process.

    Be aware that if you use the read_only mode, you MUST NOT perform any operations
    that change the state of the repository as a result of what you found. For example, opening a repo
    read only to check if the repo needs a change, closing the repo, opening it with write access, and then
    making a change IS NOT ACCEPTABLE. Checking the current state to get the contents of a file or calculate a
    statistic is acceptable. Furthermore, read_only mode does not allow performing any git related action, so
    you cannot use .last_commit.
    """

    def __init__(self, uuid, initialize: bool = False, read_only: bool = False):
        self._repo: Repo
        self._uuid = uuid
        self._initialize: bool = initialize
        self._read_only: bool = read_only
        self._modified_files: bool = False
        self._cached_entry: pynmrstar.Entry | None = None
        self._live_metadata: dict = {}
        self._original_metadata: dict = {}
        uuids = str(uuid)
        # The lock lives on a local filesystem (see _determine_lock_directory), NOT
        # inside the deposition's NFS repo, because NFS file locking is unreliable.
        self._lock_path: str = os.path.join(_LOCK_DIRECTORY, '%s.lock' % uuids)
        self._entry_dir: str = os.path.join(configuration['repo_path'], uuids[0], uuids[1], uuids)

        # Make sure the entry ID is valid, or throw an exception
        if not os.path.exists(self._entry_dir):
            if not self._initialize:
                raise RequestError('No deposition with that ID exists!', status_code=404)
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

        if not self._initialize and not self._read_only:
            self._repo = Repo(self._entry_dir)

    def __enter__(self):
        """ Get a session cookie to use for future requests. """

        if not self._read_only:
            try:
                self._lock_object.acquire()
            except Timeout:
                raise ServerError('Could not get a lock on the deposition directory. This is usually because another'
                                  ' request is already in progress.')

        return self

    def __exit__(self, exc_type, exc_value, traceback):
        """ End the current session."""

        if not self._read_only:
            # If nothing changed the commit won't do anything
            try:
                self.commit("Repo closed with changes but without a manual commit... Potential software bug.")
                self._repo.close()
            # Catches all git-related errors
            except CacheError as err:
                raise ServerError("An exception happened while closing the entry repository: %s" % err)
            finally:
                self._lock_object.release()
        else:
            if self._live_metadata != self._original_metadata:
                raise ServerError("Metadata edited for a deposition that was opened read-only! These changes have not"
                                  " been saved.")

    @property
    def metadata(self) -> dict:
        """ Return the metadata dictionary. """

        if not self._live_metadata:
            self._live_metadata = json.loads(self.get_file('submission_info.json').read())
            self._original_metadata = self._live_metadata.copy()
        return self._live_metadata

    @property
    def last_commit(self) -> str:
        if not self._repo:
            raise ServerError("Cannot access this attribute when repo opened read only.")
        return self._repo.head.object.hexsha

    def _update_database_metadata(self):
        """ Update the database with current metadata. """
        if self._read_only:
            return

        # Import here to avoid circular imports
        from bmrbdep.database import Deposition, get_db_session

        try:
            with get_db_session() as session:
                # Get current entry data
                try:
                    contact_loop = self.entry.get_loops_by_category("_Contact_Person")[0]
                    author_emails = filter_null_values(contact_loop.get_tag('Email_address'))
                    author_orcids = filter_null_values(contact_loop.get_tag('ORCID'))
                    author_names = format_contact_names(contact_loop.get_tag(['Given_name', 'Family_name']))
                except Exception:
                    # If we can't get entry data, just use empty lists
                    author_emails = []
                    author_orcids = []
                    author_names = []

                # Parse creation_date
                creation_date = None
                if 'creation_date' in self._live_metadata:
                    try:
                        date_str = self._live_metadata['creation_date']
                        creation_date = datetime.strptime(date_str, "%I:%M %p on %B %d, %Y")
                    except ValueError as e:
                        logging.warning(f"Failed to parse creation_date '{date_str}' for {self._uuid}: {e}")

                # Check if the deposition already exists
                stmt = select(Deposition).where(Deposition.deposition_id == str(self._uuid))
                existing = session.execute(stmt).scalar_one_or_none()

                if existing:
                    # Update existing record
                    existing.author_emails = author_emails
                    existing.author_orcids = author_orcids
                    existing.author_names = author_names
                    existing.bmrbnum = self._live_metadata.get('bmrbnum')
                    existing.creation_date = creation_date
                    existing.nickname = self._live_metadata.get('deposition_nickname')
                    existing.email_validated = self._live_metadata.get('email_validated', False)
                    existing.entry_deposited = self._live_metadata.get('entry_deposited', False)
                    existing.schema_version = self._live_metadata.get('schema_version')
                else:
                    # Create new record
                    deposition = Deposition(
                        deposition_id=str(self._uuid),
                        author_emails=author_emails,
                        author_orcids=author_orcids,
                        author_names=author_names,
                        bmrbnum=self._live_metadata.get('bmrbnum'),
                        creation_date=creation_date,
                        nickname=self._live_metadata.get('deposition_nickname'),
                        email_validated=self._live_metadata.get('email_validated', False),
                        entry_deposited=self._live_metadata.get('entry_deposited', False),
                        schema_version=self._live_metadata.get('schema_version')
                    )
                    session.add(deposition)
        except Exception as e:
            logging.warning(f"Could not update database metadata for {self._uuid}: {e}")

    def deposit(self, final_entry: pynmrstar.Entry) -> int:
        """ Deposits an entry into ETS. """

        self.raise_write_errors()
        if not self.metadata['email_validated']:
            raise RequestError('You must validate your e-mail before deposition.')
        contact_emails: List[str] = final_entry.get_loops_by_category("_Contact_Person")[0].get_tag(['Email_address'])
        if self.metadata['author_email'] not in contact_emails:
            raise RequestError('At least one contact person must have the email of the original deposition creator.')
        existing_entry_id = self.entry.entry_id

        if existing_entry_id != final_entry.entry_id:
            raise RequestError('Invalid deposited entry. The ID must match that of this deposition.')

        logging.info('Depositing deposition %s' % final_entry.entry_id)

        # Determine which schema version the entry is using
        schema: pynmrstar.Schema = pynmrstar.Schema(get_schema(self.metadata['schema_version'], schema_format='xml'))

        # Add tags stripped by the deposition interface
        final_entry.add_missing_tags(schema=schema)

        # We'll use this to assign Experiment_name tags later
        experiment_names: dict = {}
        try:
            experiment_names = dict(final_entry.get_loops_by_category('_Experiment')[0].get_tag(['id', 'name']))
        except IndexError:
            pass

        # Assign the PubMed ID
        for citation in final_entry.get_saveframes_by_category('citations'):
            if citation['PubMed_ID'] and citation['PubMed_ID'] != ".":
                update_citation_with_pubmed(citation, schema=schema)

        # Generate any necessary entities from chemcomps
        upgrade_chemcomps_and_create_entities_where_needed(final_entry, schema=schema)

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
        today_date: datetime = datetime.now()

        # Set the accession and submission date
        entry_saveframe: pynmrstar.Saveframe = final_entry.get_saveframes_by_category('entry_information')[0]
        entry_saveframe['Submission_date'] = today_str
        entry_saveframe['Accession_date'] = today_str

        # Do final entry normalization
        final_entry.normalize(schema=schema)

        params = {'source': 'Author',
                  'submit_type': 'Dep',
                  'status': 'nd',
                  'lit_search_required': 'N',
                  'submission_date': today_str,
                  'accession_date': today_str,
                  'last_updated': today_str,
                  'molecular_system': final_entry['entry_information_1']['Title'][0],
                  'onhold_status': 'Pub',
                  'restart_id': final_entry.entry_id
                  }

        # Dep_release_code_nmr_exptl was wrongly used in place of Release_request in dictionary versions < 3.2.8.1
        try:
            release_status: str = final_entry['entry_information_1']['Dep_release_code_nmr_exptl'][0].upper()
        except (KeyError, ValueError):
            release_status = final_entry['entry_information_1']['Release_request'][0].upper()

        if release_status == 'RELEASE NOW':
            params['onhold_status'] = today_date.strftime("%m/%d/%y")
        elif release_status == 'HOLD FOR 4 WEEKS':
            params['onhold_status'] = (today_date + relativedelta(weeks=4)).strftime("%m/%d/%y")
        elif release_status == 'HOLD FOR 8 WEEKS':
            params['onhold_status'] = (today_date + relativedelta(weeks=+8)).strftime("%m/%d/%y")
        elif release_status == 'HOLD FOR 6 MONTHS':
            params['onhold_status'] = (today_date + relativedelta(months=+6)).strftime("%m/%d/%y")
        elif release_status == 'HOLD FOR 1 YEAR':
            params['onhold_status'] = (today_date + relativedelta(years=+1)).strftime("%m/%d/%y")
        elif release_status == 'HOLD FOR PUBLICATION':
            params['onhold_status'] = 'Pub'
        else:
            raise ServerError('Invalid release code.')

        contact_loop: pynmrstar.Loop = final_entry.get_loops_by_category("_Contact_Person")[0]
        params['author_email'] = ",".join(contact_loop.get_tag(['Email_address']))
        contact_people = [', '.join(x) for x in contact_loop.get_tag(['Family_name', 'Given_name'])]
        params['contact_person1'] = contact_people[0]
        params['contact_person2'] = contact_people[1]

        ranges = configuration['ets']['deposition_ranges']
        if len(ranges) == 0:
            raise ServerError('Server configuration error.')

        # If they have already deposited, just keep the same BMRB ID. A pre-existing BMRB ID also
        # means this is a re-deposit (the entry was unlocked after a prior deposition), so we move
        # the ETS status back to 'nd' rather than creating a brand-new ETS record.
        bmrbnum = self.metadata.get('bmrbnum', None)
        is_redeposit = bool(bmrbnum)
        if configuration['debug'] and configuration['ets']['host'] == 'CHANGE_ME' and not bmrbnum:
            bmrbnum = 999999
        if bmrbnum:
            params['bmrbnum'] = bmrbnum
            if is_redeposit:
                self.set_ets_status('nd', 'Deposition re-submitted by depositor')
        else:
            conn = get_ets_connection()
            cur = conn.cursor()

            try:
                # Determine which bmrbnum to use - one range at a time
                bmrbnum: Optional[int] = None
                for id_range in ranges:
                    # Get the existing IDs from ETS
                    bmrb_sql: str = 'SELECT bmrbnum FROM entrylog WHERE bmrbnum >= %s AND bmrbnum <= %s;'
                    cur.execute(bmrb_sql, [id_range[0], id_range[1]])

                    # Calculate the list of valid IDs. The configured ranges are
                    # intentionally half-open: the upper bound is exclusive and is
                    # never assignable.
                    existing_ids: set = set([_[0] for _ in cur.fetchall()])
                    ids_in_range: set = set(range(id_range[0], id_range[1]))
                    assignable_ids = sorted(list(ids_in_range.difference(existing_ids)))

                    # A valid ID has been found in this range
                    if len(assignable_ids) > 0:
                        bmrbnum = assignable_ids[0]
                        break
                    else:
                        logging.warning('No valid IDs found in range %d to %d. Continuing to next range...' %
                                        (id_range[0], id_range[1]))

                if not bmrbnum:
                    logging.error('No valid IDs remaining in any of the ranges!')
                    raise ServerError('Could not find a valid BMRB ID to assign. Please contact us.')

                params['bmrbnum'] = bmrbnum

                # Create the deposition record
                insert_query = """
INSERT INTO entrylog (depnum, bmrbnum, status, submission_date, accession_date, onhold_status, molecular_system,
                      contact_person1, contact_person2, submit_type, source, lit_search_required, author_email,
                      restart_id, last_updated, nmr_dep_code)
  VALUES (nextval('depnum_seq'), %(bmrbnum)s, %(status)s, %(submission_date)s, %(accession_date)s, %(onhold_status)s,
                             %(molecular_system)s, %(contact_person1)s, %(contact_person2)s, %(submit_type)s,
                             %(source)s, %(lit_search_required)s, %(author_email)s, %(restart_id)s, %(last_updated)s,
                             %(restart_id)s)"""
                cur.execute(insert_query, params)
                log_sql = """
INSERT INTO logtable (logid,depnum,actdesc,newstatus,statuslevel,logdate,login)
  VALUES (nextval('logid_seq'),currval('depnum_seq'),'NEW DEPOSITION','nd',1,now(),'')"""
                cur.execute(log_sql)
                conn.commit()
            except psycopg2.IntegrityError:
                logging.exception('Could not assign the chosen BMRB ID - it was already assigned.')
                conn.rollback()
                raise ServerError('Could not create deposition. Please try again.')

        # Assign the BMRB ID in all the appropriate places in the entry
        final_entry.entry_id = bmrbnum

        # Write the final deposition to disk
        self.write_file('deposition.str', str(final_entry).encode(), root=True)
        self.metadata['entry_deposited'] = True
        self.metadata['deposition_date'] = datetime.now(timezone.utc).strftime("%I:%M %p on %B %d, %Y")
        self.metadata['bmrbnum'] = bmrbnum
        self.metadata['server_version_at_deposition'] = get_release()
        self.commit('Deposition submitted!')

        # Return the assigned BMRB ID
        return bmrbnum

    def get_ets_status(self) -> Optional[str]:
        """ Return the current ETS status code for this deposition's assigned BMRB ID.

        Returns None when there is nothing to check against: the deposition has no BMRB ID yet,
        ETS is mocked (local/dev), or no entry tracking record exists for the BMRB ID. """

        if ets_mocked():
            return None
        bmrbnum = self.metadata.get('bmrbnum')
        if not bmrbnum:
            return None
        conn = get_ets_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT status FROM entrylog WHERE bmrbnum = %s;', [bmrbnum])
            row = cur.fetchone()
            return row[0].strip() if row and row[0] else None
        finally:
            conn.close()

    def set_ets_status(self, new_status: str, action_description: str) -> None:
        """ Set the ETS status for this deposition's BMRB ID and record a logtable entry describing
        the change. No-op when ETS is mocked (local/dev). """

        if ets_mocked():
            return
        bmrbnum = self.metadata.get('bmrbnum')
        if not bmrbnum:
            raise ServerError('Cannot update entry tracking status: this deposition has no assigned BMRB ID.')
        conn = get_ets_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT depnum FROM entrylog WHERE bmrbnum = %s;', [bmrbnum])
            row = cur.fetchone()
            if not row:
                raise ServerError('Cannot update entry tracking status: no record for BMRB ID %s.' % bmrbnum)
            depnum = row[0]
            cur.execute('UPDATE entrylog SET status = %s, last_updated = %s WHERE bmrbnum = %s;',
                        [new_status, date.today().isoformat(), bmrbnum])
            log_sql = """
INSERT INTO logtable (logid, depnum, actdesc, newstatus, statuslevel, logdate, login)
  VALUES (nextval('logid_seq'), %s, %s, %s, 1, now(), '')"""
            cur.execute(log_sql, [depnum, action_description, new_status])
            conn.commit()
        except psycopg2.Error:
            conn.rollback()
            logging.exception('Failed to update ETS status to %s for BMRB ID %s', new_status, bmrbnum)
            raise ServerError('Could not update the entry tracking status. Please try again.')
        finally:
            conn.close()

    @property
    def entry(self) -> pynmrstar.Entry:
        """ Return the NMR-STAR entry for this entry. """

        if self._cached_entry is not None:
            return self._cached_entry

        entry_location = os.path.join(self._entry_dir, 'entry.str')

        try:
            return pynmrstar.Entry.from_file(entry_location)
        except Exception as e:
            raise ServerError('Error loading an entry!\nError: %s\nEntry location:%s' % (repr(e), entry_location))

    @entry.setter
    def entry(self, entry: pynmrstar.Entry) -> None:
        """ Save an entry in the standard place. """

        self.raise_write_errors()
        self.write_file('entry.str', str(entry).encode(), root=True)
        self._cached_entry = entry
        self._modified_files = True

    def get_file(self, path: str, root: bool = True) -> BinaryIO:
        """ Returns the current version of a file from the repo. """

        secured_path, secured_filename = secure_full_path(path)
        if not secured_filename:
            raise RequestError('Cannot access directories, just files.')
        try:
            if root:
                return open(os.path.join(self._entry_dir, secured_filename), "rb")
            else:
                return open(os.path.join(self._entry_dir, 'data_files', secured_path, secured_filename), 'rb')
        except IOError:
            raise RequestError('No file with that name saved for this entry.')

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

        if not self._initialize:
            if self.metadata['entry_deposited']:
                raise RequestError('Entry already deposited, no changes allowed.')
        if self._read_only:
            raise ServerError('Cannot write to a deposition opened read-only!')

    def write_file(self, filename: str,
                   data: Optional[bytes] = None,
                   source_path: Optional[str] = None,
                   root: bool = False,
                   move: bool = False) \
            -> str:
        """ Adds (or overwrites) a file to the repo. Returns the name of the written file.

        When a source_path is given, set move=True to move it into place via an atomic
        rename instead of copying. The source must be on the same filesystem as the repo. """

        # The submission info file should always be writeable. (Only the real one in the root: an uploaded data
        #  file may have the same name, and must not get past the check.)
        if not (root and filename == 'submission_info.json'):
            self.raise_write_errors()
        else:
            # Even if the submission file, it can't be written if opened read-only
            if self._read_only:
                raise ServerError('Cannot write to a deposition opened read-only!')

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

    def commit(self, message: str) -> bool:
        """ Commits the changes to the repository with a message. """

        # No recorded changes
        if not self._modified_files and self._live_metadata == self._original_metadata:
            return False

        # Store the IP of the user making the change. We purposefully do this after checking for modified files, as we don't want
        #  to update it just because a user loaded a deposition - only when they change one.
        try:
            self.metadata['last_ip'] = flask.request.environ['REMOTE_ADDR']
        except RuntimeError:
            pass

        # Check if the metadata has changed
        if self._live_metadata != self._original_metadata:
            self.write_file('submission_info.json',
                            json.dumps(self._live_metadata, indent=2, sort_keys=True).encode(),
                            root=True)

        # See if they wrote the same value to an existing file
        if not self._repo.untracked_files and not [item.a_path for item in self._repo.index.diff(None)]:
            return False

        # Add the changes, commit
        self._repo.git.add(all=True)
        self._repo.git.commit(message=message)
        self._update_database_metadata()
        self._modified_files = False
        return True
