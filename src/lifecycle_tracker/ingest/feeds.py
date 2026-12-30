"""Reading feed files.

One file per region is the common shape, but a combined export works too, because the
region is a column rather than a filename. Bad rows are collected and reported rather
than raised on: these files arrive with tens of thousands of rows, and one unreadable
timestamp should not cost you the other 40,000 events.

What is NOT tolerated is a row that cannot be attributed. A row with no product id or no
region cannot be placed on any timeline, so it is an error rather than a warning.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

from lifecycle_tracker.ingest.parse import ParseError, parse_row
from lifecycle_tracker.models import Event
from lifecycle_tracker.regions import RegionError


class FeedError(Exception):
    """A feed file could not be read at all."""


#: Extensions treated as feeds. `.txt` is included because exports get renamed.
FEED_SUFFIXES = frozenset({".csv", ".tsv", ".txt", ".json", ".jsonl", ".ndjson"})


def load_file(path: Path) -> tuple[list[Event], list[str]]:
    """Read one feed file. Returns (events, row problems).

    Each problem names the line (or the item, in a JSON array), because "3 rows failed"
    without saying which is not actionable on a file this size.
    """
    if not path.exists():
        raise FeedError(f"{path} does not exist")

    suffix = path.suffix.lower()
    problems: list[str] = []
    if suffix in (".json", ".jsonl", ".ndjson"):
        reader = _read_json
    elif suffix in (".csv", ".tsv", ".txt"):
        reader = _read_csv
    else:
        raise FeedError(
            f"{path.name}: unrecognised extension {suffix!r}. "
            f"Expected one of {', '.join(sorted(FEED_SUFFIXES))}"
        )

    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise FeedError(f"{path.name}: cannot be read as UTF-8 text ({exc})") from exc

    events: list[Event] = []
    for number, row in reader(path, text, problems):
        try:
            events.append(parse_row(row, source=f"{path.name}:{number}"))
        except (ParseError, RegionError) as exc:
            problems.append(f"{path.name}:{number}: {exc}")
        except ValueError as exc:
            # A model validator rejected it -- most likely the UTC invariant on `instant`.
            problems.append(f"{path.name}:{number}: {exc}")

    return (events, problems)


Rows = list[tuple[int, dict[str, Any]]]


def _read_csv(path: Path, text: str, problems: list[str]) -> Rows:
    """Rows with the line each one is on, so a message points at the right place."""
    # The byte-order mark of a spreadsheet export is already gone (utf-8-sig); it would
    # otherwise be part of the first column's name. Where a comma is the decimal mark,
    # spreadsheets separate the columns with semicolons.
    header = next((line for line in text.splitlines() if line.strip()), "")
    delimiter = max(",;\t", key=header.count)
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
    rows: Rows = []
    for row in reader:
        if row.pop(None, None):
            problems.append(f"{path.name}:{reader.line_num}: more values than columns")
            continue
        if any((value or "").strip() for value in row.values()):
            rows.append((reader.line_num, row))
    if not rows and not problems:
        raise FeedError(f"{path.name}: no data rows")
    return rows


def _read_json(path: Path, text: str, problems: list[str]) -> Rows:
    """One array, one object holding an array, or one object per line.

    The extension is not a reliable guide to which, so the whole text is tried first.
    """
    if not text.strip():
        raise FeedError(f"{path.name}: file is empty")
    found: list[tuple[int, Any]] = []
    try:
        data = json.loads(text)
    except json.JSONDecodeError as whole:
        if text.lstrip().startswith("["):
            raise FeedError(
                f"{path.name}: invalid JSON ({whole.msg} at line {whole.lineno})"
            ) from whole
        # One bad line must not cost the others.
        for number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                found.append((number, json.loads(line)))
            except json.JSONDecodeError as exc:
                problems.append(f"{path.name}:{number}: invalid JSON ({exc.msg})")
        if not found:
            raise FeedError(
                f"{path.name}: invalid JSON ({whole.msg} at line {whole.lineno})"
            ) from whole
    else:
        if isinstance(data, dict):
            data = next((data[k] for k in ("events", "items") if k in data), [data])
        if not isinstance(data, list) or not data:
            raise FeedError(f"{path.name}: expected a non-empty list of event objects")
        found = list(enumerate(data, start=1))
    rows: Rows = []
    for number, item in found:
        if isinstance(item, dict):
            rows.append((number, item))
        else:
            problems.append(f"{path.name}:{number}: not an event object")
    return rows


def load_directory(directory: Path) -> tuple[list[Event], list[str]]:
    """Read every feed file in a directory.

    Sorted by name so that two runs over the same directory produce the same order, which
    keeps the list of problems stable.
    """
    if not directory.is_dir():
        raise FeedError(f"{directory} is not a directory")

    paths = sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in FEED_SUFFIXES
    )
    if not paths:
        raise FeedError(f"{directory} contains no feed files ({', '.join(sorted(FEED_SUFFIXES))})")

    events: list[Event] = []
    problems: list[str] = []
    for path in paths:
        try:
            file_events, file_problems = load_file(path)
        except FeedError as exc:
            # One region's empty or broken file must not lose the other fifteen.
            problems.append(str(exc))
            continue
        events.extend(file_events)
        problems.extend(file_problems)
    return (events, problems)


def load(target: Path) -> tuple[list[Event], list[str]]:
    """Read a file or a directory, whichever was given."""
    return load_directory(target) if target.is_dir() else load_file(target)
