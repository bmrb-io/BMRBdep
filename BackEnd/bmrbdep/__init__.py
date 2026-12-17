#!/usr/bin/env python3

import datetime
import functools
import logging
import os
import shutil
import socket
import tempfile
import time
import traceback
from typing import Dict, Union, Any, Optional, List
from uuid import uuid4

import pynmrstar
import requests
import simplejson as json
import werkzeug.exceptions
from dns.exception import Timeout
from dns.resolver import NXDOMAIN
from flask import Flask, request, jsonify, url_for, redirect, send_file, send_from_directory, Response
from flask_mail import Mail, Message
from markupsafe import escape
from validate_email import validate_email

from bmrbdep import depositions
from bmrbdep.common import configuration, get_schema, root_dir, secure_filename, get_release, is_local_ip
from bmrbdep.database import init_db
from bmrbdep.depositions import DepositionRepo
from bmrbdep.exceptions import ServerError, RequestError
from bmrbdep.helpers import tokens
from bmrbdep.helpers.rate_limit import limit_outgoing_email
from bmrbdep.helpers.star_tools import assign_unique_ids, merge_entries

application = Flask(__name__)

# Set debug if running from command line
if application.debug or configuration['debug']:
    from flask_cors import CORS

    configuration['debug'] = True
    CORS(application)

application.secret_key = configuration['secret_key']
assert application.secret_key != "CHANGE_ME"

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
# history, which also keeps deleted files), so this allows about half as much data.
_DEPOSITION_QUOTA_BYTES = configuration.get('deposition_quota_gb', 60) * 1024 ** 3

# The largest request that may start a new deposition. Anybody can send one, and it is held in memory.
_MAX_NEW_DEPOSITION_BYTES = 250 * 1024 ** 2

# connect-src must list every other server the front end talks to (see supportURL in FrontEnd/src/environments).
# Angular and Angular Material need inline styles.
_CONTENT_SECURITY_POLICY = '; '.join(["default-src 'self'",
                                      "style-src 'self' 'unsafe-inline'",
                                      "img-src 'self' data:",
                                      "font-src 'self' data:",
                                      "connect-src 'self' https://nmrbox.zendesk.com",
                                      "object-src 'none'",
                                      "base-uri 'self'",
                                      "form-action 'self'",
                                      "frame-ancestors 'self'"])

# Staging directory for in-progress uploads. It lives on the same filesystem as
# the deposition repos so that moving a finished upload into a deposition is a
# fast atomic rename rather than a cross-filesystem copy held under the lock.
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

# Configure session timeout for email sessions (2 weeks)
application.config['PERMANENT_SESSION_LIFETIME'] = datetime.timedelta(weeks=2)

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
mail = Mail(application)

# Set up the SMTP error handler
if configuration['smtp'].get('server') != 'CHANGE_ME':

    # Don't send error e-mails in debugging mode, but otherwise e-mail them
    #  Using the same e-mail settings as for mailing deposition information
    if not configuration['debug']:
        mail_handler = logging.StreamHandler()
        mail_handler.setLevel(logging.WARNING)
        application.logger.addHandler(mail_handler)

else:
    logging.warning("Could not set up SMTP logger because the configuration"
                    " was not specified.")


    class MockMail:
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

# Only log pynmrstar errors of level ERROR or above.
#  Otherwise, the docker logs get super congested
logging.getLogger('pynmrstar').setLevel(logging.ERROR)

# If they upload NMR-STAR with empty strings, just map them to null rather than throw an exception
pynmrstar.definitions.STR_CONVERSION_DICT[''] = None

# Ensure that the database is set up
init_db()

# We need the context in order to load the modules
with application.app_context():
    from bmrbdep.user_endpoints import user_endpoints
    from bmrbdep.admin_endpoints import admin_endpoints

application.register_blueprint(user_endpoints)
application.register_blueprint(admin_endpoints)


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


