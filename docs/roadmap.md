# Roadmap

Ordered by increasing blast radius. Nothing here is committed to a date.

## Shipped

- 0.1: status, configuration browsing, certificate expiry. Read-only.
- 0.2: opt-in configuration editing, with snapshots, conflict detection and CSRF protection.
- 0.3: configuration guidance from the bundled specification, scaffolds for new objects, and
  advisory checks before applying.
- 0.4: a change reason, verification after applying, one-click undo, a guided editing mode that
  merges rather than replaces, snapshot diffs, references, restart and certificate upload.
- 0.5: hardening after an audit against FreeUnit 1.37.3 - proxy secret and allow-list, writes
  gated on every safeguard, dropped-configuration and missing-module detection, an audit log,
  session-carried banners, the 1.37.3 specification and its runtime semantics.
- 0.6: deploy hooks - restart-only, token-per-hook, rate-limited and audited, with an optional
  health check, on the interface or a hooks-only service; the last restart of each application on
  the overview.
- 0.7: deploy requests - a hook with `deploy = true` asks a separate root deploy queue, through a
  spool directory, to deploy one of its applications at a git ref, and polls its status.

## Next, on the write path

The rails that shipped cover snapshots, conflict detection, CSRF, the proxy secret, a
dropped-configuration alarm and an audit log. Still missing:

1. **Automatic rollback, with a health probe.** A change that unitd accepts but that breaks the
   service is not undone automatically. Rolling back blindly could undo a correct change during an
   unrelated outage, so this needs a probe the operator defines, not a timer.
2. **Fewer dependencies.** pydantic and httpx could give way to dataclasses and a small
   `http.client` subclass for the UNIX socket, leaving only Flask's dependency set for a
   root-equivalent service.
3. **An overlay ebuild** using the system's dev-python packages, so updates and security notices
   arrive through the package manager rather than a lock file.

## Next, for deploy hooks

- A restart from the overview that runs the health check of a hook naming that application.
- A reload of the hooks file without a restart (`SIGHUP`), for token rotation without a gap.
- Hook calls on the snapshots page, or a page of their own, rather than only in the audit log.

## Next: making the read-only view more useful

- Model the remaining 1.37 status fields (`access_log.lost`, detached and unaccounted processes)
- Surface access log configuration and per-listener TLS settings more legibly
- Browse arrays (route steps) like objects
- Search and filter across the configuration tree
- Structured editing for nested shapes - `processes`, `isolation`, route steps

Read-only remains the default and the documented safe deployment.

## Explicitly not planned

- Managing the host, packages, or anything outside FreeUnit
- Deploying application code
- A multi-tenant or multi-user permission model — use the proxy
- Wrapping `unitctl`; this talks to the API directly
