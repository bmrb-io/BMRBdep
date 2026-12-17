import io
import json
import re
from pathlib import Path

import pytest

from conftest import ADMIN, LOGGING_ADDRESS, TRUSTED_IP, create


def set_metadata(bmrbdep, deposition, **values):
    with bmrbdep.depositions.DepositionRepo(deposition) as repo:
        repo.metadata.update(values)
        repo.commit('Test setup')


def upload(client, deposition, name='data.txt', content=b'data'):
    return client.post(f'/deposition/{deposition}/file', data={'file': (io.BytesIO(content), name)})


def sign_in(client, sent, email):
    client.post('/deposition/request-email-access', data={'email': email})
    link = re.search(r'href="https?://[^/]+([^"]+)"', sent[-1].html).group(1)
    return client.get(link)


# ---- Links in e-mails ----

def test_untrusted_host_is_refused(client, sent):
    response = client.post('/deposition/request-email-access', data={'email': ADMIN}, headers={'Host': 'evil.example'})
    assert response.status_code == 400
    assert not sent


def test_nickname_is_escaped_in_email(client, sent):
    create(client, nickname='<h1>hello</h1>')
    assert '<h1>' not in sent[-1].html
    assert '&lt;h1&gt;' in sent[-1].html


@pytest.mark.parametrize('email, bcc', [(ADMIN, []), (ADMIN.upper(), []), ('user@example.net', [LOGGING_ADDRESS])])
def test_only_admin_links_are_not_copied(client, sent, email, bcc):
    client.post('/deposition/request-email-access', data={'email': email})
    assert list(sent[-1].bcc) == bcc


# ---- Rate limits ----

def test_rate_limit_per_recipient(client, sent):
    codes = [client.post('/deposition/request-email-access', data={'email': e}).status_code
             for e in ['a@example.net', 'A@example.net '] * 6]
    assert codes == [200] * 10 + [429] * 2
    assert len(sent) == 10
    assert client.post('/deposition/request-email-access', data={'email': 'b@example.net'}).status_code == 200


def test_rate_limit_per_client(client, sent):
    codes = [client.post('/deposition/request-email-access', data={'email': f'{i}@example.net'}).status_code
             for i in range(61)]
    assert codes == [200] * 60 + [429]


def test_resending_is_limited(client, sent, deposition):
    codes = [client.get(f'/deposition/{deposition}/resend-validation-email').status_code for _ in range(10)]
    assert codes == [200] * 9 + [429]  # Creating the deposition sent the first


def test_trusted_addresses_are_not_limited(client, sent):
    client.environ_base['REMOTE_ADDR'] = TRUSTED_IP
    for _ in range(15):
        assert client.post('/deposition/request-email-access', data={'email': 'a@example.net'}).status_code == 200


# ---- Uploads ----

def test_upload_requires_validated_email(bmrbdep, client, deposition):
    assert upload(client, deposition).status_code == 403
    set_metadata(bmrbdep, deposition, email_validated=True)
    assert upload(client, deposition).status_code == 200


def test_new_deposition_with_data_files(client):
    def files():
        return {'spectrum.txt': (io.BytesIO(b'data'), 'spectrum.txt'), 'email_validated': 'true'}

    assert create(client, **files()).status_code == 403
    client.environ_base['REMOTE_ADDR'] = TRUSTED_IP
    response = create(client, **files())
    assert response.status_code == 200
    assert client.get(f"/deposition/{response.get_json()['deposition_id']}/file/spectrum.txt").data == b'data'


def test_deposition_from_nan(client, sent):
    """ The request sent by deposit_experiments_to_bmrb() in nmrhub_api. """

    import pynmrstar
    entry = pynmrstar.Entry.from_scratch('nan')
    client.environ_base['REMOTE_ADDR'] = TRUSTED_IP
    response = client.post('/deposition/new', data={
        'email': 'user@example.net', 'deposition_nickname': 'title', 'deposition_type': 'macromolecule',
        'skip_validation': 'true', 'email_validated': 'true',
        'nmrstar_file': (io.BytesIO(str(entry).encode()), 'nmrstar_file'),
        'experiment.zip': (io.BytesIO(b'zip'), 'experiment.zip')})
    assert response.status_code == 200
    url = f"/deposition/{response.get_json()['deposition_id']}"
    assert client.delete(f'{url}/file/nmrstar_file').status_code == 200
    loaded = client.get(url).get_json()
    assert loaded['data_files'] == ['experiment.zip']
    assert loaded['email_validated'] is True


def test_quota(bmrbdep, client, deposition, monkeypatch):
    set_metadata(bmrbdep, deposition, email_validated=True)
    assert bmrbdep._DEPOSITION_QUOTA_BYTES >= 2 * 14 * 1024 ** 3
    used = bmrbdep.depositions.DepositionRepo(deposition, read_only=True).get_disk_usage()
    monkeypatch.setattr(bmrbdep, '_DEPOSITION_QUOTA_BYTES', used + 100_000)
    assert upload(client, deposition, content=b'x' * 60_000).status_code == 413
    assert upload(client, deposition, content=b'x' * 30_000).status_code == 200


def test_uploaded_html_is_not_displayed(bmrbdep, client, deposition):
    set_metadata(bmrbdep, deposition, email_validated=True)
    upload(client, deposition, 'page.html', b'<script>alert(1)</script>')
    response = client.get(f'/deposition/{deposition}/file/page.html')
    assert response.data == b'<script>alert(1)</script>'
    assert response.headers['Content-Disposition'].startswith('attachment')
    assert response.headers['X-Content-Type-Options'] == 'nosniff'


@pytest.mark.parametrize('name', ['data.txt', 'submission_info.json'])
def test_deposited_entry_is_sealed(bmrbdep, client, deposition, name):
    set_metadata(bmrbdep, deposition, email_validated=True, entry_deposited=True)
    assert upload(client, deposition, name).status_code == 400
    assert bmrbdep.depositions.DepositionRepo(deposition, read_only=True).get_data_file_list() == []


# ---- Sessions ----

def test_session_cookie_attributes(client, sent):
    cookie = sign_in(client, sent, ADMIN).headers['Set-Cookie']
    assert 'Secure' in cookie and 'HttpOnly' in cookie and 'SameSite=Lax' in cookie
    assert client.get('/deposition/session-info').get_json()['admin'] is True


def test_credentials_are_not_stored(bmrbdep, client, sent):
    sign_in(client, sent, ADMIN)
    deposition = create(client).get_json()['deposition_id']
    copy = client.post(f'/deposition/{deposition}/duplicate', data={'deposition_nickname': 'copy'}).get_json()
    for uuid in (deposition, copy['deposition_id']):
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
