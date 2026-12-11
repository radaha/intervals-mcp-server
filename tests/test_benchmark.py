"""
Tests for get_benchmark_comparison (定点比較) and its pure arithmetic.
"""

import asyncio
import json
import os
import pathlib
import sys
from datetime import date

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("API_KEY", "test")
os.environ.setdefault("ATHLETE_ID", "i1")

from intervals_mcp_server.server import get_benchmark_comparison  # noqa: E402
from intervals_mcp_server.tools.benchmark import _default_start  # noqa: E402
from intervals_mcp_server.utils.benchmark_compare import (  # noqa: E402
    compute_benchmark_comparison,
    normalize_tag,
)

TAG = "定点-SS180"


def iv(kind: str, start: int, secs: int, watts: float, hr: float, cad: float = 90) -> dict:
    return {
        "type": kind,
        "start_index": start,
        "moving_time": secs,
        "elapsed_time": secs,
        "average_watts": watts,
        "average_heartrate": hr,
        "max_heartrate": hr + 8,
        "average_cadence": cad,
        "decoupling": 2.0,
    }


def ride(aid: str, day: str, intervals: list[dict], **overrides) -> dict:
    base = {
        "id": aid,
        "name": "SS",
        "start_date_local": f"{day}T06:00:00",
        "type": "VirtualRide",
        "trainer": True,
        "device_name": "TRAINER_ROAD",
        "tags": [TAG],
        "icu_ignore_power": False,
        "icu_rpe": 6,
        "feel": 2,
        "icu_intervals": intervals,
    }
    base.update(overrides)
    return base


def erg(aid: str, day: str, hr1: float, hr2: float, **overrides) -> dict:
    return ride(
        aid,
        day,
        [
            iv("RECOVERY", 0, 600, 120, 110),
            iv("WORK", 600, 57, 214, 130),  # lead-in spike, below min_work_secs
            iv("WORK", 700, 600, 185, hr1),
            iv("RECOVERY", 1300, 300, 100, 115),
            iv("WORK", 1600, 600, 186, hr2),
        ],
        **overrides,
    )


START, END = date(2026, 7, 1), date(2026, 12, 31)


def compute(activities, **kwargs):
    return compute_benchmark_comparison(TAG, START, END, activities, **kwargs)


def test_normalize_tag_strips_hash():
    assert normalize_tag(" #定点-SS180 ") == "定点-SS180"


def test_default_start_covers_six_calendar_months():
    assert _default_start(date(2026, 12, 11)) == date(2026, 7, 1)
    assert _default_start(date(2026, 3, 5)) == date(2025, 10, 1)


def test_work_only_numbered_and_lined_up_by_rep():
    result = compute([erg("a", "2026-11-26", 150, 155), erg("b", "2026-12-10", 147, 151)])
    assert result["counts"] == {"tagged_in_period": 2, "compared": 2, "excluded": 0}
    first = result["sessions"][0]
    assert [r["rep"] for r in first["work_intervals"]] == [1, 2]
    assert first["dropped_intervals"][0]["reason"].startswith("120秒未満")
    rep1, rep2 = result["by_rep"]
    assert [r["avg_hr"] for r in rep1["sessions"]] == [150, 147]
    assert rep1["sessions"][1]["diff_hr"] == -3
    assert rep2["sessions"][1]["diff_hr"] == -4
    assert rep1["sessions"][0]["diff_hr"] is None
    # Recoveries never enter the session average.
    assert first["work_avg_watts"] == 185.5
    assert first["work_avg_hr"] == 152.5


def test_power_band_keeps_numbering_and_drops_out_of_band():
    low = ride(
        "c",
        "2026-11-09",
        [iv("WORK", 0, 600, 168, 140), iv("WORK", 700, 600, 186, 152)],
    )
    result = compute([low], power_band=(180, 190))
    session = result["sessions"][0]
    assert [r["rep"] for r in session["work_intervals"]] == [2]
    assert "帯（180〜190W）の外" in session["dropped_intervals"][0]["reason"]
    assert result["hr_at_power_trend"]["points"][0]["avg_hr"] == 152


def test_session_with_nothing_in_band_is_excluded_with_reason():
    result = compute(
        [ride("d", "2026-11-16", [iv("WORK", 0, 600, 167, 140)])], power_band=(180, 190)
    )
    assert result["counts"]["compared"] == 0
    assert result["excluded"][0]["reason"] == "比較できるWORK区間がない"


