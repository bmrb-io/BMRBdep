""" Times the parts of creating a deposition that depend on the server it runs on: looking up the depositor's e-mail
domain, and git on the deposition storage. Also times logging in to our mail relay, which is done in the background.
Sends no e-mail, and does its git test in a temporary folder in depositions/.staging, which it removes.

    docker exec -i bmrbdep /opt/venv/bin/python - YOUR_EMAIL_DOMAIN < scripts/time_new_deposition.py """

import json, os, shutil, smtplib, subprocess, sys, tempfile, time
from dns import resolver
domain, W = sys.argv[1], os.environ.get('WSGI', '/opt/wsgi')
def step(name, f):
    t = time.perf_counter()
    try: r = f(); note = ''
    except Exception as e: r, note = None, '  FAILED: %r' % e
    print('%-34s %6.0f ms%s' % (name, (time.perf_counter() - t) * 1000, note)); return r
step('MX lookup', lambda: resolver.resolve(domain, 'MX'))
c = json.load(open(W + '/bmrbdep/configuration.json'))['smtp']
def relay():
    ssl = c.get('MAIL_USE_SSL', False)
    s = (smtplib.SMTP_SSL if ssl else smtplib.SMTP)(c['server'], c.get('MAIL_PORT', 587), timeout=20)
    if c.get('MAIL_USE_TLS', True) and not ssl: s.starttls()
    if c['MAIL_USERNAME'] and c['MAIL_PASSWORD']: s.login(c['MAIL_USERNAME'], c['MAIL_PASSWORD'])
    s.quit()
step('Mail relay login (in background)', relay)
with tempfile.TemporaryDirectory(dir=W + '/depositions/.staging', ignore_cleanup_errors=True) as d:
    git = lambda *a: subprocess.run(['git', '-C', d, '-c', 'user.name=t', '-c', 'user.email=t@t', *a], check=True, capture_output=True)
    def files():
        for n, k in (('entry.str', 90), ('schema.json', 2200), ('submission_info.json', 2)):
            open(d + '/' + n, 'wb').write(os.urandom(k * 500).hex().encode())
    step('git init', lambda: git('init')); step('Write files', files)
    step('git status + diff', lambda: (git('status', '--porcelain', '-uall'), git('diff', '--raw')))
    step('git add', lambda: git('add', '-A')); step('git commit', lambda: git('commit', '-m', 't'))
# On NFS, a folder can briefly still have files in it after they are deleted
for _ in range(10):
    if not os.path.exists(d): break
    time.sleep(1); shutil.rmtree(d, ignore_errors=True)
else: print('Could not remove %s - please delete it.' % d)
