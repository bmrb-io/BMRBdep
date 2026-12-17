import logging
import socket
from typing import Optional
from uuid import UUID

from flask import Blueprint, request, url_for, session, redirect, jsonify
from markupsafe import escape
from flask_mail import Message
from sqlalchemy import select, or_

from bmrbdep import application, RequestError, configuration, mail, ServerError, depositions
from bmrbdep.common import is_admin_email, filter_null_values, get_release
from bmrbdep.database import Deposition, get_db_session, json_list_has
from bmrbdep.helpers.rate_limit import limit_outgoing_email
from bmrbdep.helpers.tokens import get_email_token, verify_email_token

user_endpoints = Blueprint('user_endpoints', __name__)


def _send_access_link(recipient: str, deposition_id: Optional[str] = None, nickname: Optional[str] = None) -> None:
    """ E-mail `recipient` a link that signs them in as that address. When `deposition_id` is given the
    message is phrased for unlocking that deposition, and following the link returns them to it rather
    than to the "my depositions" overview. """

    limit_outgoing_email(recipient)

    token = get_email_token(recipient)
    if deposition_id:
        link = url_for('activate_email_session', token=token, deposition=deposition_id, _external=True)
        subject = "BMRBdep sign-in link to unlock deposition '%s'" % nickname
        intro = f"""
        Someone asked to unlock the BMRBdep deposition '{escape(nickname or '')}' so that it can be
        edited again. Unlocking a deposition requires confirming that you are one of its contact persons.
        To sign in as {escape(recipient)} and return to the deposition, click
        <a href="{link}" target="BMRBDep">here</a>, then press the "Unlock deposition" button again.
        <br><br>
        If you did not request this, you can safely ignore this e-mail."""
    else:
        link = url_for('activate_email_session', token=token, _external=True)
        subject = "BMRBdep Access Link"
        intro = f"""
        To gain access to all depositions that list {escape(recipient)} as a contact person, click
        <a href="{link}" target="BMRBDep">here</a>."""

    # An administrator's link grants access to every deposition, so it must not be copied to anybody else
    bcc = [] if is_admin_email(recipient) else configuration['smtp'].get('logging_emails', [])
    message = Message(subject,
                      recipients=[recipient],
                      bcc=bcc,
                      reply_to=configuration['smtp']['reply_to_address'])
    message.html = f"""{intro}
        <br><br>
        This link is valid for 1 hour and will create a session that will remain active for two weeks.
        <br><br>
        If you are using a shared computer, please ensure that you click the "End Session" button in the left panel
        menu when leaving the computer. (You can always return to it using the link above.) If you fail to do so,
        others who use your computer could access your depositions.
        <br><br>
        Thank you,
        <br>
        BMRBDep System"""

    try:
        mail.send(message)
    except socket.gaierror:
        if configuration['debug']:
            logging.warning('Invalid SMTP server configured!')
        else:
            raise ServerError('Server is mis-configured, please contact the administrator.')


@application.post('/deposition/request-email-access')
def send_email_access_token():
    """ Send the user an e-mail allowing them to access all their depositions. """

    recipient = request.form.get('email')
    if not recipient:
        raise RequestError('Invalid request, no e-mail address provided.')

    _send_access_link(recipient)
    return {'status': 'sent'}


@application.get('/deposition/activate-email-session/<token>')
def activate_email_session(token: str):

    if not (email := verify_email_token(token)):
        raise RequestError('Invalid e-mail validation token.')

    session.permanent = True
    session['active_email'] = email

    # An unlock sign-in link carries the deposition to return to. It is only a redirect target (not
    # part of the signed token), so accept it only if it parses as a UUID - never redirect elsewhere.
    if deposition := request.args.get('deposition'):
        try:
            return redirect('/entry/load/%s' % UUID(deposition), code=302)
        except ValueError:
            pass
    return redirect('/my-depositions', code=302)


def _list_has(values, value: str) -> bool:
    """ Python-side counterpart of `json_list_has`: whether `values` has an element equal to `value`,
    ignoring case and surrounding whitespace. """

    return value.strip().lower() in {_.strip().lower() for _ in values or []}


