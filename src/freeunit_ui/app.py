"""Application factories: the interface, and the hooks-only application."""

from __future__ import annotations

from typing import TYPE_CHECKING

from flask import Flask, jsonify
from werkzeug.exceptions import HTTPException

from . import audit
from . import hooks as hook_definitions
from .deploys import DeployLog, Spool
from .extensions import (
    CLIENT_FACTORY_KEY,
    DEPLOY_LOG_KEY,
    HOOKS_KEY,
    PROBER_KEY,
    RESTART_CLIENT_FACTORY_KEY,
    RESTART_LOG_KEY,
    SETTINGS_KEY,
    SNAPSHOT_STORE_KEY,
    SPOOL_KEY,
    WRITE_CLIENT_FACTORY_KEY,
)
from .probe import make_prober
from .restarts import RestartLog
from .security import register_security_headers
from .settings import ConfigurationError, Settings
from .snapshots import SnapshotStore
from .unit import UnitClient, UnitRestartClient, UnitWriteClient
from .web import bp as web_bp
from .web.auth import current_identity, register_auth
from .web.hooks import bp as hooks_bp
from .web.writes import bp as writes_bp

if TYPE_CHECKING:
    from collections.abc import Callable

    from werkzeug.wrappers import Response

    from .probe import Prober

#: Largest request the hooks-only application accepts. A restart takes no body,
#: a deploy request a ref of at most 200 characters.
_HOOKS_MAX_BODY = 1024


def create_app(
    settings: Settings | None = None,
    client_factory: Callable[[], UnitClient] | None = None,
    write_client_factory: Callable[[], UnitWriteClient] | None = None,
    restart_client_factory: Callable[[], UnitRestartClient] | None = None,
    prober: Prober | None = None,
) -> Flask:
    """Build the Flask application.

    Args:
        settings: Configuration to use. Read from the environment when omitted.
        client_factory: Callable returning a read-only control API client.
            Injected by tests; by default a new client is built per request from
            ``settings.control`` so a restarted unitd is picked up without
            restarting this interface.
        write_client_factory: Callable returning a write-capable client. Only
            consulted when ``settings.enable_writes`` is set. Separate from
            ``client_factory`` so that the read path cannot be handed a client
            that is able to write.
        restart_client_factory: Callable returning a client that can restart
            applications and nothing else, for deploy hooks. Only consulted
            when ``settings.enable_hooks`` is set.
        prober: Runs a hook's health check after a restart; injected by tests.

    Returns:
        A configured Flask application.

    Raises:
        ConfigurationError: Hooks are enabled and the hooks file is invalid.
    """
    resolved = settings or Settings()
    # Templates and static assets live with the web layer they belong to.
    app = Flask(__name__, template_folder="web/templates", static_folder="web/static")
    app.config[SETTINGS_KEY] = resolved
    app.config["MAX_CONTENT_LENGTH"] = resolved.max_upload_bytes
    # Werkzeug caps non-file form fields at 500 KB by default, independent of
    # MAX_CONTENT_LENGTH - without raising it too, a configuration document
    # submitted through the JSON editor's plain <textarea> can be rejected
    # well under the limit this interface actually documents and enforces.
    app.config["MAX_FORM_MEMORY_SIZE"] = resolved.max_upload_bytes

    def default_factory() -> UnitClient:
        return UnitClient.connect(resolved.control, timeout=resolved.timeout)

    app.extensions[CLIENT_FACTORY_KEY] = client_factory or default_factory
    _register_state(app, resolved)

    @app.context_processor
    def _template_globals() -> dict[str, object]:
        """Expose write availability and the operator's identity to templates."""
        return {"writes_enabled": resolved.enable_writes, "identity": current_identity()}

    register_security_headers(app)
    register_auth(app)
    app.register_blueprint(web_bp)

    if resolved.enable_writes:
        _enable_writes(app, resolved, write_client_factory)
    if resolved.enable_hooks:
        _enable_hooks(app, resolved, restart_client_factory, prober)

    return app


