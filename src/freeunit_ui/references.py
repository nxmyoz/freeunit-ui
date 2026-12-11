"""What the configuration points at, and whether it is there.

A schema can say that ``pass`` is a string. It cannot say that
``"pass": "applications/blog"`` must name an application that exists — that
lives in the document, not the schema, and it is the mistake people actually
make: a listener left pointing at a renamed application, a route naming a
deleted one, a listener using a certificate bundle nobody uploaded.

Nothing here is authoritative either. Unit resolves ``pass`` destinations that
contain variables at request time, so those are reported as undecidable rather
than broken.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote

from .pointers import escape

Kind = Literal["application", "route", "upstream", "certificate", "other"]

#: What each ``pass`` prefix names.
_KINDS: dict[str, Kind] = {
    "applications": "application",
    "routes": "route",
    "upstreams": "upstream",
}


@dataclass(frozen=True, slots=True)
class Reference:
    """One pointer from somewhere in the configuration to something else."""

    source: str
    kind: Kind
    target: str
    #: ``None`` when the destination is built from variables and only Unit can
    #: resolve it, at request time.
    resolved: bool | None
    #: The application, route or upstream named, decoded; ``None`` when dynamic.
    name: str | None = None

    @property
    def is_broken(self) -> bool:
        """Whether this definitely points at something that is not configured."""
        return self.resolved is False


@dataclass(frozen=True, slots=True)
class Report:
    """Every reference in a configuration, and what nothing points at."""

    references: tuple[Reference, ...] = ()
    unused_applications: tuple[str, ...] = ()
    unused_certificates: tuple[str, ...] = ()

    @property
    def broken(self) -> tuple[Reference, ...]:
        """References that name something absent."""
        return tuple(r for r in self.references if r.is_broken)


def _names(value: Any) -> list[str]:
    """A certificate member is a bundle name or a list of them."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


def _split_pass(target: str) -> list[str] | None:
    """Split a literal destination the way unitd does, or ``None`` if it cannot.

    unitd cuts at ``/`` into at most three segments - kind, name and, for an
    application, a target - and percent-decodes each one, so an application
    named ``a/b`` is addressed as ``applications/a%2Fb``.
    """
    parts = target.split("/")
    if len(parts) > 3 or "" in parts:
        return None
    return [unquote(part) for part in parts]


def _destination(target: str, config: dict[str, Any]) -> tuple[Kind, bool | None, str | None]:
    """Classify a pass destination, say whether it resolves, and name what it names."""
    head = target.partition("/")[0]
    kind = _KINDS.get(head, "other")
    # Unit expands variables such as $host, and njs templates, when the request
    # arrives, so such a destination cannot be judged here.
    if "$" in target or "`" in target:
        return kind, None, None

    parts = _split_pass(target)
    if parts is None or kind == "other":
        return kind, False, None

    if kind == "route":
        routes = config.get("routes")
        if len(parts) == 1:
            return kind, isinstance(routes, list), None
        name = parts[1]
        return kind, len(parts) == 2 and isinstance(routes, dict) and name in routes, name

    if len(parts) < 2:
        return kind, False, None
    name = parts[1]
    if kind == "upstream":
        upstreams = config.get("upstreams")
        return kind, len(parts) == 2 and isinstance(upstreams, dict) and name in upstreams, name

    applications = config.get("applications")
    app = applications.get(name) if isinstance(applications, dict) else None
    if not isinstance(app, dict):
        return kind, False, name
    if len(parts) == 3:
        targets = app.get("targets")
        return kind, isinstance(targets, dict) and parts[2] in targets, name
    return kind, True, name


def _steps(routes: Any) -> list[tuple[str, Any]]:
    """Yield ``(pointer, step)`` for every route step, named or not."""
    found: list[tuple[str, Any]] = []
    if isinstance(routes, list):
        found += [(f"/routes/{i}", step) for i, step in enumerate(routes)]
    elif isinstance(routes, dict):
        for name, steps in routes.items():
            if isinstance(steps, list):
                found += [(f"/routes/{escape(name)}/{i}", step) for i, step in enumerate(steps)]
    return found


def _actions(action: Any, pointer: str) -> list[tuple[str, Any]]:
    """Yield an action and any fallback nested inside it."""
    if not isinstance(action, dict):
        return []
    found = [(pointer, action)]
    fallback = action.get("fallback")
    if isinstance(fallback, dict):
        found += _actions(fallback, f"{pointer}/fallback")
    return found


def _pass_reference(source: str, target: str, config: dict[str, Any]) -> Reference:
    kind, resolved, name = _destination(target, config)
    return Reference(source, kind, target, resolved, name)


def analyse(config: Any, certificates: set[str] | None = None) -> Report:
    """Find every reference in ``config`` and what nothing points at.

    Args:
        config: The whole configuration document.
        certificates: Names of the stored certificate bundles.

    Returns:
        A report of references, broken ones included, and of applications and
        certificate bundles nothing refers to.
    """
    if not isinstance(config, dict):
        return Report()

    stored = certificates or set()
    applications_value = config.get("applications")
    applications = set(applications_value) if isinstance(applications_value, dict) else set()
    references: list[Reference] = []

    listeners = config.get("listeners")
    for address, listener in listeners.items() if isinstance(listeners, dict) else ():
        if not isinstance(listener, dict):
            continue
        base = f"/listeners/{escape(address)}"
        if isinstance(listener.get("pass"), str):
            references.append(_pass_reference(f"{base}/pass", listener["pass"], config))
        tls = listener.get("tls")
        if isinstance(tls, dict):
            references += [
                Reference(f"{base}/tls/certificate", "certificate", name, name in stored, name)
                for name in _names(tls.get("certificate"))
            ]

    for pointer, step in _steps(config.get("routes")):
        if not isinstance(step, dict):
            continue
        for action_pointer, action in _actions(step.get("action"), f"{pointer}/action"):
            if isinstance(action.get("pass"), str):
                references.append(_pass_reference(f"{action_pointer}/pass", action["pass"], config))

    referenced_apps = {r.name for r in references if r.kind == "application" and r.name}
    referenced_certs = {r.target for r in references if r.kind == "certificate"}

    return Report(
        references=tuple(references),
        unused_applications=tuple(sorted(applications - referenced_apps)),
        unused_certificates=tuple(sorted(stored - referenced_certs)),
    )
