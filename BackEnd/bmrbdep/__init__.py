#!/usr/bin/env python3

import datetime
import functools
import logging
import os
import shutil
import tempfile
import time
import traceback
from logging.handlers import SMTPHandler
from typing import Dict, Union, Any, Optional, List
from uuid import uuid4

import pynmrstar
import requests
import simplejson as json
import werkzeug
from flask import Flask, request, jsonify, url_for, redirect, send_file, send_from_directory, session, Response
from flask_mail import Message
from itsdangerous import URLSafeSerializer
from itsdangerous.exc import BadData
from markupsafe import escape
from werkzeug.datastructures import FileStorage

from bmrbdep import depositions
from bmrbdep.common import configuration, get_schema, get_pynmrstar_schema, root_dir, secure_filename, get_release, \
    is_local_ip
from bmrbdep.depositions import DepositionRepo
from bmrbdep.exceptions import ServerError, RequestError
# Set up the flask application
from bmrbdep.helpers.sqlite import EntryDB
from bmrbdep.helpers.mail_queue import QueuedMail, mail_problem, open_queue
from bmrbdep.helpers.rate_limit import limit_outgoing_email
from bmrbdep.helpers.star_tools import merge_entries

application = Flask(__name__)
#files_index = AutoIndex(application, configuration['output_path'], add_url_rules=False)

# Set debug if running from command line
if application.debug or configuration['debug']:
    from flask_cors import CORS

    configuration['debug'] = True
    CORS(application)

application.secret_key = configuration['secret_key']
if application.secret_key == 'CHANGE_ME' and not configuration['debug']:
    raise ValueError("Set 'secret_key' in the configuration file. With the example one, anybody can forge the links "
                     "that give access to depositions.")

# Links in e-mails are built from the request's Host header, so only accept the names this server goes by.
if configuration.get('trusted_hosts'):
    application.config['TRUSTED_HOSTS'] = configuration['trusted_hosts']
elif not configuration['debug']:
    logging.warning("'trusted_hosts' is not configured, so the web server must reject unknown host names.")

application.config.update(
    SESSION_COOKIE_SAMESITE='Lax',
    # A live server is always behind TLS; local development isn't
    SESSION_COOKIE_SECURE=not configuration['debug'],
    # The completed entry is submitted as a form field, and Flask's default limit for those is only 500 kB
    MAX_FORM_MEMORY_SIZE=50 * 1024 ** 2,
)

# The most a deposition may take up on disk. Every data file is stored twice (the file, plus a copy in the git
# history, which also keeps deleted files), so this allows about half as much data. By default there is room for
# one file of the largest size that nginx_configuration_example.conf lets through, and then some.
_DEPOSITION_QUOTA_BYTES = configuration.get('deposition_quota_gb', 250) * 1024 ** 3

# The largest request that may start a new deposition. Anybody can send one, and it only has a few short fields.
_MAX_NEW_DEPOSITION_BYTES = 1024 ** 2

# connect-src must list every other server the front end talks to (see supportURL in FrontEnd/src/environments).
# Angular and Angular Material need inline styles. The README of an entry may show images from other sites.
_CONTENT_SECURITY_POLICY = '; '.join(["default-src 'self'",
                                      "style-src 'self' 'unsafe-inline'",
                                      "img-src 'self' data: https:",
                                      "font-src 'self' data:",
                                      "connect-src 'self' https://nmrbox.zendesk.com https://bmrb.zendesk.com",
                                      "object-src 'none'",
                                      "base-uri 'self'",
                                      "form-action 'self'",
                                      "frame-ancestors 'self'"])

# Uploads are streamed into this staging directory before the deposition is locked. It
# lives under repo_path so that it is on the same filesystem as the deposition repos,
# which makes moving a finished upload into a deposition a fast atomic rename rather
# than a cross-filesystem copy held under the lock.
_UPLOAD_STAGING_ROOT = os.path.join(configuration['repo_path'], '.staging')
os.makedirs(_UPLOAD_STAGING_ROOT, exist_ok=True)


def _remove_stale_upload_staging(max_age_seconds: int = 2 * 24 * 60 * 60) -> None:
    """ Remove staging directories left behind by workers that were killed mid-upload
    (TemporaryDirectory can't clean up after SIGKILL). A directory is considered stale
    once nothing in it has been written for max_age_seconds, so in-progress uploads
    - however long - are left alone. """

    cutoff = time.time() - max_age_seconds
    for name in os.listdir(_UPLOAD_STAGING_ROOT):
        path = os.path.join(_UPLOAD_STAGING_ROOT, name)
        try:
            newest = os.path.getmtime(path)
            for child in os.scandir(path):
                newest = max(newest, child.stat().st_mtime)
            if newest < cutoff:
                logging.warning('Removing stale upload staging directory: %s' % path)
                shutil.rmtree(path)
        except OSError:
            # Another worker may be removing it concurrently, or it vanished; either is fine
            pass


