# What has changed

Changes that matter to people who run a BMRBdep server, newest first. For everything else, see `git log`.
To find out which version a server has, run `git log -1` in its checkout before pulling.

## 2026-12-30: e-mail is sent in the background

### After you upgrade

**Monitor `/deposition/mail-status`**, which fails if e-mail isn't being sent. Requests no longer fail when the mail
relay can't be reached, so nobody would notice otherwise. See
[E-mail, and monitoring it](installation.md#e-mail-and-monitoring-it). There are no new settings.

### What users will notice

* Creating a deposition and depositing are faster, and work while the mail relay is down. The e-mail is sent once it
  is back.
* If the mail relay says that a new depositor's address doesn't exist, the page which asks them to validate it says so.
* Only the domain of a new depositor's address is checked beforehand, without contacting its mail server, and "My
  e-mail is correct" is gone.
* The admin page shows the e-mail which is waiting, and which couldn't be sent.

## 2026-12-17: security update

Commits `6cd1a060` to `1d5d4a4a`.

### Before you upgrade

1. **Create the socket directory, and point the web server at it.** uWSGI now listens on a Unix socket instead
   of `127.0.0.1:9000`, so the site goes down if the web server isn't changed. Follow
   [Upgrading from a release that used port 9000](installation.md#upgrading-from-a-release-that-used-port-9000).
   `deploy.sh` refuses to continue until the directory exists, but it can't check the web server.
2. **Add `trusted_hosts` to the back end configuration file**: the host names your site is reached by, such as
   `["deposit.example.org"]`. The server refuses requests for any other name, so list them all. If you leave it
   out, the server still works, but logs a warning, and the web server must reject unknown host names itself.
3. **Check `local-ips`** in the same file. An entry now matches whole octets only: `192.0.2` still covers
   `192.0.2.*`, but `192.0.2.1` no longer covers `192.0.2.10` to `192.0.2.199` as well.
4. **If you have edited `.env`**, which is checked in, `git pull` may refuse to overwrite it. Run `git stash`,
   `git pull`, `git stash pop`, then `./deploy.sh --no-pull`.

### New settings

| Setting | Where | Default |
| --- | --- | --- |
| `trusted_hosts` | configuration file | not checked |
| `deposition_quota_gb` | configuration file | `60`, which has room for about 30 GB of data files |
| `SOCKET_DIR` | `.env` | `/var/lib/bmrbdep` |

### What users will notice

* Data files can't be uploaded until the depositor has validated their e-mail.
* An upload that would take a deposition over its quota is refused, with the reason shown.
* Uploaded files are always downloaded, never displayed in the browser.
* At most 10 e-mails an hour go to one address, and 60 an hour can be requested from one IP address. Addresses in
  `local-ips` are exempt.
* Completed entries over 500 kB can be deposited again; they used to fail with error 413.

### What administrators will notice

* Sign-in links sent to `admin_emails` are no longer copied to `logging_emails`. Other users' still are.
* With `"debug": false`, the site must be served over HTTPS, or signing in won't work.
* Other sites can't show BMRBdep in a frame, and its pages can only load scripts from the server itself.
* New depositions no longer record the creator's cookies. Existing records are unchanged.
* Another system that creates depositions through `/deposition/new` can only include data files if its full address
  is in `local-ips` and it sends `email_validated=true`. Requests from other addresses are limited to 250 MB.
* The Docker image installs exactly the Python versions in `uv.lock`.

## 2026-12-08: the front end is built inside the Docker image

Commit `0f2e5193`.

* `./deploy.sh` replaces `build_angular.sh` and `upgrade.sh`. It pulls, refreshes the schemas, builds the image and
  restarts the container.
* A server from before this has no `deploy.sh` yet, so run `git pull` once by hand first.
* `FrontEnd/dist` is no longer mounted into the container, and the server no longer needs Node.

## Earlier in 2026

* **October** (`d9bafc32`): schemas are built from the dictionary's `nmr-star-production` branch instead of
  `nmr-star-development`.
* **June** (`7bb23ac3`): admin pages, for the addresses in the new `admin_emails` setting. To make depositions from
  before the upgrade searchable by contact name, run `docker exec -it bmrbdep /opt/wsgi/rescan.sh` once.
* **May** (`ab73fd83`, `c4632747`): the server needs [uv](https://docs.astral.sh/uv/), and its paths and user ID can
  be set in `.env`.
