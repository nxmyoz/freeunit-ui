# Deployment

> Read [SECURITY.md](../SECURITY.md) first. This interface talks to a root-equivalent API, and with
> writes enabled anyone who reaches it can reconfigure FreeUnit.

## Before anything else: the control socket

Check how unitd's control API is reached:

```console
$ grep -E '^NXT_CONTROL' /etc/conf.d/freeunit
$ ss -ltnpx | grep -E 'freeunit|unit'
```

It must be a **UNIX socket** (the Gentoo default, `unix:/run/freeunit.sock`). unitd checks the
peer's credentials only there - root, its own user, and since FreeUnit 1.37.0 the user and group
named by `--control-user` and `--control-group`. On a TCP control address such as
`127.0.0.1:8100`, it checks nothing: every process on the host, including any web application,
can define an application with `"user": "root"`. Then this interface adds nothing that is not
already open, and it refuses writes over TCP unless told `FREEUNIT_UI_ALLOW_TCP_CONTROL=true`.

Moving to the UNIX socket means updating every other client of the control API at the same time
(deploy scripts using `curl http://127.0.0.1:8100` become
`curl --unix-socket /run/freeunit.sock http://localhost/...`).

## Shape

The recommended shape runs the interface **outside** FreeUnit, under its own service:

```
browser ──mTLS──> nginx ──unix socket──> gunicorn: freeunit-ui ──unix socket──> unitd control
```

nginx authenticates, then adds two headers: the operator's identity, and a shared secret proving
the request came through nginx. The application refuses anything without the secret before it
looks at the identity.

Why not let FreeUnit host it? Because the failure that matters most is the one where unitd comes
up without its configuration (an invalid saved configuration, for example after a language module
was removed). An interface hosted by FreeUnit is gone in exactly that state, when you would need it
to see what happened. A separate service keeps working, and shows the alarm.

## Installing

Install as root, owned by root, so the service account cannot modify the code it runs:

```console
# useradd --system --home-dir /var/lib/freeunit-ui --shell /sbin/nologin freeunit-ui
# install -d -o root -g root -m 0755 /opt/freeunit-ui
# git -C /opt/freeunit-ui clone <this repository> src
# python3 -m venv /opt/freeunit-ui/venv
# /opt/freeunit-ui/venv/bin/pip install --require-hashes -r /opt/freeunit-ui/src/requirements.lock
# /opt/freeunit-ui/venv/bin/pip install --no-deps /opt/freeunit-ui/src
# install -d -o freeunit-ui -g freeunit-ui -m 0700 /var/lib/freeunit-ui /var/lib/freeunit-ui/snapshots
```

`requirements.lock` pins every dependency with hashes (gunicorn included); the package itself is
installed without dependencies, and nothing imports from the source tree.

## Letting it reach the control socket

Give unitd `--control-group freeunit-ui`, so this account - and nothing else beyond root and unitd's
own user - may use the control socket. The check is against the peer's primary group, which for
the account created above is `freeunit-ui`.

> The Gentoo overlay's `freeunit` init script builds unitd's command line from fixed `NXT_*`
> variables and has none for extra options yet. Until it does, either add the option to the init
> script locally, or run the interface as unitd's own user (`freeunit`) - which also has control
> access, but shares an account with any application left running as `freeunit`.

## The application socket and the proxy secret

```console
# install -d -o freeunit-ui -g nginx -m 0750 /run/freeunit-ui
```

and as a tmpfiles entry so it survives a reboot:

```
d /run/freeunit-ui 0750 freeunit-ui nginx -
```

The directory is only a first barrier. Everything running as the `nginx` group can traverse it - on
many hosts that is more than nginx (PHP-FPM pools, notify_push and similar often run as the nginx
user), so check:

```console
$ getent group nginx
$ ps -eo user,group,comm | awk '$1 == "nginx" || $2 == "nginx"'
```

That is why the shared secret is required for writes. Generate it and the signing key once, as
root, readable only by the service account:

```console
# install -d -o root -g freeunit-ui -m 0750 /etc/freeunit-ui
# umask 077
# python3 -c 'import secrets; print(secrets.token_urlsafe(48))' > /etc/freeunit-ui/proxy-secret
# python3 -c 'import secrets; print(secrets.token_urlsafe(48))' > /etc/freeunit-ui/secret-key
# chown freeunit-ui: /etc/freeunit-ui/proxy-secret /etc/freeunit-ui/secret-key
```

