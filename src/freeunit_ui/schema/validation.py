"""Advisory checks against the bundled specification.

Nothing here can refuse a configuration. unitd is the only authority on what is
valid, and the bundled specification is pinned to one release while the server
is not, so a check that blocked would eventually block something correct.

These findings exist to catch a typo at the form instead of after the round
trip. They are reported the way unitd reports its own: with an RFC 6901 JSON
Pointer at the member concerned.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from freeunit_ui.pointers import escape

from . import accepted_types, describe, first_word, raw_properties

#: How far to descend. Configurations nest, but not deeply, and a bound keeps a
#: hostile or generated document from costing anything noticeable.
_MAX_DEPTH = 6

Kind = Literal[
    "missing_required",
    "unknown_member",
    "wrong_type",
    "not_in_enum",
    "will_fail",
    "risky",
    "note",
    "running_config",
]

#: Variables whose value starts with "/" by construction: the normalised path
#: and the request target. Every other variable is client-chosen text.
_PATH_VARIABLES = frozenset({"uri", "request_uri"})


@dataclass(frozen=True, slots=True)
class Finding:
    """Something the specification suggests is wrong, at a JSON Pointer."""

    pointer: str
    kind: Kind
    message: str

    @property
    def is_certain(self) -> bool:
        """Whether this is likely a real mistake rather than specification drift.

        An unrecognised member is the one finding a newer server would disagree
        with, and a note is information rather than a problem, so both are
        presented differently.
        """
        return self.kind not in {"unknown_member", "note"}

    @property
    def needs_confirmation(self) -> bool:
        """Whether applying should stop and ask. Notes are shown by Check only."""
        return self.kind != "note"


def _check(segments: list[str], value: Any, pointer: str, depth: int) -> list[Finding]:
    """Check one node against the specification, then descend into its members."""
    info = describe(segments, value)
    if info is None or not isinstance(value, dict):
        return []

    props = raw_properties(segments, value)
    findings: list[Finding] = []

    for member in info.members:
        if member.required and member.name not in value:
            findings.append(
                Finding(
                    pointer=pointer or "/",
                    kind="missing_required",
                    message=f"{member.name!r} is required here.",
                )
            )

    # When the document's own type is not one the specification knows, the
    # branch could not be resolved and only the shared members are described.
    # Member names are then unjudgeable, so they are not reported.
    kind_unknown = any(
        member.enum
        and isinstance(value.get(member.name), str)
        and first_word(value[member.name]) not in member.enum
        for member in info.members
        if member.name == "type"
    )

    findings += (
        []
        if kind_unknown
        else [
            Finding(
                pointer=f"{pointer}/{escape(name)}",
                kind="unknown_member",
                message=(
                    f"{name!r} is not in the bundled specification. That may simply mean "
                    "your server is newer than it."
                ),
            )
            for name in info.unknown_members
        ]
    )

    for member in info.members:
        if member.name not in value:
            continue
        given = value[member.name]
        here = f"{pointer}/{escape(member.name)}"

        accepted = accepted_types(props.get(member.name))
        if accepted and not _matches(given, accepted):
            findings.append(
                Finding(
                    pointer=here,
                    kind="wrong_type",
                    message=(
                        f"expected {member.type_name or 'a different type'}, "
                        f"got {type(given).__name__}."
                    ),
                )
            )
            continue

        # Application types carry a version, as in "python 3".
        if member.enum and isinstance(given, str) and first_word(given) not in member.enum:
            findings.append(
                Finding(
                    pointer=here,
                    kind="not_in_enum",
                    message=f"{given!r} is not one of: {', '.join(member.enum)}.",
                )
            )

        if depth < _MAX_DEPTH and isinstance(given, dict):
            findings += _check([*segments, member.name], given, here, depth + 1)

    return findings


def _leading_variable(template: str) -> str | None:
    """Name of the variable a template starts with, if it starts with one."""
    if not template.startswith("$"):
        return None
    body = template[1:]
    if body.startswith("{"):
        return body[1:].partition("}")[0]
    name = ""
    for char in body:
        if not (char.isalnum() or char == "_"):
            break
        name += char
    return name


def _rewrite_findings(value: str, pointer: str) -> list[Finding]:
    """FreeUnit 1.37.3 semantics of ``rewrite`` that the specification does not state."""
    if "`" in value:
        return [
            Finding(
                pointer=pointer,
                kind="note",
                message=(
                    "An njs template's result is used as data since FreeUnit 1.37.3, not "
                    'decoded again, and must start with "/" or the request gets a 500.'
                ),
            )
        ]
    if "$" not in value:
        if value.startswith("/"):
            return []
        return [
            Finding(
                pointer=pointer,
                kind="will_fail",
                message=(
                    f'{value!r} does not start with "/". FreeUnit 1.37.3 accepts this '
                    "configuration but answers every request this action handles with 500."
                ),
            )
        ]
    leading = _leading_variable(value)
    if leading is not None and leading not in _PATH_VARIABLES:
        return [
            Finding(
                pointer=pointer,
                kind="risky",
                message=(
                    f"This rewrite starts with ${leading}, which the client chooses. Since "
                    'FreeUnit 1.37.3 a result that does not start with "/" gets a 500; '
                    "before, it could escape a share directory. Start it with a literal "
                    '"/".'
                ),
            )
        ]
    return [
        Finding(
            pointer=pointer,
            kind="note",
            message=(
                "Since FreeUnit 1.37.3 a variable's value is inserted as data: it is not "
                "percent-decoded again, so %2F stays %2F in the rewritten path."
            ),
        )
    ]


def _pass_findings(value: str, pointer: str) -> list[Finding]:
    """FreeUnit 1.37.3 semantics of a ``pass`` built from variables."""
    if "$" not in value and "`" not in value:
        return []
    return [
        Finding(
            pointer=pointer,
            kind="note",
            message=(
                "Since FreeUnit 1.37.3 a variable's value in pass is used as data, not "
                "percent-decoded, so it cannot select an application, route or upstream "
                'whose name contains "/".'
            ),
        )
    ]


def _semantics(value: Any, pointer: str, depth: int) -> list[Finding]:
    """Walk a document for ``rewrite`` and ``pass`` strings, wherever they sit.

    These are behaviour, not shape, so the specification cannot express them,
    and they sit inside route arrays the schema walk above does not enter.
    """
    if depth > _MAX_DEPTH * 2:
        return []
    found: list[Finding] = []
    if isinstance(value, dict):
        for key, child in value.items():
            here = f"{pointer}/{escape(key)}"
            if key == "rewrite" and isinstance(child, str):
                found += _rewrite_findings(child, here)
            elif key == "pass" and isinstance(child, str):
                found += _pass_findings(child, here)
            else:
                found += _semantics(child, here, depth + 1)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found += _semantics(child, f"{pointer}/{index}", depth + 1)
    return found


def check(segments: list[str], document: Any) -> list[Finding]:
    """Return everything the specification suggests is wrong with ``document``.

    Args:
        segments: Configuration path below ``/config`` the document belongs at.
        document: The document as submitted.

    Returns:
        Findings, likely mistakes before specification drift and notes last. An
        empty list means nothing here objects, which is not a promise that
        unitd will accept it.
    """
    findings = _check(segments, document, "", 0)
    leaf = segments[-1] if segments else None
    if leaf == "rewrite" and isinstance(document, str):
        findings += _rewrite_findings(document, "/")
    elif leaf == "pass" and isinstance(document, str):
        findings += _pass_findings(document, "/")
    else:
        findings += _semantics(document, "", 0)
    findings.sort(key=lambda f: (f.kind == "note", not f.is_certain, f.pointer))
    return findings


def _matches(value: Any, accepted: tuple[type, ...]) -> bool:
    """Whether ``value`` is one of the accepted types, keeping bool out of int."""
    if isinstance(value, bool) and bool not in accepted:
        return False
    return isinstance(value, accepted)
