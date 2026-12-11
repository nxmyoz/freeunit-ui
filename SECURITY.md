# Security policy

## Trust model

FreeUnit UI talks to the FreeUnit control API, which is a **root-equivalent interface**. A
configuration document can define an application with an arbitrary `executable` and `user`, so
the ability to write configuration is the ability to execute code. Read access alone discloses
the complete server configuration.

This project therefore assumes:

1. **The interface is not internet facing.** It binds to loopback by default and ships no
   authentication of its own. Authentication is delegated to a reverse proxy, which proves it is
   the proxy with a shared secret; authorisation is the proxy's plus an optional allow-list.
2. **The control API is a UNIX socket.** unitd checks peer credentials only there (root, its own
   user, and since 1.37.0 `--control-user`/`--control-group`). On TCP every local process is
   already root-equivalent, which no interface can fix; writes refuse TCP unless explicitly
   allowed.
3. **The process is privileged.** It is one of the peers unitd accepts. Compromise of this process
   is compromise of unitd.
4. **Only trusted operators reach it.** There is no per-user permission model. With writes
   enabled, anyone who reaches this interface can reconfigure FreeUnit, which is equivalent to
   code execution on the host; every attempt is recorded in an audit log.

If you cannot satisfy points 1, 2 and 4, do not deploy this.

## Design decisions that follow from that

- Writes are off by default. With `FREEUNIT_UI_ENABLE_WRITES` unset, the mutating routes are
  never registered, so there is no endpoint to reach.
- The read path uses `UnitClient`, which has no write method at all. Writing needs
  `UnitWriteClient`, which only the write views construct, so a read view cannot be tricked into
  writing even when the application is configured to allow changes.
- Enabling writes requires `FREEUNIT_UI_REQUIRE_AUTH` with an identity header, a proxy secret, a
  stable signing key, and a UNIX control socket; the application refuses to start otherwise, and
  the built-in development server refuses writes off loopback. Write forms carry a CSRF token in a
  `SameSite=Strict`, `HttpOnly`, `__Host-` session cookie.
- With a proxy secret configured, a request without it (constant-time compared) is refused before
  its identity header is read: FreeUnit creates UNIX listener sockets `0666`, so the socket
  directory's group is the only other barrier, and that group often contains more than nginx.
- Banners after a change (undo, restarted, stored) come from the signed session, never from the
  URL, so a crafted link cannot offer to "undo" into an arbitrary old snapshot.
- Changes are refused if the subtree moved since the form was built, and the whole configuration
  is snapshotted before every change. Snapshots are `0600` in a `0700` directory, and record how
  the change ended.
- If unitd is running its empty default configuration (or one far smaller than the newest
  snapshot), every write asks for a second confirmation: the next store replaces the saved
  configuration on disk, possibly the only copy.
- Every write attempt is logged as a JSON line on `freeunit_ui.audit`: identity, remote address,
  action, target, outcome, snapshot, and the SHA-256 of the document - never the document.
- Application environment values are hidden on browse and diff pages. Snapshots and the JSON
  editor keep them, because restoring and editing need the real values.
- Control API traffic ignores `HTTP_PROXY` and friends, so configuration and private keys never
  take a detour through a proxy.
- No JavaScript is served, which lets the Content-Security-Policy be `default-src 'none'` with
  no `script-src` allowance at all.
- With writes disabled, there is no session cookie and no secret key: nothing needs signing when
  there is no CSRF token to protect.
- Configuration path segments from URLs are validated, not escaped: empty and relative segments
  are rejected before a control API path is built.
- Responses are sent with `Cache-Control: no-store`, since pages contain server configuration.
- Deploy hooks are off by default and restart only; see below.

## Deploy hooks

Hooks (`FREEUNIT_UI_ENABLE_HOOKS`, off by default) let a script restart named applications with
a bearer token. They are a second way in, with a deliberately small reach:

- **What a stolen token buys:** restarting the applications its hook lists, at most once per
  `min_interval` per application. Not reading or changing configuration, not restarting anything
  else, not the interface: the hook routes are handed a `UnitRestartClient`, which has no method
  that stores anything, and the hooks-only application has no other route at all. Restarting is
  an availability risk, not a confidentiality or integrity one - which is why the limit exists.
- **Tokens** are 256 random bits (`freeunit-ui hook-token`), one per hook, two hooks may not
  share one. Only their SHA-256 is stored, in a file that must not be writable by group or others;
  a token is compared by digest in constant time, and an unknown hook costs and answers exactly
  like a wrong token (`401`), so the answer is no oracle for hook names. The digest of an empty
  token is refused, so a missing header can never match.