nginx needs the proxy secret too, in a file only root reads (the nginx master parses its
configuration as root; workers never need it):

```console
# printf 'proxy_set_header X-FreeUnit-UI-Proxy-Secret "%s";\n' "$(cat /etc/freeunit-ui/proxy-secret)" \
      > /etc/nginx/freeunit-ui-secret.conf
# chmod 0600 /etc/nginx/freeunit-ui-secret.conf
```

## Running it

[`deploy/openrc/`](../deploy/openrc/) has an OpenRC service running gunicorn on the UNIX socket as
`freeunit-ui`, with the settings in `/etc/conf.d/freeunit-ui`:

```sh
FREEUNIT_UI_CONTROL="/run/freeunit.sock"
FREEUNIT_UI_AUTH_HEADER="X-Forwarded-User"
FREEUNIT_UI_REQUIRE_AUTH="true"
FREEUNIT_UI_ALLOWED_USERS="alice"
FREEUNIT_UI_PROXY_SECRET_FILE="/etc/freeunit-ui/proxy-secret"
FREEUNIT_UI_SECRET_KEY_FILE="/etc/freeunit-ui/secret-key"
FREEUNIT_UI_SNAPSHOT_DIR="/var/lib/freeunit-ui/snapshots"
FREEUNIT_UI_STATE_DIR="/var/lib/freeunit-ui"
FREEUNIT_UI_ENABLE_WRITES="false"
```

Start read-only. Turn writes on once the overview shows no alarm and the checklist below holds.

The interface logs one JSON line per write attempt to standard error - who, what, how it ended,
the snapshot taken before it, the document's SHA-256. The OpenRC service sends that to
`/var/log/freeunit-ui.log`; keep it.

## Serving it from FreeUnit instead

[`deploy/freeunit-ui.json`](../deploy/freeunit-ui.json) is the equivalent as a FreeUnit Python
application. Apply it into the relevant part of your configuration rather than over the whole
document. Understand the failure mode before choosing it: **a configuration change that breaks
listeners, or a unitd that dropped its configuration, takes down the interface you would use to
fix it.**

## nginx

[`deploy/nginx.conf`](../deploy/nginx.conf) uses client certificates. Any scheme works - OIDC via
`auth_request`, an SSO forward-auth endpoint - provided that:

1. no request reaches the application unauthenticated;
2. the identity header and the proxy secret are **set** with `proxy_set_header`, never passed
   through: `proxy_set_header` replaces whatever the client sent;
3. `underscores_in_headers` stays `off` (the default), so a client cannot smuggle
   `X_Forwarded_User` past the replacement.

With client certificates, use a CA dedicated to this interface rather than one that also signs
other clients, list the operators by certificate fingerprint (the `map` in the example), and keep a
CRL (`ssl_crl`) so a lost certificate can be revoked.

## Deploy hooks