_remove_stale_upload_staging()

# Set up the mail interface
application.config.update(
    MAIL_SERVER=configuration['smtp']['server'],
    MAIL_DEFAULT_SENDER=configuration['smtp']['from_address'],
    MAIL_PORT=configuration['smtp'].get('MAIL_PORT', 587),
    MAIL_USE_TLS=configuration['smtp'].get('MAIL_USE_TLS', True),
    MAIL_USE_SSL=configuration['smtp'].get('MAIL_USE_SSL', False),
    MAIL_USERNAME=configuration['smtp']['MAIL_USERNAME'],
    MAIL_PASSWORD=configuration['smtp']['MAIL_PASSWORD'],
)
mail = QueuedMail(application, open_queue())

# Set up the SMTP error handler
if configuration['smtp'].get('server') != 'CHANGE_ME':

    # Don't send error e-mails in debugging mode
    if not configuration['debug']:
        mail_handler = SMTPHandler(mailhost=configuration['smtp']['server'],
                                   fromaddr=configuration['smtp']['from_address'],
                                   toaddrs=configuration['smtp']['admins'],
                                   subject='BMRB API Error occurred')
        mail_handler.setLevel(logging.WARNING)
        application.logger.addHandler(mail_handler)

else:
    logging.warning("Could not set up SMTP logger because the configuration"
                    " was not specified.")


    class MockMail:
        queue = None

        @staticmethod
        def send(message):
            logging.info('Would have sent e-mail:\n%s', message.html)


    mail = MockMail()

# Set up the logger
if configuration['debug']:
    logging.basicConfig(format='%(asctime)s %(levelname)-8s [%(filename)s:%(lineno)d] %(message)s')
    logging.getLogger().setLevel('INFO')
else:
    logging.getLogger().setLevel('WARNING')


@application.after_request
def add_security_headers(response: Response) -> Response:
    """ Adds the headers that limit what a malicious page or file could do in a visitor's browser. """

    response.headers.setdefault('Content-Security-Policy', _CONTENT_SECURITY_POLICY)
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    return response


def _requested_url() -> str:
    """ The requested URL, for logging. Falls back to the path if the request was for an untrusted host, since
    asking for the URL then raises an exception. """

    try:
        return request.url
    except werkzeug.exceptions.SecurityError:
        return request.path


# Set up error handling
@application.errorhandler(ServerError)
@application.errorhandler(RequestError)
def handle_our_errors(exception: Union[ServerError, RequestError]):
    """ Handles exceptions we raised ourselves. """

    logging.warning("A handled exception was thrown! Exception: %s" % exception)

    # Send a message to the admin on ServerError
    if isinstance(exception, ServerError) and not configuration['debug']:
        message = Message("A BMRBdep ServerException happened!", recipients=configuration['smtp']['admins'])
        message.body = "Exception raised on request %s %s\n\n%s" % \
                       (request.method, _requested_url(), traceback.format_exc())
        mail.send(message)

    response = jsonify(exception.to_dict())
    response.status_code = exception.status_code
    return response


@application.errorhandler(werkzeug.exceptions.NotFound)
@application.errorhandler(werkzeug.exceptions.MethodNotAllowed)
def handle_scan(exception: werkzeug.exceptions.MethodNotAllowed):
    logging.warning('Someone is vulnerability scanning us. Scan details'
                    f': {request.method}:{_requested_url()}')
    return Response('🤨', status=404)


@application.errorhandler(werkzeug.exceptions.HTTPException)
def handle_http_exceptions(exception: werkzeug.exceptions.HTTPException):
    """ Client-caused HTTP errors - an unsatisfiable Range header, an oversized upload, a
    malformed request - aren't server bugs, so return the real status code rather than
    letting the catch-all handler turn them into a 500 and e-mail the admins. """

    logging.warning(f'HTTP {exception.code} returned for {request.method}:{_requested_url()} - {exception.description}')

    response = jsonify({'error': exception.description})
    response.status_code = exception.code
    return response