def test_ignored_power_dual_recording_excluded_and_same_day_flagged():
    tr = erg("tr", "2026-12-08", 150, 152)
    edge = erg("edge", "2026-12-08", 150, 152, device_name="Garmin Edge 840", icu_ignore_power=True)
    result = compute([tr, edge])
    assert result["counts"]["compared"] == 1
    assert result["excluded"][0]["activity_id"] == "edge"
    assert "icu_ignore_power" in result["excluded"][0]["reason"]
    assert any("同じ日に同じタグ" in f["flag"] for f in result["flags"])


def test_manual_exclusion_reason_is_echoed_and_unused_reported():
    result = compute(
        [erg("a", "2026-11-26", 150, 155)],
        exclusions={"a": "ラップが途切れた", "zzz": "typo"},
    )
    assert result["excluded"][0]["reason"] == "指定により除外: ラップが途切れた"
    assert result["unused_exclusions"] == ["zzz"]


def test_hot_indoor_flagged_not_removed():
    result = compute([erg("a", "2026-11-26", 150, 155, average_temp=29.5)])
    assert result["counts"]["compared"] == 1
    assert "28℃超" in result["flags"][0]["flag"]


def test_untagged_and_out_of_period_ignored_and_months_without_sessions():
    other = erg("x", "2026-11-26", 150, 155, tags=["SFT"])
    old = erg("y", "2026-06-30", 150, 155)
    result = compute([other, old, erg("a", "2026-11-26", 150, 155)])
    assert result["counts"]["tagged_in_period"] == 1
    assert result["months_without_sessions"] == [
        "2026-07",
        "2026-08",
        "2026-09",
        "2026-10",
        "2026-12",
    ]


def test_hr_trend_first_to_last_and_outdoor_environment():
    outdoor = ride(
        "o",
        "2026-12-13",
        [iv("WORK", 0, 2400, 210, 160, cad=78)],
        type="Ride",
        trainer=False,
        device_name="Garmin Edge 840",
    )
    result = compute([erg("a", "2026-11-26", 150, 154), outdoor])
    assert result["sessions"][1]["environment"] == "outdoor"
    trend = result["hr_at_power_trend"]
    assert trend["first_to_last"] == {
        "from": "2026-11-26",
        "to": "2026-12-13",
        "diff_watts": 24.5,
        "diff_hr": 8.0,
    }


# --- tool wiring -----------------------------------------------------------------


def _patch(monkeypatch, *, search, full):
    calls: list[tuple[str, dict]] = []

    async def fake_request(*_args, **kwargs):
        url = kwargs["url"]
        calls.append((url, kwargs.get("params") or {}))
        if url.endswith("/activities/search"):
            return search
        if "/activities/" in url:
            return full
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr("intervals_mcp_server.tools.benchmark.make_intervals_request", fake_request)
    return calls


def _call(**kwargs) -> dict:
    return json.loads(asyncio.run(get_benchmark_comparison(**kwargs)))


def test_tool_searches_tag_and_fetches_with_intervals(monkeypatch):
    calls = _patch(
        monkeypatch,
        search=[
            {"id": "a", "start_date_local": "2026-11-26T06:00:00"},
            {"id": "old", "start_date_local": "2025-01-01T06:00:00"},
        ],
        full=[erg("a", "2026-11-26", 150, 155)],
    )
    result = _call(
        tag="#定点-SS180",
        start_date="2026-07-01",
        end_date="2026-12-31",
        power_min=180,
        power_max=190,
    )
    assert calls[0] == ("/athlete/i1/activities/search", {"q": "#定点-SS180", "limit": 1000})
    assert calls[1] == ("/athlete/i1/activities/a", {"intervals": True})
    assert result["power_band_watts"] == [180.0, 190.0]
    assert result["counts"]["compared"] == 1


def test_tool_rejects_bad_band_and_reports_search_error(monkeypatch):
    assert "power_min" in _call(tag="x", power_min=190, power_max=180)["error"]
    assert "required" in _call(tag="#")["error"]
    _patch(monkeypatch, search={"error": True, "message": "boom"}, full=[])
    assert "boom" in _call(tag="x", start_date="2026-07-01", end_date="2026-12-31")["error"]


def test_tool_reports_fetch_errors(monkeypatch):
    _patch(
        monkeypatch,
        search=[{"id": "a", "start_date_local": "2026-11-26T06:00:00"}],
        full={"error": True, "message": "429"},
    )
    result = _call(tag="x", start_date="2026-07-01", end_date="2026-12-31")
    assert result["data_errors"]["activities"] == ["a: 429"]
    assert result["counts"]["compared"] == 0
