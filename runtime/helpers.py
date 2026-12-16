"""Exact arithmetic and matching a decision module can rely on. Amounts are whole cents."""

import re
from datetime import date


def usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def days_between(start: str, end: str) -> int:
    """Whole calendar days from start to end; the start day is day 0."""
    return (date.fromisoformat(end[:10]) - date.fromisoformat(start[:10])).days


def share(amount: int, part: int, total: int) -> int:
    """amount × part ÷ total, rounded half up to the cent."""
    return (2 * amount * part + total) // (2 * total)


def percent(amount: int, pct: int) -> int:
    """pct percent of amount, rounded half up to the cent."""
    return share(amount, pct, 100)


def best_match(wanted: list[str], names: list[str]) -> int | None:
    """Index of the one name the customer's words fit best; None when nothing or several fit equally."""
    said = {w for text in wanted for w in _words(text)}
    scores = [len(said & _words(name)) / max(len(_words(name)), 1) for name in names]
    top = max(scores, default=0)
    return scores.index(top) if top > 0 and scores.count(top) == 1 else None


def _words(text: str) -> set[str]:
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}
