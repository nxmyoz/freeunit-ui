# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.0] - 2026-12-11

### Security

- Hook answers no longer carry exception text (CodeQL `py/stack-trace-exposure`,
  code-scanning alert 4 on 0.6.1): a failed restart answers with a fixed
  sentence per outcome (`unreachable`, `outcome unknown`, `rejected`), a
  malformed deploy request and an unreadable deploy status likewise. The
  details -- socket paths, OS errors, unitd's own messages -- stay in the audit
  line. The operator interface still shows unitd's reason for a rejection.

### Added

- Deploy requests: a hook with `deploy = true` (new key, default `false`) may ask for one of its
  applications to be deployed at a git ref. This interface does not deploy; it writes the request
  into a spool directory for a separate root service (the deploy queue, not part of this project),
  which checks it again, resolves the ref in the host's own repository, deploys, and writes a
  status file back.
  - `POST /hooks/<hook>/deploy/<application>` with `{"ref": "refs/tags/v1.2.3"}` answers `202` with
    the request's `id` and its `status` path. The ref must be a full `refs/heads/` or `refs/tags/`
    ref of at most 200 characters of letters, digits and `. _ / + -`, without `..`, `//`, a part
    starting with `.` or ending in `.lock`, or a trailing `/` or `.`; the body may carry nothing
    else (`400`, `413` over 1024 bytes). Same token and `401` as restarts; `403` for a hook without
    `deploy`, `404` for an application the hook does not name (unitd is not asked), `429` within
    `min_interval` of the application's last deploy request - counted separately from restarts -
    and `503` when the spool is missing or not writable.
  - `GET /hooks/<hook>/deploy/<application>/<id>` answers with the queue's status file as it is
    (`running`, `succeeded`, `failed`, `rejected`, with commit, times, exit code and log tail)
    once there is one, `{"state": "queued"}` for a request this hook made before that, and `404`
    for anything else, including a status file naming another application.
  - `FREEUNIT_UI_DEPLOY_SPOOL` (default `/var/spool/unit-deploy`): requests go to `requests/`
    (root:freeunit-ui `0730`) as `<id>.json.tmp`, created exclusively with mode `0640`, flushed and
    renamed to `<id>.json`; the content is compact JSON with exactly `version`, `id`, `app`, `ref`,
    `hook`, `requested_at` and `peer_uid`, at most 4096 bytes. Status files are read from
    `status/` (root:freeunit-ui `0750`).
  - Both the interface and `freeunit_ui.hooks_wsgi` serve the new routes.
  - Every request and every status poll is an audit line (`"action": "deploy"` or
    `"deploy-status"`) with the ref and request id; never the token.
  - The overview and each application's page show its last deploy request: when, by which hook,
    which ref, and what the queue says about it.
- docs/deployment.md: the spool's directories, a CI job that requests a deploy and waits for its
  outcome, and the contract a deploy queue implements.

### Changed

- The state file (`restarts.json`) now also holds the last deploy request per application and the
  last 200 request ids per hook, in sections of their own; restart entries are unchanged.
- A wrong method under `/hooks/` names the right one (`Use GET.` on a status path), with a
  matching `Allow` header.
- The nginx example for a remote CI passes request bodies on to `/hooks/`, which deploy requests
  need; `client_max_body_size 1k` still bounds them.
- Application names in a hook with `deploy = true` are limited to 255 characters, so a request
  always fits the spool's limit.

## [0.6.1] - 2026-12-11

### Added

- `health_socket` in a hook: the health check connects to this UNIX socket instead of TCP, for an
  application FreeUnit serves on a `unix:` listener (`health_socket =
  "/run/freeunit/apps/shop.sock"`). `health_url` still gives the path and query and must then be
  `http://localhost/<path>` - no other host, no port, no `https` - and `health_host`, if set, is
  the `Host` header. The path must be absolute; the socket need not exist at start, and a missing
  one fails the check, not the start. Without `health_socket`, nothing changes.

### Fixed

- A `health_url` whose port is no number, such as `http://127.0.0.1:abc/`, was accepted at start;
  the hook then restarted the application and answered `500` instead of reporting its health
  check. Such a URL, and a port above 65535, now stop the start like any other malformed key.

## [0.6.0] - 2026-12-11

### Added

