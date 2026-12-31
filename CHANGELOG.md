# What has changed

Changes that matter to people who run a BMRbig server, newest first. For everything else, see `git log`.

## 2026-12-31: security update

### Before you upgrade

1. **Create the socket directory, and point the web server at it.** uWSGI now listens on a Unix socket instead of
   ports 9001 and 9111, which were open to the network, so the site goes down if the web server isn't changed.
   `build_angular.sh` refuses to continue until the directory exists, but it can't check the web server. See
   [Web server](README.md#web-server). To switch without an outage with nginx, have it use either one: add this
   outside the `server` block, change `uwsgi_pass` to `uwsgi_pass bmrbig;`, and reload nginx.

   ```nginx
   upstream bmrbig {
       server unix:/var/lib/bmrbig/uwsgi.sock;
       server 127.0.0.1:9111 backup;
   }
   ```

   (If the web server uses `http://...:9001` instead, both servers in the `upstream` can't be mixed like that; change
   it to the socket when you restart the container.) Once the new version works, remove the `backup` line and reload nginx again.
2. **Add `trusted_hosts` to the configuration file**: the host names the site is reached by, such as
   `["bmrbig.org", "bmrbig.bmrb.io"]`. The server refuses requests for any other name, so list them all. If you leave
   it out, the server still works, but logs a warning, and the web server must reject unknown host names itself.
3. **Check `secret_key`** in the same file. With `"debug": false`, the server doesn't start with the example one.
4. **Check `local-ips`** in the same file. An entry now matches whole octets only: `192.0.2` still covers
   `192.0.2.*`, but `192.0.2.1` no longer covers `192.0.2.10` to `192.0.2.199` as well.
5. **Update the Python environment** for the schema loader, with `./install.sh --update`.

Afterwards, monitor `/deposition/mail-status`: requests no longer fail when e-mail can't be sent, so nobody would
notice otherwise.

### New settings

| Setting | Where | Default |
| --- | --- | --- |
| `trusted_hosts` | configuration file | not checked |
| `deposition_quota_gb` | configuration file | `250`, which has room for about 125 GB of data files |
| `SOCKET_DIR` | `.env` | `/var/lib/bmrbig` |

### What users will notice

* The ID of an entry (as in `/entry/load/ID`) no longer gives access once the entry is released, as those IDs were
  public. The link in the e-mail from when the upload was started still does, however old it is. If a depositor has
  lost it, open `/deposition/ID/resend-validation-email`, which e-mails it to them again.
* `/deposition/released` no longer includes `restart_id`.
* Uploaded files are always downloaded, never displayed in the browser. That includes the files of released entries.
* An upload that would take a deposition over its quota is refused, with the reason shown.
* At most 10 e-mails an hour go to one address, and 60 an hour can be requested from one IP address. Addresses in
  `local-ips` are exempt.
* Completed entries over 500 kB can be submitted; they used to fail with error 413.
* Creating and submitting an upload is faster, and works while the mail relay is down. If the relay says that a new
  depositor's address doesn't exist, the page which asks them to validate it says so.
* With `"debug": false`, the site must be served over HTTPS, or editing released entries won't work.
