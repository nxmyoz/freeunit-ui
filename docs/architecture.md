# Architecture

## Layers

```
freeunit_ui/
  settings.py      environment-driven configuration, and the gates writes require
  extensions.py    the app/web seam: client factory and settings accessors
  security.py      response hardening
  app.py           application factory
  wsgi.py          the freeunit_ui.wsgi:application entry point
  hooks_wsgi.py    freeunit_ui.hooks_wsgi:application, deploy hooks and nothing else
  audit.py         one JSON line per write attempt and hook call, on the freeunit_ui.audit logger
  hooks.py         the hooks file: which token may restart, or ask to deploy, which applications
  restarts.py      the shared state file, and the last restart of each application in it
  deploys.py       deploy requests: ref checks, the spool shared with the deploy queue, their state
  probe.py         the health check after a hook restarted an application
  health.py        a configuration unitd fell back to, and missing language modules
  redact.py        hiding application environment values on read pages
  unit/            control API client - knows nothing about Flask
    transport.py   builds an httpx client for a socket path or URL
    client.py      read-only and write request methods, and error mapping
    models.py      typed views of /status and /certificates
    errors.py      exception hierarchy
  schema/          FreeUnit's OpenAPI specification, vendored, and guidance built on it
    __init__.py    branch resolution and per-member description, defaults, enums
    validation.py  advisory checks against the bundled specification
    scaffolds.py   starting documents for new applications and listeners
  snapshots.py     configuration snapshots, the undo the control API lacks
  diff.py          structural comparison of two configuration documents
  references.py    what the configuration points at, and whether it is there
  pointers.py      RFC 6901 JSON Pointer construction and parsing
  web/             HTTP layer - knows nothing about sockets
    views.py       read endpoints
    writes.py      mutating endpoints, registered only when writes are enabled
    hooks.py       /hooks/<hook>/restart/<app> and /hooks/<hook>/deploy/<app>[/<id>],
                   registered only when hooks are enabled
    forms.py       the guided editor, merging typed input back into the document
    auth.py        proxy secret, identity and allow-list from the reverse proxy
    csrf.py        token issue and validation for the write forms
    notices.py     one-shot banners carried in the session, never the URL
    paths.py       config paths in URLs: escaping and validation
    templates/, static/
```

The dependency direction is one way: `web` depends on `unit`, never the reverse. `extensions.py`
exists so the web layer can reach the client factory without importing the application factory,
which would be a cycle.

## Why the client is injected

`UnitClient` takes an already built `httpx.Client`. That single decision is what makes the whole
suite runnable without a FreeUnit instance: tests pass an `httpx.MockTransport` and drive real
client code against canned payloads. `create_app` accepts a `client_factory` for the same reason.

One test deliberately does not do this. `tests/test_integration_socket.py` runs a fake unitd on a
real UNIX socket, because a mock transport cannot prove the socket transport works.

## What is modelled and what is not

`/status` and `/certificates` have small, stable shapes, so they are pydantic models. Unknown
fields are ignored rather than rejected, so a newer FreeUnit release that adds a member does not
break an older interface; `Status.telemetry` being optional is exactly this case, as 1.36.1 added
it. `Status.modules` is normalised on the way in, because unitd reports one module of a language as
an object and several as an array.

`/config` is **not** modelled. It is large, user defined, and changes every release. It is carried
as opaque JSON and rendered generically. The configuration tree is browsed by addressing members
individually (the control API exposes every subpath), rather than fetching the whole document and
walking it client side.

## Error handling

Control API failures become exceptions, and Flask error handlers turn those into pages. Since
FreeUnit 1.36.1 a rejected configuration carries an RFC 6901 JSON Pointer in `location.path` and
sometimes a `suggestion` for a near-miss member name; `UnitAPIError` keeps both, and the error
page shows them. Older servers simply omit them and the page degrades to the message alone.

Two answers are not what they look like, and are kept apart:

- **"Failed to store the configuration."** (a 500, since FreeUnit 1.37.0) means the change is
  *running* but not on disk; a restart of unitd reverts it. `UnitAPIError.not_persisted` marks
  it, and the interface reports "applied, not saved" rather than "rejected".
- **No answer after the request left** (`UnitOutcomeUnknownError`, a subclass of the connection
  error) means unitd may or may not have applied it. It is not called "unreachable", so nobody
  retries a change that already happened.

A change unitd refuses comes back in the form it was made in, with unitd's message, rather than
on a generic error page that loses the edit.

## The state of the server

`health.py` answers a question no single request does: is unitd running the configuration the
operator thinks it is? When the saved configuration is invalid at start-up - a missing language
module is enough - unitd runs its built-in empty default, and the file on disk survives only until
the next successful change replaces it. So a running configuration equal to that default, or far
smaller than the newest snapshot, is an alarm on the overview and on every editor, and applying
over it needs a second confirmation. Applications whose `type` no loaded module provides are named,
using unitd's own matching rules (`python 3.14` and `python3.14` alike, a version prefix matched
at a part boundary).

## Audit trail

Every write attempt and every hook call - applied, rejected, conflicting, refused, or of unknown
outcome - is one JSON line on
the `freeunit_ui.audit` logger: who (as the proxy asserted), from where, what, the snapshot taken
before it, and the SHA-256 of the document, never the document itself. Snapshots record the same
outcome in their `.meta.json`, but snapshots are pruned; the log is wherever the host sends standard
error, which this interface cannot rewrite.

## Why writes are a separate client class

`UnitClient` has no write method. `UnitWriteClient` subclasses it and adds `put_json`, and only the
write views ever construct one. A read view can hold a client all day and never find anything on
it capable of writing. Nobody has to remember not to call a method that was never there.