- **Authentication is the token alone.** Hook routes are exempt from the proxy secret, the
  identity header and CSRF - they take no cookie and set none - and the exemption covers the hook
  blueprint's routes and unmatched paths under `/hooks/`, nothing else; a test asserts no other
  route lives there. An identity header on a hook request is ignored, never logged as who.
- **Reach.** Locally, the hooks service's socket sits in a directory only the deploy group can
  enter; remotely, nginx should pass on `/hooks/` alone, from the CI's addresses only. Enabling
  hooks requires a UNIX control socket unless `FREEUNIT_UI_ALLOW_TCP_CONTROL` is set, as writes
  do: on TCP every local process can already restart anything.
- **Rate limit.** Per application, across every worker and both services (an `flock`ed state
  file), counting restarts from the overview too. A state that cannot be locked refuses the
  restart rather than skipping the limit.
- **Audit.** Every call, refused ones included, is a line on `freeunit_ui.audit` with the hook,
  application, outcome, health check, remote address, and the peer's UID on a UNIX socket as the
  kernel reports it. Never the token or its digest. Caller-chosen names are length-bounded there.
- **Health check.** It requests a URL from the hooks file, which only root writes; it ignores
  proxy variables, follows no redirect, and never reads the response body.

## What has been reviewed

An audit of 0.4.0 on 2026-12-11 against FreeUnit 1.37.3 found that it was not fit to deploy on a
host whose control API is on TCP, and led to 0.5.0:

- **Writes without authentication.** Writes could be enabled with no identity requirement, and the
  development server would serve them on any address. Now refused at startup and in the CLI.
- **Identity header trusted too widely.** Any process able to reach the application socket could
  assert any identity. Now gated by a proxy secret and an optional allow-list.
- **The guided form changed an application's `type`.** `"python 3.14"` became `"python"`, which
  unitd reads as "newest installed". Fixed; the test now submits what the rendered form submits.
- **A dropped configuration went unnoticed.** After unitd fell back to its empty default, the first
  write would have replaced the saved configuration. Now an alarm and a second confirmation.
- **A crafted `?undo=` link** offered one-click replacement of the configuration with any old
  snapshot. Banners now come from the session.
- Also: certificate replacement without confirmation; a store failure reported as a rejection;
  application secrets shown on read pages; proxy variables honoured for control traffic; `unix:`
  listeners unbrowsable; no audit log; Flask floor too low; no lock file.

An earlier audit of 0.4 covered authentication coverage, CSRF, injection, secret handling, resource
limits and dependencies. Findings and their fixes:

- **HTML injection through configuration member names.** The panel listing members the bundled
  specification does not recognise joined them with markup and marked the result safe, so a
  member named `<img src=x onerror=...>` was rendered unescaped. Whoever writes the configuration
  chooses those names, so this turned config-write access into an attack on the operator's
  browser. The Content-Security-Policy would have blocked the script, but the markup still
  rendered. Fixed by escaping each name; asserted by a test.
- **No request body limit.** An upload was read into memory in full before it could be inspected.
  Bounded by `FREEUNIT_UI_MAX_UPLOAD_BYTES`, default 1 MiB.
- **Unaddressable names escaped their path segment.** `quote()` does not encode dots, so a
  certificate bundle named `..` collapsed under URL normalisation into a `PUT` at the API root
  carrying its private key. Empty and relative names are now refused by the client itself.

Checked and found sound: every mutating endpoint validates a CSRF token; `require_auth` covers
every route including static assets, with only `/healthz` exempt by design; configuration paths
reject empty and relative segments; snapshot names are matched against the listing rather than
used to build a path; reflected query parameters are escaped; security headers are present on
error responses too; and snapshots never contain certificate material.

Dependencies are pinned with hashes in `requirements.lock`; check it with `pip-audit -r
requirements.lock` before deploying, since "no known vulnerability" is only ever true on the day it
was checked.

## Supported versions

Pre-1.0, only the latest release receives fixes.

## Reporting a vulnerability

Use this repository's private vulnerability reporting (Security tab → *Report a vulnerability*)
rather than opening a public issue.

Include the version, the deployment shape (proxy, control socket type), and enough detail to
reproduce. Expect acknowledgement within 72 hours and an agreed disclosure timeline; the default
is coordinated disclosure once a fix is available.

Please do not test against systems you do not own.