A deploy pipeline usually ends with a restart of its application, and on a host where the control
socket belongs to root, the account running the pipeline cannot send that request to unitd any
more. Deploy hooks give such an account one narrow, permanent, audited permission: restart the
applications its hook names. Not reconfigure them, not read the configuration, not restart
anything else. A hook with `deploy = true` may also ask for one of its applications to be deployed
at a git ref - which this interface does not do itself, see [Deploy requests](#deploy-requests).

There are two ways in, and you can use either or both:

- **A local socket**, `/run/freeunit-ui-hooks/hooks.sock`, served by a second service running
  `freeunit_ui.hooks_wsgi:application`. That application has the hook routes and `/healthz` and
  nothing else - no pages, no static files - and only members of one group can reach its socket.
  For a CI runner or a person on the same host.
- **HTTPS through nginx** to the interface itself, which serves `/hooks/` when
  `FREEUNIT_UI_ENABLE_HOOKS=true`. For a CI somewhere else.

Either way, every request carries the hook's token; hooks are exempt from the proxy secret, the
identity header and CSRF, and from nothing else.

### The hooks file

One table per hook. The token's SHA-256 is all the file holds:

```toml
# /etc/freeunit-ui/hooks.toml
[hooks.shop-deploy]
applications = ["shop"]          # required: what this token may restart
token_sha256 = "<64 hex digits>" # required
min_interval = 30                # seconds between restarts of one application (default 30)
health_url = "http://127.0.0.1:8004/healthz"   # optional
health_host = "shop.example.org"               # optional Host header for that request
health_timeout = 20              # seconds the check keeps trying (default 20, at most 60)
# health_socket = "/run/freeunit/apps/shop.sock"  # optional: ask over this UNIX socket instead
#                                                 # (then health_url = "http://localhost/...")
# deploy = true                  # optional: may also request deploys (default false)

[hooks.blog-deploy]
applications = ["blog", "blog-worker"]
token_sha256 = "<64 hex digits>"
```

| Key | Required | Meaning |
| --- | --- | --- |
| `applications` | yes | Names of the applications this hook may restart |
| `token_sha256` | yes | SHA-256 of the hook's token, from `freeunit-ui hook-token` |
| `min_interval` | no | Seconds between two restarts of one application, by anyone (default 30, at most 86400) |
| `health_url` | no | URL to ask after the restart until it answers 2xx; without it there is no health check |
| `health_host` | no | `Host` header for that request; needs `health_url` |
| `health_socket` | no | Absolute path of the UNIX socket to ask `health_url` over instead of TCP; needs `health_url`, which must then be `http://localhost/<path>` |
| `health_timeout` | no | Seconds the check keeps trying (default 20, at most 60) |
| `deploy` | no | `true` lets the hook request deploys of its applications as well (default `false`); `min_interval` then also spaces deploy requests of one application, counted separately from restarts |

It is read once, when the service starts. Anything wrong in it - an unknown key, a malformed
digest, an empty application list, two hooks sharing a token, a file group or others may write -
stops the service from starting with a message naming the file, the hook and the problem.

Create a token per hook, as root, anywhere:

```console
# /opt/freeunit-ui/venv/bin/freeunit-ui hook-token --hook shop-deploy
# The token. Give it to the deploy job (a file only that account reads, or a
# CI secret); it is not shown again and not stored anywhere:
kJ3...43 characters...Q

# For the hooks file, under [hooks.shop-deploy]:
token_sha256 = "9f2c...64 hex digits...e1"
```

Paste the `token_sha256` line into the file, and keep the file root's:

```console
# chown root:freeunit-ui /etc/freeunit-ui/hooks.toml
# chmod 0640 /etc/freeunit-ui/hooks.toml
```

### The hooks service

The deploy accounts get a group, which is all that lets them reach the socket:

```console
# groupadd --system deployers
# usermod -a -G deployers ci-runner
# cp deploy/openrc/freeunit-ui-hooks.initd /etc/init.d/freeunit-ui-hooks
# cp deploy/openrc/freeunit-ui-hooks.confd /etc/conf.d/freeunit-ui-hooks
# chmod 0755 /etc/init.d/freeunit-ui-hooks
# rc-update add freeunit-ui-hooks default
# rc-service freeunit-ui-hooks start
```

A group membership only reaches processes started after it was granted: log the account out and
in again, or restart the CI runner's service.

[`deploy/openrc/freeunit-ui-hooks.initd`](../deploy/openrc/freeunit-ui-hooks.initd) runs gunicorn
as `freeunit-ui` - the account unitd already accepts on its control socket - with the settings in
`/etc/conf.d/freeunit-ui-hooks`:

```sh
FREEUNIT_UI_HOOKS_GROUP="deployers"
FREEUNIT_UI_CONTROL="/run/freeunit.sock"
FREEUNIT_UI_ENABLE_HOOKS="true"
FREEUNIT_UI_HOOKS_FILE="/etc/freeunit-ui/hooks.toml"
FREEUNIT_UI_STATE_DIR="/var/lib/freeunit-ui"
```

The resulting permissions:

```
drwxr-x---  freeunit-ui deployers    /run/freeunit-ui-hooks/
srw-rw-rw-  freeunit-ui freeunit-ui  /run/freeunit-ui-hooks/hooks.sock
```

The directory is the gate. gunicorn chowns its socket to its own user and group after binding, so
the socket itself cannot be given to `deployers`; the directory can, and nobody outside the group
(and root) can reach anything inside it - the same arrangement FreeUnit's own listener sockets,
created `0666`, rely on. The interface's socket stays in `/run/freeunit-ui/`, which deploy
accounts cannot enter.

`FREEUNIT_UI_STATE_DIR` must be the same for both services: `restarts.json` in it holds the last
restart of each application, which is what the rate limit counts - restarts from the overview
included - and what the overview shows. The two services run as the same account, so both can
write it; an `flock` keeps every worker of both in agreement.

The service sets gunicorn's `--timeout` to 120 seconds: a hook waits for unitd and then for its
health check, and gunicorn's default of 30 would kill the worker in the middle of one.

### Calling a hook

```console
$ printf 'Authorization: Bearer %s\n' "$(cat /etc/freeunit-ui-tokens/shop-deploy)" \
    | curl -fsS --unix-socket /run/freeunit-ui-hooks/hooks.sock -X POST -H @- \
        http://localhost/hooks/shop-deploy/restart/shop
{"application":"shop","health":{"elapsed":0.412,"http_status":200,"status":"ok"},"hook":"shop-deploy","restarted_at":"2026-12-11T10:00:00Z"}
```

The header comes from standard input (`-H @-`, curl 7.55 or newer) because a command line is
public: `-H "Authorization: Bearer $(cat …)"` works too, but puts the token in `ps` for every
local user while curl runs. `printf` is a shell builtin and shows up nowhere. Keep the token in a
file only the deploy account reads, for example:

```console
# install -d -o root -g root -m 0755 /etc/freeunit-ui-tokens
# install -o ci-runner -g root -m 0400 /dev/null /etc/freeunit-ui-tokens/shop-deploy
# printf '%s\n' '<the token>' > /etc/freeunit-ui-tokens/shop-deploy
```

| Status | Meaning | Restarted? |
| --- | --- | --- |
| `200` | Restarted; `health.status` is `ok`, or `skipped` when the hook has no `health_url` | yes |
| `503` | Restarted, but the health check never got a 2xx within `health_timeout` | yes |
| `401` | No token, a wrong one, or no such hook - deliberately indistinguishable | no |
| `403` | The hook exists but does not name this application | no |
| `404` | unitd has no such application | no |
| `429` | Restarted less than `min_interval` seconds ago, by anyone; see `Retry-After` | no |
| `502` | unitd refused, was unreachable, or did not answer (`outcome` in the body; `outcome unknown` means it may have restarted, and counts towards the limit) | no / maybe |
| `405` | Anything but `POST` | no |

With `curl -f`, everything but `200` fails the step. Do not add `--retry` blindly: curl retries
`503` and `429` by default, so a failed health check would be followed by a second restart once
the interval has passed.

The health check asks `health_url` - with `health_host` as the `Host` header, so a virtual host
behind a loopback listener can be checked - until it answers 2xx or `health_timeout` runs out,
pausing half a second between attempts. Redirects are not followed and proxy variables are
ignored.

An application FreeUnit serves on a UNIX socket listener (`"unix:/run/freeunit/apps/shop.sock"`)
is checked through that socket. `health_socket` says where to connect; `health_url` then supplies
only the path and query, and must name the host `localhost`, with no port and over plain `http`, so
that nobody reads it as the place the request goes (and TLS on a local socket would be verified
against `localhost`, which no real certificate names). The `Host` header is `localhost` unless
`health_host` sets one - which a listener routing on the host needs:

```toml
[hooks.shop-deploy]
applications = ["shop"]
token_sha256 = "<64 hex digits>"
health_url = "http://localhost/healthz"
health_host = "shop.example.org"
health_socket = "/run/freeunit/apps/shop.sock"
health_timeout = 20
```

The path must be absolute; whether the socket exists is not checked at start, since the
application may not be running yet - a socket that is missing when a hook runs fails that health
check (`503`). The check runs as `freeunit-ui`, so that account must be able to connect: search
permission on every directory down to the socket, for example through the group of
`/run/freeunit/apps/`. Without that, every check fails with `"http_status": null`. To try it as
that account:

```console
# su -s /bin/sh -c 'curl -sS -o /dev/null -w "%{http_code}\n" -H "Host: shop.example.org" \
      --unix-socket /run/freeunit/apps/shop.sock http://localhost/healthz' freeunit-ui
200
```

A CI job on the same host, for example a Forgejo or GitHub Actions runner running as `ci-runner`:

```yaml
      - name: Restart the shop
        run: |
          printf 'Authorization: Bearer %s\n' "$(cat /etc/freeunit-ui-tokens/shop-deploy)" \
            | curl -fsS --unix-socket /run/freeunit-ui-hooks/hooks.sock -X POST -H @- \
                http://localhost/hooks/shop-deploy/restart/shop
```

### Remote CI, through nginx

For a CI elsewhere, the interface serves `/hooks/` itself once `/etc/conf.d/freeunit-ui` has
`FREEUNIT_UI_ENABLE_HOOKS="true"` and `FREEUNIT_UI_HOOKS_FILE`. The interface's own server block
demands a client certificate, so hooks get a server of their own, which passes on nothing but
`/hooks/`:

```nginx
limit_req_zone $binary_remote_addr zone=freeunit_hooks:1m rate=30r/m;

server {
    listen 443 ssl;
    http2 on;
    server_name deploy.example.org;

    ssl_certificate     /etc/ssl/certs/deploy.pem;
    ssl_certificate_key /etc/ssl/private/deploy.key;

    underscores_in_headers off;
    # A restart takes no body; a deploy request, {"ref": ...}, a few dozen bytes.
    client_max_body_size 1k;

    location /hooks/ {
        # The CI's egress addresses. The token is still required.
        allow 192.0.2.0/24;
        deny  all;

        limit_req zone=freeunit_hooks burst=10 nodelay;

        proxy_pass http://unix:/run/freeunit-ui/ui.sock;
        proxy_set_header Host $host;
        # Neither an identity nor the proxy secret: hooks authenticate with
        # their token, and an empty value drops whatever the client sent.
        proxy_set_header X-Forwarded-User           "";
        proxy_set_header X-FreeUnit-UI-Proxy-Secret "";
        # A hook waits for its health check.
        proxy_read_timeout 90s;
        # Never cache; the application also answers Cache-Control: no-store.
        proxy_cache off;

        # The application sees nginx, not the CI: its address is here.
        access_log /var/log/nginx/freeunit-ui-hooks.log;
    }

    location / {
        return 404;
    }
}
```

The interface's gunicorn runs with the default 30-second worker timeout. Either keep
`health_timeout` of hooks used this way at 15 seconds or less, or add `--timeout 120` to
`command_args` in `/etc/init.d/freeunit-ui` as the hooks service does.

```yaml
      - name: Restart the shop
        env:
          HOOK_TOKEN: ${{ secrets.SHOP_DEPLOY_TOKEN }}
        run: |
          printf 'Authorization: Bearer %s\n' "$HOOK_TOKEN" \
            | curl -fsS -X POST -H @- https://deploy.example.org/hooks/shop-deploy/restart/shop
```

### Rotating and revoking tokens

The hooks file is read at start, so every change takes effect when the services restart:

1. `freeunit-ui hook-token --hook shop-deploy`, and replace that hook's `token_sha256`.
2. `rc-service freeunit-ui-hooks restart` (and `freeunit-ui`, if it serves hooks too). The old
   token stops working now.
3. Put the new token where the deploy job reads it.

To rotate without a window in which deploys fail, add the new token as a second hook first
(`[hooks.shop-deploy-2]`, same applications; two hooks may not share a token, but may share
applications), restart, move the pipeline to the new URL, then delete the old hook and restart
again. To revoke, delete the hook and restart. Rotate whenever someone who could read the token
leaves, and whenever a CI log might have printed it.

### What is recorded

Every call is one line on the audit log, refused ones included:

```json
{"action": "restart", "health": "ok", "hook": "shop-deploy", "outcome": "restarted", "peer_uid": 1003, "remote": "", "target": "shop", "via": "hook", "who": "hook:shop-deploy"}
```

`peer_uid` is the local account on the other end of the UNIX socket, as the kernel reports it: the
deploy account on the hooks socket, nginx's user through nginx (whose access log then has the
address). A refused call has `"who": null` and the hook as the caller named it. The token, and its
digest, are never logged.