@application.get('/deposition/authorized-depositions')
def get_authorized_depositions():
    """ Return the list of depositions the user can access based on their session. """

    active_email = session.get('active_email')
    orcid_id = session.get('orcid_id')

    # If neither credential is present, return an empty array
    if not active_email and not orcid_id:
        return []

    # Fetch entries the user has access to
    with get_db_session() as db_session:
        conditions = []

        if active_email:
            conditions.append(json_list_has(Deposition.author_emails, active_email))

        if orcid_id:
            conditions.append(json_list_has(Deposition.author_orcids, orcid_id))

        stmt = select(Deposition).where(or_(*conditions))
        depositions = db_session.execute(stmt).scalars().all()

        # Return list of dictionaries with deposition_id, nickname, and authorization reason
        result = []
        for dep in depositions:
            auth_reasons = []

            if active_email and _list_has(dep.author_emails, active_email):
                auth_reasons.append('email')

            if orcid_id and _list_has(dep.author_orcids, orcid_id):
                auth_reasons.append('orcid')

            result.append({
                'deposition_id': dep.deposition_id,
                'nickname': dep.nickname,
                'authorized_via': auth_reasons,
                'entry_deposited': dep.entry_deposited,
                'bmrbnum': dep.bmrbnum if dep.entry_deposited else None
            })

        return result


@application.get('/deposition/session-info')
def get_session_info():
    """ Return identifying credentials present in the current session, if any.

    Used by the frontend to disambiguate "no depositions match your credentials"
    from "no credentials are present" — both look like an empty list to
    /authorized-depositions. Also reports the deployed server version. """

    result = {'version': get_release()}
    if email := session.get('active_email'):
        result['email'] = email
        if is_admin_email(email):
            result['admin'] = True
    if orcid := session.get('orcid_id'):
        result['orcid'] = orcid
    return result


@application.post('/deposition/end-session')
def end_session():
    """ Clear all session state. """

    session.clear()
    return {'status': 'success'}


def _deposition_contact_emails(repo) -> list:
    """ Return the list of contact-person e-mail addresses for a deposition, with NMR-STAR null
    placeholders removed. Used to authorize a depositor against their own deposition. """

    try:
        contact_loop = repo.entry.get_loops_by_category("_Contact_Person")[0]
        return filter_null_values(contact_loop.get_tag('Email_address'))
    except Exception:
        return []


def _unique_contact_emails(repo) -> list:
    """ The deposition's contact-person e-mail addresses, trimmed and de-duplicated case-insensitively
    (keeping the first spelling of each), in their original order. """

    return list({_.strip().lower(): _.strip() for _ in _deposition_contact_emails(repo) if _.strip()}.values())


def _unlock_permission(repo) -> Optional[str]:
    """ Decide whether the current session may unlock the deposition in `repo`. Returns None if it may,
    otherwise the reason it may not: 'no_session' (not signed in via an e-mail access link) or
    'not_contact' (signed in, but as an address that isn't one of the deposition's contact persons).
    Administrators may unlock any deposition. """

    active_email = session.get('active_email')
    if not active_email:
        return 'no_session'
    if is_admin_email(active_email):
        return None
    if not _list_has(_deposition_contact_emails(repo), active_email):
        return 'not_contact'
    return None


@application.get('/deposition/<uuid:uuid>/unlock-status')
def deposition_unlock_status(uuid):
    """ Report whether a deposited entry can still be unlocked, and whether this session may do so.

    A deposition is only unlockable while annotation has not yet begun, i.e. while the ETS status is
    still 'nd'. A None status (no BMRB ID assigned yet, or ETS mocked locally) is treated as
    unlockable so the flow works in development. `can_unlock` additionally reflects the session check
    the unlock endpoint enforces; when it is False, `reason` says why (see `_unlock_permission`), and
    `contact_emails` lists the addresses a sign-in link may be requested for. (Anyone who can call this
    can already read the entry, contact persons included, so listing them discloses nothing new.) """

    with depositions.DepositionRepo(uuid, read_only=True) as repo:
        deposited = bool(repo.metadata.get('entry_deposited'))
        ets_status = repo.get_ets_status() if deposited else None
        unlockable = deposited and (ets_status is None or ets_status.lower() == 'nd')
        reason = _unlock_permission(repo)
        contact_emails = _unique_contact_emails(repo) if unlockable and reason else []

    return jsonify({'entry_deposited': deposited,
                    'ets_status': ets_status,
                    'unlockable': unlockable,
                    'can_unlock': unlockable and reason is None,
                    'reason': reason,
                    'contact_emails': contact_emails})


