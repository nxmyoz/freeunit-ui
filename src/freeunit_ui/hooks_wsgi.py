"""WSGI entry point serving deploy hooks (restarts, deploy requests) and nothing else.

For a second WSGI process on its own UNIX socket, which deploy accounts may
reach without reaching the interface itself:

    gunicorn --bind unix:/run/freeunit-ui-hooks/hooks.sock freeunit_ui.hooks_wsgi:application

Settings come from the environment, as for ``freeunit_ui.wsgi``; this needs
``FREEUNIT_UI_ENABLE_HOOKS=true`` and ``FREEUNIT_UI_HOOKS_FILE`` and refuses to
load without them. See docs/deployment.md.
"""

from __future__ import annotations

from .app import create_hooks_app

application = create_hooks_app()
