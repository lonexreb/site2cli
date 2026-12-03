"""HTML tables as JSON rows (issue #50).

Server-rendered pages keep their data in ``<table>`` markup and make no JSON
request for it. This turns such a page into ``{"items": [{column: value}]}``
with the stdlib parser, so the API tier can serve it like a JSON endpoint.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

import httpx

from site2cli.outcome import Outcome, failure, is_challenge

_SKIPPED = frozenset({"script", "style", "select", "template"})  # never cell text
_BREAKS = frozenset({"br", "p", "div", "li", "dt", "dd", "tr", "td", "th"})  # separate words
_GENERATED_NAME = re.compile(r"column_\d+")
_PASSWORD_FIELD = re.compile(r"<input\b[^>]*\btype\s*=\s*[\"']?password", re.IGNORECASE)


@dataclass
class _Cell:
    is_header: bool
    span: int
    rowspan: int = 1
    parts: list[str] = field(default_factory=list)
    hrefs: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join("".join(self.parts).split())


@dataclass
class HtmlTable:
    """One ``<table>``: its attributes and its rows of cells, in page order."""

    index: int  # 1-based position on the page
    id: str = ""
    classes: tuple[str, ...] = ()
    in_thead: bool = False
    # (row came from <thead>, cells)
    raw_rows: list[tuple[bool, list[_Cell]]] = field(default_factory=list)

    def _split(self) -> tuple[list[_Cell], list[list[_Cell]]]:
        """Header cells (may be empty) and data rows."""
        header: list[_Cell] = []
        data: list[list[_Cell]] = []
        for in_thead, cells in self.raw_rows:
            if not cells:
                continue
            if not header and not data and all(c.is_header for c in cells):
                header = cells
            elif not in_thead:  # other <thead> rows are filters and controls
                data.append(cells)
        return header, data

    @property
    def columns(self) -> list[str]:
        header, data = self._split()
        names = [c.text for c in header for _ in range(c.span)]
        width = max([len(names)] + [sum(c.span for c in row) for row in data])
        names += [""] * (width - len(names))
        seen: dict[str, int] = {}
        columns = []
        for position, name in enumerate(names, start=1):
            name = name or f"column_{position}"
            seen[name] = seen.get(name, 0) + 1
            columns.append(name if seen[name] == 1 else f"{name}_{seen[name]}")
        return columns

    def rows(self) -> tuple[list[dict[str, str]], list[str]]:
        """Data rows keyed by column, plus the text of full-width message rows."""
        # ponytail: colspan shifts the following cells to the right columns and a
        # spanning cell's value is stored once, under its first column. A cell
        # with rowspan is repeated in the rows it covers (a report's "2022"
        # period applies to each of them); a cell with both spans only covers
        # its first column below. Upgrade: cover every spanned column.
        columns = self.columns
        items: list[dict[str, str]] = []
        notes: list[str] = []
        covered: dict[int, tuple[int, str]] = {}  # column -> (rows left, text)
        for cells in self._split()[1]:
            if len(cells) == 1 and len(columns) > 1 and cells[0].span >= len(columns):
                # e.g. "We couldn't find any records." is a message, not a record
                if cells[0].text:
                    notes.append(cells[0].text)
                continue
            item: dict[str, str] = {}
            position = 0
            for cell in [*cells, None]:
                # Columns still held by a cell from an earlier row come first.
                while position in covered:
                    left, text = covered.pop(position)
                    if left > 1:
                        covered[position] = (left - 1, text)
                    if position < len(columns):
                        item[columns[position]] = text
                    position += 1
                if cell is None:
                    break
                if cell.rowspan > 1:
                    covered[position] = (cell.rowspan - 1, cell.text)
                if position < len(columns):
                    item[columns[position]] = cell.text
                    if len(cell.hrefs) == 1:  # one link: unambiguous, worth keeping
                        item[f"{columns[position]}_href"] = cell.hrefs[0]
                position += cell.span
            items.append(item)
        return items, notes

    @property
    def size(self) -> int:
        return sum(len(cells) for cells in self._split()[1])


class _TableParser(HTMLParser):
    """Collects every table on a page; a nested table's text also stays in its cell."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[HtmlTable] = []
        self._open: list[HtmlTable] = []  # innermost last
        self._cells: list[_Cell | None] = []  # open cell per open table
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: v or "" for k, v in attrs}
        if tag in _SKIPPED:
            self._skip += 1
        elif tag == "table":
            table = HtmlTable(
                index=len(self.tables) + 1,
                id=attr.get("id", ""),
                classes=tuple(attr.get("class", "").split()),
            )
            self.tables.append(table)
            self._open.append(table)
            self._cells.append(None)
        elif not self._open:
            return
        elif tag == "thead":
            self._open[-1].in_thead = True
        elif tag == "tr":
            self._cells[-1] = None
            self._open[-1].raw_rows.append((self._open[-1].in_thead, []))
        elif tag in ("td", "th"):
            if not self._open[-1].raw_rows:  # cell without a <tr>
                self._open[-1].raw_rows.append((self._open[-1].in_thead, []))
            span = attr.get("colspan", "").strip()
            rows = attr.get("rowspan", "").strip()
            cell = _Cell(
                is_header=tag == "th",
                span=max(int(span), 1) if span.isdigit() else 1,
                rowspan=max(int(rows), 1) if rows.isdigit() else 1,
            )
            self._open[-1].raw_rows[-1][1].append(cell)
            self._cells[-1] = cell
        elif tag == "a" and attr.get("href") and self._cells[-1] is not None:
            self._cells[-1].hrefs.append(attr["href"])
        if tag in _BREAKS:
            self.handle_data(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED:
            self._skip = max(self._skip - 1, 0)
        elif not self._open:
            return
        elif tag == "table":
            self._open.pop()
            self._cells.pop()
        elif tag == "thead":
            self._open[-1].in_thead = False
        elif tag in ("td", "th", "tr"):
            self._cells[-1] = None
        if tag in _BREAKS:
            self.handle_data(" ")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        for cell in self._cells:
            if cell is not None:
                cell.parts.append(data)


def parse_tables(html: str) -> list[HtmlTable]:
    """Every ``<table>`` in the document, in page order (nested ones included)."""
    parser = _TableParser()
    parser.feed(html)
    parser.close()
    return parser.tables


def rank_tables(tables: list[HtmlTable]) -> list[HtmlTable]:
    """Tables that hold anything, most likely data table first (issue #72).

    Size alone picks an order's six-row totals table over its one-row items
    table, so a header row of named columns counts before size.
    """
    # ponytail: three fixed tiers (named header and 3+ columns, named header,
    # no header), then data cells. A two-column table is ranked as label/value
    # even when it is the real data; the caller lists the others so the user
    # can pick one explicitly. Upgrade: score cell content, not just shape.

    def rank(table: HtmlTable) -> tuple[int, int]:
        columns = table.columns
        named = any(not _GENERATED_NAME.fullmatch(c) for c in columns)
        return (named + (named and len(columns) > 2), table.size)

    # A table with no cells at all is layout, not an (empty) data table.
    candidates = [t for t in tables if any(cells for _, cells in t.raw_rows)]
    return sorted(candidates, key=rank, reverse=True)  # stable: page order breaks ties


def select_table(tables: list[HtmlTable], select: str = "") -> HtmlTable | None:
    """Pick a table: ``""`` = the best of :func:`rank_tables`, ``"2"`` = second on
    the page, anything else = an ``id`` or a class name (``#``/``.`` prefix optional)."""
    if select.isdigit():
        return tables[int(select) - 1] if 0 < int(select) <= len(tables) else None
    if select:
        name = select.lstrip("#.")
        return next((t for t in tables if t.id == name), None) or next(
            (t for t in tables if name in t.classes), None
        )
    return next(iter(rank_tables(tables)), None)


def table_result(result: dict, spec: dict) -> dict:
    """Turn a successful HTML fetch (a tier result dict) into table rows.

    A page without the table is never an empty success: a logged-out page is
    ``auth_required``, anything else ``unexpected_response``.
    """
    data = result.get("data")
    html = data.get("text", "") if isinstance(data, dict) else ""
    select = str(spec.get("select") or "")
    # Generated names (column_3) match any header-less table: not evidence.
    expected = {c for c in spec.get("columns") or [] if not _GENERATED_NAME.fullmatch(c)}
    tables = parse_tables(html)
    pool = tables
    if not select and expected:
        # "Largest" alone changes with the data: an empty result must not hand
        # the action over to some other table on the page.
        pool = [t for t in tables if expected & set(t.columns)] or tables
    table = select_table(pool, select)
    base = {**result, "data": None}  # do not hand the caller the whole page on failure
    if table is None:
        if is_challenge(httpx.Headers(result.get("headers") or {}), html):
            return {**base, **failure(Outcome.CHALLENGE, "Bot challenge page returned")}
        if _PASSWORD_FIELD.search(html):
            return {
                **base,
                **failure(Outcome.AUTH_REQUIRED, "Got a login page instead of the table"),
            }
        wanted = f"table '{select}'" if select else "a table"
        return {
            **base,
            **failure(
                Outcome.UNEXPECTED_RESPONSE,
                f"Page has no {wanted} ({len(tables)} table(s) found)",
                requires_review=True,
            ),
        }
    columns = table.columns
    if expected and not expected & set(columns):
        return {
            **base,
            **failure(
                Outcome.UNEXPECTED_RESPONSE,
                f"Table has none of the columns seen at discovery; got: {columns[:10]}",
                requires_review=True,
            ),
        }
    items, notes = table.rows()
    payload: dict = {
        "items": items,
        "columns": columns,
        "table": {"index": table.index, "id": table.id, "tables_on_page": len(tables)},
    }
    if notes:
        payload["notes"] = notes
    if spec.get("candidates") and not select:
        # Discovery only: what "auto" passed over, so the user can pick explicitly.
        payload["candidates"] = [
            {
                "index": t.index,
                "id": t.id,
                "classes": list(t.classes),
                "columns": t.columns,
                "rows": len(t.rows()[0]),
            }
            for t in rank_tables(tables)
            if t is not table
        ]
    return {**result, "data": payload}
