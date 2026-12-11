"""
Benchmark-workout (定点) comparison tool for Intervals.icu.

``get_benchmark_comparison`` finds the activities carrying a tag, fetches them
with their intervals, and hands them to the pure functions in
``utils/benchmark_compare.py``. All arithmetic happens there; the LLM only
interprets the returned numbers.
"""

import json
from datetime import date, datetime
from typing import Any

from mcp.types import ToolAnnotations

from intervals_mcp_server.api.client import make_intervals_request
from intervals_mcp_server.config import get_config
from intervals_mcp_server.utils.benchmark_compare import (
    DEFAULT_MIN_WORK_SECS,
    compute_benchmark_comparison,
    normalize_tag,
)
from intervals_mcp_server.utils.coach_metrics import JST
from intervals_mcp_server.utils.validation import resolve_athlete_id, validate_date

# Import mcp instance from shared module for tool registration
from intervals_mcp_server.mcp_instance import mcp  # noqa: F401

config = get_config()

DEFAULT_MONTHS = 6
SEARCH_LIMIT = 1000
FETCH_CHUNK = 50


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


def _api_error(result: Any) -> str | None:
    if isinstance(result, dict) and "error" in result:
        return str(result.get("message") or "Unknown error")
    return None


def _default_start(end: date, months: int = DEFAULT_MONTHS) -> date:
    """First day of the month ``months - 1`` months before ``end``'s month."""
    month_index = end.year * 12 + (end.month - 1) - (months - 1)
    return date(month_index // 12, month_index % 12 + 1, 1)


def _summary_day(item: dict[str, Any]) -> date | None:
    local = item.get("start_date_local")
    if isinstance(local, str) and len(local) >= 10:
        try:
            return date.fromisoformat(local[:10])
        except ValueError:
            return None
    return None


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get Benchmark Comparison", read_only_hint=True, destructive_hint=False
    )
)
async def get_benchmark_comparison(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    tag: str,
    start_date: str = "",
    end_date: str = "",
    power_min: float = 0,
    power_max: float = 0,
    min_work_secs: int = DEFAULT_MIN_WORK_SECS,
    exclusions: dict[str, str] | None = None,
    athlete_id: str = "",
    api_key: str = "",
) -> str:
    """Compare the WORK intervals of benchmark sessions (定点) that carry one tag.

    Collects the activities tagged ``tag`` (e.g. ``#定点-SS180``) in the period and
    returns JSON with, for each session, the WORK intervals only (recoveries never
    enter an average): average power, average / max HR, cadence, decoupling,
    duration. Intervals are numbered within each session, and ``by_rep`` lines up
    the 1st intervals of all sessions, the 2nd intervals, and so on, in date order
    with the change from the previous session. ``hr_at_power_trend`` gives the
    time-weighted power and HR per session: with ``power_min``/``power_max`` set
    (ERG, e.g. 180-190 W) only intervals inside that band count, so the HR at the
    same power can be followed over time. ``sessions_per_month`` and
    ``months_without_sessions`` support a monthly table.

    Sessions left out are listed in ``excluded`` with the reason: power set to
    ignored (e.g. the comparison copy of a dual recording), no intervals, no WORK
    interval that qualifies, or listed in ``exclusions``. ``flags`` lists what needs
    a person's judgement (two tagged recordings on one day, indoor recording hotter
    than 28 C) without removing anything. All numbers are computed in code: quote
    them as returned. Interpretation is the caller's.

    Args:
        tag: Activity tag, with or without the leading ``#``.
        start_date: First day, YYYY-MM-DD (optional; defaults to the 1st of the month
            five months before end_date, i.e. six calendar months).
        end_date: Last day, YYYY-MM-DD (optional; defaults to today in JST).
        power_min: Lower edge of the power band in watts (optional; 0 = no band).
        power_max: Upper edge of the power band in watts (optional; 0 = no band).
        min_work_secs: WORK intervals shorter than this are ignored and not numbered
            (default 120; drops lead-in spikes).
        exclusions: Activity ID -> reason for sessions to leave out (equipment fault,
            interrupted lap, hot room). The reason is echoed back in ``excluded``.
        athlete_id: The Intervals.icu athlete ID (optional, defaults to env)
        api_key: The Intervals.icu API key (optional, defaults to env)
    """
    athlete_id_to_use, error_msg = resolve_athlete_id(athlete_id, config.athlete_id)
    if error_msg:
        return _error(error_msg)
    wanted = normalize_tag(tag or "")
    if not wanted:
        return _error("tag is required.")

    try:
        end = date.fromisoformat(validate_date(end_date)) if end_date else datetime.now(JST).date()
        start = date.fromisoformat(validate_date(start_date)) if start_date else _default_start(end)
    except ValueError as exc:
        return _error(str(exc))
    if start > end:
        return _error("start_date must not be after end_date.")

    band: tuple[float, float] | None = None
    if power_min or power_max:
        if power_min <= 0 or power_max <= 0 or power_min > power_max:
            return _error("power_min and power_max must both be positive, min <= max.")
        band = (float(power_min), float(power_max))
    if min_work_secs < 0:
        return _error("min_work_secs must not be negative.")

    base = f"/athlete/{athlete_id_to_use}"
    found = await make_intervals_request(
        url=f"{base}/activities/search",
        api_key=api_key,
        params={"q": f"#{wanted}", "limit": SEARCH_LIMIT},
    )
    search_error = _api_error(found)
    if search_error:
        return _error(f"Error searching tag #{wanted}: {search_error}")

    ids: list[str] = []
    for item in found if isinstance(found, list) else []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        day = _summary_day(item)
        if day is not None and not start <= day <= end:
            continue
        ids.append(str(item["id"]))

    activities: list[dict[str, Any]] = []
    fetch_errors: list[str] = []
    for i in range(0, len(ids), FETCH_CHUNK):
        chunk = ids[i : i + FETCH_CHUNK]
        result = await make_intervals_request(
            url=f"{base}/activities/{','.join(chunk)}",
            api_key=api_key,
            params={"intervals": True},
        )
        message = _api_error(result)
        if message:
            fetch_errors.append(f"{', '.join(chunk)}: {message}")
            continue
        for activity in result if isinstance(result, list) else []:
            if not isinstance(activity, dict):
                continue
            # The search already matched the tag; keep it if the full object omits tags.
            if not isinstance(activity.get("tags"), list):
                activity = {**activity, "tags": [wanted]}
            activities.append(activity)

    payload = compute_benchmark_comparison(
        wanted,
        start,
        end,
        activities,
        power_band=band,
        min_work_secs=float(min_work_secs),
        exclusions=exclusions,
    )
    if fetch_errors:
        payload["data_errors"] = {"activities": fetch_errors}
    return json.dumps(payload, ensure_ascii=False)