@application.errorhandler(Exception)
def handle_other_errors(exception: Exception):
    """ Catches any other exceptions and formats them. Only
    displays the actual error to local clients (to prevent disclosing
    issues that could be security vulnerabilities)."""

    logging.exception("An unhandled exception was thrown! Exception: %s" % exception)

    if is_local_ip(request.remote_addr):
        return Response("NOTE: You are seeing this error because your IP was "
                        "recognized as a local IP:\n%s" %
                        traceback.format_exc(), status=500, mimetype="text/plain")
    else:
        # Send a message to the admin
        if not configuration['debug']:
            message = Message("An unhandled BMRBbig exception happened!", recipients=configuration['smtp']['admins'])
            message.body = "Exception raised on request %s %s\n\n%s" % \
                           (request.method, _requested_url(), traceback.format_exc())
            mail.send(message)

        response = jsonify({"error": "An exception has been triggered on the BMRBbig server. This error has been sent "
                                     "to BMRB staff to investigate. If you were attempting to deposit when this error "
                                     "occurred, expect us to reach out to you within one business day."})
        response.status_code = 500
        return response


def no_side_effects_on_head(func):
    """ Werkzeug implicitly allows HEAD on every rule that allows GET, and dispatches it to the same view
    function. Decorate views which have side effects so that a HEAD probe - e-mail link scanners and web
    crawlers issue them freely - can't trigger those side effects. """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        if request.method == 'HEAD':
            return Response(status=200)
        return func(*args, **kwargs)

    return wrapper


# How many depositions a browser session can hold proof of access to. They are kept in the session cookie, which
# browsers limit to 4 kB.
_MAX_SESSION_DEPOSITIONS = 40


def grant_access(deposition_id: str) -> None:
    """ Remembers, in the signed session cookie, that this browser may work on a deposition after its release. """

    deposition_id = str(deposition_id)
    granted = [_ for _ in session.get('depositions', []) if _ != deposition_id]
    session['depositions'] = (granted + [deposition_id])[-_MAX_SESSION_DEPOSITIONS:]


@application.before_request
def require_access_to_released_entries() -> None:
    """ Knowing the ID of a deposition is normally what gives access to it. That isn't enough once it is released,
    as the IDs of released entries used to be public. So those also need a session which made or submitted the
    deposition, or which followed the signed link that was e-mailed to the depositor. """

    deposition_id = (request.view_args or {}).get('uuid')
    # Anybody may have the link e-mailed (again), since it only goes to the depositor
    if deposition_id is None or request.endpoint == 'send_validation_email':
        return
    deposition_id = str(deposition_id)
    if deposition_id in session.get('depositions', []):
        return
    with EntryDB() as entry_db:
        if entry_db.is_released(deposition_id):
            raise RequestError('This entry has been released. To view or change your upload, please open it using the '
                               'link in the e-mail you were sent when you started it. If you can no longer find that '
                               'e-mail, please contact help@bmrb.io.', status_code=403)


@application.route('/deposition/released')
def all_released():

    with EntryDB() as entry_database:
        # The restart ID gives access to the deposition, so it must never be made public
        return jsonify([{key: value for key, value in entry.items() if key != 'restart_id'}
                        for entry in entry_database.get_released()])


@application.route('/deposition/released/<string:entry_id>')
@application.route('/deposition/released/<string:entry_id>/<file_name>')
def released(entry_id: str, file_name=None):

    not_found = "No deposition with that ID exists or has been released!"

    # Accept either 'bmrbig5' or '5'. Anything else (such as a link mangled by an e-mail
    # URL rewriter, e.g. 'bmrbig1&gsessionid=...') is simply not a released entry.
    try:
        entry_id = int(entry_id.removeprefix('bmrbig'))
    except ValueError:
        raise RequestError(not_found, status_code=404)

    # Check if the entry is released
    with EntryDB() as entry_db:
        restart_id = entry_db.get_id_from_released_entry(entry_id)
        if not restart_id:
            raise RequestError(not_found, status_code=404)

    with DepositionRepo(restart_id) as deposition_repo:

        # If they are viewing a particular deposition, send the file they want
        if file_name:
            path, file = deposition_repo.get_file_path(file_name, root=False)
            # As with file_operations(), never display an uploaded file
            return send_from_directory(path, file, as_attachment=True)

        # Get the information about the entry
        entry = deposition_repo.get_entry()

        # If we want to restore the type display
        # available_data = entry.get_tags(['_Upload_data.Data_file_name', '_Upload_data.Data_file_content_type'])
        # file_data = {}
        # for x, name in enumerate(available_data['_Upload_data.Data_file_name']):
        #     if name in file_data:
        #         file_data[name].append(available_data['_Upload_data.Data_file_content_type'][x])
        #     else:
        #         file_data[name] = [available_data['_Upload_data.Data_file_content_type'][x]]

        files = entry.get_tags(['_Upload_data.Data_file_name'])['_Upload_data.Data_file_name']
        if f'bmrbig{entry_id}.str' not in files:
            files.append(f'bmrbig{entry_id}.str')
        files = [{'path': url_for("released", entry_id=entry_id, file_name=f, _external=True), 'name': f} for f in files]

        try:
            details = deposition_repo.get_file("README.md", root=False).read().decode()
        except IOError:
            details = ""
        details += "\n" + entry.get_tag('Entry.Details')[0]

        return jsonify({'files': files, 'title': entry.get_tag('Entry.Title')[0], 'details': details})


