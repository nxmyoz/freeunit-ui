#!/usr/bin/env python
"""Vendor FreeUnit's OpenAPI specification into the package.

unitd does not serve its own specification, so a copy is bundled and will drift
from whatever server it is pointed at. That is why everything built on it is
advisory: see freeunit_ui/schema/__init__.py.

    python tools/vendor_spec.py 1.37.3
    python tools/vendor_spec.py 1.37.3 --source /var/cache/distfiles/freeunit-1.37.3.tar.gz
    python tools/vendor_spec.py 1.37.3 --source ./freeunit-1.37.3

``--source`` takes a release tarball or an unpacked source tree already on
disk - for example the distfile a package manager verified - instead of
downloading from GitHub.

Converts to JSON so the package needs no YAML dependency at runtime.
"""

from __future__ import annotations

import argparse
import json
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

SOURCE = "https://github.com/freeunitorg/freeunit/archive/refs/tags/{version}.tar.gz"
TARGET = Path(__file__).resolve().parent.parent / "src" / "freeunit_ui" / "schema"


def main() -> int:
    """Download a release, extract its spec, and write it as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="FreeUnit release, e.g. 1.37.3")
    parser.add_argument(
        "--source",
        type=Path,
        help="release tarball or unpacked source tree to read instead of downloading",
    )
    args = parser.parse_args()

    try:
        import yaml
    except ImportError:
        print("This script needs PyYAML: pip install pyyaml", file=sys.stderr)
        return 1

    member = f"freeunit-{args.version}/docs/unit-openapi.yaml"
    if args.source is not None and args.source.is_dir():
        candidates = [args.source / "docs" / "unit-openapi.yaml", args.source / member]
        found = next((c for c in candidates if c.is_file()), None)
        if found is None:
            print(f"no docs/unit-openapi.yaml under {args.source}", file=sys.stderr)
            return 1
        spec = yaml.safe_load(found.read_bytes())
    else:
        with tempfile.TemporaryDirectory() as tmp:
            archive = args.source
            if archive is None:
                url = SOURCE.format(version=args.version)
                print(f"fetching {url}")
                archive = Path(tmp) / "src.tar.gz"
                with urllib.request.urlopen(url) as response, archive.open("wb") as handle:  # noqa: S310
                    handle.write(response.read())
            with tarfile.open(archive) as tar:
                try:
                    extracted = tar.extractfile(member)
                except KeyError:
                    extracted = None
                if extracted is None:
                    print(f"{member} not found in the release", file=sys.stderr)
                    return 1
                spec = yaml.safe_load(extracted.read())

    TARGET.mkdir(parents=True, exist_ok=True)
    (TARGET / "unit-openapi.json").write_text(
        json.dumps(spec, indent=1, sort_keys=True), encoding="utf-8"
    )
    (TARGET / "VERSION").write_text(f"{args.version}\n", encoding="utf-8")
    count = len(spec.get("components", {}).get("schemas", {}))
    print(f"vendored {count} schemas from FreeUnit {args.version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
