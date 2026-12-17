"""
Read-only TrainerRoad tool.

TrainerRoad has no public API. This module reads the same private endpoints
the TrainerRoad web app uses (notes: github.com/pashol/trainerroad-mcp,
docs/reverse-engineering.md, live-validated 2026-12-13/14). They can change
without notice, so every field is read defensively and missing values stay
``None``.

Only GET requests are sent after sign-in. Nothing here schedules, moves or
deletes anything in TrainerRoad.

Configuration (owner only):
  TRAINERROAD_USERNAME, TRAINERROAD_PASSWORD — the owner's TrainerRoad login.
The tool refuses calls from other people in multi-user mode, so they never see
the owner's TrainerRoad data.
"""

import asyncio
import html
import json
import os
import re
from zoneinfo import ZoneInfo
from datetime import date, datetime, timedelta
from typing import Any

import httpx
from mcp.types import ToolAnnotations

from intervals_mcp_server.mcp_instance import mcp  # noqa: F401
from intervals_mcp_server.utils.user_credentials import current_user_credentials

TR_BASE = "https://www.trainerroad.com"
AUTH_COOKIE = "SharedTrainerRoadAuth"
ZONES = {
    16: "Tempo",
    33: "Endurance",
    41: "Sprint",
    79: "Anaerobic",
    83: "Threshold",
    84: "SweetSpot",
    85: "VO2Max",
}
# AI Predicted Difficulty as the TrainerRoad app names it. 2 (Easy) and 4 (Hard)
# were matched against the app on 2026-12-17; 3, 5 and 6 follow the app's order.
DIFFICULTY = {2: "Easy", 3: "Moderate", 4: "Hard", 5: "Very Hard", 6: "Max Effort"}
# Red Light / Green Light: color 1 showed as "Yellow Day - Recovery Recommended"
# in the app on 2026-12-17. Other codes stay unnamed until seen.
RLGL = {1: "yellow"}
# workout.predictionMetrics keys of the AI Predicted Difficulty odds; matched
# against the app's bars on 2026-12-17 (Picket Guard +3: 221 0.6476 = Hard 64.7%).
ODDS = {
    "219": "Easy",
    "220": "Moderate",
    "221": "Hard",
    "222": "Very Hard",
    "223": "Max Effort",
    "224": "Fail",
}
_RAW_SKIP = re.compile(r"token|cookie|secret|password|session|authorization|url|email", re.I)
_TIMEOUT = httpx.Timeout(20.0)
# Cloudflare in front of trainerroad.com answers 403 to the default
# "python-httpx/..." user agent, so send the same one a desktop browser does.
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.0 Safari/605.1.15"
)
# Tests set this to an httpx.MockTransport.
_transport: httpx.AsyncBaseTransport | None = None  # pylint: disable=invalid-name


class TrainerRoadError(Exception):
    """A TrainerRoad request failed."""


class _Session:  # pylint: disable=too-few-public-methods
    """Cached sign-in: cookie header, username and member id."""

    cookies: str | None = None
    username: str | None = None
    member_id: int | None = None
    tz: str | None = None
    lock = asyncio.Lock()


def _num(v: Any) -> float | None:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _get(obj: Any, key: str) -> Any:
    """Read camelCase or PascalCase key."""
    if not isinstance(obj, dict):
        return None
    if key in obj:
        return obj[key]
    return obj.get(key[0].upper() + key[1:])


def _text(v: Any, limit: int = 400) -> str | None:
    if not isinstance(v, str) or not v.strip():
        return None
    s = html.unescape(re.sub(r"<[^>]+>", " ", v))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit] + ("…" if len(s) > limit else "")


def _date(v: Any) -> str | None:
    if isinstance(v, dict):
        y, m, d = _get(v, "year"), _get(v, "month"), _get(v, "day")
        if all(isinstance(x, int) for x in (y, m, d)):
            return f"{y:04d}-{m:02d}-{d:02d}"
        return None
    if isinstance(v, str) and re.match(r"^\d{4}-\d{2}-\d{2}", v):
        return v[:10]
    return None


