""" Limits how often the server can be made to send e-mail.

The counts are shared by all of the uWSGI workers, so they are kept in a small SQLite database next to the
deposition locks: on a local filesystem (normally /dev/shm), and cleared by a restart of the container. """

import logging
import os
import sqlite3
import time
from contextlib import closing
from email.utils import parseaddr

from flask import request

from bmrbdep.common import is_local_ip
from bmrbdep.depositions import _LOCK_DIRECTORY
from bmrbdep.exceptions import RequestError

_DATABASE_PATH = os.path.join(_LOCK_DIRECTORY, 'rate_limits.sqlite3')

WINDOW_SECONDS = 60 * 60
EMAILS_PER_RECIPIENT = 10
# A whole workshop or institution can share one address, so this is deliberately generous
EMAILS_PER_CLIENT = 60


def _count_hit(key: str, limit: int) -> bool:
    """ Records one use of `key`, and returns whether it is within `limit` uses per window. Uses that are
    refused are not recorded, so retrying doesn't extend the wait. """

    now = time.time()
    with closing(sqlite3.connect(_DATABASE_PATH, timeout=5, isolation_level=None)) as connection:
        connection.execute('CREATE TABLE IF NOT EXISTS hits (key TEXT NOT NULL, at REAL NOT NULL)')
        connection.execute('CREATE INDEX IF NOT EXISTS hits_key ON hits (key)')
        # Take the write lock before reading, so that concurrent workers can't both use the last slot
        connection.execute('BEGIN IMMEDIATE')
        connection.execute('DELETE FROM hits WHERE at < ?', [now - WINDOW_SECONDS])
        used = connection.execute('SELECT count(*) FROM hits WHERE key = ?', [key]).fetchone()[0]
        allowed = used < limit
        if allowed:
            connection.execute('INSERT INTO hits (key, at) VALUES (?, ?)', [key, now])
        connection.execute('COMMIT')
        return allowed


def limit_outgoing_email(recipient: str) -> None:
    """ Call before doing work that e-mails a caller-chosen `recipient`. Raises a RequestError if that address,
    or the client asking, has caused too many e-mails recently. Local addresses are exempt. """

    if is_local_ip(request.remote_addr):
        return

    address = (parseaddr(recipient)[1] or recipient).strip().lower()
    try:
        allowed = _count_hit('client:%s' % request.remote_addr, EMAILS_PER_CLIENT) and \
                  _count_hit('recipient:%s' % address, EMAILS_PER_RECIPIENT)
    except sqlite3.Error:
        # Better to send an e-mail too many than to stop people depositing
        logging.exception('Could not check the e-mail rate limit.')
        return

    if not allowed:
        logging.warning('E-mail rate limit reached by %s for %s', request.remote_addr, address)
        raise RequestError('Too many e-mails have been requested recently. Please check your spam folder for the '
                           'earlier ones, or try again in an hour.', status_code=429)