- Deploy hooks, behind their own switch `FREEUNIT_UI_ENABLE_HOOKS` (off by default, independent
  of writes): `POST /hooks/<hook>/restart/<application>` with `Authorization: Bearer <token>`
  restarts an application the hook names, and nothing else. For deploy pipelines that cannot use
  the root-owned control socket.
  - Hooks are defined in a TOML file, `FREEUNIT_UI_HOOKS_FILE`: applications, the token's SHA-256,
    `min_interval`, and an optional `health_url`, `health_host` and `health_timeout`. Read once at
    start; anything unknown or malformed, or a file group or others may write, stops the start.
  - `401` for a missing or wrong token and for an unknown hook alike, `403` outside the hook's
    applications, `404` for an application unitd lacks, `429` with `Retry-After` within
    `min_interval` of the application's last restart by anyone, `502` when unitd refuses, is
    unreachable or does not answer, `405` for anything but `POST`.
  - The optional health check is repeated until 2xx or `health_timeout`; a failure answers `503`
    with a body that says the restart happened, so `curl -f` fails the deploy.
  - `freeunit_ui.hooks_wsgi:application` serves hooks and `/healthz` and nothing else, for a
    second service on a socket only a deploy group can reach; `deploy/openrc/freeunit-ui-hooks`
    runs it. With hooks enabled the interface serves `/hooks/` too, for a remote CI through nginx.
  - Every call, refused ones included, is an audit line with the hook, application, outcome,
    health check, and on a UNIX socket the caller's UID; never the token.
- `freeunit-ui hook-token [--hook NAME]` prints a fresh token once and the `token_sha256` line for
  the hooks file, and writes the token nowhere.