# noinspection PyUnusedLocal
@application.errorhandler(werkzeug.exceptions.MethodNotAllowed)
@application.errorhandler(werkzeug.exceptions.NotFound)
def handle_scanner(exception: werkzeug.exceptions.MethodNotAllowed):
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
            message = Message("An unhandled BMRBdep exception happened!", recipients=configuration['smtp']['admins'])
            message.body = "Exception raised on request %s %s\n\n%s" % \
                           (request.method, _requested_url(), traceback.format_exc())
            mail.send(message)

        response = jsonify({"error": "An exception has been triggered on the BMRBdep server. This error has been sent "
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


def _origination_info() -> dict:
    """ What to record about the request that created a deposition. Leaves out the headers holding credentials. """

    return {'request': {name: value for name, value in request.headers.items()
                        if name.lower() not in ('cookie', 'authorization')},
            'ip': request.environ['REMOTE_ADDR']}


@application.route('/')
@application.route('/<path:filename>', methods=['GET'])
def send_local_file(filename: str = None) -> Response:
    if filename is None:
        filename = "index.html"

    angular_path: str = os.path.join(root_dir, '..', '..', 'FrontEnd', 'dist')
    if not os.path.exists(angular_path):
        angular_path = os.path.join(root_dir, '..', 'dist')
    if not os.path.exists(angular_path):
        return Response('Broken installation. The Angular HTML/JS/CSS files are missing from the docker container. ')

    if not os.path.exists(os.path.join(angular_path, filename)):
        filename = 'index.html'

    return send_from_directory(directory=angular_path, path=filename)


@application.route('/deposition/<uuid:uuid>/check-valid')
def send_validation_status(uuid) -> Response:
    """ Returns whether or not an entry has been validated. """

    with depositions.DepositionRepo(str(uuid)) as repo:
        return jsonify({'status': repo.metadata['email_validated'],
                        'commit': repo.last_commit})


@application.route('/deposition/<uuid:uuid>/resend-validation-email')
@no_side_effects_on_head
def send_validation_email(uuid, repo_object: Optional[DepositionRepo] = None) -> Response:
    """ Sends the validation e-mail. """

    uuid = str(uuid)

    if not repo_object:
        with depositions.DepositionRepo(uuid, read_only=True) as repo:
            limit_outgoing_email(repo.metadata['author_email'])
        repo_object = depositions.DepositionRepo(uuid)

    with repo_object as repo:
        # Already validated, don't re-send the email
        if repo.metadata['email_validated']:
            # Ask them to confirm their e-mail
            confirm_message = Message("Entry reference for BMRBDep deposition '%s'." %
                                      repo.metadata['deposition_nickname'],
                                      recipients=[repo.metadata['author_email']],
                                      bcc=configuration['smtp'].get('logging_emails', []),
                                      reply_to=configuration['smtp']['reply_to_address'])
            token = tokens.get_deposition_token(uuid)

            confirm_message.html = """
            Thank you for your deposition '%s' created %s (UTC).
            <br><br>
            To return to this deposition, click <a href="%s" target="BMRBDep">here</a>.
            <br><br>
            If you wish to share access with collaborators, simply forward them this e-mail. Be aware that anyone you
            share this e-mail with will have access to the full contents of your in-progress deposition and can make
            changes to it.

            If you are using a shared computer, please ensure that you click the "End Session" button in the left panel
            menu when leaving the computer. (You can always return to it using the link above.) If you fail to do so,
            others who use your computer could access your in-process deposition.
            <br><br>
            Thank you,
            <br>
            BMRBDep System""" % (escape(repo.metadata['deposition_nickname']), repo.metadata['creation_date'],
                                 url_for('validate_user', token=token, _external=True))

            try:
                mail.send(confirm_message)
            except socket.gaierror:
                if configuration['debug']:
                    logging.warning('Invalid SMTP server configured!')
                else:
                    raise ServerError('Server is mis-configured, please contact the administrator.')
            return jsonify({'status': 'validated'})

        # Ask them to confirm their e-mail
        confirm_message = Message("Please validate your e-mail address for BMRBdep deposition '%s'." %
                                  repo.metadata['deposition_nickname'],
                                  recipients=[repo.metadata['author_email']],
                                  bcc=configuration['smtp'].get('logging_emails', []),
                                  reply_to=configuration['smtp']['reply_to_address'])
        token = tokens.get_deposition_token(uuid)

        confirm_message.html = """
Thank you for your deposition '%s' created %s (UTC).
<br><br>
Please click <a href="%s" target="BMRBDep">here</a> to validate your e-mail for this session. This is required to
proceed. You can also use this link to return to your deposition later if you close the page before
it is complete.
<br><br>
If you wish to share access with collaborators, simply forward them this e-mail. Be aware that anyone you
share this e-mail with will have access to the full contents of your in-progress deposition and can make
changes to it.

If you are using a shared computer, please ensure that you click the "End Session" button in the left panel menu when
leaving the computer. (You can always return to it using the link above.) If you fail to do so, others who use your
computer could access your in-process deposition.
<br><br>
Thank you,
<br>
BMRBDep System""" % (escape(repo.metadata['deposition_nickname']), repo.metadata['creation_date'],
                     url_for('validate_user', token=token, _external=True))

        mail.send(confirm_message)

    return jsonify({'status': 'unvalidated'})


@application.route('/deposition/validate_email/<token>')
@no_side_effects_on_head
def validate_user(token: str):
    """ Perform validation of user-email and then redirect to the entry loader URL. """

    deposition_id = tokens.verify_deposition_token(token)

    with depositions.DepositionRepo(deposition_id) as repo:
        if not repo.metadata['email_validated']:
            repo.metadata['email_validated'] = True
            repo.commit("E-mail validated.")

    return redirect('/entry/load/%s' % deposition_id, code=302)


@application.route('/deposition/<uuid:uuid>/duplicate', methods=('POST',))
def duplicate_deposition(uuid) -> Response:
    """ Starts a new deposition from an existing deposition. """

    request_info: Dict[str, Any] = request.form

    # Create the deposition
    deposition_id = str(uuid4())
    schema_name = configuration['schema_version']
    if request_info.get('deposition_type', 'macromolecule') == "small molecule":
        schema_name += "-sm"
    schema: pynmrstar.Schema = pynmrstar.Schema(get_schema(schema_name, schema_format='xml'))
    json_schema: dict = get_schema(schema_name)
    entry_template: pynmrstar.Entry = pynmrstar.Entry.from_template(entry_id=deposition_id, all_tags=True,
                                                                    default_values=True, schema=schema)

    with depositions.DepositionRepo(uuid, read_only=True) as repo:
        limit_outgoing_email(repo.metadata['author_email'])
        merge_entries(entry_template, repo.entry, schema, preserve_entry_information=True)
        # Clones get their own fresh per-saveframe IDs so edits to the clone
        # are never matched against the source deposition.
        assign_unique_ids(entry_template, overwrite=True)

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
            new_repo.entry = entry_template
            new_repo.write_file('schema.json', data=json.dumps(json_schema).encode(), root=True)
            # Delete data files when cloning
            for file_ in new_repo.get_data_file_list():
                new_repo.delete_data_file(file_)
            new_repo.commit('Creating new deposition from existing deposition %s' % uuid)
            send_validation_email(deposition_id, new_repo)

    return jsonify({'deposition_id': deposition_id})


@application.route('/deposition/new', methods=('POST',))
def new_deposition() -> Response:
    """ Starts a new deposition. """

    # Must be set before the form is read
    if not is_local_ip(request.remote_addr):
        request.max_content_length = _MAX_NEW_DEPOSITION_BYTES

    request_info: Dict[str, Any] = request.form

    if not request_info or 'email' not in request_info:
        raise RequestError("Must specify user e-mail to start a session.")

    if 'deposition_nickname' not in request_info:
        raise RequestError("Must specify a nickname for the deposition.")

    author_email: str = request_info.get('email', '').lower()
    limit_outgoing_email(author_email)

    # A system that has already validated the user's e-mail (like NAN) may say so, if it is one we trust
    from_validated_system: bool = request.environ['REMOTE_ADDR'] in configuration['local-ips'] and \
        request_info.get('email_validated') == 'true'
    email_validated: bool = configuration['debug'] or from_validated_system

    if not email_validated and any(_ != 'nmrstar_file' for _ in request.files):
        raise RequestError('You must validate your e-mail before uploading data files.', status_code=403)

    skip_email_validation = False
    if 'skip_validation' in request_info:
        skip_email_validation = True

    uploaded_entry: Optional[pynmrstar.Entry] = None
    entry_bootstrap: bool = False
    if 'nmrstar_file' in request.files and request.files['nmrstar_file'] and request.files['nmrstar_file'].filename:
        try:
            # noinspection PyUnresolvedReferences
            uploaded_entry = pynmrstar.Entry.from_string(request.files['nmrstar_file'].read().decode())
        except pynmrstar.exceptions.ParsingError as e:
            raise RequestError("Invalid NMR-STAR file: %s" % repr(e))
        except UnicodeDecodeError:
            raise RequestError("Invalid uploaded file. It is not an ASCII file.")
    # Check if they are bootstrapping from an existing entry - if so, make sure they didn't also upload a file
    if 'bootstrapID' in request_info and request_info['bootstrapID'] != 'null':
        if uploaded_entry:
            raise RequestError('Cannot create an entry from an uploaded file and existing entry.')
        try:
            uploaded_entry = pynmrstar.Entry.from_database(request_info['bootstrapID'])
        except IOError:
            raise RequestError('Invalid entry ID specified. No such entry exists, or is released.')
        entry_bootstrap = True

    author_orcid: Optional[str] = request_info.get('orcid')
    if not author_orcid:
        author_orcid = None

    # Check the e-mail
    if not skip_email_validation and not application.debug:
        try:
            if not validate_email(author_email):
                raise RequestError("The e-mail you provided is not a valid e-mail. Please check the e-mail you "
                                   "provided for typos.")
            elif not validate_email(author_email, check_mx=True, smtp_timeout=3):
                raise RequestError("The e-mail you provided is invalid. There is no e-mail server at '%s'. (Do you "
                                   "have a typo in the part of your e-mail after the @?) If you are certain"
                                   " that your e-mail is correct, please select the 'My e-mail is correct' checkbox "
                                   "and click to start a new deposition again." %
                                   (author_email[author_email.index("@") + 1:]))
        except Timeout:
            raise RequestError("The e-mail you provided is invalid. There was no response when attempting to connect "
                               "to the server at %s. If you are certain that your e-mail is correct, please select the"
                               " 'My e-mail is correct' checkbox and click to start a new deposition again."
                               % author_email[author_email.index("@") + 1:])
        except NXDOMAIN:
            raise RequestError("The e-mail you provided is invalid. The domain '%s' is not a valid domain." %
                               author_email[author_email.index("@") + 1:])

    # Create the deposition
    deposition_id = str(uuid4())
    schema_name = configuration['schema_version']
    if request_info.get('deposition_type', 'macromolecule') == "small molecule":
        schema_name += "-sm"
    schema: pynmrstar.Schema = pynmrstar.Schema(get_schema(schema_name, schema_format='xml'))
    json_schema: dict = get_schema(schema_name)
    entry_template: pynmrstar.Entry = pynmrstar.Entry.from_template(entry_id=deposition_id, all_tags=True,
                                                                    default_values=True, schema=schema)

    # Merge the entries
    if uploaded_entry:
        merge_entries(entry_template, uploaded_entry, schema)

    # Delete the large data loops after merging, if the entry was uploaded and may have them
    if uploaded_entry:
        for saveframe in entry_template:
            for loop in saveframe:
                if loop.category in ['_Atom_chem_shift', '_Peak', '_Atom_site', '_Gen_dist_constraint',
                                     '_Peak_general_char', '_Peak_char', '_Assigned_peak_chem_shift',
                                     '_Peak_row_format']:
                    loop.data = []
                # Metadata loops will almost never have more than this much data
                if len(loop.data) > 300:
                    loop.data = []

    # Calculate the uploaded file types, if they upload a file
    if uploaded_entry and not entry_bootstrap:
        data_file_loop: pynmrstar.Loop = pynmrstar.Loop.from_scratch()
        data_file_loop.add_tag(['_Upload_data.Data_file_ID',
                                '_Upload_data.Deposited_data_files_ID',
                                '_Upload_data.Data_file_name',
                                '_Upload_data.Data_file_content_type',
                                '_Upload_data.Data_file_Sf_category'])
        upload_filename: str = secure_filename(request.files['nmrstar_file'].filename)

        # Get the categories types which are "data types"
        legal_data_categories: dict = dict()
        for data_upload_record in json_schema['file_upload_types']:
            for one_data_type in data_upload_record[1]:
                legal_data_categories[one_data_type] = data_upload_record[0]

        # If this entry has categories that are valid data types, add them
        pos: int = 1
        for data_type in uploaded_entry.category_list:
            if data_type in legal_data_categories:
                if data_type != 'chem_comp' and data_type != 'experiment_list':
                    data_file_loop.add_data([pos, 1, upload_filename, legal_data_categories[data_type], data_type])
                    pos += 1
                    # Set the linked file automatically when uploaded data types are in the bootstrap entry
                    for saveframe in entry_template.get_saveframes_by_category(data_type):
                        if 'Data_file_name' in saveframe:
                            saveframe['Data_file_name'] = upload_filename
        data_file_loop.add_missing_tags(all_tags=True, schema=schema)
        entry_template.get_saveframes_by_category('deposited_data_files')[0]['_Upload_data'] = data_file_loop

    entry_template.normalize(schema=schema)

    # Set the entry information tags
    entry_saveframe: pynmrstar.Saveframe = entry_template.get_saveframes_by_category('entry_information')[0]
    entry_saveframe['NMR_STAR_version'] = schema.version
    entry_saveframe['Original_NMR_STAR_version'] = schema.version

    # Suggest some default sample conditions
    sample_conditions: pynmrstar.Loop = entry_template.get_loops_by_category('_Sample_condition_variable')[0]
    if sample_conditions.empty:
        sample_conditions.data = [[None for _ in range(len(sample_conditions.tags))] for _ in range(4)]
        sample_conditions['Type'] = ['temperature', 'pH', 'pressure', 'ionic strength']
        sample_conditions['Val'] = [None, None, '1', None]
        sample_conditions['Val_units'] = ['K', 'pH', 'atm', 'M']

    # Just add a single row to the entry author loop if this is a new deposition and it isn't from a validated system like NAN
    author_loop: pynmrstar.Loop = entry_saveframe['_Entry_author']
    if not from_validated_system:
        author_loop.data.insert(0, ['.'] * len(author_loop.tags))

    # Modify the contact_loop as needed
    contact_loop: pynmrstar.Loop = entry_saveframe['_Contact_person']

    # Make sure that whoever started the deposition is locked as the first contact person
    contact_emails: List[str] = contact_loop.get_tag('email_address')
    if author_email in contact_emails:
        # They are already there, move their data to the first row and update it if necessary
        contact_loop.data.insert(0, contact_loop.data.pop(contact_emails.index(author_email)))
    else:
        # They are not yet present in the contact persons
        contact_loop.data.insert(0, ['.'] * len(contact_loop.tags))
        contact_loop.data[0][contact_loop.tag_index('Email_address')] = author_email
    # Need to be 2 contact authors
    if len(contact_loop.data) < 2:
        contact_loop.data.append(['.'] * len(contact_loop.tags))
    contact_loop.renumber_rows('ID')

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
        saveframe.add_tag('_Deleted', 'no', update=True)
        # Add a stable per-saveframe ID used by the incremental save endpoint
        saveframe.add_tag('_Unique_ID', str(uuid4()), update=True)

        for loop in saveframe:
            if not loop.data:
                loop.data = []

                iterations: int = 1
                if "Experiment_ID" in loop.tags or loop.category == '_Sample_component':
                    iterations = 3

                for x in range(1, iterations + 1):
                    row_data = []
                    for tag in loop.tags:
                        fqtn = (loop.category + '.' + tag).lower()
                        if tag == "ID":
                            row_data.append(x)
                        elif schema.schema[fqtn]['default value'] not in ["?", '']:
                            row_data.append(schema.schema[fqtn]['default value'])
                        else:
                            row_data.append('.')
                    loop.data.append(row_data)

    # Set the entry_interview tags
    entry_interview: pynmrstar.Saveframe = entry_template.get_saveframes_by_category('entry_interview')[0]
    for tag in json_schema['file_upload_types']:
        entry_interview[tag[2]] = "no"
    entry_interview['PDB_deposition'] = "no"
    entry_interview['BMRB_deposition'] = "yes"
    # Set the tag to store that this entry was bootstrapped
    if entry_bootstrap:
        entry_interview['Previous_BMRB_entry_used'] = request_info['bootstrapID']

    entry_meta: dict = {'deposition_id': deposition_id,
                        'author_email': author_email,
                        'author_orcid': author_orcid,
                        'last_ip': request.environ['REMOTE_ADDR'],
                        'deposition_origination': _origination_info(),
                        'email_validated': email_validated,
                        'schema_version': schema.version,
                        'entry_deposited': False,
                        'server_version_at_creation': get_release(),
                        'creation_date': datetime.datetime.now(datetime.timezone.utc).strftime("%I:%M %p on %B %d, %Y"),
                        'deposition_nickname': request_info['deposition_nickname'],
                        'deposition_from_file': True if uploaded_entry else False}

    # Initialize the repo
    with depositions.DepositionRepo(deposition_id, initialize=True) as repo:
        # Manually set the metadata during object creation - never should be done this way elsewhere
        repo._live_metadata = entry_meta

        # If they uploaded files, add them to the repo
        upload_data = entry_template.get_saveframes_by_category('deposited_data_files')[0]['_Upload_data']
        pos = len(upload_data.data) + 1
        for file_name, file in request.files.to_dict().items():
            if file_name == 'nmrstar_file':
                continue
            else:
                filename = repo.write_file(filename=file_name, data=file.read())
                upload_data.add_data([{'Data_file_ID': pos,
                                       'Deposited_data_files_ID': 1,
                                       'Data_file_name': filename,
                                       'Data_file_content_type': 'Time-domain data (raw spectral data)',
                                       'Data_file_Sf_category': "*"}])
                pos += 1

        # Write out the NMR-STAR file, plus the schema being used
        repo.entry = entry_template
        repo.write_file('schema.json', data=json.dumps(json_schema).encode(), root=True)

        # Create the rest of the metadata
        if uploaded_entry:
            if entry_bootstrap:
                entry_meta['bootstrap_entry'] = request_info['bootstrapID']
                repo.write_file('bootstrap_entry.str', data=str(uploaded_entry).encode(), root=True)
            else:
                # noinspection PyUnresolvedReferences
                request.files['nmrstar_file'].seek(0)
                # noinspection PyUnresolvedReferences
                repo.write_file('bootstrap_entry.str', data=request.files['nmrstar_file'].read(), root=True)
                entry_meta['bootstrap_filename'] = repo.write_file(request.files['nmrstar_file'].filename,
                                                                   data=str(uploaded_entry).encode())
        repo.commit("Entry created.")

        # Send the validation e-mail
        send_validation_email(deposition_id, repo)

    return jsonify({'deposition_id': deposition_id})


@application.route('/deposition/<uuid:uuid>/deposit', methods=('POST',))
def deposit_entry(uuid) -> Response:
    """ Complete the deposition. """

    if 'deposition_contents' not in request.form or not request.form['deposition_contents']:
        raise RequestError('No deposition submitted.')
    final_entry: pynmrstar.Entry = pynmrstar.Entry.from_string(request.form['deposition_contents'])

    with depositions.DepositionRepo(uuid) as repo:
        bmrb_num = repo.deposit(final_entry)

        # Send out the e-mails
        contact_emails: List[str] = final_entry.get_loops_by_category("_Contact_Person")[0].get_tag(['Email_address'])
        contact_full = ["%s %s <%s>" % tuple(x) for x in
                        final_entry.get_loops_by_category("_Contact_Person")[0].get_tag(
                            ['Given_name', 'Family_name', 'Email_address'])]
        message = Message("Your entry has been deposited!",
                          recipients=contact_emails,
                          bcc=configuration['smtp'].get('logging_emails', []),
                          reply_to=configuration['smtp']['reply_to_address'])
        message.html = 'Thank you for your deposition! Your assigned BMRB ID is %s. We have attached a copy of the ' \
                       'deposition contents for reference. You may also use this file to start a new deposition. ' \
                       'You will hear from our annotators in the next few days. Please note that any data files that ' \
                       'you uploaded will be manually integrated into the final NMR-STAR file by the BMRB annotators ' \
                       '- their contents are not included in the NMR-STAR file attached to this e-mail.<br><br>' \
                       'Deposited data files: %s' % (bmrb_num, repo.get_data_file_list())
        message.attach("%s.str" % uuid, "text/plain", str(final_entry))
        mail.send(message)

        # Send a message to the annotators
        if not configuration['debug']:
            if isinstance(configuration['smtp']['annotator_address'], list):
                send_to = configuration['smtp']['annotator_address']
            else:
                send_to = [configuration['smtp']['annotator_address']]
            message = Message("BMRBdep: BMRB entry %s has been deposited." % bmrb_num, recipients=send_to)
            message.body = '''The following new entry has been deposited via BMRBdep:

restart id:            %s
bmrb accession number: %s

title: %s

contact persons: %s
''' % (uuid, bmrb_num, final_entry['entry_information_1']['Title'][0], contact_full)
            mail.send(message)

    return jsonify({'commit': repo.last_commit})


@application.route('/deposition/<uuid:uuid>/file/<path:path>', methods=('GET', 'DELETE'))
def file_operations(uuid, path: str) -> Response:
    """ Either retrieve or delete a file. """

    # Werkzeug implicitly allows HEAD wherever GET is allowed, and dispatches it to this view
    if request.method in ("GET", "HEAD"):
        with depositions.DepositionRepo(uuid, read_only=True) as repo:
            return send_file(path_or_file=repo.get_file(path, root=False), download_name=path,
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
    """ Stores a data file based on uuid. """

    # Build the repo object (this validates that the UUID exists) but do NOT take
    # the lock yet: we want to receive the upload - the slow, network-bound part -
    # without blocking every other request to this deposition.
    repo = depositions.DepositionRepo(uuid)

    # Refuse an upload that isn't allowed before receiving it.
    with depositions.DepositionRepo(uuid, read_only=True) as current:
        if not current.metadata['email_validated']:
            raise RequestError('You must validate your e-mail before uploading data files.', status_code=403)
        # The new files will take up twice their size; see _DEPOSITION_QUOTA_BYTES
        if current.get_disk_usage() + 2 * (request.content_length or 0) > _DEPOSITION_QUOTA_BYTES:
            raise RequestError('This upload would exceed the storage limit for a deposition. Please contact '
                               'help@bmrb.io to arrange depositing this much data.', status_code=413)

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

        # noinspection PyUnusedLocal,PyShadowingNames
        def custom_stream_factory(total_content_length, filename, content_type, content_length=None):
            temp_file = tempfile.NamedTemporaryFile('wb+', prefix='flaskapp', dir=upload_dir, delete=False)
            open_files.append(temp_file)
            return temp_file

        try:
            # noinspection PyUnresolvedReferences
            stream, form, files = werkzeug.formparser.parse_form_data(request.environ,
                                                                      stream_factory=custom_stream_factory)

            # A single POST may carry many files (e.g. an uploaded folder).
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

                changed: bool = repo.commit("User uploaded %d file(s)." % len(filenames))
                return jsonify({'filenames': filenames, 'changed': changed, 'commit': repo.last_commit})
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
            existing_entry: pynmrstar.Entry = repo.entry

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
            repo.entry = entry
            repo.commit("Entry updated.")

            return jsonify({'commit': repo.last_commit})

    # Load an entry
    else:

        with depositions.DepositionRepo(uuid) as repo:
            entry: pynmrstar.Entry = repo.entry
            schema_version: str = repo.metadata['schema_version']
            data_files: List[str] = repo.get_data_file_list()
            email_validated: bool = repo.metadata['email_validated']
            entry_deposited: bool = repo.metadata['entry_deposited']
            deposition_nickname: str = repo.metadata['deposition_nickname']
            bmrbnum: Optional[int] = repo.metadata.get('bmrbnum')

            # Lazy backfill: pre-existing depositions created before incremental save
            # have no `_Unique_ID` tags. Assign them on first GET so subsequent
            # per-saveframe PUTs can match by ID. Deposited entries are sealed.
            if not entry_deposited and assign_unique_ids(entry, overwrite=False) > 0:
                repo.entry = entry
                repo.commit("Backfilled per-saveframe unique IDs.")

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
        entry['bmrbnum'] = bmrbnum
        entry['commit'] = [commit]

        return jsonify(entry)


@application.route('/deposition/<uuid:uuid>/saveframes', methods=('PUT',))
def store_saveframes(uuid) -> Response:
    """ Incremental save: replace only the saveframes the client marks as dirty.

    Body: {"commit": [<known commit hashes>], "force"?: true,
           "saveframes": [<pynmrstar saveframe-JSON>, ...]}

    Each incoming saveframe is matched against the existing entry by its
    `_Unique_ID` tag and replaced in place. Saveframes whose IDs are not found
    are appended (this is how the client creates new saveframes — it generates
    a uuid client-side and sends it).
    """
    payload: dict = request.get_json()
    if not payload or 'saveframes' not in payload:
        raise RequestError("Missing 'saveframes' in request body.")
    if 'commit' not in payload:
        raise RequestError("Missing 'commit' in request body.")

    incoming: List[dict] = payload['saveframes']

    try:
        parsed_saveframes: List[pynmrstar.Saveframe] = [
            pynmrstar.Saveframe.from_json(sf_json) for sf_json in incoming
        ]
    except ValueError as err:
        raise RequestError("Invalid saveframe JSON: %s" % repr(err))

    # Every incoming saveframe must carry a _Unique_ID
    incoming_ids: List[str] = []
    for sf_json, sf in zip(incoming, parsed_saveframes):
        try:
            sf_id = sf.get_tag('_Unique_ID')[0]
        except IndexError:
            raise RequestError("Saveframe '%s' is missing a %s tag." % (sf.name, '_Unique_ID'))
        incoming_ids.append(sf_id)

    with depositions.DepositionRepo(uuid) as repo:
        existing_entry: pynmrstar.Entry = repo.entry

        if repo.last_commit not in payload['commit']:
            if not payload.get('force'):
                logging.warning('Stale incremental save for deposition %s.', uuid)
                return jsonify({'error': 'reload'})

        # Index existing saveframes by their _Unique_ID for O(1) lookup, and also
        # by name for the migration-skew fallback below.
        existing_by_id: Dict[str, pynmrstar.Saveframe] = {}
        existing_by_name: Dict[str, pynmrstar.Saveframe] = {}
        for sf in existing_entry:
            existing_by_name[sf.name] = sf
            existing_id = sf.get_tag('_Unique_ID')
            if existing_id and existing_id[0]:
                existing_by_id[existing_id[0]] = sf

        changed = False
        for sf_id, sf in zip(incoming_ids, parsed_saveframes):
            target = existing_by_id.get(sf_id)
            # Fallback: if the client minted a UUID that the server doesn't know
            # about, try matching by saveframe name. This handles a client whose
            # IndexedDB cache predates the migration — the cached entry has no
            # `_Unique_ID` tags, the client's `uniqueId` getter generated fresh
            # ones, and the server happens to hold the same saveframe under the
            # same name. We adopt the client's UUID so future saves match cleanly.
            if target is None:
                target = existing_by_name.get(sf.name)
            if target is None:
                # Genuinely new saveframe — append. Client allocated the uuid.
                existing_entry.add_saveframe(sf)
                changed = True
            else:
                # Replace in place. Skip the rewrite if nothing actually changed
                # so we don't churn commits on no-op saves.
                try:
                    if target == sf:
                        continue
                except ValueError:
                    pass
                existing_entry[target.name] = sf
                changed = True

        if not changed:
            return jsonify({'commit': repo.last_commit})

        repo.entry = existing_entry
        repo.commit("Entry updated (incremental).")

        return jsonify({'commit': repo.last_commit})
