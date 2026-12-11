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
FREEUNIT_UI_ALLOWED_USERS="vd"
FREEUNIT_UI_PROXY_SECRET_FILE="/etc/freeunit-ui/proxy-secret"
FREEUNIT_UI_SECRET_KEY_FILE="/etc/freeunit-ui/secret-key"
FREEUNIT_UI_SNAPSHOT_DIR="/var/lib/freeunit-ui/snapshots"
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