@application.route('/')
@application.route('/<path:filename>', methods=['GET'])
def send_local_file(filename: str = None) -> Response:
    if filename is None:
        filename = "index.html"

    angular_path: str = os.path.join(root_dir, '..', '..', 'FrontEnd', 'dist')
    if not os.path.exists(angular_path):
        angular_path = os.path.join(root_dir, '..', 'dist')
    if not os.path.exists(angular_path):
        return Response(f'Broken installation. The Angular HTML/JS/CSS files are missing from the docker container: '
                        f'{angular_path} ')

    if not os.path.exists(os.path.join(angular_path, filename)):
        filename = 'index.html'

    return send_from_directory(angular_path, filename)


@application.route('/deposition/<uuid:uuid>/check-valid')
def send_validation_status(uuid) -> Response:
    """ Returns whether or not an entry has been validated. """

    with depositions.DepositionRepo(str(uuid)) as repo:
        author_email: str = repo.metadata['author_email']
        refused = not repo.metadata['email_validated'] and mail.queue and mail.queue.is_refused(author_email)
        return jsonify({'status': repo.metadata['email_validated'],
                        'commit': repo.last_commit,
                        # The address, if our mail relay says that it doesn't exist
                        'refused_email': author_email if refused else None})


@application.route('/deposition/mail-status')
def mail_status() -> Response:
    """ For a monitoring system: fails if e-mail isn't being sent, and says why. """

    problem = mail_problem(mail.queue)
    response = jsonify({'status': 'error' if problem else 'ok', 'problem': problem})
    response.status_code = 503 if problem else 200
    return response


@application.route('/deposition/<uuid:uuid>/resend-validation-email')
@no_side_effects_on_head
def send_validation_email(uuid) -> Response:
    """ Sends the validation e-mail (again). """

    with depositions.DepositionRepo(uuid) as repo:
        limit_outgoing_email(repo.metadata['author_email'])
    return _send_validation_email(str(uuid))


def _send_validation_email(uuid: str) -> Response:
    with depositions.DepositionRepo(uuid) as repo:
        # Already validated, don't re-send the email
        if repo.metadata['email_validated']:
            # Ask them to confirm their e-mail
            confirm_message = Message("Entry reference for BMRbig deposition '%s'." %
                                      repo.metadata['deposition_nickname'],
                                      recipients=[repo.metadata['author_email']],
                                      reply_to=configuration['smtp']['reply_to_address'])
            token = URLSafeSerializer(configuration['secret_key']).dumps({'deposition_id': uuid})

            confirm_message.html = """
            Thank you for your upload '%s' created %s (UTC).
            <br><br>
            To return to this upload, click <a href="%s" target="BMRbig">here</a>.
            <br><br>
            If you wish to share access with collaborators, simply forward them this e-mail. Be aware that anyone you
            share this e-mail with will have access to the full contents of your in-progress upload and can make
            changes to it.

            If you are using a shared computer, please ensure that you click the "End Session" button in the left panel menu when
            leaving the computer. (You can always return to it using the link above.) If you fail to do so, others who use your
            computer could access your in-process upload.
            <br><br>
            Thank you,
            <br>
            BMRbig System""" % (escape(repo.metadata['deposition_nickname']), repo.metadata['creation_date'],
                                 url_for('validate_user', token=token, _external=True))

            mail.send(confirm_message)

            return jsonify({'status': 'validated'})


        # Ask them to confirm their e-mail
        confirm_message = Message("Please validate your e-mail address for BMRbig upload '%s'." %
                                  repo.metadata['deposition_nickname'],
                                  recipients=[repo.metadata['author_email']],
                                  reply_to=configuration['smtp']['reply_to_address'])
        token = URLSafeSerializer(configuration['secret_key']).dumps({'deposition_id': uuid})

        confirm_message.html = """
Thank you for your upload '%s' created %s (UTC).
<br><br>
Please click <a href="%s" target="BMRbig">here</a> to validate your e-mail for this session. This is required to
proceed. You can also use this link to return to your upload later if you close the page before
it is complete.
<br><br>
If you wish to share access with collaborators, simply forward them this e-mail. Be aware that anyone you
share this e-mail with will have access to the full contents of your in-progress upload and can make
changes to it.

If you are using a shared computer, please ensure that you click the "End Session" button in the left panel menu when
leaving the computer. (You can always return to it using the link above.) If you fail to do so, others who use your
computer could access your in-process upload.
<br><br>
Thank you,
<br>
BMRbig System""" % (escape(repo.metadata['deposition_nickname']), repo.metadata['creation_date'],
                     url_for('validate_user', token=token, _external=True))

        mail.send(confirm_message)

    return jsonify({'status': 'unvalidated'})


