import json
import os
import re
import smtplib
import stat
import sys
import time

import pytest

from conftest import ADMIN, create

USER = 'user@example.net'
UNKNOWN = (550, b'5.1.1 User unknown')


@pytest.fixture
def mail_queue(bmrbdep):
    from bmrbdep.helpers import mail_queue
    return mail_queue


class Relay:
    """ Stands in for the connection to the mail relay. """

    def __init__(self):
        self.sent = []
        self.connections = 0
        self.refuse_connection = None
        self.error = None
        self.replies = {}

    def configure_host(self):
        self.connections += 1
        if self.refuse_connection:
            raise self.refuse_connection
        return self

    def sendmail(self, sender, recipients, message):
        if self.error:
            raise self.error
        replies = {_: self.replies[_] for _ in recipients if _ in self.replies}
        if len(replies) == len(recipients):
            raise smtplib.SMTPRecipientsRefused(replies)
        self.sent.append((sender, [_ for _ in recipients if _ not in replies], message))
        return replies

    def quit(self):
        pass

    close = quit


@pytest.fixture
def relay(bmrbdep, mail_queue, tmp_path, monkeypatch):
    """ Has the server use a queue, whose messages go to this relay. """

    relay = Relay()
    monkeypatch.setitem(bmrbdep.application.extensions, 'mail', None)  # Has it restored afterwards
    mail = mail_queue.QueuedMail(bmrbdep.application, mail_queue.MailQueue(str(tmp_path / 'queue')))
    monkeypatch.setattr(mail, 'connect', lambda: relay, raising=False)
    for module in ('bmrbdep', 'bmrbdep.user_endpoints', 'bmrbdep.admin_endpoints'):
        monkeypatch.setattr(sys.modules[module], 'mail', mail)
    relay.queue = mail.queue
    relay.sender = mail_queue.Sender(mail)
    relay.mail = mail
    return relay


@pytest.fixture
def user(bmrbdep, relay, tmp_path, monkeypatch):
    """ A client whose requests really queue their e-mail, unlike with the `client` fixture. """

    from bmrbdep.helpers import rate_limit
    monkeypatch.setattr(rate_limit, '_DATABASE_PATH', str(tmp_path / 'rate_limits.sqlite3'))
    client = bmrbdep.application.test_client()
    client.environ_base.update({'REMOTE_ADDR': '203.0.113.5', 'wsgi.url_scheme': 'https'})
    return client


@pytest.fixture
def clock(mail_queue, monkeypatch):
    """ Lets a test move time forward. """

    class Clock:
        now = time.time()

        def time(self):
            return self.now

        def time_ns(self):
            return int(self.now * 1e9)

    clock = Clock()
    monkeypatch.setattr(mail_queue, 'time', clock)
    return clock


def add(relay, *recipients):
    relay.queue.add('help@example.org', recipients or [USER], b'message', 'subject')


# ---- Requests ----

def test_request_queues_and_sender_sends(user, relay):
    response = create(user)
    assert response.status_code == 200
    assert relay.connections == 0
    waiting, = relay.queue.waiting()
    assert set(waiting['recipients']) == {USER, 'log@example.org'}

    relay.sender.run_once()
    (sender, recipients, message), = relay.sent
    assert sender == 'help@bmrb.io'
    assert set(recipients) == {USER, 'log@example.org'}
    assert re.search(rb'^Reply-To: ', message, re.MULTILINE) and b'log@example.org' not in message
    assert relay.queue.waiting() == []
    assert not [_ for _ in os.listdir(relay.queue.directory) if _.endswith('.eml')]


def test_request_succeeds_while_the_relay_is_down(user, relay, clock):
    relay.refuse_connection = ConnectionRefusedError()
    assert create(user).status_code == 200
    relay.sender.run_once()
    assert len(relay.queue.waiting()) == 1

    # It waits before connecting again, and doesn't blame the message
    relay.sender.run_once()
    assert relay.connections == 1
    assert 'ConnectionRefusedError' in relay.queue.relay_error()
    relay.refuse_connection = None
    clock.now += 31
    relay.sender.run_once()
    assert len(relay.sent) == 1
    assert relay.queue.relay_error() is None


def test_sends_directly_if_the_message_cannot_be_queued(user, relay, monkeypatch):
    def full(*_):
        raise OSError(28, 'No space left on device')

    direct = []
    monkeypatch.setattr(relay.queue, 'add', full)
    monkeypatch.setattr(relay, 'send', lambda message, *_: direct.append(message), raising=False)
    monkeypatch.setattr(Relay, '__enter__', lambda self: self, raising=False)
    monkeypatch.setattr(Relay, '__exit__', lambda *_: None, raising=False)
    assert create(user).status_code == 200
    assert direct[0].recipients == [USER]


def test_queue_is_private(relay):
    add(relay)
    assert stat.S_IMODE(os.stat(relay.queue.directory).st_mode) == 0o700


def test_no_queue_outside_uwsgi(mail_queue):
    assert mail_queue.open_queue() is None


# ---- Refused addresses ----

def test_depositor_is_told_about_a_refused_address(user, relay):
    deposition = create(user, email='typo@example.net').get_json()['deposition_id']
    status = f'/deposition/{deposition}/check-valid'
    assert user.get(status).get_json()['refused_email'] is None

    relay.replies = {'typo@example.net': UNKNOWN}
    relay.sender.run_once()
    # The copy to logging_emails was still sent, and nothing is retried
    assert relay.sent[0][1] == ['log@example.org']
    assert relay.queue.waiting() == []
    assert user.get(status).get_json()['refused_email'] == 'typo@example.net'
    assert relay.queue.problem() is None

    # The address works after all
    relay.replies = {}
    user.get(f'/deposition/{deposition}/resend-validation-email')
    relay.sender.run_once()
    assert user.get(status).get_json()['refused_email'] is None


