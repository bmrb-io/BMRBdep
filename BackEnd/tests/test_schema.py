import os
import shutil

import pynmrstar
import pytest

from conftest import SCHEMA_DATA, create


@pytest.fixture
def common(bmrbdep, tmp_path, monkeypatch):
    """ The common module, using a copy of the current schemas which the test may change. """

    from bmrbdep import common
    version = common.configuration['schema_version']
    for path in SCHEMA_DATA.glob(version + '*'):
        shutil.copy(path, tmp_path)
    monkeypatch.setattr(common, '_schema_file', lambda name: str(tmp_path / name))
    common._parse_schema.cache_clear()
    yield common
    common._parse_schema.cache_clear()


def test_schema_is_parsed_once(common, tmp_path):
    version = common.configuration['schema_version']
    schemas = [common.get_pynmrstar_schema(_) for _ in (version, version + '-sm') * 2]
    assert [_.version for _ in schemas[:2]] == [version, version + '-sm']
    assert schemas[0] is schemas[2] and schemas[1] is schemas[3]


def test_changed_schema_file_is_parsed_again(common, tmp_path):
    version = common.configuration['schema_version']
    path = tmp_path / (version + '.xml')
    before = common.get_pynmrstar_schema(version)

    # Even if it is the same size
    text = path.read_text()
    path.write_text(text.replace('_Entry.Title', '_Entry.Titel'))
    os.utime(path, ns=(1, 1))
    after = common.get_pynmrstar_schema(version)
    assert '_entry.title' in before.schema and '_entry.titel' not in before.schema
    assert '_entry.titel' in after.schema and '_entry.title' not in after.schema


def test_unknown_schema(common):
    from bmrbdep.exceptions import RequestError
    for function in (common.get_schema, common.get_pynmrstar_schema):
        with pytest.raises(RequestError):
            function('0.0.0.0')


@pytest.mark.parametrize('kind', ['macromolecule', 'small molecule'])
def test_creating_depositions_does_not_change_the_schema(client, bmrbdep, common, kind):
    """ Every request in a worker shares the parsed schema. """

    version = common.configuration['schema_version'] + ('-sm' if kind == 'small molecule' else '')
    for _ in range(2):
        response = create(client, deposition_type=kind)
        assert response.status_code == 200
    deposition = response.get_json()['deposition_id']
    assert client.post(f'/deposition/{deposition}/duplicate',
                       data={'deposition_nickname': 'copy', 'deposition_type': kind}).status_code == 200

    assert common._parse_schema.cache_info().misses == 1
    shared, fresh = common.get_pynmrstar_schema(version), pynmrstar.Schema(common._schema_file(version + '.xml'))
    for attribute in ('version', 'schema', 'schema_order', 'category_order', 'enumerations', 'saveframe_categories'):
        assert getattr(shared, attribute) == getattr(fresh, attribute)
