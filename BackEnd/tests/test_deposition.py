import io

import pynmrstar

from conftest import USER, create, follow_link, submit


def test_submitting(bmrbdep, client, sent):
    deposition = create(client).get_json()['deposition_id']
    follow_link(client, sent.pop())
    entry = bmrbdep.depositions.DepositionRepo(deposition).get_entry()
    authors = entry.get_loops_by_category('_Entry_author')[0]
    authors.data[0][authors.tag_index('First_initial')] = 'A'
    authors.data[0][authors.tag_index('Middle_initials')] = 'BC'
    with bmrbdep.depositions.DepositionRepo(deposition) as repo:
        repo.write_entry(entry)
        repo.commit('Test setup')

    assert submit(client, bmrbdep, deposition).status_code == 200
    assert [_.recipients for _ in sent] == [[USER], ['annotators@bmrb.io']]
    submitted = pynmrstar.Entry.from_file(bmrbdep.depositions.DepositionRepo(deposition).get_file('deposition.str'))
    assert submitted.get_loops_by_category('_Entry_author')[0].get_tag(['First_initial', 'Middle_initials']) == \
        [['A.', 'B.C.']]


def test_annotators_are_not_emailed_in_debug_mode(bmrbdep, client, sent, monkeypatch):
    deposition = create(client).get_json()['deposition_id']
    follow_link(client, sent.pop())
    monkeypatch.setitem(bmrbdep.configuration, 'debug', True)
    assert submit(client, bmrbdep, deposition).status_code == 200
    assert [_.recipients for _ in sent] == [[USER]]


def test_upload_response(client, deposition):
    def upload(*names):
        return client.post(f'/deposition/{deposition}/file',
                           data={'file': [(io.BytesIO(_.encode()), _) for _ in names]}).get_json()

    # automated_deposition_demo reads 'filename'
    assert upload('one file.txt')['filename'] == 'one_file.txt'
    assert upload('a.txt', 'folder/b.txt')['filenames'] == ['a.txt', 'folder/b.txt']