`create_app` takes the read and write factories separately for the same reason: it is not possible
to accidentally hand the read path something that can write.

Deploy hooks get a third class between the two. `UnitRestartClient` can read and restart an
application, and `UnitWriteClient` extends it with the methods that store. The generic "send this
request" helper they share is a module function rather than a method, so no class carries a way
to issue an arbitrary request: a hook's client restarts, by construction.

## Deploy hooks

`hooks.py` parses the hooks file once, at start, and refuses anything it does not fully
understand. `web/hooks.py` is the route, in a blueprint registered only with hooks enabled - on
the interface, and as the whole of `create_hooks_app`, which has no static folder, no templates
and no other route. The proxy-secret and identity gate in `web/auth.py` steps aside for that
blueprint's routes (and for unmatched paths under `/hooks/`, so a wrong method gets its 405);
CSRF is per view, and the hook view takes no session at all.

The rate limit needs state every process agrees on: gunicorn workers, and the interface and the
hooks service, which may both restart the same application. `restarts.py` keeps it in one JSON
file, read and written under an `flock`, replaced atomically, so the check and the restart it
guards happen under one lock. The health check runs after the lock is released and fills in its
result afterwards, unless a newer restart replaced the entry in the meantime.

## Deploy requests

A deploy runs code, and this process must not, so deploy requests leave it as data. `deploys.py`
checks the ref, writes the request into the spool's `requests/` directory under a temporary name
and renames it into place, and reads the queue's answer from `status/`; the root deploy queue,
another program, does the rest. The deploy routes hold no control API client. The last request per
application (the rate limit, the overview) and the ids each hook was given (so a poll can answer
`queued` before the queue has written anything) are further sections of the same state file:
`StateFile` in `restarts.py` owns the file, its `flock` and its atomic replacement, and
`RestartLog` and `DeployLog` each write back only the section they changed.

## The bundled specification

`schema/` holds FreeUnit's OpenAPI specification, vendored as JSON so nothing needs a YAML
dependency at runtime, plus the release it came from. It answers two questions: what does this
member mean, and what does a valid starting point look like. It deliberately does not answer a
third, whether a document is valid.

That restraint is forced by drift: unitd does not serve its own specification, so this copy is
pinned to one release while the server it talks to is not. A bundled schema that confidently
refused something a newer server accepts would be worse than no schema at all. So unknown members
are reported, never removed, and nothing here can block an apply: the server's rejection, with its
JSON Pointer, remains the real answer.

`schema/validation.py` adds checks on top of that, and inherits the same restraint: a finding is
a suggestion. The apply path asks for confirmation when something looks wrong and proceeds when
the operator says so, because refusing outright would eventually refuse a correct document that a
newer server would have accepted.

One subtlety worth keeping: when a document's `type` is not one the specification knows, no branch
can be resolved and only the members common to every application are described. Member names are
then unjudgeable, so unknown-member findings are suppressed for that node; otherwise every real
member of a newer application type would be reported as unrecognised.

Scaffolds are written by hand rather than generated, because a document assembled from types alone
is valid and useless. They are checked against the schema by the test suite instead: every scaffold
must carry every member its schema marks required, so a FreeUnit release that adds one fails the
tests rather than silently producing documents the server rejects.

## Why a generated form is safe here

The usual objection to generating a form from a schema is that it becomes the only expression of
the document and silently discards whatever the schema does not cover. For a configuration format
that gains members every release, that is a guarantee of data loss.

`web/forms.py` avoids it by never replacing a document. It renders the scalar members the
specification describes, and on submit merges those values into the document as it was found:
objects, arrays and unrecognised members are copied across untouched and listed in the interface
so the operator can see the form is partial. The raw JSON editor is how those are reached, and it
is not going away.

Two consequences fall out of that. A blank field removes an optional member but never a required
one, so the form cannot construct a document it knows to be invalid. An untouched round trip is a
no-op, which the tests assert directly since it's the property the whole design rests on - and
they build the submission from the rendered HTML, the way a browser does, because 0.4's test
submitted the stored value and so missed that the form itself rewrote `"python 3.14"` to `"python"`.

Enum members are where that went wrong: the specification lists bare names (`python`), while
applications store a versioned value, and unitd reads an unversioned type as "the newest version
installed". The form now offers the stored value as it is, offers a value the specification does
not list at all rather than silently selecting "not set", and the merge keeps a versioned value
when the bare name comes back.

## Paths in URLs

A member name may contain `/` - every `unix:` listener does. The interface's URL for a member is
its JSON Pointer without the leading slash (`~1` for `/`, `~0` for `~`), so such names can be
browsed and edited, and a pointer from a finding or a reference is a link as it stands. Towards
unitd each segment is percent-encoded on its own, which FreeUnit decodes within the segment.

## Secrets on read pages

Values under `applications/*/environment` are shown as `<hidden>` when browsing and in diffs: that
is where credentials end up, this interface's own signing key included if configured that way. The
JSON editor still shows them, because writing back a redacted value would destroy the real one, and
snapshots keep them, because a snapshot that cannot be restored is not one.

## URL namespaces

Configuration members are named by the operator, so an action word must never be a path segment
inside a configuration path (an application named `edit` would otherwise be unreachable). Editing
lives under `/edit/`, with the same URL serving the form (GET) and receiving the change (POST), and
snapshots sit at `/snapshots` rather than under `/edit`.

## Why there is no JavaScript

The Content-Security-Policy is `default-src 'none'` with no `script-src` at all, which is only
possible because nothing on any page needs script. This is a deliberate constraint, not an
oversight — CONTRIBUTING.md has the reasoning.