@application.route('/deposition/validate_email/<token>')
@no_side_effects_on_head
def validate_user(token: str):
    """ Perform validation of user-email and then redirect to the entry loader URL. """

    serializer = URLSafeSerializer(application.config['SECRET_KEY'])
    try:
        deposition_data = serializer.loads(token)
        deposition_id = deposition_data['deposition_id']
    except (BadData, KeyError, TypeError):
        raise RequestError('Invalid e-mail validation token. Please request a new e-mail validation message.')

    with depositions.DepositionRepo(deposition_id) as repo:
        if not repo.metadata['email_validated']:
            repo.metadata['email_validated'] = True
            repo.commit("E-mail validated.")

    grant_access(deposition_id)
    return redirect('/entry/load/%s' % deposition_id, code=302)


def _origination_info() -> dict:
    """ What to record about the request that created a deposition. Leaves out the headers holding credentials. """

    return {'request': {name: value for name, value in request.headers.items()
                        if name.lower() not in ('cookie', 'authorization')},
            'ip': request.environ['REMOTE_ADDR']}


@application.route('/deposition/<uuid:uuid>/duplicate', methods=('POST',))
def duplicate_deposition(uuid) -> Response:
    """ Starts a new deposition from an existing deposition. """

    request_info: Dict[str, Any] = request.form

    # Create the deposition
    deposition_id = str(uuid4())
    schema_name = configuration['schema_version']
    if request_info.get('deposition_type', 'macromolecule') == "small molecule":
        schema_name += "-sm"
    schema: pynmrstar.Schema = get_pynmrstar_schema(schema_name)
    json_schema: dict = get_schema(schema_name)
    entry_template: pynmrstar.Entry = pynmrstar.Entry.from_template(entry_id=deposition_id, all_tags=True,
                                                                    default_values=True, schema=schema)

    with depositions.DepositionRepo(uuid) as repo:
        merge_entries(entry_template, repo.get_entry(), schema)

        with depositions.DepositionRepo(deposition_id, initialize=True) as new_repo:
            new_repo._live_metadata = {'deposition_id': deposition_id,
                                       'author_email': repo.metadata['author_email'],
                                       'author_orcid': repo.metadata['author_orcid'],
                                       'last_ip': request.environ['REMOTE_ADDR'],
                                       'deposition_origination': _origination_info(),
                                       'email_validated': repo.metadata['email_validated'],
                                       'schema_version': schema.version,
                                       'entry_deposited': False,
                                       'server_version_at_creation': get_release(),
                                       'creation_date': datetime.datetime.now(datetime.timezone.utc).strftime("%I:%M %p on %B %d, %Y"),
                                       'deposition_nickname': request_info['deposition_nickname'],
                                       'deposition_from_file': False,
                                       'deposition_cloned_from': str(uuid)
                                       }
            new_repo.write_entry(entry_template)
            new_repo.write_file('schema.json', data=json.dumps(json_schema).encode(), root=True)
            # Delete data files when cloning
            for file_ in new_repo.get_data_file_list():
                new_repo.delete_data_file(file_)
            new_repo.commit('Creating new deposition from existing deposition %s' % uuid)

    grant_access(deposition_id)
    return jsonify({'deposition_id': deposition_id})