def create_hooks_app(
    settings: Settings | None = None,
    restart_client_factory: Callable[[], UnitRestartClient] | None = None,
    prober: Prober | None = None,
) -> Flask:
    """Build the application that serves deploy hooks and nothing else.

    For a second WSGI process on its own UNIX socket, reachable by deploy
    accounts: ``POST /hooks/<hook>/restart/<application>``, ``POST
    /hooks/<hook>/deploy/<application>``, ``GET
    /hooks/<hook>/deploy/<application>/<id>`` and ``GET /healthz`` exist; every
    other path is a 404, with no templates, static files, session or identity
    gate behind it. See docs/deployment.md.

    Args:
        settings: Configuration to use. Read from the environment when omitted.
        restart_client_factory: As for :func:`create_app`.
        prober: As for :func:`create_app`.

    Raises:
        ConfigurationError: Hooks are not enabled, or the hooks file is invalid.
    """
    resolved = settings or Settings()
    if not resolved.enable_hooks:
        msg = (
            "freeunit_ui.hooks_wsgi serves deploy hooks only, and FREEUNIT_UI_ENABLE_HOOKS "
            "is not set. Set it, and FREEUNIT_UI_HOOKS_FILE, for this service."
        )
        raise ConfigurationError(msg)
    app = Flask(__name__, static_folder=None, template_folder=None)
    app.config[SETTINGS_KEY] = resolved
    app.config["MAX_CONTENT_LENGTH"] = _HOOKS_MAX_BODY
    _register_state(app, resolved)
    register_security_headers(app)
    _enable_hooks(app, resolved, restart_client_factory, prober)

    @app.get("/healthz")
    def healthz() -> tuple[str, int, dict[str, str]]:
        """Liveness probe that does not touch the control socket."""
        return "ok\n", 200, {"Content-Type": "text/plain; charset=utf-8"}

    def as_json(error: HTTPException) -> Response:
        """Answer every HTTP error in JSON; there is no page to render here."""
        response = jsonify({"error": error.description})
        response.status_code = error.code or 500
        for name, value in error.get_headers():
            if name.lower() != "content-type":
                response.headers[name] = value
        return response

    # Registered after the hooks blueprint, whose 404 and 405 handlers only
    # answer in JSON under /hooks/ because the main interface renders pages.
    for code in (404, 405):
        app.register_error_handler(code, as_json)
    app.register_error_handler(HTTPException, as_json)
    return app


def _register_state(app: Flask, settings: Settings) -> None:
    """Register the state every process of an installation shares, and the spool."""
    app.extensions[RESTART_LOG_KEY] = RestartLog(settings.restart_state_dir)
    app.extensions[DEPLOY_LOG_KEY] = DeployLog(settings.restart_state_dir)
    app.extensions[SPOOL_KEY] = Spool(settings.deploy_spool)


def _enable_hooks(
    app: Flask,
    settings: Settings,
    restart_client_factory: Callable[[], UnitRestartClient] | None,
    prober: Prober | None,
) -> None:
    """Load the hooks file and register the hook routes.

    The file is read here, once: an invalid one raises, so the WSGI server
    fails to load the application rather than serving hooks nobody meant.
    """
    app.extensions[HOOKS_KEY] = hook_definitions.load(settings.hooks_file)

    def default_restart_factory() -> UnitRestartClient:
        return UnitRestartClient.connect(settings.control, timeout=settings.timeout)

    app.extensions[RESTART_CLIENT_FACTORY_KEY] = restart_client_factory or default_restart_factory
    app.extensions[PROBER_KEY] = prober or make_prober()
    audit.configure()
    app.register_blueprint(hooks_bp)


def _enable_writes(
    app: Flask,
    settings: Settings,
    write_client_factory: Callable[[], UnitWriteClient] | None,
) -> None:
    """Register everything the mutating endpoints need.

    Called only when writes are enabled, so that with the default configuration
    the write routes do not exist at all rather than existing and refusing.
    """
    # Settings already refuses to construct with writes on and no usable key.
    app.secret_key = settings.secret_key
    app.config.update(
        # The __Host- prefix makes the browser refuse the cookie unless it is
        # Secure, host-only and Path=/, so a sibling subdomain cannot plant a
        # session (and with it a CSRF token) here. Browsers reject the prefix
        # without Secure, hence the plain name for loopback testing.
        SESSION_COOKIE_NAME=(
            "__Host-freeunit-ui" if settings.session_cookie_secure else "freeunit-ui"
        ),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_SECURE=settings.session_cookie_secure,
    )
    audit.configure()

    def default_write_factory() -> UnitWriteClient:
        return UnitWriteClient.connect(settings.control, timeout=settings.timeout)

    app.extensions[WRITE_CLIENT_FACTORY_KEY] = write_client_factory or default_write_factory
    app.extensions[SNAPSHOT_STORE_KEY] = SnapshotStore(
        settings.snapshot_dir, keep=settings.snapshot_keep
    )
    app.register_blueprint(writes_bp)
