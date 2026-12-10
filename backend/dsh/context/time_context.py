"""Time and working-directory prompt context builders.

Counterpart of ``packages/context/time-context/src/{index,timestamp}.ts`` and
workspace environment context sections.
"""

from __future__ import annotations

import os
import platform
import sys
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

__all__ = [
    "build_time_context",
    "build_working_directory_context",
    "format_duration",
    "format_timestamp",
]


def _resolve_tz(time_zone: str | None) -> tzinfo | None:
    """Resolve an optional time zone name without requiring ``tzdata`` for UTC/offsets."""
    if not time_zone:
        return None
    upper = time_zone.strip().upper()
    if upper in ("UTC", "ETC/UTC", "GMT", "Z"):
        return timezone.utc
    if len(upper) == 6 and upper[0] in ("+", "-") and upper[3] == ":":
        try:
            hours = int(upper[1:3])
            minutes = int(upper[4:6])
            delta = timedelta(hours=hours, minutes=minutes)
            return timezone(delta if upper[0] == "+" else -delta)
        except ValueError:
            pass
    return ZoneInfo(time_zone)


def _coerce_datetime(now: datetime | int | float | None, time_zone: str | None) -> tuple[datetime, str]:
    """Normalize a timestamp input into a timezone-aware ``datetime`` and zone label."""
    tz = _resolve_tz(time_zone)
    if now is None:
        dt = datetime.now(tz) if tz is not None else datetime.now().astimezone()
    elif isinstance(now, datetime):
        if now.tzinfo is None:
            dt = now.replace(tzinfo=tz or timezone.utc)
        else:
            dt = now.astimezone(tz) if tz is not None else now
    elif isinstance(now, (int, float)):
        # Treat values above 10^11 as Unix epoch milliseconds (matching JS Date.now()).
        seconds = float(now) / 1000.0 if abs(now) >= 100_000_000_000 else float(now)
        dt = datetime.fromtimestamp(seconds, tz=tz or timezone.utc)
        if tz is None:
            dt = dt.astimezone()
    else:
        raise TypeError(f"time-context: unsupported timestamp type {type(now).__name__}")

    if time_zone:
        zone_label = time_zone
    else:
        tzinfo = dt.tzinfo
        zone_key = getattr(tzinfo, "key", None)
        zone_label = str(zone_key) if zone_key else (dt.tzname() or "UTC")
    return dt, zone_label


def format_duration(elapsed_ms: int | float) -> str:
    """Format a non-negative millisecond span as compact whole-second units.

    1:1 port of ``formatDuration`` in ``packages/context/time-context/src/index.ts``.

    :param elapsed_ms: elapsed duration in milliseconds; negative values clamp to 0.
    :returns: compact duration text such as ``"2h 15m 4s"`` or ``"0s"``.
    """
    total_seconds = int(max(0, elapsed_ms) // 1000)
    days, rem = divmod(total_seconds, 86_400)
    hours, rem = divmod(rem, 3_600)
    minutes, seconds = divmod(rem, 60)
    parts: list[str] = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)


