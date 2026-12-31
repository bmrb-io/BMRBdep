""" Sends e-mail from a background process, so that requests don't wait for our mail relay, and don't fail when it
can't be reached.

A request saves its message in a directory which outlives the container. One uWSGI mule (see wsgi.conf) runs
run_sender(), which sends the messages, retries those that can't be sent yet, and records those that never can be.

The directory must be private: the messages contain links which give access to depositions. Its contents are:

    ID.json, ID.eml     A message waiting to be sent: who it is still to be sent to and how that has gone, and the
                        message itself. A message without its .json file isn't complete, and is not sent.
    refused/HASH.json   An address which the relay said doesn't exist. Removed if it later accepts the address.
    failed/ID.json      A message we stopped trying to send.
    sender.json         When the sender last ran, and why it can't connect to the relay, if it can't. """

import hashlib
import json
import logging
import os
import re
import smtplib
import time
from contextlib import suppress
from typing import Dict, Iterable, List, Optional
from uuid import uuid4

from flask_mail import Connection, Mail, Message, sanitize_address

from bmrbdep.common import configuration

# The parent is also where the web server's socket is, so build_angular.sh has checked that it exists (see SOCKET_DIR)
_QUEUE_DIRECTORY = '/var/lib/bmrbig/mail_queue'

# How long to wait before each new attempt. The last one repeats.
_RETRY_SECONDS = [30, 60, 2 * 60, 5 * 60, 10 * 60, 30 * 60, 60 * 60]
# If we can't connect, that says nothing about the messages, so check more often than that
_MAX_RECONNECT_SECONDS = 5 * 60
_GIVE_UP_SECONDS = 4 * 24 * 60 * 60
_KEEP_RECORDS_SECONDS = 30 * 24 * 60 * 60

# When to report a problem
_STUCK_SECONDS = 15 * 60
_SENDER_MISSING_SECONDS = 5 * 60

_RELAY_TIMEOUT_SECONDS = 60
_HEARTBEAT_SECONDS = 30


def _read(path: str) -> Optional[dict]:
    """ Returns what is in a JSON file, or None if it was removed in the meantime. """

    try:
        with open(path) as file:
            return json.load(file)
    except FileNotFoundError:
        return None


def _write(path: str, data: bytes) -> None:
    """ Writes a file such that it is either complete or not there, even if the server loses power. """

    temporary = '%s.%s.tmp' % (path, uuid4().hex)
    try:
        with open(temporary, 'wb') as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except OSError:
        with suppress(OSError):
            os.remove(temporary)
        raise


def _normalize(address: str) -> str:
    """ Returns an address the way that it is given to the relay, but in lower case. """

    return sanitize_address(address).strip().lower()


def _describe(code: int, reply: bytes) -> str:
    return '%s %s' % (code, reply.decode(errors='replace') if isinstance(reply, bytes) else reply)


def _address_does_not_exist(code: int, reply: bytes) -> bool:
    """ Whether the relay's reply to a recipient means that the address is wrong, as opposed to a problem with our
    account or the relay itself, for which it can also refuse every recipient. Goes by the enhanced status code
    (RFC 3463). Without one there is no telling, so the message is retried, and reported once it is stuck. """

    status = re.match(r'5\.(\d+)\.(\d+)\b', _describe(code, reply).split(' ', 1)[1])
    if not 500 <= code < 600 or not status:
        return False
    subject, detail = (int(_) for _ in status.groups())
    # 5.1.7 and 5.1.8 are about the sender's address. 5.2.1 is a mailbox which is disabled.
    return (subject == 1 and detail not in (0, 7, 8)) or (subject, detail) == (2, 1)


