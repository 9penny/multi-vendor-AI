"""Subscription budgets. No API keys, account names or prompts are persisted."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import os
import sqlite3
from typing import Any

from mvai.config import get_cache_dir, get_quota_url
from mvai.quota import _percentage

DAY = 86400


def _minutes(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 44640 else None


@dataclass(frozen=True)
class Budget:
    vendor: str
    account: str
    five: float | None
    week: float | None
    reset_five: int | None
    reset_week: int | None
    blocked: bool
    cached: bool
    plan: str | None = None
    review: float | None = None
    long_window: str | None = None

    def public(self):
        return {"5h_pct": self.five, "week_pct": self.week, "reset_5h_in_min": self.reset_five,
                "reset_week_in_min": self.reset_week, "blocked": self.blocked, "cached_only": self.cached,
                "plan_type": self.plan, "code_review_5h_pct": self.review, "long_window": self.long_window}

    def windows(self):
        return {"5h": (self.five, self.reset_five), "week": (self.week, self.reset_week)}


@dataclass(frozen=True)
class Snapshot:
    timestamp: float
    budgets: dict[str, Budget]
    ag_summary: dict[str, Any]


def _budget(vendor: str, group: Any, cached: bool, local: bool = False) -> Budget:
    group = group if isinstance(group, dict) else {}
    pin = os.getenv("MVAI_CODEX_ACCOUNT" if vendor == "gpt" else "MVAI_ANTIGRAVITY_ACCOUNT", "").strip().lower()
    accounts = group.get("accounts")
    rows = [a for a in accounts if isinstance(a, dict)] if isinstance(accounts, list) else []
    if pin:
        rows = [a for a in rows if str(a.get("title", "")).lower() == pin]
    # The healthiest of several CPA accounts need not be the one signed into this CLI.
    ambiguous = not pin and group.get("account_count", 1) != 1
    if ambiguous or ((pin or accounts) and len(rows) != 1):
        return Budget(vendor, "", None, None, None, None, True, cached)
    row = rows[0] if rows else group
    five, week, review = (("five_hour_pct", "weekly_pct", "code_review_5h_pct") if rows else
                          ("best_5h_pct", "best_week_pct", "best_code_review_5h_pct"))
    identity = ("local" if local else get_quota_url(), vendor, row.get("title"), row.get("plan_type"),
                row.get("long_window"))
    key = hashlib.sha256(repr(identity).encode()).hexdigest()
    return Budget(vendor, key, _percentage(row.get(five)), _percentage(row.get(week)),
                  _minutes(row.get("reset_5h_in_min")), _minutes(row.get("reset_week_in_min")),
                  bool(row.get("blocked") or group.get("blocked") or group.get("any_available") is False),
                  cached, row.get("plan_type"), _percentage(row.get(review)), row.get("long_window"))


def budgets(summary: dict, local: bool) -> dict[str, Budget]:
    ag = summary.get("antigravity")
    if not isinstance(ag, dict):
        ag = {}
    cached = bool(summary.get("cached_only"))
    gpt = _budget("gpt", summary.get("codex"), cached)
    gemini = _budget("gemini", ag.get("gemini"), cached and not local, local)
    claude = _budget("claude", ag.get("claude_gpt"), cached and not local, local)
    return {"gpt": gpt, "gemini": gemini, "claude": claude}


def _trend(points, reset):
    """Newest first. Only compare observations within a single uninterrupted window."""
    result = {"samples": len(points), "pp_per_day": None, "exhaust_in_min": None, "lasts_until_reset": None}
    result["observed_24h_pp"] = None
    if len(points) < 3:
        return result
    now, left = points[0]
    start, initial = points[-1]
    if now - start < 3600:
        return result
    rate = (initial - left) / (now - start)
    result["pp_per_day"] = round(rate * DAY, 2)
    if rate > 0:
        minutes = round(left / rate / 60)
        result["exhaust_in_min"] = minutes
        if reset is not None:
            result["lasts_until_reset"] = minutes >= reset
    return result


def _continuous(old, new):
    ts, value, reset = old
    end, left, next_reset = new
    if left > value or end < ts or end - ts > 6 * 3600:
        return False
    if reset is None:
        return True
    deadline = ts + 60 * reset
    return deadline > end and (next_reset is None or abs(deadline - end - 60 * next_reset) <= 120)


def _measure(db, budget, now, before, task):
    result = {}
    for name, (pct, reset) in budget.windows().items():
        result[name] = _trend([], None)
        if pct is None or budget.cached or not budget.account:
            continue
        key = (budget.account, name)
        point = (now, pct, reset)
        db.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?)", (*key, *point))
        history = db.execute("SELECT stamp,pct,reset FROM samples WHERE account=? AND window=? "
                             "AND stamp BETWEEN ? AND ? ORDER BY stamp DESC", (*key, now-DAY, now))
        rows = list(history)
        current_span = len(rows)
        used = 0.0
        comparisons = 0
        for index, (new, old) in enumerate(zip(rows, rows[1:]), start=1):
            if _continuous(old, new):
                used += old[1] - new[1]
                comparisons += 1
            else:
                current_span = min(current_span, index)
        result[name] = _trend([(ts, v) for ts, v, _ in rows[:current_span]], reset)
        if comparisons:
            result[name]["observed_24h_pp"] = round(used, 3)
        if task and before:
            old = before.budgets[budget.vendor]
            prev, old_reset = old.windows()[name]
            if (not old.cached and old.account == budget.account and prev is not None
                    and _continuous((before.timestamp, prev, old_reset), point)):
                db.execute("INSERT INTO intervals VALUES (?,?,?,?,?,?)",
                           (*key, before.timestamp, now, task, prev-pct))
    result["tasks"] = {}
    for task_name, window, count, average in db.execute(
            # Only isolated intervals can be attributed to one task. A later
            # completion may invalidate an earlier one. Never apportion overlaps.
            """SELECT task,window,count(*),avg(cost) FROM intervals AS i
               WHERE account=? AND NOT EXISTS (
                   SELECT 1 FROM intervals AS j WHERE i.account=j.account AND i.window=j.window
                   AND i.rowid!=j.rowid AND i.start<j.stamp AND j.start<i.stamp)
               GROUP BY task,window""",
            (budget.account,)):
        item = result["tasks"].setdefault(task_name, {})
        item[window+"_pp"] = round(average, 3)
        item[window+"_samples"] = count
    return result


def measure(snapshot: Snapshot, before: Snapshot | None = None, vendor: str | None = None,
            task: str | None = None) -> dict:
    now = snapshot.timestamp
    root = get_cache_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "usage.sqlite3"
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS samples (account TEXT, window TEXT, stamp REAL, pct REAL, "
                   "reset INTEGER, PRIMARY KEY(account,window,stamp))")
        # Pre-upgrade costs have no start time. Do not mix them with attributable samples.
        db.execute("CREATE TABLE IF NOT EXISTS intervals (account TEXT, window TEXT, start REAL, "
                   "stamp REAL, task TEXT, cost REAL)")
        db.execute("CREATE INDEX IF NOT EXISTS interval_idx ON intervals(account,window,stamp)")
        db.execute("DELETE FROM samples WHERE stamp < ?", (now-30*DAY,))
        db.execute("DELETE FROM intervals WHERE stamp < ?", (now-30*DAY,))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='costs'").fetchone():
            db.execute("DELETE FROM costs WHERE stamp < ?", (now-30*DAY,))
        return {name: _measure(db, b, now, before, task if name == vendor else None)
                for name, b in snapshot.budgets.items()}


def recommend(current, usage, gate):
    def state(b):
        values = b.windows()
        if b.cached or b.blocked or all(v is None for v, _ in values.values()):
            return "unavailable"
        if any(v is not None and v <= 10 for v, _ in values.values()):
            return "reserve"
        for window, (pct, reset) in values.items():
            if pct is None or (reset is not None and 0 < reset <= 10):
                continue
            history = usage.get(b.vendor, {})
            cost = history.get("tasks", {}).get("code", {})
            estimate = cost.get(window+"_pp", 0) if cost.get(window+"_samples", 0) >= 3 else 0
            forecast = history.get(window, {})
            short_runway = (reset is None and pct <= 30 and forecast.get("exhaust_in_min") is not None
                            and forecast["exhaust_in_min"] <= 180)
            if pct <= max(15, 10 + estimate) or short_runway or forecast.get("lasts_until_reset") is False:
                return "conserve"
        return "ready"

    states = {name: state(current[name]) for name in ("gpt", "gemini")}
    # Preference order breaks ties, without equating percentages across subscriptions.
    order = [name for level in ("ready", "conserve") for name in states if states[name] == level]
    return {"code": order[0] if order else None, "review": order[1] if len(order) > 1 else None,
            "ui": "claude" if gate.allowed and not current["claude"].cached else "confirm",
            "states": states}
