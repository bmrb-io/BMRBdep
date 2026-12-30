# BMRBdep installation

A BMRBdep server runs as a single Docker container, behind nginx or Apache. The container holds the
Flask/uWSGI back end and the compiled Angular front end, and serves both. For working on the code,
see [Local development](#local-development) instead.

## Deploying a server

### Requirements

* [Docker](https://www.docker.com/) with the Compose v2 plugin (`docker compose`). The user who deploys
  must be able to run `docker`.
* [uv](https://docs.astral.sh/uv/getting-started/installation/), for the Python environment the schema
  loader runs in.
* git, and network access to GitHub (the schema loader pulls the NMR-STAR dictionary from there).
* nginx or Apache, to put the server on the web.

Node is not needed: the front end is compiled inside the Docker image.

### First-time setup

1. Clone the repository and `cd` into it:

   ```bash
   git clone https://github.com/bmrb-io/BMRBDep.git BMRBdep
   cd BMRBdep
   ```

2. Edit `.env` at the repository root. It is checked in with BMRB's values, which are also the defaults
   for anything left unset.

   | Variable | Meaning |
   | --- | --- |
   | `ENVIRONMENT` | **Required.** `production` or `development`; see [Production vs. development](#production-vs-development). |
   | `CONFIG_FILE` | Path on the host of the back end configuration file (next step). Default: `/projects/BMRB/public/BMRBdep/BackEnd/bmrbdep/configuration_${ENVIRONMENT}.json`. |
   | `DEPOSITIONS_DIR` | Host directory where depositions are stored. Default: `/projects/BMRB/depositions/bmrbdep`. |
   | `SOCKET_DIR` | Host directory for the socket the web server connects to (step 4). Must be on a local disk. Default: `/var/lib/bmrbdep`. |
   | `UID`, `GID` | The user and group the container runs as, which must be able to write to `DEPOSITIONS_DIR`. `deploy.sh` refuses to run as any user other than `UID`. Default: `17473:10144` (bmrbsvc). |

3. Create the back end configuration file at the path `CONFIG_FILE` points to, starting from
   `BackEnd/bmrbdep/example_config.json`, and fill it in:
   * `secret_key` must be set to a randomly generated value (see `secret_key_generation_instructions` in
     the file). Do not change it once the server is live, or existing validation e-mails stop working.
   * `smtp`: the mail server and addresses used for depositor e-mails and error reports.
   * `ets`: the ETS database that assigns BMRB IDs. Use a test ETS database while checking a new
     installation.
   * `orcid`: ORCID API credentials. You can get an API key
     [here](https://orcid.org/organizations/integrators/API); `BackEnd/get_orcid_token.py` fetches the
     bearer and refresh tokens.
   * `schema_version`: the NMR-STAR version new depositions use. It must be one the schema loader has
     generated (see `BackEnd/schema/schema_data/` after the first deploy).
   * `admin_emails`: e-mail addresses that get access to the admin pages.
   * `trusted_hosts`: the host names the server is reached by, such as `["bmrbdep.example.org"]`. Requests for
     any other host are refused, so that nobody can make the links in e-mails point to a different server. If it
     is empty or missing, the web server has to reject unknown host names itself.
   * `deposition_quota_gb`: the most disk space one deposition may use. Each data file takes up twice its size,
     and deleted files still count (both are because of the git history), so the default of `60` has room for about
     30 GB of data.
   * `debug`: `false` for a live server; see [Production vs. development](#production-vs-development).
   * `local-ips`: requests from these addresses get a full stack trace instead of a basic error. Only
     list development machines, or end users may see stack traces. An entry is a full address, or the leading
     octets of a network (`192.0.2` covers `192.0.2.*`). These addresses are also exempt from the e-mail rate
     limits, and the ones listed in full may start depositions with an already validated e-mail.
   * `repo_path` is ignored in Docker, which always uses `DEPOSITIONS_DIR` from `.env`.

4. Configure the web server. uWSGI listens with the uwsgi protocol on a Unix socket, `uwsgi.sock` in
   `SOCKET_DIR`. Anybody who can connect to it can run code as the service user, so create the directory such
   that only that user (`UID` in `.env`) and the web server's group (`www-data` on Debian and Ubuntu) can enter:

   ```bash
   sudo install -d -o 17473 -g www-data -m 2750 /var/lib/bmrbdep
   ```

   The `2` in the mode matters: it gives the socket the web server's group too. Then have the web server forward
   every request to the socket. `nginx_configuration_example.conf` and `apache_configuration_example.conf` both do that; the Apache
   one also sets up TLS and lifts Apache's 1 GiB default upload limit.

5. Build and start the container:

   ```bash
   ./deploy.sh
   ```

   The first run takes a while, since it downloads the dictionary, generates every schema version and
   builds the image from scratch. If the server doesn't respond afterwards, check the container's log with
   `docker logs bmrbdep`.

### Upgrading to a new release

First check [CHANGELOG.md](CHANGELOG.md) for anything you have to do beforehand. Then, from the repository root, run:

```bash
./deploy.sh
```

This pulls the new code, updates the Python environment (`uv sync`), refreshes the schemas, rebuilds
whatever changed (front end, back end or both) and restarts the container. Docker's build cache skips
the parts whose source hasn't changed. To deploy the code as currently checked out without pulling,
use `./deploy.sh --no-pull`.

#### Upgrading from a release that used port 9000

uWSGI used to listen on `127.0.0.1:9000` instead of a Unix socket. To switch without an outage:

1. Create the socket directory, as in step 4 above. `deploy.sh` stops before changing anything if it is missing.
2. Let nginx use either one. Add this outside the `server` block, change `uwsgi_pass` to
   `uwsgi_pass bmrbdep;`, and reload nginx:

   ```nginx
   upstream bmrbdep {
       server unix:/var/lib/bmrbdep/uwsgi.sock;
       server 127.0.0.1:9000 backup;
   }
   ```
3. Run `./deploy.sh`, and check that the site works.
4. Remove the `backup` line and reload nginx. Don't leave it in: whenever the container is down, any local
   user could listen on port 9000 and receive the site's requests.

### E-mail, and monitoring it

Requests don't send e-mail themselves. They save it in `mail_queue` in `SOCKET_DIR`, and a background process of
uWSGI's sends it, using the `smtp` settings. If the mail relay can't be reached or doesn't accept a message, it
tries again for four days. The queue is kept when the container is replaced. It is private to the service user,
because the messages contain links which give access to depositions.

The admin page lists the messages which are waiting, and those which couldn't be sent.

`https://YOUR_SERVER/deposition/mail-status` returns status 200 if all is well. It returns 503, and the reason, if:
* a message has been waiting for more than 15 minutes;
* the background process isn't running;
* the relay says that one of the addresses in `smtp` in the configuration file doesn't exist.

A depositor mistyping their own address isn't reported there. The depositor is told on the page which asks them to
validate their e-mail.

In Uptime Kuma, add a monitor of type "HTTP(s)" for that URL, with the default accepted status codes (200-299) and
2 retries, so that a restart isn't reported. Have it notify you in some way that doesn't use the same mail relay.

### Production vs. development

Two settings make a server a production server:

* **`ENVIRONMENT=production` in `.env`** builds the front end with its production configuration. This
  turns off console logging and hides the experimental "small molecule" deposition type.
  `ENVIRONMENT=development` builds the `devprod` configuration instead. Change it, then run
  `./deploy.sh`.
* **`"debug": false` in the configuration file.** With `debug` on, the server logs at INFO level,
  allows cross-origin requests, doesn't e-mail admins about errors, tolerates a misconfigured SMTP
  server, and fakes BMRB IDs when `ets.host` is `CHANGE_ME`. Restart the container after changing it:
  `docker compose restart`.

## Local development

```bash
./run_locally.sh
```

Then open http://localhost:4200. This needs only `uv`; Docker isn't used. The first run, through
`install.sh`, does the following:
* creates the Python environment (`BackEnd/bmrbdep/.venv`) and a Node environment (`FrontEnd/node_env`);
* copies `example_config.json` to `BackEnd/bmrbdep/configuration.json`, which stores depositions in
  `/tmp/depositions`;
* generates the schemas.

After that, it runs the Flask back end on port 9000 and the Angular dev server (`ng serve`) on port 4200.
Run `./install.sh --update` to update the environments and schemas later.