async def _sign_in(client: httpx.AsyncClient) -> None:
    username = os.getenv("TRAINERROAD_USERNAME", "")
    password = os.getenv("TRAINERROAD_PASSWORD", "")
    if not username or not password:
        raise TrainerRoadError(
            "TrainerRoad is not configured: set TRAINERROAD_USERNAME and TRAINERROAD_PASSWORD"
        )
    res = await client.post(
        f"{TR_BASE}/app/api/login/login",
        json={"username": username, "password": password, "returnUrl": "/app/calendar"},
        headers={"origin": TR_BASE, "referer": f"{TR_BASE}/app/login"},
        follow_redirects=False,
    )
    jar = dict(res.cookies.items())
    if AUTH_COOKIE not in jar:
        raise TrainerRoadError(f"TrainerRoad sign-in failed (HTTP {res.status_code})")
    _Session.cookies = "; ".join(f"{k}={v}" for k, v in jar.items())
    _Session.username = username
    res = await client.get(f"{TR_BASE}/app/api/member-info", headers=_headers())
    if res.status_code >= 400:
        raise TrainerRoadError(f"TrainerRoad member-info returned HTTP {res.status_code}")
    info = res.json()
    tz = _get(info, "tzdbIdentifier")
    _Session.tz = tz if isinstance(tz, str) and tz else None
    member_id = _get(info, "memberId")
    if not isinstance(member_id, int):
        raise TrainerRoadError("TrainerRoad member-info has no memberId")
    _Session.member_id = member_id
    _Session.username = _get(info, "username") or username


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    return {
        "accept": "application/json",
        "trainerroad-jsonformat": "camel-case",
        "tr-cache-control": "use-cache",
        "referer": f"{TR_BASE}/app/calendar/{_Session.username or ''}",
        "cookie": _Session.cookies or "",
        **({"x-trainerroad-username": _Session.username} if _Session.username else {}),
        **(extra or {}),
    }


async def _ensure_session(client: httpx.AsyncClient, force: bool = False) -> None:
    async with _Session.lock:
        if force or _Session.cookies is None or _Session.member_id is None:
            _Session.cookies = None
            await _sign_in(client)


async def _request(
    client: httpx.AsyncClient,
    path: str,
    headers: dict[str, str] | None = None,
    retry: bool = True,
) -> Any:
    """GET a TrainerRoad JSON endpoint, signing in again once on 401/403."""
    await _ensure_session(client)
    res = await client.get(f"{TR_BASE}{path}", headers=_headers(headers))
    if res.status_code in (401, 403) and retry:
        await _ensure_session(client, force=True)
        return await _request(client, path, headers, retry=False)
    if res.status_code >= 400:
        raise TrainerRoadError(f"TrainerRoad {path.split('?')[0]} returned HTTP {res.status_code}")
    try:
        return res.json()
    except ValueError as e:
        raise TrainerRoadError(f"TrainerRoad {path.split('?')[0]} did not return JSON") from e


def _r1(v: float | None) -> float | None:
    return round(v, 1) if v is not None else None


def _sanitize(v: Any, depth: int = 0) -> Any:
    """Copy of a raw payload for inspection, without credentials or links."""
    if depth > 4:
        return "…"
    if isinstance(v, dict):
        return {k: _sanitize(x, depth + 1) for k, x in v.items() if not _RAW_SKIP.search(k)}
    if isinstance(v, list):
        return [_sanitize(x, depth + 1) for x in v[:12]]
    if isinstance(v, str):
        return v[:200]
    return v


def _levels(raw: Any) -> dict[int, dict[str, float | None]]:
    out: dict[int, dict[str, float | None]] = {}
    for zid, v in (_get(raw, "levels") or {}).items():
        try:
            key = int(zid)
        except (TypeError, ValueError):
            continue
        pred = _num(_get(v, "predicted"))
        out[key] = {
            "recent": _r1(_num(_get(v, "recent"))),
            "predicted": _r1(pred) if pred else None,
        }
    return out