class MailQueue:
    """ The messages waiting to be sent, and what is known about those which couldn't be. """

    def __init__(self, directory: str):
        self.directory = directory
        for path in (directory, self._path('refused'), self._path('failed')):
            os.makedirs(path, exist_ok=True)
            os.chmod(path, 0o700)

    def _path(self, *names: str) -> str:
        return os.path.join(self.directory, *names)

    def _records(self, *directory: str) -> List[dict]:
        """ Returns the contents of the JSON files in a directory, oldest first. """

        names = sorted(_ for _ in os.listdir(self._path(*directory)) if _.endswith('.json') and _ != 'sender.json')
        return [_ for _ in (_read(self._path(*directory, name)) for name in names) if _]

    # ---- Used by requests ----

    def add(self, sender: str, recipients: Iterable[str], message: bytes, subject: str) -> None:
        """ Saves a message to be sent. """

        # Sorts by age
        message_id = '%020d-%s' % (time.time_ns(), uuid4().hex)
        _write(self._path(message_id + '.eml'), message)
        try:
            self._save({'id': message_id, 'created': time.time(), 'sender': sender, 'recipients': list(recipients),
                        'subject': subject, 'attempts': 0, 'next_attempt': 0, 'error': None})
        except OSError:
            with suppress(OSError):
                os.remove(self._path(message_id + '.eml'))
            raise

    def is_refused(self, address: str) -> bool:
        """ Whether the relay said that an address doesn't exist, the last time something was sent to it. """

        return os.path.exists(self._refusal_path(address))

    def waiting(self) -> List[dict]:
        return self._records()

    def failures(self) -> List[dict]:
        """ Returns the refused addresses and the messages we gave up on, newest first. """

        return sorted(self._records('refused') + self._records('failed'), key=lambda _: _['at'], reverse=True)

    def relay_error(self) -> Optional[str]:
        """ Returns why the sender can't connect to the relay, if it can't. """

        return (_read(self._path('sender.json')) or {}).get('error')

    def problem(self) -> Optional[str]:
        """ Returns what needs the attention of whoever runs the server, if anything does. This is public, so it
        doesn't include any addresses or replies from the relay. """

        now = time.time()
        sender = _read(self._path('sender.json'))
        if not sender or sender['at'] < now - _SENDER_MISSING_SECONDS:
            return 'The process which sends e-mail is not running.'
        waiting = self.waiting()
        if waiting and waiting[0]['created'] < now - _STUCK_SECONDS:
            return 'An e-mail has been waiting to be sent for %d minutes.' % ((now - waiting[0]['created']) // 60)
        # A depositor mistyping their address isn't a problem, but not being able to reach us is
        our_addresses = []
        for setting in ('admins', 'annotator_address', 'logging_emails'):
            value = configuration['smtp'].get(setting) or []
            our_addresses.extend(value if isinstance(value, list) else [value])
        if any(self.is_refused(_) for _ in our_addresses):
            return 'The mail relay refuses an e-mail address in the configuration file.'
        return None

    # ---- Used by the sender ----

    def _save(self, entry: dict) -> None:
        _write(self._path(entry['id'] + '.json'), json.dumps(entry).encode())

    def _remove(self, entry: dict) -> None:
        # The .json file first, as the message is only complete with it
        for extension in ('.json', '.eml'):
            with suppress(FileNotFoundError):
                os.remove(self._path(entry['id'] + extension))

    def _refusal_path(self, address: str) -> str:
        return self._path('refused', hashlib.sha256(_normalize(address).encode()).hexdigest() + '.json')

    def message(self, entry: dict) -> bytes:
        with open(self._path(entry['id'] + '.eml'), 'rb') as file:
            return file.read()

    def heartbeat(self, error: Optional[str]) -> None:
        _write(self._path('sender.json'), json.dumps({'at': time.time(), 'error': error}).encode())

    def record_attempt(self, entry: dict, replies: Dict[str, tuple]) -> None:
        """ Updates the queue after the relay accepted a message for all of its recipients other than those in
        `replies`, for which it gives the code and text the relay replied with. """

        remaining, error = [], None
        for recipient in entry['recipients']:
            if recipient not in replies:
                with suppress(FileNotFoundError):
                    os.remove(self._refusal_path(recipient))
            elif _address_does_not_exist(*replies[recipient]):
                reason = _describe(*replies[recipient])
                logging.warning('The mail relay refused the address %s: %s', recipient, reason)
                _write(self._refusal_path(recipient), json.dumps(
                    {'at': time.time(), 'recipients': [recipient], 'subject': entry['subject'],
                     'error': reason}).encode())
            else:
                remaining.append(recipient)
                error = _describe(*replies[recipient])

        if remaining:
            self.record_failure({**entry, 'recipients': remaining}, error)
        else:
            self._remove(entry)

    def record_failure(self, entry: dict, error: str) -> None:
        """ Tries a message again later, or gives up on it if it is too old. """

        now = time.time()
        if entry['created'] < now - _GIVE_UP_SECONDS:
            logging.error('Giving up on e-mail %s to %s: %s', entry['id'], entry['recipients'], error)
            _write(self._path('failed', entry['id'] + '.json'), json.dumps(
                {'at': now, 'recipients': entry['recipients'], 'subject': entry['subject'], 'error': error}).encode())
            self._remove(entry)
            return

        logging.warning('Could not send e-mail %s, will try again: %s', entry['id'], error)
        wait = _RETRY_SECONDS[min(entry['attempts'], len(_RETRY_SECONDS) - 1)]
        self._save({**entry, 'attempts': entry['attempts'] + 1, 'next_attempt': now + wait, 'error': error})

    def clean_up(self) -> None:
        """ Removes old records, and what is left of messages which were being saved when the server stopped. """

        now = time.time()
        for directory, _, names in os.walk(self.directory):
            for name in names:
                path = os.path.join(directory, name)
                with suppress(FileNotFoundError):
                    age = now - os.path.getmtime(path)
                    if directory == self.directory:
                        incomplete = name.endswith('.tmp') or (
                            name.endswith('.eml') and not os.path.exists(path.removesuffix('.eml') + '.json'))
                        remove = incomplete and age > 60 * 60
                    else:
                        remove = age > _KEEP_RECORDS_SECONDS
                    if remove:
                        os.remove(path)


class _RelayConnection(Connection):
    """ Flask-Mail's connection has no timeout, so it could wait for the relay forever. """

    def configure_host(self) -> smtplib.SMTP:
        host = (smtplib.SMTP_SSL if self.mail.use_ssl else smtplib.SMTP)(self.mail.server, self.mail.port,
                                                                         timeout=_RELAY_TIMEOUT_SECONDS)
        try:
            if self.mail.use_tls:
                host.starttls()
            if self.mail.username and self.mail.password:
                host.login(self.mail.username, self.mail.password)
        except Exception:
            host.close()
            raise
        return host


class _QueueConnection(Connection):
    """ Has Flask-Mail check and format a message as usual, but then saves it rather than sending it. """

    def __init__(self, mail: Mail, queue: MailQueue, subject: str):
        super().__init__(mail)
        self._queue = queue
        self._subject = subject

    def configure_host(self):
        return self

    def sendmail(self, sender: str, recipients: List[str], message: bytes, *_) -> None:
        self._queue.add(sender, recipients, message, self._subject)

    def quit(self) -> None:
        pass


class QueuedMail(Mail):
    """ Sends e-mail through the queue if there is one, and otherwise directly. """

    def __init__(self, app, queue: Optional[MailQueue]):
        super().__init__(app)
        self.queue = queue

    def connect(self) -> Connection:
        return _RelayConnection(self)

    def send(self, message: Message) -> None:
        if self.queue:
            try:
                with _QueueConnection(self, self.queue, message.subject) as connection:
                    message.send(connection)
                return
            except OSError:
                # Such as if the disk is full
                logging.exception('Could not add an e-mail to the queue, so sending it directly.')
        super().send(message)


def open_queue() -> Optional[MailQueue]:
    """ Returns the queue, or None if nothing would send what is in it, such as in local development. """

    try:
        # Only exists within uWSGI
        import uwsgi
    except ImportError:
        return None
    if 'mule' not in uwsgi.opt:
        return None
    try:
        return MailQueue(_QUEUE_DIRECTORY)
    except OSError:
        logging.exception('Could not open the mail queue. E-mail will be sent directly.')
        return None


def mail_problem(queue: Optional[MailQueue]) -> Optional[str]:
    """ Returns what is wrong with sending e-mail, if anything is. """

    return queue.problem() if queue else 'There is no mail queue, so e-mail is sent directly or not at all.'


class Sender:
    """ Sends what is in the queue. There must only be one, or messages are sent more than once. """

    def __init__(self, mail: QueuedMail):
        self._mail = mail
        self._queue: MailQueue = mail.queue
        self._error: Optional[str] = None
        self._connection_failures = 0
        self._next_connection = self._next_heartbeat = self._next_clean_up = 0.0

    def _heartbeat(self, error: Optional[str]) -> None:
        now = time.time()
        if error != self._error or now >= self._next_heartbeat:
            self._queue.heartbeat(error)
            self._error, self._next_heartbeat = error, now + _HEARTBEAT_SECONDS

    def run_once(self) -> None:
        """ Sends every message which is due. """

        now = time.time()
        self._heartbeat(self._error)
        if now >= self._next_clean_up:
            self._queue.clean_up()
            self._next_clean_up = now + 60 * 60

        if now < self._next_connection:
            return
        host = None
        try:
            for entry in self._queue.waiting():
                if entry['next_attempt'] > now:
                    continue
                if not host:
                    host = self._connect()
                    if not host:
                        return
                if not self._send(host, entry):
                    # The connection may not be usable any more, which must not count against the next message
                    host.close()
                    host = None
                self._heartbeat(None)
        finally:
            if host:
                with suppress(smtplib.SMTPException, OSError):
                    host.quit()

    def _connect(self) -> Optional[smtplib.SMTP]:
        try:
            host = self._mail.connect().configure_host()
        except Exception as err:
            wait = min(_RETRY_SECONDS[min(self._connection_failures, len(_RETRY_SECONDS) - 1)], _MAX_RECONNECT_SECONDS)
            self._connection_failures += 1
            self._next_connection = time.time() + wait
            logging.warning('Could not connect to the mail relay, will try again in %d seconds: %r', wait, err)
            self._heartbeat(repr(err))
            return None
        self._connection_failures = 0
        self._heartbeat(None)
        return host

    def _send(self, host: smtplib.SMTP, entry: dict) -> bool:
        """ Returns whether the message was handled without any error from the relay. """

        try:
            replies = host.sendmail(entry['sender'], entry['recipients'], self._queue.message(entry))
        except smtplib.SMTPRecipientsRefused as err:
            replies = err.recipients
        except Exception as err:
            self._queue.record_failure(entry, repr(err))
            return False
        self._queue.record_attempt(entry, replies)
        return not replies


def run_sender() -> None:
    """ The uWSGI mule. uWSGI starts it again if it ever stops. """

    from bmrbdep import mail

    if not getattr(mail, 'queue', None):
        # E-mail isn't configured, or the queue couldn't be opened
        while True:
            time.sleep(60 * 60)

    sender = Sender(mail)
    while True:
        try:
            sender.run_once()
        except Exception:
            logging.exception('The mail sender failed.')
            time.sleep(30)
        time.sleep(1)
