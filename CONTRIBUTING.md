# Contributing

Thanks for considering a contribution.

## Ground rules

This is privileged software — see [SECURITY.md](SECURITY.md). Two rules follow from that and are
not negotiable in review:

1. **No JavaScript.** The Content-Security-Policy forbids scripts entirely. Adding one inline
   handler silently weakens the whole policy.
2. **No rounded corners**, native controls included - `app.css` resets them; keep it that way.
3. **Write paths keep their rails.** Anything issuing a non-`GET` request must go through
   `UnitWriteClient`, be registered only when `enable_writes` is set, verify the CSRF token,
   check the baseline digest, snapshot before applying, record the outcome with `audit.record`,
   and carry any banner it shows through `web/notices.py`, never the query string. Do not add a
   mutating route that skips one of those, and do not put write methods on `UnitClient`.
   Deploy hooks are the one other way to change something, and their rails are as fixed:
   restart only, through `UnitRestartClient`, registered only when `enable_hooks` is set, token
   checked, rate limited, audited. Their one other operation, a deploy request, only writes a
   request file into the spool for the root deploy queue and reads its status; it must never run
   anything, touch unitd, or pass caller input anywhere but that file. Do not give a hook a third
   operation, nor `UnitRestartClient` a method that stores.

## Development setup

```console
$ python -m venv .venv && . .venv/bin/activate
$ pip install --require-hashes -r requirements-dev.lock
$ pip install --no-deps -e .
$ pre-commit install && pre-commit install --hook-type pre-push
$ pytest
```

The hooks run formatting, linting and type checking on every commit, and the
test suite on push.

## Dependencies

`pyproject.toml` states floors; `requirements.lock` (runtime, plus gunicorn for serving) and
`requirements-dev.lock` pin exact versions with hashes. Regenerate both after changing a
dependency, never picking up anything released in the last two weeks:

```console
$ uv pip compile pyproject.toml --extra serve --universal --python-version 3.11 \
      --generate-hashes --exclude-newer "$(date -d '14 days ago' +%F)" -o requirements.lock
$ uv pip compile pyproject.toml --extra serve --extra dev --universal --python-version 3.11 \
      --generate-hashes --exclude-newer "$(date -d '14 days ago' +%F)" -o requirements-dev.lock
```

Bump the ruff and mypy pins in `.pre-commit-config.yaml` to the versions the dev lock resolved.

## Before opening a pull request

```console
$ ruff format .
$ ruff check .
$ mypy
$ pytest
```

All four must pass. Coverage is enforced at 90%.

## Looking at it without a FreeUnit instance

See the README's "Quick start" for how to run `tools/demo.py`. Its fixture deliberately includes a
certificate expiring soon and one already expired, failing telemetry spans, and applications in
three languages, so the states worth designing for are all visible without having to construct
them by hand.

## Testing without a FreeUnit instance

The control API client takes an injected `httpx.Client`, so tests drive it with
`httpx.MockTransport`. See `tests/conftest.py` for the canned payloads. You do not need a running
unitd to work on this.

If you are adding support for a field that a newer FreeUnit release introduced, add it to the
canned payload and assert both that it is read and that its absence is tolerated — the models
ignore unknown fields on purpose so that a newer server does not break an older interface.

## Commit messages

One logical change per commit. Explain *why* in the body; the diff already shows what. If a
change is driven by upstream behaviour, cite the release that changed it.

## Code of conduct

This project follows the [Contributor Covenant](CODE_OF_CONDUCT.md).
