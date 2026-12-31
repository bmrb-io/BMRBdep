""" Knowing the ID of a released entry must not be enough to see or change the deposition. """

import io

import pytest

from conftest import USER, create, follow_link, submit


@pytest.fixture
def released(bmrbdep, client, sent):
    """ The ID of a released deposition, which `client` made. """

    deposition = create(client).get_json()['deposition_id']
    follow_link(client, sent[-1])
    assert upload(client, deposition).status_code == 200
    assert submit(client, bmrbdep, deposition).status_code == 200
    return deposition


def upload(client, deposition, content=b'data'):
    return client.post(f'/deposition/{deposition}/file', data={'file': (io.BytesIO(content), 'data.txt')})


def test_listing_does_not_include_the_restart_id(new_client, released):
    response = new_client().get('/deposition/released')
    assert response.get_json()[-1]['title'] == 'test'
    assert 'restart_id' not in response.get_json()[-1]
    assert released not in response.get_data(as_text=True)


def test_id_alone_gives_no_access(new_client, released):
    stranger = new_client()
    url = f'/deposition/{released}'
    entry_id = stranger.get('/deposition/released').get_json()[-1]['id']
    for response in (stranger.get(url), stranger.get(url.upper().replace('/DEPOSITION', '/deposition')),
                     stranger.put(url, json={}), upload(stranger, released, b'changed'),
                     stranger.delete(f'{url}/file/data.txt'), stranger.get(f'{url}/file/data.txt'),
                     stranger.post(f'{url}/duplicate', data={'deposition_nickname': 'copy'}),
                     stranger.post(f'{url}/deposit', data={'deposition_contents': 'data_x'}),
                     stranger.get(f'{url}/check-valid')):
        assert response.status_code == 403
        assert USER not in response.get_data(as_text=True)
    # What was released is still public, and unchanged
    assert stranger.get(f'/deposition/released/{entry_id}').status_code == 200
    assert stranger.get(f'/deposition/released/{entry_id}/data.txt').data == b'data'


def test_depositor_can_still_edit_after_submitting(bmrbdep, client, released):
    assert client.get(f'/deposition/{released}').get_json()['entry_deposited'] is True
    assert upload(client, released, b'changed').status_code == 200
    assert submit(client, bmrbdep, released).status_code == 200


def test_emailed_link_gives_access(new_client, sent, released):
    browser = new_client()
    # Anybody can have the link sent, but only to the depositor
    assert browser.get(f'/deposition/{released}/resend-validation-email').status_code == 200
    assert sent[-1].recipients == [USER]
    assert browser.get(f'/deposition/{released}').status_code == 403
    assert follow_link(browser, sent[-1]).status_code == 302
    assert browser.get(f'/deposition/{released}').status_code == 200
    assert upload(browser, released, b'changed').status_code == 200


def test_access_is_per_deposition(new_client, released):
    other = new_client()
    create(other)
    assert other.get(f'/deposition/{released}').status_code == 403


def test_unreleased_depositions_can_be_shared_by_id(bmrbdep, new_client, client, sent, deposition):
    assert new_client().get(f'/deposition/{deposition}').status_code == 200
    follow_link(client, sent[-1])
    assert submit(client, bmrbdep, deposition, release='Hold for 4 weeks').status_code == 200
    assert new_client().get(f'/deposition/{deposition}').status_code == 200


def test_session_with_many_depositions_fits_in_a_cookie(bmrbdep, client):
    with client.session_transaction() as session:
        session['depositions'] = ['%032x-....' % (i * 7919 ** 9) for i in range(bmrbdep._MAX_SESSION_DEPOSITIONS)]
    response = create(client)
    assert len(response.headers['Set-Cookie']) < 4000
    with client.session_transaction() as session:
        assert len(session['depositions']) == bmrbdep._MAX_SESSION_DEPOSITIONS
        assert session['depositions'][-1] == response.get_json()['deposition_id']
