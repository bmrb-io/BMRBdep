import io
import json
from pathlib import Path

import pytest

from conftest import TRUSTED_IP, USER, create, follow_link, submit


def upload(client, deposition, name='data.txt', content=b'data'):
    return client.post(f'/deposition/{deposition}/file', data={'file': (io.BytesIO(content), name)})


# ---- E-mails ----

def test_untrusted_host_is_refused(client, sent):
    response = client.post('/deposition/new', data={'email': USER, 'deposition_nickname': 'test'},
                           headers={'Host': 'evil.example'})
    assert response.status_code == 400
    assert not sent


def test_nickname_is_escaped_in_email(client, sent):
    deposition = create(client, nickname='<h1>hello</h1>').get_json()['deposition_id']
    follow_link(client, sent[-1])
    client.get(f'/deposition/{deposition}/resend-validation-email')
    assert len(sent) == 2
    for message in sent:
        assert '<h1>' not in message.html and '&lt;h1&gt;' in message.html


def test_rate_limit_per_recipient(client, sent):
    codes = [create(client, email=_).status_code for _ in [USER, USER.upper()] * 6]
    assert codes == [200] * 10 + [429] * 2
    assert len(sent) == 10
    assert create(client, email='other@example.net').status_code == 200


def test_resending_is_limited(client, sent, deposition):
    codes = [client.get(f'/deposition/{deposition}/resend-validation-email').status_code for _ in range(10)]
    assert codes == [200] * 9 + [429]  # Creating the deposition sent the first


def test_trusted_addresses_are_not_limited(client, sent):
    client.environ_base['REMOTE_ADDR'] = TRUSTED_IP
    assert {create(client).status_code for _ in range(12)} == {200}


# ---- Uploads ----

def test_upload_before_validating_email(client, deposition):
    """ Unlike BMRBdep, this is allowed, as automated_deposition_demo does it. """

    assert upload(client, deposition).status_code == 200


def test_quota(bmrbdep, client, deposition, monkeypatch):
    # The largest file that nginx_configuration_example.conf lets through must fit
    assert bmrbdep._DEPOSITION_QUOTA_BYTES > 2 * 100 * 1024 ** 3
    used = bmrbdep.depositions.DepositionRepo(deposition).get_disk_usage()
    monkeypatch.setattr(bmrbdep, '_DEPOSITION_QUOTA_BYTES', used + 100_000)
    assert upload(client, deposition, content=b'x' * 60_000).status_code == 413
    assert upload(client, deposition, content=b'x' * 30_000).status_code == 200


def test_uploaded_html_is_not_displayed(bmrbdep, client, sent, deposition):
    upload(client, deposition, 'page.html', b'<script>alert(1)</script>')
    follow_link(client, sent[-1])
    assert submit(client, bmrbdep, deposition).status_code == 200
    entry_id = client.get('/deposition/released').get_json()[-1]['id']
    for url in (f'/deposition/{deposition}/file/page.html', f'/deposition/released/{entry_id}/page.html'):
        response = client.get(url)
        assert response.data == b'<script>alert(1)</script>'
        assert response.headers['Content-Disposition'].startswith('attachment')
        assert response.headers['X-Content-Type-Options'] == 'nosniff'


# ---- Sessions ----

def test_session_cookie_attributes(client):
    cookie = create(client).headers['Set-Cookie']
    assert 'Secure' in cookie and 'HttpOnly' in cookie and 'SameSite=Lax' in cookie


def test_credentials_are_not_stored(bmrbdep, client, deposition):
    second = create(client).get_json()['deposition_id']
    copy = client.post(f'/deposition/{deposition}/duplicate', data={'deposition_nickname': 'copy'}).get_json()
    for uuid in (second, copy['deposition_id']):
        path = Path(bmrbdep.configuration['repo_path'], uuid[0], uuid[1], uuid, 'submission_info.json')
        headers = json.loads(path.read_text())['deposition_origination']['request']
        assert 'Host' in headers and 'Cookie' not in headers


# ---- Errors and limits ----

def test_local_ip_matching(bmrbdep):
    from bmrbdep.common import is_local_ip
    assert is_local_ip('192.0.2.7') and is_local_ip('198.51.100.20')
    assert not is_local_ip('192.0.2.70') and not is_local_ip('198.51.1.1') and not is_local_ip(None)


@pytest.mark.parametrize('address, has_traceback', [('192.0.2.7', True), ('192.0.2.70', False)])
def test_unhandled_errors(client, deposition, address, has_traceback):
    client.environ_base['REMOTE_ADDR'] = address
    entry = client.get(f'/deposition/{deposition}').get_json()
    del entry['commit']
    entry['saveframes'][0]['tags'][-1][1] = 'changed'
    response = client.put(f'/deposition/{deposition}', json=entry)
    assert response.status_code == 500
    assert (b'Traceback' in response.data) == has_traceback


def test_new_deposition_size_is_limited(client):
    assert create(client, junk='x' * 2 * 1024 ** 2).status_code == 413


def test_large_entry_can_be_submitted(client, deposition):
    entry = 'data_x\n' + '# padding\n' * 100_000
    response = client.post(f'/deposition/{deposition}/deposit', data={'deposition_contents': entry},
                           content_type='multipart/form-data')
    # Refused for not having a validated e-mail, rather than for its size
    assert 'validate your e-mail' in response.get_json()['error']


def test_deposition_survives_pubmed_outage(bmrbdep, monkeypatch):
    import pynmrstar
    import requests
    from bmrbdep.helpers import pubmed

    def fail(*_, **kwargs):
        assert kwargs['timeout']
        raise requests.exceptions.ReadTimeout

    monkeypatch.setattr(pubmed.requests, 'get', fail)
    citation = pynmrstar.Saveframe.from_scratch('citation_1', '_Citation')
    citation.add_tag('PubMed_ID', '1')
    pubmed.update_citation_with_pubmed(citation)
    assert 'PubMed' in citation['Note_to_annotator'][0]
