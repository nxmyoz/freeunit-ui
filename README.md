# FreeUnit UI

A web interface for the [FreeUnit](https://github.com/freeunitorg/freeunit) control API, the
community LTS fork of NGINX Unit.

[![License: Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-006644.svg?style=flat-square&labelColor=1a1a1a)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-006644.svg?style=flat-square&labelColor=1a1a1a)
![Read-only by default](https://img.shields.io/badge/config%20writes-opt--in-006644.svg?style=flat-square&labelColor=1a1a1a)

Unit is configured entirely through a JSON REST API rather than config files, which makes it
excellent to automate and awkward to inspect. Every "nginx GUI" project out there targets classic
nginx config files, and none of them speak this API. FreeUnit UI reads it directly: runtime
status, the full configuration tree, and certificate expiry, rendered as pages instead of `curl`
output piped through `jq`.

![Overview page showing connection counters, running applications, and a certificate expiring soon](docs/images/dashboard.png)

## Read this before you install it

Writing FreeUnit configuration is equivalent to root. A configuration document can define an
application with an arbitrary `executable` and `user`, so anything able to write config can run
arbitrary code. Even read access exposes your full server configuration, including which
certificates and applications exist.

Consequently:

- **This interface authenticates nobody.** Put it behind something that does: a reverse proxy
  with client certificates, OIDC, or an SSO forward-auth endpoint. It reads the identity that
  proxy asserts - only after checking a shared secret only the proxy knows - shows it, records it
  against every change, and refuses requests without one, but the proxy decides who gets in.
- **It binds to `127.0.0.1` by default.** Do not expose it directly to a network. The built-in
  server refuses writes on anything but loopback.
- **Use a UNIX control socket.** unitd checks peer credentials only there: root, its own user, and
  since FreeUnit 1.37.0 `--control-user`/`--control-group`. A TCP control address (say
  `127.0.0.1:8100`) lets every local process reconfigure FreeUnit, so writes refuse it unless
  explicitly allowed, and the overview says so.
- A compromise of this interface is a compromise of unitd. Treat it as privileged software.

Read-only is the default for that reason: with writes off, the mutating routes are never
registered, and the read path is built on a client class that has no write method on it at all.

## Requirements

- Python 3.11 or newer
- FreeUnit or NGINX Unit with a reachable control socket
- FreeUnit 1.36.1 or newer for JSON Pointer error locations (older releases work, with less
  precise error reporting); 1.37.0 or newer to replace a certificate bundle in place and to tell
  "applied but not stored" apart from a rejection. The bundled specification is from 1.37.3.

## Quick start

Not published to a package index yet, so build it from a checkout:

```console
$ python -m venv .venv && . .venv/bin/activate
$ pip install --require-hashes -r requirements.lock && pip install --no-deps -e .
$ FREEUNIT_UI_CONTROL=/run/freeunit.sock freeunit-ui
```

Then open <http://127.0.0.1:8099/>. `freeunit-ui` runs Flask's development server: fine for a
look around, not for anything else. See [docs/deployment.md](docs/deployment.md) for a real
deployment.

No FreeUnit instance handy? Skip straight to it:

```console
$ python tools/demo.py --writes --user alice@example.org
```

That runs the interface against a fake control API with realistic data (an application in each of
three languages, a certificate expiring soon, one already expired) on the same
<http://127.0.0.1:8099/>, playing the authenticating proxy itself so writes can be tried.

## Two ways to configure

<img src="docs/images/guided-editor.png" alt="Guided editor showing typed fields for a Python application, with callable, group, home, module and path" width="560" align="right">

**Guided** renders the members the bundled specification describes as typed inputs: text,
numbers, true/false, and a menu where the value must be one of a set. **Edit as JSON** remains,
and is how you reach everything else. The two modes link to each other from every configuration
page.

The guided form **never replaces a document, it merges into it**. Objects, arrays, and members the
specification has never heard of are carried across untouched and named in the interface. A schema
that gains fields every release will eventually outrun any form built purely from types; the ones
that replace the document lose what they don't recognise, sooner or later.

A blank field removes an optional member; a required one is never removed, so the form cannot
produce a document it already knows is invalid. A value the form only knows by its first word -
an application's `"type": "python 3.14"` against the specification's `python` - is kept exactly as
stored, never widened to "whichever Python is newest".

<br clear="right">

## Configuration guidance

FreeUnit publishes an OpenAPI specification, and a copy is bundled here. Browsing shows what each
member means, which are required, and their defaults and permitted values, resolved for the right
application type since Python and PHP applications describe different shapes. Creating a listener
or application offers a starting point with the required members already present.

Editing also checks the document before it's sent: missing required members, values outside a
permitted set, members of the wrong type, and names the specification doesn't recognise, each
reported at a JSON Pointer the way unitd reports its own errors. A typo like `modul` shows up
twice, as a missing `module` and an unrecognised `modul`, which is exactly the signal you want.

Some things are behaviour rather than shape, and are checked too: since FreeUnit 1.37.3 a
`rewrite` that does not start with `/` answers every request with 500, and one starting with a
client-chosen variable is flagged; variables in `pass` and `rewrite` get a note on how 1.37.3
treats them.

Findings **warn and ask**, never refuse: an *Apply anyway* button, and a *Check* button to look
before applying (notes show only there). It is guidance, not a gate. unitd doesn't serve its own
specification, so this copy is pinned to one release and will drift from your server - the
overview shows both versions and flags a mismatch; nothing here can block an apply, and
unrecognised members are reported rather than removed.

## Beyond the configuration

![References page listing what listeners and routes point at, and a certificate nothing refers to](docs/images/references.png)

**The overview watches the server itself.** If unitd is running its built-in empty configuration -
which is also what it does when it rejects the saved one at start-up, for example after a language
module was removed - or one far smaller than the newest snapshot, it says so, offers that snapshot
back, and every editor asks before writing over it: the next change would replace the saved file,
the only copy left. Applications whose language module is not loaded are named.

**References** shows what listeners and routes point at and whether it resolves: the class of
mistake a schema can't catch, since it lives in the document rather than its shape. Application
targets, upstreams and percent-encoded names are resolved the way unitd resolves them;
destinations built from request-time variables are reported as decided-per-request.

**Snapshots**, taken automatically before every change, record how that change ended and can be
compared against the running configuration or against each other, so a change is readable, not
merely reversible. Application environment values - where credentials live - are hidden when
browsing and in comparisons.

**Applications** can be restarted from the overview. Not a configuration change: nothing is
stored, no snapshot is taken. The overview shows each application's last restart - when, by whom
or which deploy hook, and how it ended.

**Certificate bundles** upload by file or paste. Replacing an existing one (FreeUnit 1.37.0 and
newer) needs an explicit confirmation that shows its fingerprint and the listeners using it, since
FreeUnit never hands a stored key back. Key material is never written to a snapshot and never
echoed back into a form.

## Enabling configuration editing

Writes need every gate that makes them defensible, and the interface refuses to start otherwise:

- `FREEUNIT_UI_REQUIRE_AUTH=true` with `FREEUNIT_UI_AUTH_HEADER`: an authenticating proxy;
- `FREEUNIT_UI_PROXY_SECRET` (or `_FILE`): the secret that proxy adds, so nothing else that can
  reach the socket can claim to be an operator;
- `FREEUNIT_UI_SECRET_KEY` (or `_FILE`): a stable signing key. A generated one would appear to work
  and then silently break CSRF protection across workers and restarts;
- a UNIX control socket, unless `FREEUNIT_UI_ALLOW_TCP_CONTROL=true` says otherwise.

```console
$ python -c 'import secrets; print(secrets.token_urlsafe(48))'   # once per secret
```

With writes on, every change goes through the same sequence: the CSRF token is checked; the
subtree is re-read and compared against what the form was built from, since the control API offers
no `ETag` and two operators could otherwise silently overwrite each other; the whole configuration
is snapshotted, because the API has no undo; then the change is applied. If unitd refuses, the form
comes back with your edit and unitd's own JSON Pointer and typo suggestion; if it applied the change
but could not store it, you are told it will not survive a restart. Every attempt is logged as one
JSON line - who, what, how it ended, and the document's SHA-256, never its content.

## Deploy hooks

Deploy pipelines often finish with a restart of their application. Once the control socket
belongs to root, a CI runner account or a person without sudo can no longer send that request to
unitd. Deploy hooks give them exactly that and nothing more:

```console
$ curl -fsS --unix-socket /run/freeunit-ui-hooks/hooks.sock -X POST \
      -H "Authorization: Bearer $(cat ~/.config/shop-deploy.token)" \
      http://localhost/hooks/shop-deploy/restart/shop
{"application":"shop","health":{"elapsed":0.412,"http_status":200,"status":"ok"},"hook":"shop-deploy","restarted_at":"2026-12-11T10:00:00Z"}
```

- **Restart only** - or, with `deploy = true`, a deploy *request* (below). A hook names the
  applications it may restart; it can never touch the configuration. The control API client hooks
  are given has no method that could.
- **A token per hook**, stored only as its SHA-256 in a root-owned TOML file
  (`FREEUNIT_UI_HOOKS_FILE`), compared in constant time. An unknown hook and a wrong token get the
  same `401`; an application outside the hook gets `403`, one unitd does not have `404`.
- **Rate limited** per application (`min_interval`, 30 s by default, `429` with `Retry-After`),
  counting restarts from the overview too, across every worker and both services.
- **An optional health check** after the restart: the hook's `health_url` is asked until it
  answers 2xx or `health_timeout` runs out, over TCP or, with `health_socket`, over the UNIX socket
  the application listens on. If it never does, the answer is `503` - `curl -f` fails the deploy -
  with a body that still says the restart happened.
- **Audited** like every change: one JSON line per call, refused ones included, with the hook, the
  application, the outcome and the health check; never the token.
- **Its own switch**, `FREEUNIT_UI_ENABLE_HOOKS`, independent of writes: the interface can stay
  read-only and still serve hooks. `freeunit_ui.hooks_wsgi:application` serves hooks and nothing
  else, for a second service on a socket only a deploy group can reach; the main interface can
  serve `/hooks/` too, for a CI elsewhere reaching it through nginx.

```toml
# /etc/freeunit-ui/hooks.toml - root:freeunit-ui 0640
[hooks.shop-deploy]
applications = ["shop"]
token_sha256 = "<from freeunit-ui hook-token>"
min_interval = 30
health_url = "http://127.0.0.1:8004/healthz"
health_host = "shop.example.org"
health_timeout = 20

[hooks.blog-deploy]                  # an application on a UNIX socket listener
applications = ["blog"]
token_sha256 = "<from freeunit-ui hook-token>"
health_url = "http://localhost/healthz"    # path and query; the host must be localhost
health_host = "blog.example.org"
health_socket = "/run/freeunit/apps/blog.sock"
```

`freeunit-ui hook-token --hook shop-deploy` prints a fresh token, once, and the `token_sha256`
line to paste; it writes the token nowhere. [docs/deployment.md](docs/deployment.md#deploy-hooks)
has the service, the socket's permissions, the nginx location for a remote CI, and token rotation.

### Deploy requests

A hook with `deploy = true` may also ask for one of its applications to be **deployed at a git
ref** - without any power to run code here. This interface does not deploy: it writes a small
request file into a spool directory (`FREEUNIT_UI_DEPLOY_SPOOL`, by default
`/var/spool/unit-deploy`), and a separate service running as root - not part of this project -
checks the request against its own rules, resolves the ref in the host's own repository, deploys,
and writes a status file back, which the CI polls:

```console
$ ... -X POST --data '{"ref": "refs/tags/v1.2.3"}' http://localhost/hooks/shop-ci/deploy/shop
{"id":"3f6c0e8a9b1d4c2e8f7a6b5c4d3e2f10","status":"/hooks/shop-ci/deploy/shop/3f6c0e8a9b1d4c2e8f7a6b5c4d3e2f10"}
$ ... http://localhost/hooks/shop-ci/deploy/shop/3f6c0e8a9b1d4c2e8f7a6b5c4d3e2f10
{"id":"3f6c0e8a9b1d4c2e8f7a6b5c4d3e2f10","app":"shop","ref":"refs/tags/v1.2.3","state":"queued"}
```

- **A request, not a deploy.** `202` once the request is in the spool. The token cannot choose
  code, run a command or reach unitd; which refs of which application may be deployed, and what
  deploying means, is the queue's decision.
- **Validated** before it is written: a full `refs/heads/...` or `refs/tags/...` ref of at most
  200 plain characters (`400` otherwise); `403` for a hook without `deploy`, `404` for an
  application the hook does not name, `429` within `min_interval` of that application's last
  request, `503` when the spool is missing.
- **Its status** is `queued` until the queue writes one, then the queue's own report: `running`,
  `succeeded`, `failed` or `rejected`, with the commit and the end of the log. The overview shows
  the last request of each application.
- **Audited**, every request and every poll.

The spool's permissions, a CI job that deploys and waits for the result, and the contract a queue
implements are in [docs/deployment.md](docs/deployment.md#deploy-requests).

## Configuration

Every setting is an environment variable prefixed `FREEUNIT_UI_`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `FREEUNIT_UI_CONTROL` | `/run/freeunit.sock` | Control socket path, or an `http://` URL for a TCP control socket |
| `FREEUNIT_UI_ALLOW_TCP_CONTROL` | `false` | Permit writes and hooks over a TCP control endpoint, where unitd checks nobody |
| `FREEUNIT_UI_HOST` | `127.0.0.1` | Development server bind address |
| `FREEUNIT_UI_PORT` | `8099` | Development server port |
| `FREEUNIT_UI_TIMEOUT` | `10.0` | Control API request timeout, seconds |
| `FREEUNIT_UI_CERT_EXPIRY_WARNING_DAYS` | `30` | Highlight certificates expiring within this window |
| `FREEUNIT_UI_MAX_RENDER_CHARS` | `512000` | Truncate a rendered configuration document beyond this size |
| `FREEUNIT_UI_MAX_UPLOAD_BYTES` | `1048576` | Largest request body accepted, certificate uploads included |
| `FREEUNIT_UI_AUTH_HEADER` | — | Header the proxy sets with the operator's identity, e.g. `X-Forwarded-User` |
| `FREEUNIT_UI_REQUIRE_AUTH` | `false` | Refuse requests arriving without that identity |
| `FREEUNIT_UI_ALLOWED_USERS` | — | Comma-separated identities allowed in; empty allows anyone the proxy authenticated |
| `FREEUNIT_UI_PROXY_SECRET` | — | Secret the proxy sends; checked before the identity is read. Required for writes |
| `FREEUNIT_UI_PROXY_SECRET_FILE` | — | Read the proxy secret from this file instead |
| `FREEUNIT_UI_PROXY_SECRET_HEADER` | `X-FreeUnit-UI-Proxy-Secret` | Header carrying it |
| `FREEUNIT_UI_ENABLE_WRITES` | `false` | Allow configuration changes; read "Read this before you install it" first |
| `FREEUNIT_UI_SECRET_KEY` | — | Session signing key, required when writes are enabled |
| `FREEUNIT_UI_SECRET_KEY_FILE` | — | Read the signing key from this file instead |
| `FREEUNIT_UI_SESSION_COOKIE_SECURE` | `true` | Mark the session cookie Secure; turn off only for plain-HTTP loopback testing |
| `FREEUNIT_UI_SNAPSHOT_DIR` | `/var/lib/freeunit-ui/snapshots` | Where configuration is saved before each change |
| `FREEUNIT_UI_SNAPSHOT_KEEP` | `50` | Snapshots retained before pruning |
| `FREEUNIT_UI_STATE_DIR` | parent of the snapshot directory | Where the last restart of each application is kept; every service of one installation must agree |
| `FREEUNIT_UI_ENABLE_HOOKS` | `false` | Serve deploy hooks, independent of writes |
| `FREEUNIT_UI_HOOKS_FILE` | — | The hooks file, TOML; required with hooks, read once at start |
| `FREEUNIT_UI_DEPLOY_SPOOL` | `/var/spool/unit-deploy` | Where deploy requests are written for the deploy queue, and its status files read |
| `FREEUNIT_UI_SHRINK_ALARM_RATIO` | `0.25` | Warn when the running configuration is smaller than this fraction of the newest snapshot |

Distributions differ on the socket path: a Gentoo overlay package for FreeUnit might use
`/run/freeunit.sock`, while upstream packages commonly use `/var/run/control.unit.sock`.

## Deploying

The recommended shape runs the interface under its own service, on a UNIX socket, with nginx in
front doing the authentication:

```mermaid
flowchart LR
    A["browser"] -- mTLS --> B["nginx"]
    B -- "unix socket + proxy secret" --> C["freeunit-ui (gunicorn)"]
    C -- "unix control socket" --> D["unitd"]
```

Working configuration is in [`deploy/`](deploy/) - nginx, an OpenRC service, and the alternative of
letting FreeUnit host it - and [docs/deployment.md](docs/deployment.md) walks through it, including
why the control API must be a UNIX socket, why the application socket alone is not a sufficient
barrier, and why an interface hosted by the server it configures is gone exactly when unitd has
dropped its configuration.

## Scope

In scope: reading and presenting what the control API exposes, making expiry, misconfiguration,
and runtime health legible, and editing configuration safely for operators who opt in.

Out of scope: being a PaaS, deploying applications, managing the host, or wrapping `unitctl`.
Deploy hooks restart an application at the end of someone else's deploy, or leave a request for a
separate deploy service; they never deploy anything themselves.

## Documentation

| | |
| --- | --- |
| [Architecture](docs/architecture.md) | How the pieces fit together, and why |
| [Deployment](docs/deployment.md) | Running it safely |
| [Security model](SECURITY.md) | Trust boundaries and how to report a vulnerability |
| [Contributing](CONTRIBUTING.md) | Development setup and expectations |

## License

Apache License 2.0, see [LICENSE](LICENSE): the same license FreeUnit itself uses.
