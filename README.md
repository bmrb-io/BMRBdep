# BMRBDep

This is the beta version of the new BMRB deposition server. It is still in active development.

Relevant links:
* [Beta server implementation](http://dev-bmrbdep.bmrb.io/) 
* [Server requirements](FrontEnd/specification/requirements.md)
* [Development timeline](FrontEnd/specification/timeline.md)
* [Historical ADIT-NMR documents](FrontEnd/specification/macromolecular_system/ADIT-documents)

To report a bug with the system, please visit [the github issues page](https://github.com/uwbmrb/BMRBDep/issues)

## Web server

uWSGI listens with the uwsgi protocol on a Unix socket, `uwsgi.sock` in `SOCKET_DIR` (see `.env.example`). Anybody
who can connect to it can run code as the service user, so create the directory such that only that user (`UID` in
`.env`) and the web server's group (`www-data` on Debian and Ubuntu, `apache` on Red Hat) can enter:

```bash
sudo install -d -o 17473 -g www-data -m 2750 /var/lib/bmrbig
```

The `2` in the mode matters: it gives the socket the web server's group too. Then have the web server forward every
request to the socket, as in `nginx_configuration_example.conf` or `apache_configuration_example.conf`.

## E-mail

Requests don't send e-mail themselves. They save it in `mail_queue` in `SOCKET_DIR`, and a background process of
uWSGI's sends it, using the `smtp` settings. If the mail relay can't be reached or doesn't accept a message, it tries
again for four days. The queue is kept when the container is replaced. It is private to the service user, because the
messages contain links which give access to uploads.

`/deposition/mail-status` returns status 200 if all is well. It returns 503, and the reason, if a message has been
waiting for more than 15 minutes, if the background process isn't running, or if the relay says that one of the
addresses in the configuration file doesn't exist. Have a monitoring system check it, and notify you in some way that
doesn't use the same mail relay.

## Tests

The back end tests are in `BackEnd/tests`; `conftest.py` says how to run them.