def format_timestamp(now: datetime | int | float | None = None, *, time_zone: str | None = None) -> str:
    """Format one instant as ``YYYY-MM-DDTHH:MM:SS±HH:MM[Zone]``.

    Matches ``packages/context/time-context/src/timestamp.ts``.

    :param now: ``datetime``, Unix epoch seconds/milliseconds, or ``None`` for now.
    :param time_zone: optional IANA time zone name such as ``"UTC"`` or ``"Asia/Shanghai"``.
    :returns: formatted ISO-shaped timestamp with numeric offset and zone label.
    """
    dt, zone_label = _coerce_datetime(now, time_zone)
    offset = dt.utcoffset()
    if offset is None:
        offset_str = "+00:00"
    else:
        total_minutes = int(offset.total_seconds() // 60)
        sign = "+" if total_minutes >= 0 else "-"
        abs_minutes = abs(total_minutes)
        oh, om = divmod(abs_minutes, 60)
        offset_str = f"{sign}{oh:02d}:{om:02d}"
    return f"{dt:%Y-%m-%dT%H:%M:%S}{offset_str}[{zone_label}]"


def build_time_context(
    now: datetime | int | float | None = None,
    *,
    time_zone: str | None = None,
    turn: int | None = None,
    step: int | None = None,
    elapsed_ms: int | float | None = None,
) -> str:
    """Build the time context prompt section text.

    When ``turn`` and ``step`` are supplied, formats the per-step ``time-context``
    reading matching ``packages/context/time-context/src/index.ts``. Otherwise
    formats a concise current-time prompt section suitable for system or
    developer context.

    :param now: ``datetime``, Unix epoch seconds/milliseconds, or ``None`` for now.
    :param time_zone: optional IANA time zone name.
    :param turn: optional turn index for step-level readings.
    :param step: optional step index for step-level readings.
    :param elapsed_ms: optional elapsed milliseconds since preceding reading.
    :returns: rendered prompt section text.
    """
    dt, zone_label = _coerce_datetime(now, time_zone)
    timestamp = format_timestamp(dt, time_zone=time_zone)
    if turn is not None and step is not None:
        elapsed_text = "unavailable" if elapsed_ms is None else format_duration(elapsed_ms)
        baseline = "model-visible message" if step == 1 else "step context"
        return (
            f"Time sampled while preparing turn {turn}, step {step}: {timestamp}\n"
            f"Elapsed since the preceding {baseline}: {elapsed_text}."
        )
    weekday = dt.strftime("%A")
    return (
        f"Current time: {timestamp} ({weekday})\n"
        f"Date: {dt:%Y-%m-%d}\n"
        f"Time zone: {zone_label}"
    )


def _detect_git_info(directory: Path) -> tuple[Path, str | None] | None:
    """Locate the enclosing git repository root and current branch without subprocesses."""
    current = directory
    while True:
        git_marker = current / ".git"
        if git_marker.exists():
            branch: str | None = None
            head_path: Path | None = None
            if git_marker.is_dir():
                head_path = git_marker / "HEAD"
            elif git_marker.is_file():
                try:
                    pointer = git_marker.read_text(encoding="utf-8").strip()
                    if pointer.startswith("gitdir:"):
                        git_dir = Path(pointer[len("gitdir:") :].strip())
                        if not git_dir.is_absolute():
                            git_dir = (current / git_dir).resolve()
                        head_path = git_dir / "HEAD"
                except OSError:
                    head_path = None
            if head_path is not None and head_path.is_file():
                try:
                    head_text = head_path.read_text(encoding="utf-8").strip()
                    if head_text.startswith("ref: refs/heads/"):
                        branch = head_text[len("ref: refs/heads/") :]
                    elif head_text.startswith("ref: "):
                        branch = head_text[len("ref: ") :]
                    elif head_text:
                        branch = head_text[:12]
                except OSError:
                    branch = None
            return current, branch
        parent = current.parent
        if parent == current:
            return None
        current = parent


def build_working_directory_context(cwd: Path | str | None) -> str:
    """Build the working-directory prompt section text.

    :param cwd: session working directory; falls back to ``os.getcwd()`` when ``None``.
    :returns: rendered prompt section describing the working directory, platform,
        and enclosing git repository (if any).
    """
    resolved = Path(cwd if cwd else os.getcwd()).expanduser().resolve()
    lines = [
        f"Working directory: {resolved}",
        f"Platform: {platform.system() or sys.platform} ({sys.platform})",
    ]
    if resolved.is_dir():
        git_info = _detect_git_info(resolved)
        if git_info is not None:
            git_root, branch = git_info
            branch_suffix = f" (branch: {branch})" if branch else ""
            lines.append(f"Git repository root: {git_root}{branch_suffix}")
    return "\n".join(lines)
