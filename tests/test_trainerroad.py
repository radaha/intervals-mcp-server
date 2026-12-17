"""Tests for the read-only TrainerRoad tool (no network: httpx.MockTransport)."""

import asyncio
import json
import os
import pathlib
import sys

import httpx
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("API_KEY", "test")
os.environ.setdefault("ATHLETE_ID", "i1")

from intervals_mcp_server.tools import trainerroad as tr  # noqa: E402

TIMELINE = {
    "plannedActivities": [
        {"id": 11, "date": {"year": 2026, "month": 12, "day": 17}},
        {"id": 12, "date": {"year": 2026, "month": 12, "day": 18}},
        {"id": 13, "date": {"year": 2026, "month": 12, "day": 20}},
    ],
    "rlGlStatuses": [
        {"date": "2026-12-17T00:00:00", "color": 1, "source": 2, "debugValues": {"x": 1}}
    ],
}
DETAILS = [
    {
        "id": 11,
        "date": {"year": 2026, "month": 12, "day": 17},
        "durationInSeconds": 5400,
        "progressionDetails": {
            "progressionId": 84,
            "prescribedLevel": 6.170000076293945,
            "difficultyRating": 4,
        },
        "aiWorkoutDetails": {"probabilities": [0.0, 0.034], "sessionToken": "secret"},
        "workout": {
            "id": 900,
            "predictionMetrics": {
                "219": 0.0,
                "220": 0.0339,
                "221": 0.6476,
                "224": 0.0118,
                "300": 0,
            },
            "workoutName": "Applegate",
            "tss": 123,
            "intensityFactor": 0.906,
            "workoutDescription": "Sweet spot intervals",
        },
    }
]
LEVELS = {
    "levels": {"84": {"recent": 5.6, "predicted": 6.0}, "85": {"recent": 4.1, "predicted": 0}}
}


def _handler(seen: list[httpx.Request], *, fail_auth_once: bool = False):
    state = {"failed": False}

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        path = req.url.path
        assert req.headers["user-agent"].startswith("Mozilla/5.0"), "Cloudflare blocks python-httpx"
        if path == "/app/api/login/login":
            assert req.method == "POST"
            return httpx.Response(
                200,
                json={"Success": True},
                headers={"set-cookie": "SharedTrainerRoadAuth=abc; Path=/"},
            )
        assert req.method == "GET", "only reads after sign-in"
        if path == "/app/api/member-info":
            return httpx.Response(
                200, json={"memberId": 7, "username": "rider", "tzdbIdentifier": "Asia/Tokyo"}
            )
        if fail_auth_once and not state["failed"]:
            state["failed"] = True
            return httpx.Response(401)
        if path.endswith("/timeline"):
            return httpx.Response(200, json=TIMELINE)
        if path.endswith("/levels"):
            return httpx.Response(200, json=LEVELS)
        if path == "/app/api/workouts/900/summary":
            summary = {"profileName": "Over-Unders", "goalDescription": "<p>Build <b>FTP</b></p>"}
            return httpx.Response(200, json={"summary": summary})
        if path.endswith("/planned-activities"):
            assert req.headers["ids"] == "11,12"
            return httpx.Response(200, json=DETAILS)
        return httpx.Response(404)

    return handle


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setenv("TRAINERROAD_USERNAME", "rider")
    monkeypatch.setenv("TRAINERROAD_PASSWORD", "pw")
    tr._Session.cookies = tr._Session.username = tr._Session.tz = None
    tr._Session.member_id = None
    yield
    tr._transport = None


def _run(**kw):
    return json.loads(asyncio.run(tr.get_trainerroad_plan(**kw)))


def test_plan_reads_zone_level_and_gap():
    seen: list[httpx.Request] = []
    tr._transport = httpx.MockTransport(_handler(seen))
    out = _run(start_date="2026-12-17", days=2)
    assert out["start"] == "2026-12-17" and out["end"] == "2026-12-18"
    w = out["workouts"][0]
    assert w["name"] == "Applegate"
    assert w["zone"] == "SweetSpot"
    assert w["workout_level"] == 6.2 and w["athlete_level"] == 5.6 and w["level_gap"] == 0.6
    assert w["difficulty_rating"] == 4 and w["difficulty"] == "Hard"
    assert w["profile"] == "Over-Unders"
    assert w["difficulty_odds_pct"] == {"Easy": 0.0, "Moderate": 3.4, "Hard": 64.8, "Fail": 1.2}
    assert w["duration_min"] == 90 and w["if"] == 0.906
    assert w["goal"] == "Build FTP"
    assert out["levels"]["VO2Max"] == {"recent": 4.1, "predicted": None}
    assert out["red_light_green_light"] == [
        {"date": "2026-12-17", "status": "yellow", "color": 1, "source": 2}
    ]
    assert "raw" not in out
    # the window end is asked one day later and trimmed
    tl = next(r for r in seen if r.url.path.endswith("/timeline"))
    assert tl.url.params["end"] == "2026-12-19"


def test_signs_in_again_after_401():
    seen: list[httpx.Request] = []
    tr._transport = httpx.MockTransport(_handler(seen, fail_auth_once=True))
    out = _run(start_date="2026-12-17", days=2)
    assert out["workouts"][0]["zone"] == "SweetSpot"
    assert sum(r.url.path == "/app/api/login/login" for r in seen) == 2


def test_not_configured(monkeypatch):
    monkeypatch.delenv("TRAINERROAD_PASSWORD")
    tr._transport = httpx.MockTransport(_handler([]))
    assert "not configured" in _run()["error"]


def test_bad_date():
    assert "YYYY-MM-DD" in _run(start_date="17/12")["error"]


def test_refuses_other_users(monkeypatch):
    monkeypatch.setattr(tr, "current_user_credentials", lambda: object())
    assert "owner only" in _run()["error"]


def test_include_raw_drops_credentials():
    tr._transport = httpx.MockTransport(_handler([]))
    out = _run(start_date="2026-12-17", days=2, include_raw=True)
    ai = out["raw"]["planned_activities"][0]["aiWorkoutDetails"]
    assert ai == {"probabilities": [0.0, 0.034]}
    assert out["raw"]["workout_summaries"][0]["summary"]["profileName"] == "Over-Unders"