- The last restart of each application - when, by which hook or operator, how it ended - on the
  overview and on the application's configuration page. Kept in `restarts.json` in the new
  `FREEUNIT_UI_STATE_DIR` (by default the snapshot directory's parent), shared by every worker and
  service under an `flock`; restarts from the overview are recorded there too.
- `UnitRestartClient`: reads and restarts, and has no method that stores anything. Hooks get this;
  `UnitWriteClient` now extends it.

### Changed

- `FREEUNIT_UI_ALLOW_TCP_CONTROL` covers hooks as well as writes; hooks refuse a TCP control
  endpoint without it.
- The proxy-secret and identity gate steps aside for the hook routes, which authenticate with
  their token, and for nothing else.
- A restart from the overview that times out or cannot reach unitd is now audited as such
  (`outcome unknown`, `unreachable`); before, only a refusal was.

### Fixed

- The interface's OpenRC service bound its socket with `--umask 0007`. gunicorn
  chowns the socket to its own user and group, so it came out
  `srwxrwx--- freeunit-ui:freeunit-ui` and nginx could not connect. The socket
  is now 0666 inside the `freeunit-ui:nginx` 0750 directory, which decides who
  may connect, as for the hooks socket.
- `FREEUNIT_UI_GUNICORN` selects the gunicorn binary for both services
  (default `${FREEUNIT_UI_VENV}/bin/gunicorn`), so a system-wide install can use
  `/usr/bin/gunicorn`.

### Tests

- Assertions that a host name occurs somewhere in a page (flagged by CodeQL as incomplete URL
  substring sanitisation) now read the certificate table's cells and the replacement warning's
  definition list, and compare exactly; `tests/markup.py` has the helpers.

## [0.5.0] - 2026-12-11

Follows an audit of 0.4.0 against FreeUnit 1.37.3; see SECURITY.md.

### Security

- Writes now refuse to start unless every gate is in place: `FREEUNIT_UI_REQUIRE_AUTH` with an
  identity header, a proxy secret, a signing key, and a UNIX control socket. TCP control needs an
  explicit `FREEUNIT_UI_ALLOW_TCP_CONTROL=true`, because unitd checks no credentials there.
- `FREEUNIT_UI_PROXY_SECRET` (or `_FILE`): a shared secret the proxy adds, checked in constant
  time before the identity header is read, so other processes in the socket directory's group
  cannot assert an identity. `FREEUNIT_UI_ALLOWED_USERS` narrows who gets in.
- The `freeunit-ui` command refuses writes off loopback and warns that it is a development server.
- The undo, restarted and stored banners come from the signed session instead of the query string;
  a crafted `?undo=` link can no longer offer one-click replacement with an arbitrary snapshot.
- Replacing an existing certificate bundle needs an explicit confirmation showing its fingerprint
  and the listeners using it.
- Application environment values are hidden when browsing and in diffs.
- Control API requests ignore proxy environment variables (`trust_env=False`).
- The session cookie is `__Host-` prefixed when Secure; `Cross-Origin-Opener-Policy` and
  `Cross-Origin-Resource-Policy` are sent.
- Signing key and proxy secret can be read from files (`*_FILE`), so they need not sit in a
  configuration document this interface displays.

### Fixed

- The guided form no longer rewrites a versioned application type (`python 3.14` became `python`,
  which unitd reads as the newest version installed); a stored value the specification does not
  list is kept instead of silently becoming "not set".
- Member names containing `/` - every `unix:` listener - can be browsed and edited. URLs escape
  segments as JSON Pointer tokens.
- References resolve application targets (`applications/shop/front`), upstreams and
  percent-encoded names the way unitd does, build pointers with proper escaping, and no longer list
  an application reached through a target as unused.
- A change unitd refuses comes back in the form with your edit and unitd's message, instead of a
  generic error page; the snapshot records that it was rejected.
- unitd's "Failed to store the configuration." (FreeUnit 1.37.0+) is reported as applied but not
  saved - it is running and a restart reverts it - rather than as a rejection.
- A write that times out after it was sent is reported as "outcome unknown", not "unreachable".
- Duplicate member names in submitted JSON are refused instead of silently dropping one.
- Certificate validity with a single-digit day parses without the invalid `%e` format.
- A snapshot lock that cannot be opened is a snapshot error, not a bare 500; failing to prune old
  snapshots no longer fails the change.
- Certificate bundle names FreeUnit refuses (leading dot, over 255 bytes) are refused in the form.
- Native controls are square too: the file input's button, selects in WebKit, spinners in Gecko.

### Added

- Detection of a dropped configuration: the overview and every editor raise an alarm when unitd
  runs its empty default or a configuration far smaller than the newest snapshot, offer that
  snapshot back, and ask for a second confirmation before writing over it.
- `/status/modules`: the overview lists language modules and names applications whose `type` no
  loaded module provides, matched the way unitd matches.
- The overview shows the FreeUnit version from the `Server` header next to the bundled
  specification's, and flags a mismatch; it also flags a TCP control endpoint.
- An audit log: one JSON line per write attempt on the `freeunit_ui.audit` logger (standard error),
  with identity, action, outcome, snapshot and document SHA-256.
- Snapshots record how the change they preceded ended; the snapshots page shows it.
- Checks for FreeUnit 1.37.3 behaviour the specification does not state: a literal `rewrite` not
  starting with `/` (now a 500 at runtime), a `rewrite` starting with a client-chosen variable, and
  notes on variables in `pass` and `rewrite`. Notes appear on Check and do not stop an apply.
- `requirements.lock` and `requirements-dev.lock`, hashed; a `serve` extra with gunicorn.
- `deploy/openrc/`: running the interface under gunicorn as its own service, outside FreeUnit.
- `tools/vendor_spec.py --source` vendors from a local tarball or source tree.

### Changed

- The bundled specification is FreeUnit 1.37.3 (was 1.36.1).
- Requires Flask 3.1 or newer (`MAX_FORM_MEMORY_SIZE`); httpx is capped below 0.30.
- The deployment documentation recommends running outside FreeUnit, as a dedicated user allowed
  through `--control-group`, installed root-owned from the lock file, and covers the nginx
  allow-list by certificate fingerprint, `ssl_crl`, `client_max_body_size` and
  `underscores_in_headers`.
- `tools/demo.py` plays the authenticating proxy, since writes now require one.
- The interface now looks like the project it configures: FreeUnit's own warm off-white ground,
  deep green accent and IBM Plex type, square corners throughout (native controls included), and
  section labels set as small mono captions carried by a hairline. The fonts are named rather than fetched, so the
  `default-src 'none'` policy is unchanged and nothing is requested from a third party.
- Configuration documents and the JSON and PEM fields that edit them sit on a dark code surface,
  so the machine's own text is plainly not part of the interface around it.
- Form controls, buttons and the segmented mode switch have a boundary that clears the 3:1 of
  WCAG 1.4.11; previously they were drawn with the decorative hairline.
- A diff's *added* badge now uses the accent rather than a second, unrelated green.
- The dark palette is derived from the same tokens, so both schemes carry at least 4.5:1 on text
  and 3:1 on control boundaries.

## [0.4.0] - 2026-09-15

### Added

- Opt-in configuration editing behind `FREEUNIT_UI_ENABLE_WRITES`, off by default. When off the
  mutating routes are not registered at all.
- Configuration snapshots, taken automatically before every change and before every restore, with
  a page to review and restore them. Written `0600` in a `0700` directory.
- Conflict detection: a change is refused if the subtree moved since the form was built, since the
  control API offers no `ETag`.
- CSRF protection on every write form, in a `SameSite=Strict`, `HttpOnly` session cookie. Enabling
  writes requires an explicit `FREEUNIT_UI_SECRET_KEY` and refuses to start without one.
- `/healthz` liveness endpoint that deliberately does not touch the control socket.
- Truncation of oversized configuration documents, bounded by `FREEUNIT_UI_MAX_RENDER_CHARS`.
- `py.typed`, so the package's annotations are visible to consumers.
- pre-commit hooks: formatting, linting and typing per commit, tests on push, plus private-key
  detection.

- Identity from a reverse proxy via `FREEUNIT_UI_AUTH_HEADER`, shown in the interface and
  recorded against every snapshot, with `FREEUNIT_UI_REQUIRE_AUTH` to refuse requests that arrive
  without one.
- `freeunit_ui.wsgi:application` entry point, and `deploy/` with working FreeUnit and nginx
  configuration for running the interface under FreeUnit behind nginx.

- `tools/demo.py`, which runs the interface against a fake control API so it can be looked at
  and worked on without a FreeUnit instance.

- Configuration guidance from FreeUnit's OpenAPI specification, vendored into the package:
  member descriptions, required members, defaults and permitted values while browsing, resolved
  against the right branch for an application's `type`.
- Scaffolds for new applications and listeners, offered when editing a path that does not exist
  yet, which now creates it rather than failing to load.
- `tools/vendor_spec.py` to re-vendor the specification on a FreeUnit bump.

- Advisory checks before applying a configuration: missing required members, values outside an
  enum, wrong types (including inside nested objects), and unrecognised member names, each at a
  JSON Pointer. Findings warn and ask for confirmation rather than refusing, and a Check button
  reports without applying.

- A reason recorded with every change, shown on the snapshots page, so snapshots say why as well
  as what and who.
- Verification after applying: the subtree is read back and the result reported when what unitd
  stored differs from what was sent.
- A one-click undo on the page you land on after a change, restoring the snapshot taken
  immediately before it.

- A guided editing mode rendering described members as typed inputs, alongside the raw JSON
  editor, which remains. The form merges into the stored document rather than replacing it, so
  objects, arrays and members the specification does not describe survive untouched and are named
  in the interface.

- A references page showing what listeners and routes point at, whether it resolves, and what
  nothing refers to.
- Snapshot comparison, against the running configuration or another snapshot.
- Application restart from the overview, via the control API. Not a configuration change, so it
  takes no snapshot.
- Certificate bundle upload, by file or paste, replacing an existing bundle under the same name.
  Key material is never snapshotted and never echoed back into the form.

### Security

- Escape configuration member names in the unrecognised-members list, which were rendered as
  markup. See SECURITY.md for the audit this came from.
- Limit request bodies, configurable with `FREEUNIT_UI_MAX_UPLOAD_BYTES`.
- Refuse empty and relative names for certificate bundles and applications, which URL
  normalisation would otherwise collapse out of their path segment.

### Changed

- Writing is a separate `UnitWriteClient` subclass; `UnitClient` still has no write method, so the
  read path cannot write even when writes are enabled.
- CI additionally tests Python 3.14.
- Snapshots keep their metadata in a sibling `.meta.json`, so the snapshot file itself stays a
  plain configuration document usable with `curl` or `unitctl`.

## [0.1.0] - 2026-09-06

Initial release. Read-only throughout.

### Added

- Overview page with connection and request counters, per-application process counts, and
  OpenTelemetry span export health where FreeUnit 1.36.1 or newer reports it.
- Browsable configuration tree backed by the control API, addressing members individually
  rather than fetching the whole document for every view.
- Certificate listing with parsed expiry and a configurable warning window.
- Error pages that surface the RFC 6901 JSON Pointer and typo suggestion that FreeUnit 1.36.1
  added to configuration validation failures.
- Hardened responses: `default-src 'none'` with no script allowance, `no-store`, and the usual
  framing and sniffing protections.