@application.route('/deposition/new', methods=('POST',))
def new_deposition_micro() -> Response:
    """ Starts a new micro deposition. """

    # Must be set before the form is read
    request.max_content_length = _MAX_NEW_DEPOSITION_BYTES

    request_info: Dict[str, Any] = request.form

    if not request_info or 'email' not in request_info:
        raise RequestError("Must specify user e-mail to start a session.")

    if 'deposition_nickname' not in request_info:
        raise RequestError("Must specify a nickname for the deposition.")

    author_email: str = request_info['email'].lower()
    limit_outgoing_email(author_email)
    author_orcid: Optional[str] = request_info.get('orcid')
    if not author_orcid:
        author_orcid = None

    # Create the deposition
    deposition_id = str(uuid4())
    schema_name = configuration['schema_version']
    schema: pynmrstar.Schema = get_pynmrstar_schema(schema_name)
    json_schema: dict = get_schema(schema_name)
    entry_template: pynmrstar.Entry = pynmrstar.Entry.from_scratch(deposition_id)
    entry_template.add_saveframe(pynmrstar.Saveframe.from_template('entry_interview', entry_id=deposition_id,
                                                                   all_tags=True, default_values=True, schema=schema))
    entry_template.add_saveframe(pynmrstar.Saveframe.from_template('deposited_data_files', entry_id=deposition_id,
                                                                   all_tags=True, default_values=True, schema=schema))
    entry_saveframe: pynmrstar.Saveframe = pynmrstar.Saveframe.from_template('entry_information',
                                                                             entry_id=deposition_id,
                                                                             all_tags=True, default_values=True,
                                                                             schema=schema)
    citation_saveframe: pynmrstar.Saveframe = pynmrstar.Saveframe.from_template('citations', entry_id=deposition_id,
                                                                                all_tags=True,
                                                                                default_values=True, schema=schema)
    entry_template.add_saveframe(entry_saveframe)
    entry_template.add_saveframe(citation_saveframe)

    # Set the entry information tags
    entry_saveframe: pynmrstar.Saveframe = entry_template.get_saveframes_by_category('entry_information')[0]
    entry_saveframe['NMR_STAR_version'] = schema.version
    entry_saveframe['Original_NMR_STAR_version'] = schema.version
    entry_saveframe['Title'] = request_info['deposition_nickname']
    entry_saveframe['Release_privacy'] = request_info.get('session_validity', 'public')
    citation_saveframe['Title'] = request_info['deposition_nickname']

    # Modify the contact_loop as needed
    contact_loop: pynmrstar.Loop = entry_saveframe['_Contact_person']
    contact_loop.data.insert(0, ['.'] * len(contact_loop.tags))
    contact_loop.data[0][contact_loop.tag_index('Email_address')] = author_email

    # Look up information based on the ORCID
    if author_orcid:
        contact_loop.data[0][contact_loop.tag_index('ORCID')] = author_orcid
        if 'orcid' not in configuration or configuration['orcid']['bearer'] == 'CHANGEME':
            logging.warning('Please specify your ORCID API credentials, or else auto-filling from ORCID will fail.')
        else:
            try:
                r = requests.get(configuration['orcid']['url'] % author_orcid,
                                 headers={"Accept": "application/json",
                                          'Authorization': 'Bearer %s' % configuration['orcid']['bearer']},
                                 timeout=15)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
                raise ServerError('An error occurred while contacting the ORCID server.')
            if not r.ok:
                if r.status_code == 404:
                    raise RequestError('Invalid ORCID!')
                else:
                    raise ServerError('An error occurred while contacting the ORCID server.')
            else:
                orcid_json = r.json()
                try:
                    author_given = orcid_json['person']['name']['given-names']['value']
                except (TypeError, KeyError):
                    author_given = None
                try:
                    author_family = orcid_json['person']['name']['family-name']['value']
                except (TypeError, KeyError):
                    author_family = None
                contact_loop.data[0][contact_loop.tag_index('Given_name')] = author_given
                contact_loop.data[0][contact_loop.tag_index('Family_name')] = author_family

    # Set the loops to have at least one row of data
    for saveframe in entry_template:

        # Add a "deleted" tag to use to track deletion status
        saveframe.add_tag('_Deleted', 'no')

        for loop in saveframe:
            if not loop.data:
                row_data = []
                for tag in loop.tags:
                    fqtn = (loop.category + '.' + tag).lower()
                    if tag == "ID":
                        row_data.append(1)
                    elif schema.schema[fqtn]['default value'] not in ["?", '']:
                        row_data.append(schema.schema[fqtn]['default value'])
                    else:
                        row_data.append('.')
                loop.data = [row_data]

    entry_meta: dict = {'deposition_id': deposition_id,
                        'author_email': author_email,
                        'author_orcid': author_orcid,
                        'last_ip': request.environ['REMOTE_ADDR'],
                        'deposition_origination': _origination_info(),
                        'email_validated': configuration['debug'],
                        'schema_version': schema.version,
                        'entry_deposited': False,
                        'server_version_at_creation': get_release(),
                        'creation_date': datetime.datetime.now(datetime.timezone.utc).strftime("%I:%M %p on %B %d, %Y"),
                        'deposition_nickname': request_info['deposition_nickname'],
                        'deposition_from_file': False}

    # Initialize the repo
    with depositions.DepositionRepo(deposition_id, initialize=True) as repo:
        # Manually set the metadata during object creation - never should be done this way elsewhere
        repo._live_metadata = entry_meta
        repo.write_entry(entry_template)
        repo.write_file('schema.json', data=json.dumps(json_schema).encode(), root=True)
        repo.commit("Entry created.")

    grant_access(deposition_id)

    # Send the validation e-mail
    _send_validation_email(deposition_id)

    return jsonify({'deposition_id': deposition_id})


