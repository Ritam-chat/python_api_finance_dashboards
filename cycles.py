"""Pure billing-cycle and due-date functions (IST calendar dates)."""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_DUE_RULE: Dict[str, Any] = {"type": "OFFSET_DAYS", "days": 14}


def parse_ist_date(value: str | date | datetime) -> date:
    """Convert an ISO timestamp or YYYY-MM-DD string to an IST calendar date."""
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=IST)
        return dt.astimezone(IST).date()
    if isinstance(value, date):
        return value

    raw = value.strip()
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        return date.fromisoformat(raw)

    normalized = raw.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(IST).date()
    except ValueError:
        for fmt in ("%d/%m/%y %I:%M %p", "%d-%m-%y %H:%M:%S", "%d/%m/%Y %I:%M %p", "%d-%m-%Y %H:%M:%S"):
            try:
                return datetime.strptime(raw, fmt).date()
            except ValueError:
                continue
        raise


def clamp_day(year: int, month: int, day: int) -> int:
    """Clamp day-of-month to the number of days in (year, month)."""
    _, max_day = calendar.monthrange(year, month)
    return max(1, min(day, max_day))


def statement_date(year: int, month: int, statement_day: int) -> date:
    """Return the clamped statement date for a given year and month."""
    return date(year, month, clamp_day(year, month, statement_day))


def _prev_month(year: int, month: int) -> Tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _next_month(year: int, month: int) -> Tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def cycle_for(
    txn_date: str | date | datetime,
    statement_day: int,
    cutoff_shift_days: int = 0,
) -> Dict[str, str]:
    """Return inclusive {start, end} YYYY-MM-DD strings for the cycle containing txn_date."""
    d = parse_ist_date(txn_date) + timedelta(days=cutoff_shift_days)
    s_this = statement_date(d.year, d.month, statement_day)
    if d <= s_this:
        end = s_this
    else:
        ny, nm = _next_month(d.year, d.month)
        end = statement_date(ny, nm, statement_day)

    py, pm = _prev_month(end.year, end.month)
    prev_end = statement_date(py, pm, statement_day)
    start = prev_end + timedelta(days=1)
    return {"start": start.isoformat(), "end": end.isoformat()}


def due_date_for(cycle_end: str | date, due_rule: Optional[Dict[str, Any]] = None) -> str:
    """Compute the due date (YYYY-MM-DD) for a cycle end date and dueRule."""
    end = parse_ist_date(cycle_end)
    rule = due_rule or DEFAULT_DUE_RULE
    rule_type = rule.get("type", "OFFSET_DAYS")

    if rule_type == "OFFSET_DAYS":
        days = int(rule.get("days", 14))
        return (end + timedelta(days=days)).isoformat()

    if rule_type == "FIXED_DAY":
        target_day = int(rule.get("day", 1))
        same_month = statement_date(end.year, end.month, target_day)
        if same_month > end:
            return same_month.isoformat()
        ny, nm = _next_month(end.year, end.month)
        return statement_date(ny, nm, target_day).isoformat()

    raise ValueError(f"Unsupported dueRule type: {rule_type}")


def effective_billing_rule(
    billing_entries: List[Dict[str, Any]],
    cycle_end: str | date,
) -> Optional[Dict[str, Any]]:
    """Pick the billing entry with the greatest effectiveFromStatementDate <= cycle_end."""
    if not billing_entries:
        return None
    end_iso = parse_ist_date(cycle_end).isoformat()
    eligible = [
        entry
        for entry in billing_entries
        if entry.get("effectiveFromStatementDate", "") <= end_iso
    ]
    if not eligible:
        return sorted(billing_entries, key=lambda e: e.get("effectiveFromStatementDate", ""))[0]
    return max(eligible, key=lambda e: e.get("effectiveFromStatementDate", ""))


def statement_id_for(card_id: str, cycle_end: str | date) -> str:
    """Return canonical statement doc ID: {cardId}_{YYYY-MM}."""
    end_iso = parse_ist_date(cycle_end).isoformat()
    return f"{card_id}_{end_iso[:7]}"


def recent_cycles(
    statement_day: int,
    due_rule: Optional[Dict[str, Any]] = None,
    count: int = 6,
    as_of: Optional[str | date | datetime] = None,
    cutoff_shift_days: int = 0,
) -> List[Dict[str, str]]:
    """Return `count` cycles ending with the current cycle as of `as_of` (IST today by default)."""
    today = parse_ist_date(as_of) if as_of is not None else datetime.now(IST).date()
    current = cycle_for(today, statement_day, cutoff_shift_days=cutoff_shift_days)
    end = date.fromisoformat(current["end"])

    results: List[Dict[str, str]] = []
    for _ in range(max(1, count)):
        py, pm = _prev_month(end.year, end.month)
        prev_end = statement_date(py, pm, statement_day)
        start = prev_end + timedelta(days=1)
        results.append(
            {
                "cycleStart": start.isoformat(),
                "cycleEnd": end.isoformat(),
                "dueDate": due_date_for(end, due_rule),
            }
        )
        end = prev_end
    return results
