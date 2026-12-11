"""Outcome measurement never turns missing Search Console data into zeros (outcomes.py)."""

import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from alexios_hermes_control_plane.activities import outcomes


def test_no_row_is_no_data_not_zero() -> None:
    assert outcomes._rows_to_metrics([]) is None
    assert outcomes._rows_to_metrics(None) is None
    assert outcomes._rows_to_metrics(["not a row"]) is None


def test_ctr_and_position_exist_only_with_impressions() -> None:
    row = {"clicks": 3, "impressions": 120, "ctr": 0.025, "position": 7.4}
    assert outcomes._rows_to_metrics([row]) == {
        "clicks": 3.0,
        "impressions": 120.0,
        "ctr": 0.025,
        "position": 7.4,
    }
    empty = outcomes._rows_to_metrics([{"clicks": 0, "impressions": 0, "ctr": 0, "position": 0}])
    assert empty == {"clicks": 0.0, "impressions": 0.0, "ctr": None, "position": None}


def test_baseline_ends_on_a_finalized_day() -> None:
    start, end = outcomes._finalized_window(date(2026, 12, 11), 28)
    assert end == date(2026, 12, 8)
    assert (end - start).days + 1 == 28


def test_window_status() -> None:
    metrics = {"clicks": 1.0, "impressions": 10.0, "ctr": 0.1, "position": 9.0}
    start, end = date(2026, 11, 1), date(2026, 11, 7)
    assert outcomes._window_record(start, end, 7, metrics)["status"] == outcomes.STATUS_OK
    missing_day = outcomes._window_record(start, end, 6, metrics)
    assert missing_day["status"] == outcomes.STATUS_INCOMPLETE
    assert missing_day["clicks"] is None
    no_page = outcomes._window_record(start, end, 7, None)
    assert no_page["status"] == outcomes.STATUS_NO_PAGE_DATA
    assert no_page["impressions"] is None


def test_baseline_measurable_needs_one_window_with_page_data() -> None:
    assert not outcomes.baseline_measurable({})
    assert not outcomes.baseline_measurable(None)
    assert not outcomes.baseline_measurable(
        {
            "7": {"status": outcomes.STATUS_NO_PAGE_DATA},
            "28": {"status": outcomes.STATUS_INCOMPLETE},
        }
    )
    assert outcomes.baseline_measurable({"28": {"status": outcomes.STATUS_OK, "clicks": 4.0}})
    # Legacy (pre-fix) baselines carry no status: they do not count as measurable.
    assert not outcomes.baseline_measurable({"28": {"clicks": 4.0, "impressions": 90.0}})


def test_legacy_zero_filled_baselines_keep_only_positive_values() -> None:
    legacy = json.dumps({"28": {"clicks": 0.0, "impressions": 80.0, "ctr": 0.0, "position": 0.0}})
    window = outcomes._baseline_window(legacy, 28)
    assert window == {
        "status": outcomes.STATUS_LEGACY,
        "clicks": None,
        "impressions": 80.0,
        "ctr": None,
        "position": None,
    }
    assert outcomes._baseline_window({}, 14)["status"] == outcomes.STATUS_INCOMPLETE


def test_deltas_are_none_without_both_sides() -> None:
    delta = outcomes._outcome_delta(
        {"clicks": 10.0, "impressions": 200.0, "ctr": None, "position": 6.0},
        {"clicks": None, "impressions": 100.0, "ctr": 0.05, "position": None},
    )
    assert delta == {
        "clicks_pct": None,
        "impressions_pct": 1.0,
        "ctr_pct": None,
        "position_change": None,
    }
    # A missing page after the change is not a -100% drop.
    assert outcomes._outcome_delta(
        {"clicks": None, "impressions": None, "ctr": None, "position": None},
        {"clicks": 5.0, "impressions": 100.0, "ctr": 0.05, "position": 8.0},
    ) == {"clicks_pct": None, "impressions_pct": None, "ctr_pct": None, "position_change": None}