@application.route('/deposition/<uuid:uuid>/deposit', methods=('POST',))
def deposit_entry(uuid) -> Response:
    """ Complete the deposition. """

    if 'deposition_contents' not in request.form or not request.form['deposition_contents']:
        raise RequestError('No deposition submitted.')
    final_entry: pynmrstar.Entry = pynmrstar.Entry.from_string(request.form['deposition_contents'])

    with depositions.DepositionRepo(uuid) as repo:
        bmrb_num = repo.deposit(final_entry)
        # It may have been released just now
        grant_access(uuid)

        # Send out the e-mails
        contact_emails: List[str] = final_entry.get_loops_by_category("_Contact_Person")[0].get_tag(['Email_address'])
        contact_full = ["%s %s <%s>" % tuple(x) for x in
                        final_entry.get_loops_by_category("_Contact_Person")[0].get_tag(
                            ['Given_name', 'Family_name', 'Email_address'])]
        message = Message("Your entry has been uploaded!", recipients=contact_emails,
                          reply_to=configuration['smtp']['reply_to_address'])
        message.html = f'''Thank you for your upload! Your assigned BMRbig ID is {bmrb_num}. We have attached a
copy of the deposition contents for reference. If you have marked your submission as for immediate release,
it will be visible <a href="https://bmrbig.org/released/{bmrb_num}">here</a>.<br><br>
Deposited data files: {repo.get_data_file_list()}'''
        message.attach("%s.str" % uuid, "text/plain", str(final_entry))
        mail.send(message)

        # Send a message to the annotators
        if not configuration['debug']:
            if isinstance(configuration['smtp']['annotator_address'], list):
                send_to = configuration['smtp']['annotator_address']
            else:
                send_to = [configuration['smtp']['annotator_address']]
            message = Message("BMRbig: BMRB entry %s has been uploaded." % bmrb_num, recipients=send_to)
            entry_saveframe = final_entry.get_saveframes_by_category('entry_information')[0]
            message.body = '''The following new entry has been uploaded via BMRbig:

restart id:              %s
BMRbig accession number: %s
release status:          %s

title: %s

contact persons: %s
''' % (uuid, bmrb_num, entry_saveframe['Release_request'][0], entry_saveframe['Title'][0], contact_full)
            mail.send(message)

    return jsonify({'commit': repo.last_commit})


@application.route('/deposition/<uuid:uuid>/file/<path:path>', methods=('GET', 'DELETE'))
def file_operations(uuid, path: str) -> Response:
    """ Either retrieve or delete a file. """

    # Werkzeug implicitly allows HEAD wherever GET is allowed, and dispatches it to this view
    if request.method in ("GET", "HEAD"):
        with depositions.DepositionRepo(uuid) as repo:
            return send_file(path_or_file=repo.get_file(path, root=False),
                             download_name=path,
                             # Never display an uploaded file: an HTML file would run as part of this site
                             as_attachment=True)
    elif request.method == "DELETE":
        with depositions.DepositionRepo(uuid) as repo:
            if repo.delete_data_file(path):
                repo.commit('Deleted file %s' % path)
        return jsonify({'commit': repo.last_commit})
    else:
        raise ServerError('If you see this, then somebody changed the allowed methods without changing the logic.')