def _workout_row(
    detail: dict[str, Any],
    levels: dict[int, dict[str, float | None]],
    summaries: dict[Any, Any],
) -> dict[str, Any]:
    w = _get(detail, "workout") or _get(detail, "idealWorkout") or {}
    prog = _get(detail, "progressionDetails") or {}
    wprog = _get(w, "progression") or {}
    zone_id = (
        _num(_get(prog, "progressionId"))
        or _num(_get(w, "progressionId"))
        or _num(_get(wprog, "id"))
    )
    zone_id = int(zone_id) if zone_id is not None else None
    level = _r1(_num(_get(prog, "prescribedLevel")) or _num(_get(w, "progressionLevel")))
    summ = _get(summaries.get(_get(w, "id")), "summary") or summaries.get(_get(w, "id")) or {}
    rating = _num(_get(prog, "difficultyRating")) or _num(_get(w, "workoutDifficultyRating"))
    pm = _get(w, "predictionMetrics") or _get(detail, "metrics") or {}
    odds = {
        name: round(v * 100, 1)
        for key, name in ODDS.items()
        if isinstance(pm, dict) and (v := _num(pm.get(key))) is not None
    }
    ai = _get(detail, "aiWorkoutDetails") or {}
    athlete = levels.get(zone_id, {}).get("recent") if zone_id is not None else None
    secs = _num(_get(detail, "durationInSeconds")) or _num(_get(w, "durationInSeconds"))
    if_raw = _num(_get(w, "intensityFactor"))
    return {
        "date": _date(_get(detail, "date")),
        "planned_id": _get(detail, "id"),
        "workout_id": _get(w, "id"),
        "name": _get(w, "workoutName") or _get(w, "name") or _get(detail, "name"),
        "zone": _text(_get(wprog, "text"), 40) or (ZONES.get(zone_id) if zone_id else None),
        "zone_id": zone_id,
        "profile": _text(_get(ai, "workoutProfileName"), 60)
        or _text(_get(w, "profileName"), 60)
        or _text(_get(summ, "profileName"), 60),
        "workout_level": level,
        "athlete_level": athlete,
        "level_gap": round(level - athlete, 1)
        if level is not None and athlete is not None
        else None,
        "difficulty_rating": rating,
        "difficulty": DIFFICULTY.get(int(rating)) if rating is not None else None,
        "difficulty_odds_pct": odds or None,
        "duration_min": round(secs / 60) if secs else None,
        "tss": _num(_get(w, "tss")) or _num(_get(detail, "tss")),
        "if": round(if_raw / 100, 3) if if_raw and if_raw > 1.5 else if_raw,
        "goal": _text(_get(w, "goalDescription")) or _text(_get(summ, "goalDescription")),
        "description": _text(_get(w, "workoutDescription"))
        or _text(_get(summ, "workoutDescription")),
    }


