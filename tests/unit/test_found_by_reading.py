"""Faults found by reading the code and using the program, after the first tests all passed."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

from lifecycle_tracker.cli import main
from lifecycle_tracker.core.merge import consolidate
from lifecycle_tracker.ingest.feeds import load
from lifecycle_tracker.ingest.parse import parse_row, parse_timestamp
from lifecycle_tracker.models import State
from lifecycle_tracker.render import export
from lifecycle_tracker.render.text import gantt

FEEDS = Path(__file__).resolve().parents[2] / "data" / "feeds"


def event(kind: str, timestamp: str, region: str = "us", product: str = "P"):
    return parse_row(
        {"product_id": product, "region": region, "kind": kind, "timestamp": timestamp}
    )


def timeline(*events):
    return consolidate(events)["P"]


class TestOneEventFromTwoFeeds:
    LOCAL = event("listed", "2025-11-02T01:30:00")          # happens twice; first is 05:30Z
    GLOBAL = event("listed", "2025-11-02T06:30:00Z")        # the second one

    @pytest.mark.parametrize("order", [1, -1])
    def test_an_offset_settles_a_time_that_happened_twice(self, order):
        found = timeline(*[self.LOCAL, self.GLOBAL][::order])
        assert [e.instant.hour for e in found.events] == [6]
        assert found.duplicates_removed == 1
        assert "redundant_transition" not in {c.reason for c in found.conflicts}

    def test_a_different_event_an_hour_later_is_kept(self):
        other = event("suppressed", "2025-11-02T06:30:00Z")
        assert len(timeline(self.LOCAL, other).events) == 2

    def test_the_surer_row_is_kept_whichever_comes_first(self):
        same = event("listed", "2025-11-02T05:30:00Z")
        for rows in ([self.LOCAL, same], [same, self.LOCAL]):
            assert timeline(*rows).events[0].resolution.value == "offset_given"


class TestWhatIsReported:
    def test_an_offset_is_not_a_daylight_saving_problem(self):
        assert "dst-flagged" not in timeline(event("created", "2025-01-01T00:00:00Z")).summary()

    def test_a_date_without_a_time_says_so(self):
        assert parse_timestamp("2025-05-02", "de").resolution.value == "date_only"
        assert parse_timestamp("2025-05-02T00:00:00", "de").resolution.value == "exact"

    def test_a_short_suppression_is_in_the_chart(self):
        found = timeline(
            event("created", "2025-01-01T00:00:00Z"), event("listed", "2025-01-02T00:00:00Z"),
            event("suppressed", "2025-06-01T00:00:00Z"),
            event("reinstated", "2025-06-01T09:00:00Z"),
            event("delisted", "2025-12-01T00:00:00Z"),
        )
        for width in range(8, 90):
            assert gantt(found, width)[0].count("x") == 1, width

    @pytest.mark.parametrize(("kinds", "reason"), [
        (("created", "listed", "created"), "created_again"),
        (("created", "listed", "suppressed", "listed"), "listed_while_suppressed"),
    ])
    def test_a_silent_change_of_state_is_a_conflict(self, kinds, reason):
        rows = [event(k, f"2025-0{i + 1}-01T00:00:00Z") for i, k in enumerate(kinds)]
        assert reason in {c.reason for c in timeline(*rows).conflicts}

    def test_events_on_one_date_follow_the_lifecycle(self):
        found = timeline(event("archived", "2025-05-02"), event("delisted", "2025-05-02"))
        assert found.current_state("us") is State.ARCHIVED

    def test_a_span_of_no_length_is_zero_not_unknown(self):
        found = timeline(event("created", "2025-05-02"), event("listed", "2025-05-02"))
        assert export.span_row(found.spans[0])["duration_hours"] == 0


class TestReadingFiles:
    def read(self, tmp_path, name, text):
        (tmp_path / name).write_text(text, encoding="utf-8")
        return load(tmp_path)

    def test_an_empty_region_does_not_lose_the_others(self, tmp_path):
        (tmp_path / "a.csv").write_text("product_id,region,kind,timestamp\n")
        events, problems = self.read(
            tmp_path, "b.csv", "product_id,region,kind,timestamp\nP,us,created,2025-01-01\n"
        )
        assert len(events) == 1 and "a.csv: no data rows" in problems

    def test_semicolons(self, tmp_path):
        text = "productId;region;event type;timestamp\nP;de;created;2025-01-01T08:00:00\n"
        assert self.read(tmp_path, "a.csv", text)[0][0].product_id == "P"

    def test_a_row_with_too_many_values_is_reported_with_its_line(self, tmp_path):
        text = "product_id,region,kind,timestamp\n\nP,us,created,2025-01-01,extra\n"
        assert self.read(tmp_path, "a.csv", text) == ([], ["a.csv:3: more values than columns"])

    def test_one_broken_line_does_not_lose_the_file(self, tmp_path):
        good = json.dumps({"sku": "P", "id": 77, "region": "us", "kind": "created",
                           "timestamp": "2025-01-01"})
        events, problems = self.read(tmp_path, "a.jsonl", f"{good}\n{{broken\n{good}\n")
        assert [e.product_id for e in events] == ["P", "P"]
        assert problems[0].startswith("a.jsonl:2:")

    @pytest.mark.parametrize("indent", [None, 2])
    def test_an_object_that_holds_the_list(self, tmp_path, indent):
        row = {"product": "P", "region": "us", "kind": "created", "timestamp": "2025-01-01"}
        assert len(self.read(tmp_path, "a.json", json.dumps({"events": [row]}, indent=indent))[0])


class TestExport:
    def test_doubt_survives_a_round_trip(self, tmp_path):
        first = consolidate(load(FEEDS)[0])
        export.write_csv(first, tmp_path)
        again = consolidate(load(tmp_path / "events.csv")[0])
        plain = {"source"}
        for product, built in first.items():
            assert [e.model_dump(exclude=plain) for e in again[product].events] == [
                e.model_dump(exclude=plain) for e in built.events
            ]

    def test_an_id_that_looks_like_a_formula_comes_back_as_it_was(self, tmp_path):
        rows = {"=1+1": timeline(event("created", "2025-01-01T00:00:00Z"))}
        rows["=1+1"].events[0].product_id = "=1+1"
        export.write_csv(rows, tmp_path)
        assert "'=1+1" in (tmp_path / "events.csv").read_text()
        assert load(tmp_path / "events.csv")[0][0].product_id == "=1+1"

    def test_the_report_lists_rows_that_were_left_out(self, tmp_path):
        source = tmp_path / "a.csv"
        source.write_text("product_id,region,kind,timestamp\nP,us,created,2025-01-01\nP,us,x,y\n")
        CliRunner().invoke(main, ["export-all", "-i", str(source), "-o", str(tmp_path / "o")])
        report = json.loads((tmp_path / "o" / "report.json").read_text())
        assert report["summary"]["rows_not_read"] == len(report["problems"]) == 1


def test_a_bad_setting_is_one_line():
    result = CliRunner().invoke(main, ["show", "-i", str(FEEDS)], env={"LT_WIDTH": "wide"})
    assert isinstance(result.exception, SystemExit) and "width" in result.output


def test_the_later_of_two_readings():
    from lifecycle_tracker.ingest.parse import second_occurrence

    assert second_occurrence(datetime(2025, 11, 2, 1, 30), "us") == datetime(
        2025, 11, 2, 6, 30, tzinfo=UTC
    )
