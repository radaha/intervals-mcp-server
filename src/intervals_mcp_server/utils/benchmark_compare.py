"""
Pure (no I/O) arithmetic behind ``get_benchmark_comparison``.

A benchmark workout (定点) is a repeatable effort the athlete marks with an
Intervals.icu tag. Only the WORK intervals are compared: each one gets its
number within the session (1st, 2nd, ...), so the 1st intervals of all sessions
are lined up together, the 2nd together, and so on. For indoor ERG sessions the
power is fixed by the trainer, so the heart rate at the same power band is the
signal worth following over time.

Everything here is arithmetic and filtering. Interpreting the numbers (fatigue,
heat, fitness) is left to the caller.
"""

from datetime import date
from typing import Any

from intervals_mcp_server.utils.coach_metrics import activity_local_date

DEFAULT_MIN_WORK_SECS = 120
# Indoor sessions recorded above this temperature are flagged (not removed):
# head-unit temperature is only a proxy for room temperature.
HOT_INDOOR_TEMP_C = 28.0


def normalize_tag(tag: str) -> str:
    """Tag as Intervals.icu stores it (no leading ``#``, surrounding spaces removed)."""
    return tag.strip().lstrip("#").strip()


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _get(row: dict[str, Any] | None, key: str) -> float | None:
    return None if row is None else row.get(key)


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


