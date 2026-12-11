"""Tests for reference analysis."""

from __future__ import annotations

from typing import Any

from freeunit_ui.references import analyse

CONFIG: dict[str, Any] = {
    "listeners": {
        "*:443": {"pass": "routes/main", "tls": {"certificate": "example-org"}},
        "*:81": {"pass": "applications/gone"},
    },
    "routes": {
        "main": [
            {"action": {"pass": "applications/blog"}},
            {"action": {"share": "/srv", "fallback": {"pass": "applications/missing"}}},
        ]
    },
    "applications": {"blog": {}, "orphan": {}},
}


def test_resolved_references_are_found() -> None:
    report = analyse(CONFIG, {"example-org"})
    resolved = {r.target for r in report.references if r.resolved is True}
    assert resolved == {"routes/main", "example-org", "applications/blog"}


def test_broken_references_are_identified() -> None:
    report = analyse(CONFIG, {"example-org"})
    assert {r.target for r in report.broken} == {"applications/gone", "applications/missing"}


def test_fallbacks_are_followed() -> None:
    report = analyse(CONFIG, set())
    assert any(r.source.endswith("/fallback/pass") for r in report.references)


def test_destinations_built_from_variables_are_not_judged() -> None:
    # Unit expands these per request, so calling them broken would be wrong.
    report = analyse({"listeners": {"*:80": {"pass": "applications/$host"}}}, set())
    assert report.references[0].resolved is None
    assert report.broken == ()


def test_a_missing_certificate_bundle_is_broken() -> None:
    report = analyse(CONFIG, set())
    assert any(r.kind == "certificate" and r.is_broken for r in report.references)


def test_multiple_certificates_on_one_listener() -> None:
    config = {"listeners": {"*:443": {"tls": {"certificate": ["a", "b"]}}}}
    report = analyse(config, {"a"})
    assert [(r.target, r.resolved) for r in report.references] == [("a", True), ("b", False)]


def test_unnamed_route_array_resolves() -> None:
    config = {"listeners": {"*:80": {"pass": "routes"}}, "routes": [{"action": {}}]}
    assert analyse(config, set()).references[0].resolved is True


def test_pass_to_routes_when_routes_is_an_object_does_not_resolve() -> None:
    config = {"listeners": {"*:80": {"pass": "routes"}}, "routes": {"main": []}}
    assert analyse(config, set()).references[0].resolved is False


def test_unused_applications_and_certificates_are_listed() -> None:
    report = analyse(CONFIG, {"example-org", "never-used"})
    assert report.unused_applications == ("orphan",)
    assert report.unused_certificates == ("never-used",)


def test_an_empty_configuration_yields_an_empty_report() -> None:
    report = analyse({}, set())
    assert report.references == ()
    assert report.unused_applications == ()


def test_a_non_dict_applications_member_does_not_crash() -> None:
    # Nothing here is authoritative on what the configuration must look
    # like; a document that does not match this module's expectations has
    # to degrade gracefully rather than raise.
    report = analyse({"applications": "not an object"}, set())
    assert report.unused_applications == ()


def test_a_non_dict_listeners_member_does_not_crash() -> None:
    report = analyse({"listeners": ["not", "an", "object"]}, set())
    assert report.references == ()


def test_a_non_object_configuration_is_tolerated() -> None:
    assert analyse("nonsense", set()).references == ()


def test_upstreams_are_judged_as_upstreams() -> None:
    # 0.4 called them "route" and never checked them.
    config = {
        "listeners": {"*:80": {"pass": "upstreams/pool"}, "*:81": {"pass": "upstreams/gone"}},
        "upstreams": {"pool": {"servers": {"10.0.0.1:80": {}}}},
    }
    first, second = analyse(config, set()).references
    assert (first.kind, first.resolved) == ("upstream", True)
    assert (second.kind, second.resolved) == ("upstream", False)


def test_an_unknown_destination_kind_is_broken() -> None:
    # unitd only accepts applications/, routes and upstreams/.
    reference = analyse({"listeners": {"*:80": {"pass": "elsewhere/x"}}}, set()).references[0]
    assert (reference.kind, reference.resolved) == ("other", False)


def test_an_application_target_resolves_and_counts_as_using_the_application() -> None:
    # S2 of the 0.4 audit: "applications/shop/front" was reported as not
    # configured, and shop as referred to by nothing.
    config = {
        "listeners": {"*:80": {"pass": "applications/shop/front"}},
        "applications": {"shop": {"type": "php", "targets": {"front": {"root": "/srv"}}}},
    }
    report = analyse(config, set())
    assert report.references[0].resolved is True
    assert report.references[0].name == "shop"
    assert report.unused_applications == ()


def test_a_missing_application_target_is_broken() -> None:
    config = {
        "listeners": {"*:80": {"pass": "applications/shop/back"}},
        "applications": {"shop": {"type": "php", "targets": {"front": {"root": "/srv"}}}},
    }
    assert analyse(config, set()).references[0].is_broken


def test_a_name_with_a_slash_is_addressed_percent_encoded() -> None:
    # unitd decodes each segment of a literal pass, so "a%2Fb" names "a/b".
    config = {
        "listeners": {"*:80": {"pass": "applications/a%2Fb"}},
        "applications": {"a/b": {"type": "python"}},
    }
    report = analyse(config, set())
    assert report.references[0].resolved is True
    assert report.unused_applications == ()


def test_too_many_segments_is_broken() -> None:
    config = {
        "listeners": {"*:80": {"pass": "applications/a/b/c"}},
        "applications": {"a": {"type": "python"}},
    }
    assert analyse(config, set()).references[0].is_broken


def test_source_pointers_escape_member_names() -> None:
    config = {
        "listeners": {"unix:/run/x.sock": {"pass": "routes/a/b"}},
        "routes": {"a/b": [{"action": {"pass": "applications/x"}}]},
        "applications": {"x": {"type": "python"}},
    }
    sources = [r.source for r in analyse(config, set()).references]
    assert sources == ["/listeners/unix:~1run~1x.sock/pass", "/routes/a~1b/0/action/pass"]


def test_a_named_route_with_a_slash_must_be_encoded_in_pass() -> None:
    # A literal "routes/a/b" is three segments to unitd, not route "a/b".
    def config(destination: str) -> dict[str, Any]:
        return {"listeners": {"*:80": {"pass": destination}}, "routes": {"a/b": []}}

    assert analyse(config("routes/a/b"), set()).references[0].is_broken
    assert analyse(config("routes/a%2Fb"), set()).references[0].resolved is True


def test_a_variable_destination_is_left_to_unitd() -> None:
    config = {"listeners": {"*:80": {"pass": "upstreams/$host"}}}
    reference = analyse(config, set()).references[0]
    assert (reference.kind, reference.resolved) == ("upstream", None)