@pytest.mark.parametrize('code, reply, refused', [
    (550, b'5.1.1 User unknown', True),
    (550, b'5.1.10 RESOLVER.ADR.RecipientNotFound', True),
    (550, b'5.1.2 Bad destination system', True),
    (550, b'5.2.1 Mailbox disabled', True),
    # These are about us, not about the address
    (550, b'5.1.8 Bad sender', False),
    (550, b'5.7.1 Relaying denied', False),
    (554, b'Relay access denied', False),
    (452, b'4.2.2 Mailbox full', False),
    (451, b'4.7.1 Greylisted', False)])
def test_what_counts_as_refused(relay, code, reply, refused):
    add(relay)
    relay.replies = {USER: (code, reply)}
    relay.sender.run_once()
    assert relay.queue.is_refused(USER.upper()) is refused
    assert bool(relay.queue.waiting()) is not refused


def test_only_recipients_not_reached_are_retried(relay, clock):
    add(relay, USER, 'other@example.net')
    relay.replies = {USER: (451, b'4.7.1 Greylisted')}
    relay.sender.run_once()
    relay.sender.run_once()
    assert [_[1] for _ in relay.sent] == [['other@example.net']]
    relay.replies = {}
    clock.now += 31
    relay.sender.run_once()
    assert [_[1] for _ in relay.sent] == [['other@example.net'], [USER]]


# ---- Retrying ----

def test_a_failing_message_does_not_hold_up_others(relay):
    add(relay, 'first@example.net')
    add(relay)
    original = relay.sendmail

    def sendmail(sender, recipients, message):
        if recipients == ['first@example.net']:
            raise smtplib.SMTPServerDisconnected('Connection unexpectedly closed')
        return original(sender, recipients, message)

    relay.sendmail = sendmail
    relay.sender.run_once()
    assert [_[1] for _ in relay.sent] == [[USER]]
    assert relay.connections == 2
    waiting, = relay.queue.waiting()
    assert waiting['attempts'] == 1 and 'unexpectedly closed' in waiting['error']


def test_gives_up_after_four_days(relay, clock):
    add(relay)
    relay.error = smtplib.SMTPDataError(552, b'5.3.4 Message too big')
    start = clock.now
    while relay.queue.waiting():
        relay.sender.run_once()
        clock.now += 60
        assert clock.now < start + 5 * 24 * 60 * 60
    assert clock.now > start + 4 * 24 * 60 * 60
    # Quickly at first, and then hourly
    assert 90 < relay.connections < 110
    failure, = relay.queue.failures()
    assert failure['recipients'] == [USER] and 'too big' in failure['error']


def test_clean_up(relay, clock):
    add(relay)
    directory = relay.queue.directory
    for name in ('1.eml', '2.json.0.tmp', 'refused/a.json', 'failed/b.json'):
        with open(os.path.join(directory, name), 'w') as file:
            file.write('{}')
    clock.now += 2 * 60 * 60
    relay.queue.clean_up()
    assert not {'1.eml', '2.json.0.tmp'} & set(os.listdir(directory))
    assert os.listdir(directory + '/refused') and os.listdir(directory + '/failed')
    clock.now += 31 * 24 * 60 * 60
    relay.queue.clean_up()
    assert not os.listdir(directory + '/refused') and not os.listdir(directory + '/failed')
    # However old, a message is only removed once it was sent or given up on
    assert relay.queue.message(relay.queue.waiting()[0]) == b'message'


# ---- Monitoring ----

def test_mail_status(user, relay, clock):
    def problem():
        response = user.get('/deposition/mail-status')
        text = response.get_json()['problem']
        assert response.status_code == (503 if text else 200)
        return text

    assert 'not running' in problem()
    relay.sender.run_once()
    assert problem() is None

    relay.refuse_connection = smtplib.SMTPAuthenticationError(535, b'5.7.8 secret detail')
    add(relay)
    for _ in range(14):
        relay.sender.run_once()
        clock.now += 60
    assert problem() is None
    clock.now += 120
    relay.sender.run_once()
    assert re.fullmatch(r'An e-mail has been waiting to be sent for 16 minutes\.', problem())
    relay.refuse_connection = None
    clock.now += 5 * 60
    relay.sender.run_once()
    assert problem() is None

    clock.now += 6 * 60
    assert 'not running' in problem()


def test_refusal_of_a_configured_address_is_a_problem(user, relay):
    add(relay, 'log@example.org')
    relay.replies = {'log@example.org': UNKNOWN}
    relay.sender.run_once()
    assert 'configuration' in user.get('/deposition/mail-status').get_json()['problem']


def test_mail_status_without_a_queue(client):
    assert client.get('/deposition/mail-status').status_code == 503


def test_admin_page(user, relay):
    assert user.get('/deposition/admin/mail').status_code == 403
    user.post('/deposition/request-email-access', data={'email': ADMIN})
    relay.sender.run_once()
    body = relay.sent[-1][2].replace(b'=\r\n', b'').replace(b'=\n', b'').replace(b'=3D', b'=').decode()
    user.get(re.search(r'href="https?://[^/]+([^"]+)"', body).group(1))

    add(relay, 'typo@example.net')
    relay.replies = {'typo@example.net': UNKNOWN}
    relay.sender.run_once()
    add(relay)
    result = user.get('/deposition/admin/mail').get_json()
    assert result['problem'] is None and result['relay_error'] is None
    assert [_['recipients'] for _ in result['waiting']] == [[USER]]
    assert [(_['recipients'], _['error']) for _ in result['failures']] == [(['typo@example.net'], '550 5.1.1 User unknown')]
    assert 'message' not in json.dumps(result)