@application.post('/deposition/<uuid:uuid>/request-unlock-access')
def request_unlock_access(uuid):
    """ E-mail one of the deposition's contact persons, chosen by the depositor, a sign-in link that returns
    them to the deposition, so a depositor without a qualifying session can authenticate and then unlock
    it. The requested address must be one of the contact persons; the link is sent to that address only. """

    requested = ((request.get_json(silent=True) or {}).get('email') or '').strip()
    if not requested:
        raise RequestError('Please choose the e-mail address to send the sign-in link to.')

    with depositions.DepositionRepo(uuid, read_only=True) as repo:
        # Only send mail for a deposition that could actually be unlocked; anything else would just be
        # an e-mail the recipient can do nothing with.
        if not repo.metadata.get('entry_deposited'):
            raise RequestError('This deposition has not been submitted, so there is nothing to unlock.')
        ets_status = repo.get_ets_status()
        if ets_status is not None and ets_status.lower() != 'nd':
            raise RequestError('This deposition can no longer be unlocked because it has begun being processed '
                               'by BMRB annotators. Please e-mail any further changes to help@bmrb.io.')
        contact_emails = _unique_contact_emails(repo)
        nickname = repo.metadata.get('deposition_nickname')

    # Send to the address as recorded on the deposition, never to arbitrary caller-supplied text.
    recipient = next((_ for _ in contact_emails if _.lower() == requested.lower()), None)
    if not recipient:
        raise RequestError('That e-mail address is not one of the contact persons for this deposition.')

    _send_access_link(recipient, deposition_id=str(uuid), nickname=nickname)
    logging.info('Sent unlock sign-in link for %s to %s', uuid, recipient)

    return jsonify({'status': 'sent', 'sent_to': recipient})


@application.post('/deposition/<uuid:uuid>/unlock')
def unlock_own_deposition(uuid):
    """ Allow a depositor authenticated by e-mail to re-open their own deposited entry for editing.

    This mirrors the administrator unlock, but is gated on the signed session e-mail being one of the
    deposition's contact persons (or an administrator) rather than on administrator privilege alone.
    Unlocking is only permitted while the ETS status is still 'nd' (annotation has not yet begun). As
    with the admin path, only the metadata is mutated (entry.str is left untouched) and the assigned
    BMRB ID is retained so a subsequent re-deposit reuses the same number. """

    active_email = session.get('active_email')

    with depositions.DepositionRepo(uuid) as repo:
        if reason := _unlock_permission(repo):
            if reason == 'no_session':
                raise RequestError('You must be signed in via an e-mail access link to unlock a deposition. Use the '
                                   '"Access my depositions" e-mail link, then try again.', status_code=403)
            logging.warning('Denied unlock of %s to %s (not a contact person)', uuid, active_email)
            raise RequestError('You can only unlock depositions that list your e-mail address as a contact person.',
                               status_code=403)

        if repo.metadata.get('entry_deposited'):
            ets_status = repo.get_ets_status()
            if ets_status is not None and ets_status.lower() != 'nd':
                raise RequestError('This deposition can no longer be unlocked because it has begun being processed '
                                   'by BMRB annotators. Please e-mail any further changes to help@bmrb.io.')
            if is_admin_email(active_email):
                logging.warning('Admin action by %s: unlock of %s from the entry view', active_email, uuid)
                note, commit_message = ('Deposition unlocked for editing by administrator',
                                        'Manual deposition unlock by administrator %s' % active_email)
            else:
                note, commit_message = ('Deposition unlocked for editing by depositor',
                                        'Deposition unlocked by depositor %s' % active_email)
            # Flip the ETS status to 'unlk' (recording a logtable entry) before re-opening the entry.
            repo.set_ets_status('unlk', note)
            repo.metadata['entry_deposited'] = False
            repo.commit(commit_message)

        return jsonify({'commit': repo.last_commit,
                        'entry_deposited': repo.metadata.get('entry_deposited', False)})