def _diff(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None:
        return None
    return round(current - previous, 1)


def is_indoor(activity: dict[str, Any]) -> bool:
    if activity.get("trainer") is True:
        return True
    kind = str(activity.get("type") or "").lower()
    device = str(activity.get("device_name") or "").lower().replace("_", "")
    return kind.startswith("virtual") or "zwift" in device or "trainerroad" in device


def has_tag(activity: dict[str, Any], tag: str) -> bool:
    tags = activity.get("tags")
    if not isinstance(tags, list):
        return False
    wanted = normalize_tag(tag)
    return any(isinstance(t, str) and normalize_tag(t) == wanted for t in tags)


def _interval_secs(interval: dict[str, Any]) -> float | None:
    for key in ("moving_time", "elapsed_time"):
        value = _num(interval.get(key))
        if value is not None and value > 0:
            return value
    return None


def _rpe(activity: dict[str, Any]) -> float | None:
    for key in ("icu_rpe", "perceived_exertion"):
        value = _num(activity.get(key))
        if value is not None and value > 0:
            return value
    return None


def _work_row(interval: dict[str, Any], number: int) -> dict[str, Any]:
    return {
        "rep": number,
        "secs": _round(_interval_secs(interval), 0),
        "avg_watts": _round(_num(interval.get("average_watts"))),
        "avg_hr": _round(_num(interval.get("average_heartrate"))),
        "max_hr": _round(_num(interval.get("max_heartrate"))),
        "avg_cadence": _round(_num(interval.get("average_cadence"))),
        "decoupling_pct": _round(_num(interval.get("decoupling"))),
        "distance_m": _round(_num(interval.get("distance")), 0),
        "elevation_gain_m": _round(_num(interval.get("total_elevation_gain")), 0),
    }


def _in_band(watts: float | None, band: tuple[float, float] | None) -> bool:
    if band is None:
        return True
    if watts is None:
        return False
    return band[0] <= watts <= band[1]


def _session_exclusion(activity: dict[str, Any], manual: dict[str, str]) -> str | None:
    """Reason the whole session is left out of the comparison, or None."""
    activity_id = str(activity.get("id") or "")
    if activity_id in manual:
        return f"指定により除外: {manual[activity_id] or '理由の記載なし'}"
    if activity.get("icu_ignore_power") is True:
        return "パワーが無視設定（icu_ignore_power）。デュアルレコードの比較用記録などのため"
    if not isinstance(activity.get("icu_intervals"), list):
        return "区間データがない（解析前、または取得できなかった）"
    return None


def _work_intervals(
    activity: dict[str, Any], min_secs: float, band: tuple[float, float] | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Kept and dropped WORK intervals of one session, numbered in ride order.

    Numbering counts every WORK interval at least ``min_secs`` long, before the
    power-band filter, so the 2nd interval stays "2nd" even if the 1st falls
    outside the band.
    """
    intervals = [
        iv
        for iv in activity.get("icu_intervals") or []
        if isinstance(iv, dict) and str(iv.get("type") or "").upper() == "WORK"
    ]
    intervals.sort(key=lambda iv: _num(iv.get("start_index")) or 0.0)
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    number = 0
    for iv in intervals:
        secs = _interval_secs(iv)
        if secs is None or secs < min_secs:
            dropped.append(
                {
                    "rep": None,
                    "secs": _round(secs, 0),
                    "avg_watts": _round(_num(iv.get("average_watts"))),
                    "reason": f"{int(min_secs)}秒未満のWORK区間",
                }
            )
            continue
        number += 1
        row = _work_row(iv, number)
        if row["avg_watts"] is None:
            dropped.append({**row, "reason": "パワーの記録がない"})
        elif not _in_band(row["avg_watts"], band):
            assert band is not None
            dropped.append({**row, "reason": f"平均パワーが帯（{band[0]:g}〜{band[1]:g}W）の外"})
        else:
            kept.append(row)
    return kept, dropped


def _time_weighted(rows: list[dict[str, Any]], key: str) -> float | None:
    total = 0.0
    weight = 0.0
    for row in rows:
        value = row.get(key)
        secs = row.get("secs")
        if value is None or not secs:
            continue
        total += float(value) * float(secs)
        weight += float(secs)
    return round(total / weight, 1) if weight else None


def _month_keys(start: date, end: date) -> list[str]:
    keys: list[str] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        keys.append(f"{year:04d}-{month:02d}")
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return keys


def compute_benchmark_comparison(  # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
    tag: str,
    start: date,
    end: date,
    activities: list[dict[str, Any]],
    *,
    power_band: tuple[float, float] | None = None,
    min_work_secs: float = DEFAULT_MIN_WORK_SECS,
    exclusions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Line up the WORK intervals of every session carrying ``tag``.

    ``activities`` are full activity objects with ``icu_intervals``. Sessions
    outside ``start``..``end`` or without the tag are ignored silently (they
    were never candidates); sessions that carry the tag but cannot be compared
    are returned in ``excluded`` with the reason.
    """
    manual = {str(k): str(v) for k, v in (exclusions or {}).items()}
    wanted = normalize_tag(tag)

    candidates: list[tuple[date, dict[str, Any]]] = []
    for activity in activities:
        if not has_tag(activity, wanted):
            continue
        day = activity_local_date(activity)
        if day is None or not start <= day <= end:
            continue
        candidates.append((day, activity))
    candidates.sort(key=lambda item: (item[0], str(item[1].get("start_date_local") or "")))

    sessions: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    flags: list[dict[str, Any]] = []
    per_day: dict[str, int] = {}

    for day, activity in candidates:
        day_str = day.isoformat()
        base: dict[str, Any] = {
            "activity_id": str(activity.get("id") or ""),
            "date": day_str,
            "name": activity.get("name"),
        }
        per_day[day_str] = per_day.get(day_str, 0) + 1
        reason = _session_exclusion(activity, manual)
        if reason:
            excluded.append({**base, "reason": reason})
            continue
        kept, dropped = _work_intervals(activity, min_work_secs, power_band)
        if not kept:
            excluded.append(
                {
                    **base,
                    "reason": "比較できるWORK区間がない",
                    "dropped_intervals": dropped,
                }
            )
            continue
        indoor = is_indoor(activity)
        temp = _num(activity.get("average_temp"))
        session = {
            **base,
            "month": day_str[:7],
            "environment": "indoor" if indoor else "outdoor",
            "device": activity.get("device_name"),
            "rpe": _rpe(activity),
            "feel": _num(activity.get("feel")),
            "recorded_temp_c": _round(temp),
            "work_intervals": kept,
            "dropped_intervals": dropped,
            "work_avg_watts": _time_weighted(kept, "avg_watts"),
            "work_avg_hr": _time_weighted(kept, "avg_hr"),
            "work_secs": sum(float(r["secs"] or 0) for r in kept),
        }
        sessions.append(session)
        if indoor and temp is not None and temp > HOT_INDOOR_TEMP_C:
            flags.append(
                {
                    **base,
                    "flag": f"屋内で記録温度が{HOT_INDOOR_TEMP_C:g}℃超（{temp:g}℃）。"
                    "室温か確認し、該当すれば exclusions で外す",
                }
            )

    for day_str, count in per_day.items():
        if count > 1:
            flags.append(
                {
                    "date": day_str,
                    "flag": f"同じ日に同じタグの記録が{count}件。"
                    "デュアルレコードなら片方を外す（本数の番号は記録ごとに振っている）",
                }
            )

    # 1st intervals together, 2nd together, ... each in date order with the
    # change from the previous session's interval of the same number.
    by_rep: dict[int, list[dict[str, Any]]] = {}
    for session in sessions:
        for row in session["work_intervals"]:
            by_rep.setdefault(row["rep"], []).append(
                {
                    "date": session["date"],
                    "activity_id": session["activity_id"],
                    "environment": session["environment"],
                    **{k: v for k, v in row.items() if k != "rep"},
                }
            )
    reps_out: list[dict[str, Any]] = []
    for rep in sorted(by_rep):
        rows = by_rep[rep]
        previous: dict[str, Any] | None = None
        for row in rows:
            row["diff_watts"] = _diff(row["avg_watts"], _get(previous, "avg_watts"))
            row["diff_hr"] = _diff(row["avg_hr"], _get(previous, "avg_hr"))
            previous = row
        reps_out.append({"rep": rep, "sessions": rows})

    # Heart rate at the same power, session by session (the ERG view).
    hr_trend: list[dict[str, Any]] = []
    previous_point: dict[str, Any] | None = None
    for session in sessions:
        point = {
            "date": session["date"],
            "activity_id": session["activity_id"],
            "environment": session["environment"],
            "intervals": len(session["work_intervals"]),
            "avg_watts": session["work_avg_watts"],
            "avg_hr": session["work_avg_hr"],
            "diff_watts": _diff(session["work_avg_watts"], _get(previous_point, "avg_watts")),
            "diff_hr": _diff(session["work_avg_hr"], _get(previous_point, "avg_hr")),
        }
        hr_trend.append(point)
        previous_point = point
    first_last: dict[str, Any] | None = None
    if len(hr_trend) >= 2:
        first, last = hr_trend[0], hr_trend[-1]
        first_last = {
            "from": first["date"],
            "to": last["date"],
            "diff_watts": _diff(last["avg_watts"], first["avg_watts"]),
            "diff_hr": _diff(last["avg_hr"], first["avg_hr"]),
        }

    months = _month_keys(start, end)
    counts = dict.fromkeys(months, 0)
    for session in sessions:
        counts[session["month"]] = counts.get(session["month"], 0) + 1

    unused_exclusions = sorted(set(manual) - {str(a.get("id") or "") for _, a in candidates})

    return {
        "tag": wanted,
        "period": {"start": start.isoformat(), "end": end.isoformat()},
        "power_band_watts": list(power_band) if power_band else None,
        "min_work_secs": min_work_secs,
        "counts": {
            "tagged_in_period": len(candidates),
            "compared": len(sessions),
            "excluded": len(excluded),
        },
        "sessions": sessions,
        "by_rep": reps_out,
        "hr_at_power_trend": {
            "note": "power_band を指定したときは帯の中のWORK区間だけの時間加重平均"
            if power_band
            else "全WORK区間の時間加重平均（power_band を指定すると同じ帯どうしになる）",
            "points": hr_trend,
            "first_to_last": first_last,
        },
        "sessions_per_month": [{"month": m, "sessions": counts[m]} for m in months],
        "months_without_sessions": [m for m in months if counts[m] == 0],
        "excluded": excluded,
        "flags": flags,
        "unused_exclusions": unused_exclusions,
    }
