#!/usr/bin/env python3

import functools
import os
import pathlib
import zlib
from typing import Tuple, Iterable, List, Optional

import pynmrstar
import simplejson as json
import werkzeug.utils

from bmrbdep.exceptions import ServerError, RequestError

root_dir: str = os.path.dirname(os.path.realpath(__file__))
with open(os.path.join(root_dir, 'configuration.json'), "r") as _config_file:
    configuration: dict = json.loads(_config_file.read())

# If we are running in docker, ignore the 'repo_path' and use the standard location
try:
    with open('/proc/self/cgroup', 'r') as _cgroup_file:
        in_docker = '/docker' in _cgroup_file.read()
    if in_docker or os.path.exists('/.dockerenv'):
        configuration['repo_path'] = '/opt/wsgi/depositions'
except IOError:
    pass

residue_mappings = {'polypeptide(L)': {'P': 'PRO', 'G': 'GLY', 'A': 'ALA', 'R': 'ARG', 'N': 'ASN',
                                       'D': 'ASP', 'C': 'CYS', 'Q': 'GLN', 'E': 'GLU', 'H': 'HIS',
                                       'I': 'ILE', 'L': 'LEU', 'K': 'LYS', 'M': 'MET', 'F': 'PHE',
                                       'S': 'SER', 'T': 'THR', 'W': 'TRP', 'Y': 'TYR', 'V': 'VAL',
                                       'U': 'SEC'},
                    'polyribonucleotide': {'A': 'A', 'C': 'C', 'G': 'G', 'T': 'T', 'U': 'U'},
                    'polydeoxyribonucleotide': {'A': 'DA', 'C': 'DC', 'G': 'DG', 'T': 'DT', 'U': 'DU'}}


def filter_null_values(values: Iterable[Optional[str]]) -> List[str]:
    """ Filters NMR-STAR null placeholders ("." and "?") and None out of a list of tag values. """

    return [_ for _ in values if _ != "." and _ != "?" and _ is not None]


def format_contact_names(given_family_pairs: Iterable[Iterable[Optional[str]]]) -> List[str]:
    """ Turns a list of (Given_name, Family_name) pairs (as returned by
    `loop.get_tag(['Given_name', 'Family_name'])`) into a list of "Given Family" strings,
    dropping NMR-STAR null placeholders and entries that come out empty. """

    names: List[str] = []
    for pair in given_family_pairs:
        parts = [p.strip() for p in filter_null_values(list(pair)) if p and p.strip()]
        if parts:
            names.append(" ".join(parts))
    return names


def is_admin_email(email: Optional[str]) -> bool:
    """ Returns whether the given e-mail address belongs to a configured administrator.

    The comparison is case-insensitive and whitespace-insensitive on both sides so that the
    session e-mail and the configured admin list don't have to match byte-for-byte. """

    if not email:
        return False
    normalized = email.strip().lower()
    admins = configuration.get('admin_emails') or []
    return normalized in {str(_).strip().lower() for _ in admins}


def is_local_ip(address: Optional[str]) -> bool:
    """ Returns whether an address is in the configured `local-ips`. Each entry is either a full address or the
    leading octets of a network: '144.92.167' covers 144.92.167.*, but '10.0.0.6' does not cover 10.0.0.60. """

    if not address:
        return False
    return any(address == _ or address.startswith(_.rstrip('.') + '.') for _ in configuration['local-ips'])


def _schema_file(name: str) -> str:
    """ Returns the path of a file in the schema directory. """

    # When running locally
    schema_dir = os.path.join(root_dir, '..', 'schema', 'schema_data')
    if not os.path.exists(schema_dir):
        schema_dir = os.path.join(root_dir, '..', 'schema_data')
        if not os.path.exists(schema_dir):
            raise IOError("No schema directory found: %s" % schema_dir)
    return os.path.join(schema_dir, name)


def get_schema(version: str) -> dict:
    """ Return the schema the front end uses from disk. """

    path = _schema_file(version + '.json.zlib')
    try:
        with open(path, 'rb') as schema_file:
            return json.loads(zlib.decompress(schema_file.read()).decode())
    except IOError:
        raise RequestError("Invalid schema version.")


# A parsed schema takes up about 50 MB in each uWSGI worker, so only keep as many as new depositions use: the
#  macromolecule and the small molecule one.
@functools.lru_cache(maxsize=2)
def _parse_schema(path: str, _modified: int, _size: int) -> pynmrstar.Schema:
    """ Parses a schema. The modification time and size are only there so that a changed file is parsed again. """

    return pynmrstar.Schema(path)


def get_pynmrstar_schema(version: str) -> pynmrstar.Schema:
    """ Return the schema to use with pynmrstar. It is shared between requests, so it must not be modified. """

    # Despite the name, this is the xlschem_ann.csv of the NMR-STAR dictionary
    path = _schema_file(version + '.xml')
    try:
        # Deploying can replace the file without restarting the server
        stat = os.stat(path)
        return _parse_schema(path, stat.st_mtime_ns, stat.st_size)
    except IOError:
        raise RequestError("Invalid schema version.")


def get_release():
    """ Returns the git branch and last commit that were present during the last release. """

    with open(os.path.join(root_dir, 'version.txt'), 'r') as version_file:
        return version_file.read().strip()


def secure_filename(filename: str) -> str:
    """ Wraps werkzeug secure_filename but raises an error if the filename comes out empty. """

    filename = werkzeug.utils.secure_filename(filename)
    if not filename:
        raise RequestError('Invalid upload file name. Please rename the file and try again.')
    return filename


def secure_full_path(path: str) -> Tuple[str, str]:
    """ Takes a path, secures each component, reassembles them,
        and returns (secure_path, secure_file_name)."""

    # This ensures that no hijinks in the file names or issues with OS file names exist
    joined_path_elements = [secure_filename(_) for _ in pathlib.Path(os.path.dirname(path)).parts if _]
    if joined_path_elements:
        file_path = os.path.join(*joined_path_elements)
    else:
        file_path = ''
    file_name: str = secure_filename(os.path.basename(path))

    return file_path, file_name

def list_all_depositions() -> Iterable[str]:
    repo = configuration['repo_path']

    for level1 in os.scandir(repo):
        if not level1.is_dir() or len(level1.name) != 1:
            continue
        for level2 in os.scandir(level1.path):
            if not level2.is_dir():
                continue
            for level3 in os.scandir(level2.path):
                if level3.is_dir():
                    yield level3.name