class _FakeConnection:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def execute(self, *args: Any) -> None:
        self.calls.append(args)

    async def close(self) -> None:
        return None


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"days": 28, "metrics": None, "conn": _FakeConnection()}
    monkeypatch.setattr(
        outcomes,
        "get_settings",
        lambda: SimpleNamespace(gsc_service_account_file="/x.json", database_url="postgres://x"),
    )
    monkeypatch.setattr(outcomes, "_credentials_token", lambda _f: "token")
    monkeypatch.setattr(outcomes, "_property_for_site", lambda _s: "sc-domain:gearuptofit.com")

    async def days(*_a: Any) -> int:
        return int(state["days"])

    async def metrics(*_a: Any) -> Any:
        return state["metrics"]

    class _FakePool:
        @contextlib.asynccontextmanager
        async def acquire(self) -> AsyncIterator[_FakeConnection]:
            yield state["conn"]

    async def pool() -> _FakePool:
        return _FakePool()

    monkeypatch.setattr(outcomes, "_days_reported", days)
    monkeypatch.setattr(outcomes, "_url_metrics", metrics)
    monkeypatch.setattr(outcomes.db, "pool", pool)
    return state


def _item(days_ago: int, window: int = 28) -> dict[str, Any]:
    baseline = {
        str(window): {
            "status": outcomes.STATUS_OK,
            "clicks": 10.0,
            "impressions": 400.0,
            "ctr": 0.025,
            "position": 9.0,
        }
    }
    return {
        "mutation_id": "m1",
        "site_id": "gearuptofit",
        "target_url": "https://gearuptofit.com/a/",
        "window_days": window,
        "applied_at": datetime.now(UTC) - timedelta(days=days_ago),
        "baseline_json": json.dumps(baseline),
    }


async def test_an_incomplete_window_stays_due_and_writes_nothing(wired: dict[str, Any]) -> None:
    wired["days"] = 25
    wired["metrics"] = {"clicks": 1.0, "impressions": 10.0, "ctr": 0.1, "position": 9.0}
    result = await outcomes.measure_and_record_outcome(_item(33))
    assert result["recorded"] is False
    assert result["status"] == outcomes.STATUS_INCOMPLETE
    assert wired["conn"].calls == []


async def test_a_page_missing_from_a_complete_window_is_recorded_without_zeros(
    wired: dict[str, Any],
) -> None:
    result = await outcomes.measure_and_record_outcome(_item(33))
    assert result["status"] == outcomes.STATUS_NO_PAGE_DATA
    assert result["metrics"] == {"clicks": None, "impressions": None, "ctr": None, "position": None}
    assert result["delta"]["clicks_pct"] is None
    args = wired["conn"].calls[0]
    assert args[5:9] == (None, None, None, None)  # clicks, impressions, ctr, position
    assert args[14:17] == (outcomes.STATUS_NO_PAGE_DATA, outcomes.STATUS_OK, 28)


async def test_a_complete_window_with_page_data_measures(wired: dict[str, Any]) -> None:
    wired["metrics"] = {"clicks": 15.0, "impressions": 600.0, "ctr": 0.025, "position": 7.0}
    result = await outcomes.measure_and_record_outcome(_item(33))
    assert result["status"] == outcomes.STATUS_OK
    assert result["delta"] == {
        "clicks_pct": 0.5,
        "impressions_pct": 0.5,
        "ctr_pct": 0.0,
        "position_change": -2.0,
    }


async def test_a_window_not_finalized_yet_is_not_due(wired: dict[str, Any]) -> None:
    result = await outcomes.measure_and_record_outcome(_item(29))
    assert result == {
        "mutation_id": "m1",
        "window_days": 28,
        "status": "NOT_DUE",
        "recorded": False,
    }
    assert wired["conn"].calls == []
