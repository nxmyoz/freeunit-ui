# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