def _today() -> date:
    """Today in the athlete's TrainerRoad time zone (else TRAINERROAD_TZ, else Asia/Tokyo)."""
    name = _Session.tz or os.getenv("TRAINERROAD_TZ") or "Asia/Tokyo"
    try:
        return datetime.now(ZoneInfo(name)).date()
    except Exception:  # pylint: disable=broad-except  # noqa: BLE001 - unknown zone name
        return datetime.now(ZoneInfo("Asia/Tokyo")).date()


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get TrainerRoad Plan",
        read_only_hint=True,
        destructive_hint=False,
        open_world_hint=True,
    )
)
async def get_trainerroad_plan(  # pylint: disable=too-many-locals
    start_date: str = "", days: int = 2, include_raw: bool = False
) -> str:
    """Read the owner's planned TrainerRoad workouts with TrainerRoad's own labels.

    Returns JSON: for each planned workout its zone (Endurance, Tempo, SweetSpot,
    Threshold, VO2Max, Anaerobic, Sprint), workout profile, workout level, the
    athlete's current level in that zone and the gap, TrainerRoad's
    AI Predicted Difficulty (difficulty: Easy / Moderate / Hard / Very Hard /
    Max Effort, with the raw difficulty_rating code, and difficulty_odds_pct: the
    percentages behind it, including Fail), duration, TSS, IF, goal
    and description; plus the athlete's levels per zone and Red Light / Green
    Light rows for the window (status "yellow" = Recovery Recommended). A workout
    already ridden today is no longer listed by TrainerRoad. Read-only.

    Args:
        start_date: First day YYYY-MM-DD (default: today in the athlete's time zone)
        days: Number of days from start_date, 1-14 (default 2: today and tomorrow)
        include_raw: Also return the raw planned-activity payloads (credentials and
            links removed), for checking field names
    """
    if current_user_credentials() is not None:
        return json.dumps({"error": "TrainerRoad data is available to the server owner only"})
    if start_date:
        try:
            date.fromisoformat(start_date)
        except ValueError:
            return json.dumps({"error": "start_date must be YYYY-MM-DD"})
    days = max(1, min(int(days or 2), 14))
    try:
        async with httpx.AsyncClient(
            timeout=_TIMEOUT, transport=_transport, headers={"user-agent": _USER_AGENT}
        ) as client:
            await _ensure_session(client)
            start = date.fromisoformat(start_date) if start_date else _today()
            end = start + timedelta(days=days - 1)
            mid = _Session.member_id
            # The timeline's end bound is read inclusively; ask through the next day and trim.
            timeline, levels_raw = await asyncio.gather(
                _request(
                    client,
                    f"/app/api/react-calendar/{mid}/timeline?start={start}&end={end + timedelta(days=1)}",
                ),
                _request(client, f"/app/api/career/{mid}/levels"),
            )
            levels = _levels(levels_raw)
            stubs = [
                s
                for s in (_get(timeline, "plannedActivities") or [])
                if (d := _date(_get(s, "date"))) and str(start) <= d <= str(end)
            ]
            ids = [str(_get(s, "id")) for s in stubs if _get(s, "id") is not None]
            details: list[Any] = []
            if ids:
                got = await _request(
                    client,
                    f"/app/api/react-calendar/{mid}/planned-activities",
                    headers={"ids": ",".join(ids[:100])},
                )
                details = got if isinstance(got, list) else []
            wids = {
                wid
                for d in details
                if isinstance(d, dict)
                and (wid := _get(_get(d, "workout") or _get(d, "idealWorkout") or {}, "id"))
            }
            got_s = await asyncio.gather(
                *(
                    _request(client, f"/app/api/workouts/{wid}/summary?withDifficultyRating=true")
                    for wid in wids
                ),
                return_exceptions=True,
            )
            summaries = {
                wid: r
                for wid, r in zip(wids, got_s, strict=True)
                if not isinstance(r, BaseException)
            }
    except (TrainerRoadError, httpx.HTTPError) as e:
        return json.dumps({"error": str(e) or e.__class__.__name__})

    workouts = [_workout_row(d, levels, summaries) for d in details if isinstance(d, dict)]
    workouts.sort(key=lambda r: r.get("date") or "")
    rlgl = [
        {
            "date": d,
            "status": RLGL.get(c) if isinstance(c := _get(r, "color"), int) else None,
            "color": c,
            "source": _get(r, "source"),
        }
        for r in (_get(timeline, "rlGlStatuses") or [])
        if (d := _date(_get(r, "date"))) and str(start) <= d <= str(end)
    ]
    out: dict[str, Any] = {
        "start": str(start),
        "end": str(end),
        "workouts": workouts,
        "levels": {ZONES.get(k, str(k)): v for k, v in sorted(levels.items())},
        "red_light_green_light": rlgl,
    }
    if include_raw:
        out["raw"] = {
            "planned_activities": _sanitize(details),
            "workout_summaries": _sanitize(list(summaries.values())),
        }
    return json.dumps(out, ensure_ascii=False)