@application.route('/deposition/<uuid:uuid>/file', methods=('POST',))
def store_file(uuid) -> Response:
    """ Stores one or more data files based on uuid. """

    # Build the repo object (this validates that the UUID exists) but do NOT take
    # the lock yet: we want to receive the upload - the slow, network-bound part -
    # without blocking every other request to this deposition.
    repo = depositions.DepositionRepo(uuid)

    # Refuse an upload that is too large before receiving it. The new files will take up twice their size; see
    # _DEPOSITION_QUOTA_BYTES
    if repo.get_disk_usage() + 2 * (request.content_length or 0) > _DEPOSITION_QUOTA_BYTES:
        raise RequestError('This upload would exceed the storage limit for a deposition. Please contact '
                           'help@bmrb.io to arrange uploading this much data.', status_code=413)

    # Stream the upload into a staging directory on the same filesystem as the
    # deposition repos. Using delete=False means closing the FileStorage won't
    # unlink the staged file out from under us; the TemporaryDirectory still
    # removes anything left behind (e.g. on error or a partial upload).
    with tempfile.TemporaryDirectory(dir=_UPLOAD_STAGING_ROOT) as upload_dir:
        # Every staged file must be closed before the directory is removed. The staging root is on
        # NFS, where deleting an open file "silly-renames" it to .nfsXXXX instead, so cleanup fails
        # with "Directory not empty" - which, after an aborted upload, masks the 400 from
        # ClientDisconnected and turns it into a 500.
        open_files = []

        # noinspection PyUnusedLocal
        def custom_stream_factory(total_content_length, filename, content_type, content_length=None):
            temp_file = tempfile.NamedTemporaryFile('wb+', prefix='flaskapp', dir=upload_dir, delete=False)
            open_files.append(temp_file)
            return temp_file

        try:
            stream, form, files = werkzeug.formparser.parse_form_data(request.environ,
                                                                      stream_factory=custom_stream_factory)

            # A single POST may carry many files (the front end batches small files together).
            # Their names may include a folder-relative path, which write_file preserves.
            uploaded = files.getlist('file')
            if not uploaded:
                raise RequestError('No file uploaded, or file uploaded with the wrong parameter name!')

            # Capture (staged path, destination name) before taking the lock. Closing
            # the FileStorage flushes and closes the file without deleting it.
            staged: List[tuple] = []
            for file_ in uploaded:
                source_path = file_.stream.name
                file_.close()
                staged.append((source_path, file_.filename))

            # Now take the lock only to move the staged files into place and commit -
            # a fast, atomic rename per file rather than the whole upload duration.
            with repo:
                filenames: List[str] = []
                for source_path, destination in staged:
                    filenames.append(repo.write_file(destination, source_path=source_path, move=True))

                if len(filenames) == 1:
                    message = "User uploaded file: %s" % filenames[0]
                else:
                    message = "User uploaded %d files." % len(filenames)
                changed: bool = repo.commit(message)
                result = {'filenames': filenames, 'changed': changed, 'commit': repo.last_commit}
                if len(filenames) == 1:
                    # For scripts which upload one file at a time, such as automated_deposition_demo
                    result['filename'] = filenames[0]
                return jsonify(result)
        finally:
            for temp_file in open_files:
                temp_file.close()


@application.route('/deposition/<uuid:uuid>', methods=('GET', 'PUT'))
def fetch_or_store_deposition(uuid):
    """ Fetches or stores an entry based on uuid """

    # Store an entry
    if request.method == "PUT":
        entry_json: dict = request.get_json()
        try:
            entry: pynmrstar.Entry = pynmrstar.Entry.from_json(entry_json)
        except ValueError:
            raise RequestError("Invalid JSON uploaded. The JSON was not a valid NMR-STAR entry.")

        with depositions.DepositionRepo(uuid) as repo:
            existing_entry: pynmrstar.Entry = repo.get_entry()

            # If they aren't making any changes
            try:
                if existing_entry == entry:
                    return jsonify({'commit': repo.last_commit})
            except ValueError as err:
                raise RequestError(repr(err))

            if existing_entry.entry_id != entry.entry_id:
                raise RequestError("Refusing to overwrite entry with entry of different ID.")

            if repo.last_commit not in entry_json['commit']:
                if 'force' not in entry_json:
                    logging.warning('An entry changed on the server!')
                    return jsonify({'error': 'reload'})

            # Update the entry data
            repo.write_entry(entry)
            repo.commit("Entry updated.")

            return jsonify({'commit': repo.last_commit})

    # Load an entry
    else:

        with depositions.DepositionRepo(uuid) as repo:
            entry: pynmrstar.Entry = repo.get_entry()
            schema_version: str = repo.metadata['schema_version']
            data_files: List[str] = repo.get_data_file_list()
            email_validated: bool = repo.metadata['email_validated']
            entry_deposited: bool = repo.metadata['entry_deposited']
            deposition_nickname: str = repo.metadata['deposition_nickname']
            commit: str = repo.last_commit
        try:
            schema: dict = get_schema(schema_version)
        except RequestError:
            raise ServerError("Entry specifies schema that doesn't exist on the server: %s" % schema_version)

        entry: dict = entry.get_json(serialize=False)
        entry['schema'] = schema
        entry['data_files'] = data_files
        entry['email_validated'] = email_validated
        entry['entry_deposited'] = entry_deposited
        entry['deposition_nickname'] = deposition_nickname
        entry['commit'] = [commit]

        return jsonify(entry)


@application.route('/refresh')
@no_side_effects_on_head
def re_release_entries():
    """ Re-releases all entries. """

    with EntryDB() as entry_db:
        for record in entry_db.get_all():
            with DepositionRepo(record['restart_id']) as deposition_repo:
                deposition_repo.update_db()
        for record in entry_db.get_released():
            with DepositionRepo(record['restart_id']) as deposition_repo:
                deposition_repo.release_entry()

    return jsonify(True)