Deploy requests are `"action": "deploy"`, with the ref and the request id; every status poll is
`"action": "deploy-status"`, whose outcome is the state it answered (`queued`, `running`,
`succeeded`...) or why it did not (`unknown request`):

```json
{"action": "deploy", "hook": "shop-ci", "id": "3f6c0e8a9b1d4c2e8f7a6b5c4d3e2f10", "outcome": "requested", "peer_uid": 1003, "ref": "refs/tags/v1.2.3", "remote": "", "target": "shop", "via": "hook", "who": "hook:shop-ci"}
```

## Deploy requests

A deploy is more than a restart: fetch, check out a ref, install, migrate, then restart. This
interface does none of it. It is root-equivalent towards unitd, but it must not become a way to
run code on the host, so a hook with `deploy = true` may only **ask**: it writes a small request
file into a spool directory, and a separate service, running as root and not part of this project
(called the *deploy queue* here), checks that request against its own rules, resolves the ref in
the host's own git repository, runs the deployment, and writes a status file back. freeunit-ui
accepts, validates, enqueues and reports - nothing more.

```
CI ──token──> freeunit-ui ──requests/<id>.json──> deploy queue (root) ──> git, build, restart
CI <─status── freeunit-ui <──status/<id>.json──── deploy queue
```

What a deploy token can therefore do is bounded twice: by its hook (which applications) and by the
queue (which refs of those applications, and what deploying them means). See
[SECURITY.md](../SECURITY.md#deploy-requests).

### The spool

`FREEUNIT_UI_DEPLOY_SPOOL`, by default `/var/spool/unit-deploy`, with two directories the queue
owns:

```console
# install -d -o root -g root        -m 0755 /var/spool/unit-deploy
# install -d -o root -g freeunit-ui -m 0730 /var/spool/unit-deploy/requests
# install -d -o root -g freeunit-ui -m 0750 /var/spool/unit-deploy/status
```

```
drwxr-xr-x  root root         /var/spool/unit-deploy/
drwx-wx---  root freeunit-ui  /var/spool/unit-deploy/requests/   freeunit-ui creates files; cannot list or read them
drwxr-x---  root freeunit-ui  /var/spool/unit-deploy/status/     the queue writes <id>.json 0640 root:freeunit-ui
```

`requests/` is write-and-search only for the group: the service can create a request, but not see
which others exist or read them. Both services (`freeunit-ui-hooks`, and `freeunit-ui` if it serves
hooks through nginx) must name the same spool - and, as for restarts, the same
`FREEUNIT_UI_STATE_DIR`, where the last request per application and the ids each hook was given
are kept. If the spool is missing or not writable, a deploy request answers `503` and nothing is
recorded.

### Allowing a hook to deploy

```toml
[hooks.shop-ci]
applications = ["shop"]
token_sha256 = "<64 hex digits>"
deploy = true
min_interval = 60     # also between two deploy requests of one application
```

A hook with `deploy = true` still restarts as before. Application names of such a hook may be at
most 255 characters, so a request always fits the queue's limit.

### Requesting a deploy

```console
$ printf 'Authorization: Bearer %s\n' "$(cat /etc/freeunit-ui-tokens/shop-ci)" \
    | curl -fsS --unix-socket /run/freeunit-ui-hooks/hooks.sock -X POST -H @- \
        -H 'Content-Type: application/json' --data '{"ref": "refs/tags/v1.2.3"}' \
        http://localhost/hooks/shop-ci/deploy/shop
{"id":"3f6c0e8a9b1d4c2e8f7a6b5c4d3e2f10","status":"/hooks/shop-ci/deploy/shop/3f6c0e8a9b1d4c2e8f7a6b5c4d3e2f10"}
```

The body is `{"ref": "<full git ref>"}` and nothing else: `refs/heads/<branch>` or
`refs/tags/<tag>`, at most 200 characters of letters, digits and `. _ / + -`, without `..` or
`//`, a part starting with `.` or ending in `.lock`, or a trailing `/` or `.`. Whether the ref
exists, and whether this application may be deployed from it, is for the queue to decide.

| Status | Meaning | Requested? |
| --- | --- | --- |
| `202` | In the spool; `id` names it, `status` is where to ask about it | yes |
| `400` | The body is not `{"ref": ...}` with a usable ref | no |
| `401` | No token, a wrong one, or no such hook | no |
| `403` | The hook exists but may not request deploys (`deploy` is not `true`) | no |
| `404` | The hook does not name this application (unitd is not asked; the queue knows what it deploys) | no |
| `413` | The body is over 1024 bytes | no |
| `429` | A deploy of this application was requested less than `min_interval` seconds ago, by any hook; see `Retry-After` | no |
| `500` | The state file could not be locked, so the limit could not be checked | no |
| `503` | The spool is missing or not writable | no |

### Asking what became of it

`GET` the `status` path, with the same token:

```console
$ printf 'Authorization: Bearer %s\n' "$(cat /etc/freeunit-ui-tokens/shop-ci)" \
    | curl -fsS --unix-socket /run/freeunit-ui-hooks/hooks.sock -H @- \
        http://localhost/hooks/shop-ci/deploy/shop/3f6c0e8a9b1d4c2e8f7a6b5c4d3e2f10
{"id":"3f6c0e8a9b1d4c2e8f7a6b5c4d3e2f10","app":"shop","ref":"refs/tags/v1.2.3","state":"queued"}
```

Until the queue has written a status file the answer is `queued`; after that, it is the status file
exactly as the queue wrote it, with `state` one of `running`, `succeeded`, `failed` or `rejected`
(see [the contract](#for-implementers-the-deploy-queue-contract) for its fields). A request id this
service does not remember for this hook and application, or a status file naming another
application, is `404`; `502` means the status file is not a JSON object of at most 1 MiB, `503`
that it exists but cannot be read. Polls are not rate limited, but each is an audit line: every
five seconds or so is plenty.

The overview shows the last deploy request of each application - when, by which hook, which ref,
and the queue's state - next to its last restart, and so does the application's page.

### A CI job that deploys and waits

On the same host, through the hooks socket; through nginx, use
`https://deploy.example.org/hooks/...` and `https://deploy.example.org$status` instead, with the
token from a CI secret. It fails the job unless the queue reports `succeeded`:

```yaml
      - name: Deploy the shop
        env:
          REF: ${{ github.ref }}       # refs/tags/v1.2.3 for a tag push
          SOCKET: /run/freeunit-ui-hooks/hooks.sock
        run: |
          set -eu
          auth() { printf 'Authorization: Bearer %s\n' "$(cat /etc/freeunit-ui-tokens/shop-ci)"; }
          status=$(auth | curl -fsS --unix-socket "$SOCKET" -X POST -H @- \
              -H 'Content-Type: application/json' \
              --data "$(jq -nc --arg ref "$REF" '{ref: $ref}')" \
              http://localhost/hooks/shop-ci/deploy/shop | jq -r .status)
          for _ in $(seq 120); do          # at most ten minutes
            sleep 5
            answer=$(auth | curl -fsS --unix-socket "$SOCKET" -H @- "http://localhost$status")
            case "$(printf '%s' "$answer" | jq -r .state)" in
              queued|running) continue ;;
              succeeded) printf '%s\n' "$answer" | jq -r '.commit, .log_tail[]?'; exit 0 ;;
              *) printf '%s\n' "$answer" | jq . >&2; exit 1 ;;
            esac
          done
          echo "the deploy did not finish within ten minutes" >&2
          exit 1
```

`curl -f` makes any refusal (`429`, `503`...) fail the step at once; do not add `--retry` to the
`POST`, or one push may queue two deploys. A poll that fails transiently can be retried freely.

### For implementers: the deploy queue contract

The queue is a separate program, running as root, that this repository does not contain. This is
what freeunit-ui writes and reads; build against exactly this.

**Directories.** `<spool>/requests/` root:freeunit-ui `0730` and `<spool>/status/` root:freeunit-ui
`0750`, as above. The queue creates them, and should refuse to run if either is writable by
anyone but root and the group, or `requests/` is readable by the group.

**Request files.** freeunit-ui creates `requests/<id>.json.tmp` with `O_CREAT|O_EXCL`, mode `0640`,
writes the request, `fsync`s it, and renames it to `requests/<id>.json`. A `.tmp` file is a request
being written (or one a crash interrupted, safe to delete when it is older than a minute); only
names matching `^[0-9a-f]{32}\.json$` are requests. The content is compact JSON of at most 4096
bytes with exactly these keys, in this order:

```json
{"version":1,"id":"3f6c0e8a9b1d4c2e8f7a6b5c4d3e2f10","app":"shop","ref":"refs/tags/v1.2.3","hook":"shop-ci","requested_at":"2026-12-11T10:00:00Z","peer_uid":1003}
```

| Key | Type | Meaning |
| --- | --- | --- |
| `version` | integer | `1`; refuse anything else |
| `id` | string | 32 lower-case hex digits, 128 random bits; equal to the file name |
| `app` | string | An application the hook names; the queue decides whether it knows it |
| `ref` | string | A full ref, checked as described above |
| `hook` | string | The hook that asked |
| `requested_at` | string | UTC, ISO 8601, whole seconds, `Z` |
| `peer_uid` | integer or `null` | The local account on the hooks socket; `null` through nginx or when unknown |

**Before trusting a request**, the queue should treat it as written by an unprivileged account,
because it was: open it with `O_NOFOLLOW`, require a regular file owned by freeunit-ui's UID of at
most 4096 bytes, require exactly these keys and types, an `id` equal to the file name, and the ref
rules above. Then apply its own policy - which applications exist, which refs of each may be
deployed (only tags, say), and which hooks may ask for which application - and never hand `app` or
`ref` to a shell: resolve the ref with something like
`git rev-parse --verify --end-of-options "$ref^{commit}"` in the application's own repository,
after a fetch, and deploy that commit. Move or delete the request file once it is claimed, so it
runs once.

**Status files.** Written by root as `status/<id>.json`, mode `0640`, root:freeunit-ui - through a
temporary name and a rename, since freeunit-ui may read it at any moment and answers `502` to
anything that is not a complete JSON object. It must stay under 1 MiB, and its `app` must equal the
request's (freeunit-ui answers `404` otherwise). freeunit-ui passes it to the CI unchanged:

```json
{"version":1,"id":"3f6c0e8a9b1d4c2e8f7a6b5c4d3e2f10","app":"shop","ref":"refs/tags/v1.2.3","commit":"<40 hex digits>","state":"succeeded","started_at":"2026-12-11T10:00:02Z","finished_at":"2026-12-11T10:00:41Z","exit_code":0,"message":"Deployed.","log_tail":["...","restarted shop"]}
```

| Key | Meaning |
| --- | --- |
| `state` | `running` while it runs; then `succeeded` or `failed`; `rejected` when the queue refused the request (unknown application, ref not allowed or not found) |
| `commit` | The commit the ref resolved to, or `null` before that |
| `started_at`, `finished_at` | UTC, ISO 8601, `Z`; `null` until known |
| `exit_code` | The deployment's exit status, or `null` |
| `message` | One line for a person |
| `log_tail` | The last lines of the deployment's output, as strings. The CI shows them, so nothing secret |

Write `running` when a request is claimed and the final state when it ends. Keep status files for
at least as long as a CI job may poll (a day is plenty; freeunit-ui remembers the last 200 request
ids per hook and would otherwise answer `queued` for an id whose status was pruned). What happens
to a second request for an application while one runs - wait, or supersede it with `rejected` - is
the queue's choice.

## Recovery without this interface

Snapshots are plain configuration documents. Before restoring anything by hand, **copy the file
unitd stores its configuration in** - it is the only copy of the real configuration if unitd
dropped it at start-up, and the next successful change replaces it:

```console
# cp -a /var/lib/freeunit/conf.json /root/conf.json.$(date +%Y%m%dT%H%M%S)
# curl -X PUT --data-binary @/var/lib/freeunit-ui/snapshots/20260906T101500123456Z.json \
      --unix-socket /run/freeunit.sock http://localhost/config
```

On a host whose control API is still on TCP, the last line is
`curl -X PUT --data-binary @... http://127.0.0.1:8100/config`.

Keep these commands somewhere you can find them at 3am.

## Checklist

- [ ] unitd's control API is a UNIX socket, and every other client of it was moved too
- [ ] the service account may use it (`--control-group`, or unitd's own user)
- [ ] `/opt/freeunit-ui` owned by root; installed from `requirements.lock` with hashes
- [ ] application reachable only through nginx: UNIX socket in a `0750` directory
- [ ] nginx authenticates every request, including static assets
- [ ] identity header and proxy secret set with `proxy_set_header`; secret file `0600 root`
- [ ] `FREEUNIT_UI_REQUIRE_AUTH=true`, `FREEUNIT_UI_ALLOWED_USERS` lists the operators
- [ ] dedicated client CA, fingerprint allow-list and `ssl_crl` in nginx
- [ ] snapshot directory exists, `0700`, owned by the service account
- [ ] audit lines reach a log you keep
- [ ] the recovery commands recorded somewhere outside this interface

With deploy hooks:

- [ ] `hooks.toml` owned by root, `0640` to `freeunit-ui`; one token per hook, nothing but digests
- [ ] the hooks socket's directory is `0750` to the deploy group, and that group holds only
      deploy accounts
- [ ] both services use the same `FREEUNIT_UI_STATE_DIR`
- [ ] token files readable by their deploy account only; tokens never on a command line
- [ ] for a remote CI: a separate nginx server, `allow`/`deny` for its addresses, nothing but
      `/hooks/` passed on
- [ ] a health check on every hook whose application has an endpoint for one
- [ ] with `health_socket`: `freeunit-ui` can reach the application's socket (directory search
      permission), checked once by hand with `curl --unix-socket`

With deploy requests:

- [ ] `deploy = true` only on hooks that should deploy, each naming only its own applications
- [ ] the spool exists: `requests/` root:freeunit-ui `0730`, `status/` root:freeunit-ui `0750`
- [ ] both services use the same `FREEUNIT_UI_DEPLOY_SPOOL`
- [ ] the deploy queue checks every request again, owner and content, and has its own policy of
      which refs each application may be deployed from
