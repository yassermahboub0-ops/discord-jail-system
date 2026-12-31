"""Parsing and formatting of sentence lengths."""

from __future__ import annotations

import re

UNITS = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
MIN_SECONDS = 60
MAX_SECONDS = 365 * 86400
PERMANENT_WORDS = {"permanent", "perm", "forever", "0"}


class DurationError(ValueError):
    pass


def parse_duration(text: str) -> int:
    """'30m', '24h', '1w 2d', 'permanent' -> seconds (0 means permanent)."""
    cleaned = text.strip().lower().replace(" ", "")
    if cleaned in PERMANENT_WORDS:
        return 0
    if not re.fullmatch(r"([0-9]{1,9}[wdhms])+", cleaned):
        raise DurationError("Use a duration like `30m`, `24h`, `7d`, `1w2d` or `permanent`.")
    total = sum(int(n) * UNITS[u] for n, u in re.findall(r"([0-9]+)([wdhms])", cleaned))
    if total < MIN_SECONDS:
        raise DurationError("The shortest sentence is 1 minute.")
    if total > MAX_SECONDS:
        raise DurationError("The longest timed sentence is 365 days. Use `permanent` instead.")
    return total


def format_duration(seconds: int) -> str:
    if not seconds:
        return "Permanent"
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        value, seconds = divmod(seconds, size)
        if value:
            parts.append(f"{value}{unit}")
    return " ".join(parts)
