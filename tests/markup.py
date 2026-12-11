"""Read values out of rendered pages the way a person reads them: by cell and label.

Asserting that a host name occurs somewhere in a page proves little (it could be
in a link, a hint or another row) and reads like a URL check to static analysis.
These helpers return the text of the cell or definition a value belongs in, so a
test can compare exactly that.
"""

from __future__ import annotations

from html.parser import HTMLParser


def _text(parts: list[str]) -> str:
    return " ".join("".join(parts).split())


class _TableReader(HTMLParser):
    """Collect every table body row as {column heading: cell text}."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[dict[str, str]] = []
        self._headings: list[str] = []
        self._section = ""
        self._cells: list[str] = []
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._headings = []
        elif tag in {"thead", "tbody"}:
            self._section = tag
        elif tag == "tr":
            self._cells = []
        elif tag in {"th", "td"}:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in {"th", "td"} and self._cell is not None:
            self._cells.append(_text(self._cell))
            self._cell = None
        elif tag == "tr" and self._section == "thead":
            self._headings = self._cells
        elif tag == "tr" and self._section == "tbody":
            self.rows.append(dict(zip(self._headings, self._cells, strict=False)))

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


class _FactsReader(HTMLParser):
    """Collect <dt>/<dd> pairs as {term: definition text}."""

    def __init__(self) -> None:
        super().__init__()
        self.facts: dict[str, str] = {}
        self._term = ""
        self._open: str | None = None
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"dt", "dd"}:
            self._open, self._parts = tag, []

    def handle_endtag(self, tag: str) -> None:
        if tag != self._open:
            return
        if tag == "dt":
            self._term = _text(self._parts)
        else:
            self.facts[self._term] = _text(self._parts)
        self._open = None

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._parts.append(data)


def table_rows(page: str) -> list[dict[str, str]]:
    """Every body row of every table on ``page``, keyed by its column headings."""
    reader = _TableReader()
    reader.feed(page)
    return reader.rows


def facts(page: str) -> dict[str, str]:
    """Every term of every definition list on ``page``, with its definition."""
    reader = _FactsReader()
    reader.feed(page)
    return reader.facts


def listed(cell: str) -> set[str]:
    """The comma-separated items in one cell."""
    return {item.strip() for item in cell.split(",") if item.strip()}
