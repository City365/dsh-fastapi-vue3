"""Scheduled follow-ups, one-shot timers, and 5-field cron matching.

1:1 port of ``packages/schedule``: persists schedules in ``<home>/schedules.json``,
provides a pure-stdlib 5-field cron matcher supporting ``*``, ``*/n``, ``a-b``,
``a-b/n``, and ``a,b``, dispatches async callbacks when due, and exposes the
``schedule_task`` tool.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from dsh.contracts import HarnessError, ToolDefinition, ToolRunContext

__all__ = [
    "ScheduleCallback",
    "ScheduleManager",
    "ScheduleRecord",
    "ScheduleStatus",
    "ScheduleTaskTool",
    "cron_matches",
    "next_cron_time",
    "validate_cron",
]

ScheduleStatus = Literal["active", "paused", "completed"]
ScheduleTargetKind = Literal["session", "new", "new_once"]
ScheduleCallback = Callable[["ScheduleRecord"], Awaitable[Any]]

MAX_DELIVERY_HISTORY = 100
RUN_NOW_INTERVAL_MS = 60_000


@dataclass
class ScheduleDeliveryReceipt:
    """Durable record of one acknowledged delivery of a scheduled reminder."""

    messageId: str
    targetSessionId: str
    scheduledAt: int
    deliveredAt: int
    prompt: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "messageId": self.messageId,
            "targetSessionId": self.targetSessionId,
            "scheduledAt": self.scheduledAt,
            "deliveredAt": self.deliveredAt,
            "prompt": self.prompt,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ScheduleDeliveryReceipt":
        return cls(
            messageId=str(raw.get("messageId", "")),
            targetSessionId=str(raw.get("targetSessionId", "")),
            scheduledAt=int(raw.get("scheduledAt", 0)),
            deliveredAt=int(raw.get("deliveredAt", 0)),
            prompt=raw.get("prompt") if isinstance(raw.get("prompt"), str) else None,
        )

_FIELD_BOUNDS: tuple[tuple[str, int, int], ...] = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day_of_month", 1, 31),
    ("month", 1, 12),
    ("day_of_week", 0, 7),
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _parse_cron_field(token: str, *, name: str, minimum: int, maximum: int, is_dow: bool = False) -> set[int]:
    """Expand a single 5-field cron token into its matched integer set."""
    if not token:
        raise HarnessError(f"empty cron {name} field", "INVALID_CRON")
    values: set[int] = set()
    for part in token.split(","):
        if not part:
            raise HarnessError(f'invalid cron {name} list "{token}"', "INVALID_CRON")
        step = 1
        base = part
        if "/" in part:
            pieces = part.split("/")
            if len(pieces) != 2 or not pieces[1].isdigit():
                raise HarnessError(f'invalid cron step "{part}" in {name}', "INVALID_CRON")
            base, step_str = pieces
            step = int(step_str)
            if step <= 0:
                raise HarnessError(f'cron step must be positive in "{part}"', "INVALID_CRON")

        if base == "*":
            start, end = minimum, (6 if is_dow else maximum)
        elif "-" in base:
            bounds = base.split("-")
            if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                raise HarnessError(f'invalid cron range "{base}" in {name}', "INVALID_CRON")
            start, end = int(bounds[0]), int(bounds[1])
            if start < minimum or end > maximum or start > end:
                raise HarnessError(f'cron range "{base}" out of bounds [{minimum}, {maximum}]', "INVALID_CRON")
        else:
            if not base.isdigit():
                raise HarnessError(f'invalid cron value "{base}" in {name}', "INVALID_CRON")
            val = int(base)
            if val < minimum or val > maximum:
                raise HarnessError(f'cron value "{val}" out of bounds [{minimum}, {maximum}]', "INVALID_CRON")
            if "/" in part:
                start, end = val, (6 if is_dow else maximum)
            else:
                values.add(0 if (is_dow and val == 7) else val)
                continue

        for v in range(start, end + 1, step):
            values.add(0 if (is_dow and v == 7) else v)

    return values


def _compile_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    parts = expr.strip().split()
    if len(parts) != 5:
        raise HarnessError(
            f'cron expression "{expr}" must have exactly 5 fields',
            "INVALID_CRON",
        )
    compiled: list[set[int]] = []
    for index, (field_name, low, high) in enumerate(_FIELD_BOUNDS):
        compiled.append(
            _parse_cron_field(
                parts[index],
                name=field_name,
                minimum=low,
                maximum=high,
                is_dow=(index == 4),
            )
        )
    return compiled[0], compiled[1], compiled[2], compiled[3], compiled[4]


def validate_cron(expr: str) -> None:
    """Validate a 5-field cron expression or raise ``INVALID_CRON``."""
    _compile_cron(expr)


def cron_matches(expr: str, dt: datetime) -> bool:
    """Return ``True`` when ``dt`` satisfies the 5-field cron ``expr``."""
    minutes, hours, doms, months, dows = _compile_cron(expr)
    # Standard cron day-of-week: 0=Sunday, 1=Monday, ..., 6=Saturday.
    cron_dow = (dt.weekday() + 1) % 7
    return (
        dt.minute in minutes
        and dt.hour in hours
        and dt.day in doms
        and dt.month in months
        and cron_dow in dows
    )


def next_cron_time(expr: str, *, after: datetime | None = None, max_days: int = 366) -> datetime:
    """Compute the next minute-aligned UTC datetime matching ``expr``."""
    minutes, hours, doms, months, dows = _compile_cron(expr)
    base = (after or datetime.now(timezone.utc)).replace(second=0, microsecond=0) + timedelta(minutes=1)
    deadline = base + timedelta(days=max_days)
    cursor = base
    while cursor <= deadline:
        if cursor.month not in months:
            if cursor.month == 12:
                cursor = cursor.replace(year=cursor.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cursor = cursor.replace(month=cursor.month + 1, day=1, hour=0, minute=0)
            continue
        cron_dow = (cursor.weekday() + 1) % 7
        if cursor.day not in doms or cron_dow not in dows:
            cursor = (cursor + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cursor.hour not in hours:
            cursor = (cursor + timedelta(hours=1)).replace(minute=0)
            continue
        if cursor.minute in minutes:
            return cursor
        cursor += timedelta(minutes=1)
    raise HarnessError(f'cron expression "{expr}" does not match within {max_days} days', "INVALID_CRON")


@dataclass
class ScheduleRecord:
    """Persisted definition and state of a one-shot or recurring schedule."""

    id: str
    sessionId: str
    prompt: str
    title: str | None = None
    cwd: str | None = None
    targetKind: ScheduleTargetKind = "session"
    agentPreset: str | None = None
    delaySeconds: float | None = None
    cronExpression: str | None = None
    status: ScheduleStatus = "active"
    nextRunAt: int | None = None
    lastRunAt: int | None = None
    runCount: int = 0
    lastDelivery: ScheduleDeliveryReceipt | None = None
    deliveries: list[ScheduleDeliveryReceipt] = field(default_factory=list)
    lastError: str | None = None
    createdAt: int = field(default_factory=_now_ms)
    updatedAt: int = field(default_factory=_now_ms)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to camelCase JSON."""
        return {
            "id": self.id,
            "sessionId": self.sessionId,
            "title": self.title,
            "cwd": self.cwd,
            "targetKind": self.targetKind,
            "agentPreset": self.agentPreset,
            "prompt": self.prompt,
            "delaySeconds": self.delaySeconds,
            "cronExpression": self.cronExpression,
            "status": self.status,
            "nextRunAt": self.nextRunAt,
            "lastRunAt": self.lastRunAt,
            "runCount": self.runCount,
            "lastDelivery": self.lastDelivery.to_dict() if self.lastDelivery is not None else None,
            "deliveries": [d.to_dict() for d in self.deliveries],
            "lastError": self.lastError,
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ScheduleRecord":
        """Rehydrate from persisted JSON."""
        status = str(raw.get("status", "active"))
        if status not in ("active", "paused", "completed"):
            status = "active"
        session_id = str(raw.get("sessionId", ""))
        raw_target = str(raw.get("targetKind") or ("session" if session_id.strip() else "new"))
        target_kind: ScheduleTargetKind = (
            "new_once" if raw_target == "new_once" else "new" if raw_target == "new" else "session"
        )
        raw_last = raw.get("lastDelivery")
        last_delivery = (
            ScheduleDeliveryReceipt.from_dict(raw_last) if isinstance(raw_last, dict) else None
        )
        raw_deliveries = raw.get("deliveries")
        deliveries = [
            ScheduleDeliveryReceipt.from_dict(item)
            for item in (raw_deliveries or [])
            if isinstance(item, dict)
        ]
        if not deliveries and last_delivery is not None:
            deliveries.append(last_delivery)
        return cls(
            id=str(raw["id"]),
            sessionId=session_id,
            title=str(raw["title"]) if raw.get("title") else None,
            cwd=str(raw["cwd"]) if raw.get("cwd") else None,
            targetKind=target_kind,
            agentPreset=str(raw["agentPreset"]) if raw.get("agentPreset") else None,
            prompt=str(raw.get("prompt", "")),
            delaySeconds=float(raw["delaySeconds"]) if raw.get("delaySeconds") is not None else None,
            cronExpression=str(raw["cronExpression"]) if raw.get("cronExpression") else None,
            status=status,  # type: ignore[arg-type]
            nextRunAt=int(raw["nextRunAt"]) if raw.get("nextRunAt") is not None else None,
            lastRunAt=int(raw["lastRunAt"]) if raw.get("lastRunAt") is not None else None,
            runCount=int(raw.get("runCount", 0)),
            lastDelivery=last_delivery,
            deliveries=deliveries,
            lastError=str(raw["lastError"]) if isinstance(raw.get("lastError"), str) else None,
            createdAt=int(raw.get("createdAt", _now_ms())),
            updatedAt=int(raw.get("updatedAt", _now_ms())),
        )


class ScheduleManager:
    """Persists and executes per-session one-shot timers and cron schedules."""

    def __init__(
        self,
        home: Path,
        *,
        on_trigger: ScheduleCallback | None = None,
    ) -> None:
        self._path = Path(home) / "schedules.json"
        self._on_trigger = on_trigger
        self._records: dict[str, ScheduleRecord] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._delivery_locks: dict[str, asyncio.Lock] = {}
        self._load()

    def set_callback(self, on_trigger: ScheduleCallback | None) -> None:
        """Attach or replace the async callback invoked when a schedule fires."""
        self._on_trigger = on_trigger

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        items = data.get("schedules", []) if isinstance(data, dict) else []
        for item in items:
            if isinstance(item, dict) and "id" in item:
                rec = ScheduleRecord.from_dict(item)
                self._records[rec.id] = rec

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"schedules": [rec.to_dict() for rec in self._records.values()]}
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._path)

    def _cancel_task(self, schedule_id: str) -> None:
        task = self._tasks.pop(schedule_id, None)
        if task is not None and not task.done():
            task.cancel()

    def bind_new_session(self, record: ScheduleRecord, session_id: str) -> None:
        """Commit the reusable target before admitting its first delivery."""
        record.sessionId = session_id
        try:
            self._save()
        except OSError:
            record.sessionId = ""
            raise

    def _check_delivery_idle(self, schedule_id: str) -> None:
        lock = self._delivery_locks.get(schedule_id)
        if lock is not None and lock.locked():
            raise HarnessError("自动化任务正在投递，请稍后重试。", "SCHEDULE_BUSY")

    def delivery_history(self, schedule_id: str, *, before: int | None, limit: int) -> dict[str, Any]:
        record = self.get(schedule_id)
        # An ordinal cursor is independent of wall time and new appends.
        end = max(record.runCount, len(record.deliveries))
        start = end - len(record.deliveries)
        if before is not None and not start + 1 < before <= end:
            raise HarnessError("投递记录游标已失效，请刷新。", "INVALID_SCHEDULE_CURSOR")
        stop_index = len(record.deliveries) if before is None else before - start - 1
        first_index = max(0, stop_index - limit)
        deliveries = record.deliveries[first_index:stop_index]
        return {
            "deliveries": [entry.to_dict() for entry in reversed(deliveries)],
            "nextBefore": start + first_index + 1 if first_index else None,
            "historyTruncated": start > 0,
        }

    async def run_now(
        self,
        schedule_id: str,
        *,
        delivery_pending: Callable[[ScheduleRecord], bool] | None = None,
    ) -> ScheduleRecord:
        """Admit one extra delivery while preserving the scheduled occurrence."""
        record = self.get(schedule_id)
        self._check_delivery_idle(schedule_id)
        async with self._delivery_locks.setdefault(schedule_id, asyncio.Lock()):
            now = _now_ms()
            if record.lastRunAt is not None and now - record.lastRunAt < RUN_NOW_INTERVAL_MS:
                raise HarnessError("距离上次投递不足一分钟。", "SCHEDULE_COOLDOWN")
            if delivery_pending is not None and delivery_pending(record):
                raise HarnessError("这项任务已在会话中排队或执行。", "SCHEDULE_BUSY")
            if not await self._deliver_and_record(record, now, one_shot=False):
                raise HarnessError(record.lastError or "投递失败", "SCHEDULE_DELIVERY_FAILED")
        return record

    async def _deliver_on_timer(
        self, record: ScheduleRecord, scheduled_at_ms: int, *, one_shot: bool
    ) -> None:
        while record.status == "active":
            async with self._delivery_locks.setdefault(record.id, asyncio.Lock()):
                # An immediate run can have occurred while this timer was sleeping.
                previous_slot = record.lastDelivery.scheduledAt if record.lastDelivery else 0
                earliest = previous_slot + RUN_NOW_INTERVAL_MS
                wait_ms = earliest - _now_ms() if scheduled_at_ms < earliest else 0
                if wait_ms <= 0:
                    await self._deliver_and_record(record, scheduled_at_ms, one_shot=one_shot)
                    return
            await asyncio.sleep(wait_ms / 1000)

    async def _deliver_and_record(
        self,
        record: ScheduleRecord,
        scheduled_at_ms: int,
        *,
        one_shot: bool,
    ) -> bool:
        """Invoke the delivery callback and commit completion/receipt only after acknowledgement."""
        if self._on_trigger is None:
            record.lastError = "no schedule delivery handler configured"
            record.updatedAt = _now_ms()
            self._save()
            return False

        try:
            outcome = await self._on_trigger(record)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - failed delivery never fakes completion
            record.lastError = str(error) or type(error).__name__
            record.updatedAt = _now_ms()
            self._save()
            return False

        delivered_at = _now_ms()
        if isinstance(outcome, ScheduleDeliveryReceipt):
            receipt = outcome
        elif isinstance(outcome, dict):
            receipt = ScheduleDeliveryReceipt(
                messageId=str(outcome.get("messageId", "")),
                targetSessionId=str(outcome.get("targetSessionId", record.sessionId)),
                scheduledAt=int(outcome.get("scheduledAt", scheduled_at_ms)),
                deliveredAt=int(outcome.get("deliveredAt", delivered_at)),
            )
        else:
            receipt = ScheduleDeliveryReceipt(
                messageId="",
                targetSessionId=record.sessionId,
                scheduledAt=scheduled_at_ms,
                deliveredAt=delivered_at,
            )

        receipt.scheduledAt = scheduled_at_ms
        receipt.prompt = record.prompt
        record.lastError = None
        record.lastDelivery = receipt
        record.deliveries.append(receipt)
        if len(record.deliveries) > MAX_DELIVERY_HISTORY:
            record.deliveries = record.deliveries[-MAX_DELIVERY_HISTORY:]
        record.lastRunAt = receipt.deliveredAt
        record.runCount += 1
        record.updatedAt = receipt.deliveredAt
        if one_shot:
            record.status = "completed"
            record.nextRunAt = None
        self._save()
        return True

    def start_all(self) -> int:
        """Arm timers for all persisted ``active`` schedules (call on server startup)."""
        armed = 0
        for rec in self._records.values():
            if rec.status == "active":
                self._arm_timer(rec)
                armed += 1
        return armed

    def _arm_timer(self, record: ScheduleRecord) -> None:
        """Schedule an asyncio task for ``record`` if an event loop is running."""
        self._cancel_task(record.id)
        if record.status != "active":
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _runner() -> None:
            try:
                while record.status == "active":
                    now_ms = _now_ms()
                    if record.delaySeconds is not None and not record.cronExpression:
                        target_ms = record.nextRunAt or (now_ms + int(record.delaySeconds * 1000))
                        wait_s = max(0.0, (target_ms - now_ms) / 1000.0)
                        await asyncio.sleep(wait_s)
                        if record.status != "active":
                            return
                        await self._deliver_on_timer(record, target_ms, one_shot=True)
                        return

                    if record.cronExpression:
                        nxt = next_cron_time(record.cronExpression)
                        target_ms = int(nxt.timestamp() * 1000)
                        record.nextRunAt = target_ms
                        record.updatedAt = _now_ms()
                        self._save()
                        wait_s = max(0.05, (target_ms - _now_ms()) / 1000.0)
                        await asyncio.sleep(wait_s)
                        if record.status != "active":
                            return
                        await self._deliver_on_timer(record, target_ms, one_shot=False)
                    else:
                        return
            except asyncio.CancelledError:
                return

        self._tasks[record.id] = loop.create_task(_runner())

    def create(
        self,
        session_id: str,
        prompt: str,
        *,
        title: str | None = None,
        cwd: str | None = None,
        agent_preset: str | None = None,
        target_kind: ScheduleTargetKind | None = None,
        delay_seconds: float | None = None,
        cron_expression: str | None = None,
    ) -> ScheduleRecord:
        """Create, persist, and arm a one-shot or cron schedule."""
        if not prompt or not prompt.strip():
            raise HarnessError("schedule prompt must be non-empty", "INVALID_REQUEST")
        if delay_seconds is None and not cron_expression:
            raise HarnessError("must provide delaySeconds or cronExpression", "INVALID_REQUEST")
        if delay_seconds is not None and cron_expression:
            raise HarnessError("delaySeconds and cronExpression are mutually exclusive", "INVALID_REQUEST")

        now = _now_ms()
        next_run_at: int | None = None
        if delay_seconds is not None:
            if delay_seconds <= 0:
                raise HarnessError("delaySeconds must be positive", "INVALID_REQUEST")
            next_run_at = now + int(delay_seconds * 1000)
        if cron_expression is not None:
            cron_expression = cron_expression.strip()
            validate_cron(cron_expression)
            next_run_at = int(next_cron_time(cron_expression).timestamp() * 1000)

        clean_title = title.strip() if title and title.strip() else None
        clean_cwd = cwd.strip() if cwd and cwd.strip() else None
        clean_preset = agent_preset.strip() if agent_preset and agent_preset.strip() else None
        resolved_target: ScheduleTargetKind = (
            target_kind
            if target_kind in ("session", "new", "new_once")
            else ("session" if session_id and session_id.strip() else "new")
        )
        record = ScheduleRecord(
            id=f"sch_{uuid.uuid4().hex[:8]}",
            sessionId=session_id if resolved_target == "session" else "",
            title=clean_title,
            cwd=clean_cwd,
            targetKind=resolved_target,
            agentPreset=clean_preset,
            prompt=prompt.strip(),
            delaySeconds=delay_seconds,
            cronExpression=cron_expression,
            status="active",
            nextRunAt=next_run_at,
            createdAt=now,
            updatedAt=now,
        )
        self._records[record.id] = record
        self._save()
        self._arm_timer(record)
        return record

    def list(self, session_id: str | None = None) -> list[ScheduleRecord]:
        """List all persisted schedules, optionally filtered by ``session_id``."""
        records = list(self._records.values())
        if session_id is not None:
            records = [r for r in records if r.sessionId == session_id]
        records.sort(key=lambda r: r.createdAt)
        return records

    def get(self, schedule_id: str) -> ScheduleRecord:
        """Return one schedule record or raise ``SCHEDULE_NOT_FOUND``."""
        record = self._records.get(schedule_id)
        if record is None:
            raise HarnessError(f'schedule "{schedule_id}" not found', "SCHEDULE_NOT_FOUND")
        return record

    def pause(self, schedule_id: str) -> ScheduleRecord:
        """Pause an active schedule and cancel its pending timer."""
        record = self.get(schedule_id)
        self._check_delivery_idle(schedule_id)
        self._cancel_task(schedule_id)
        if record.status == "active":
            record.status = "paused"
            record.updatedAt = _now_ms()
            self._save()
        return record

    def resume(self, schedule_id: str) -> ScheduleRecord:
        """Resume a paused schedule and re-arm its timer."""
        record = self.get(schedule_id)
        self._check_delivery_idle(schedule_id)
        if record.status == "paused":
            record.status = "active"
            if record.cronExpression:
                record.nextRunAt = int(next_cron_time(record.cronExpression).timestamp() * 1000)
            elif record.delaySeconds is not None:
                record.nextRunAt = _now_ms() + int(record.delaySeconds * 1000)
            record.updatedAt = _now_ms()
            self._save()
            self._arm_timer(record)
        return record

    def update(
        self,
        schedule_id: str,
        *,
        title: str | None = None,
        prompt: str | None = None,
        cwd: str | None = None,
        cron_expression: str | None = None,
        delay_seconds: float | None = None,
        status: str | None = None,
        target_kind: ScheduleTargetKind | None = None,
        clear_cwd: bool = False,
    ) -> ScheduleRecord:
        """Update schedule metadata, trigger expression, or status."""
        record = self.get(schedule_id)
        self._check_delivery_idle(schedule_id)
        if target_kind == "session" and record.targetKind != "session":
            raise HarnessError("没有可关联的现有会话。", "INVALID_REQUEST")
        if prompt is not None and not prompt.strip():
            raise HarnessError("schedule prompt must be non-empty", "INVALID_REQUEST")
        if cron_expression is not None:
            validate_cron(cron_expression.strip())
        if delay_seconds is not None and delay_seconds <= 0:
            raise HarnessError("delaySeconds must be positive", "INVALID_REQUEST")
        normalized = "completed" if status == "ended" else status
        if normalized not in (None, "active", "paused", "completed"):
            raise HarnessError(f'invalid schedule status "{status}"', "INVALID_REQUEST")
        if target_kind is not None and record.targetKind != target_kind:
            record.targetKind = target_kind
            record.sessionId = ""
        if title is not None:
            record.title = title.strip() or None
        if prompt is not None:
            record.prompt = prompt.strip()
        if cwd is not None or clear_cwd:
            next_cwd = (cwd or '').strip() or None
            if record.targetKind == "new_once" and next_cwd != record.cwd:
                record.sessionId = ""
            record.cwd = next_cwd
        if cron_expression is not None:
            clean_cron = cron_expression.strip()
            record.cronExpression = clean_cron
            record.delaySeconds = None
            record.nextRunAt = int(next_cron_time(clean_cron).timestamp() * 1000)
        elif delay_seconds is not None:
            record.delaySeconds = delay_seconds
            record.cronExpression = None
            record.nextRunAt = _now_ms() + int(delay_seconds * 1000)

        if normalized is not None:
            if normalized == "paused":
                return self.pause(schedule_id)
            if normalized == "active":
                record.status = "active"
                if record.cronExpression:
                    record.nextRunAt = int(next_cron_time(record.cronExpression).timestamp() * 1000)
                elif record.delaySeconds is not None:
                    record.nextRunAt = _now_ms() + int(record.delaySeconds * 1000)
            else:
                self._cancel_task(schedule_id)
                record.status = "completed"
                record.nextRunAt = None

        record.updatedAt = _now_ms()
        self._save()
        if record.status == "active":
            self._arm_timer(record)
        else:
            self._cancel_task(schedule_id)
        return record

    def clear_completed(self) -> int:
        """Delete all completed/ended schedules and return how many were removed."""
        ended_ids = [
            sid for sid, rec in self._records.items()
            if rec.status == "completed"
            and not (sid in self._delivery_locks and self._delivery_locks[sid].locked())
        ]
        for sid in ended_ids:
            self._cancel_task(sid)
            del self._records[sid]
            self._delivery_locks.pop(sid, None)
        if ended_ids:
            self._save()
        return len(ended_ids)

    def delete(self, schedule_id: str) -> bool:
        """Cancel and remove a schedule."""
        if schedule_id not in self._records:
            raise HarnessError(f'schedule "{schedule_id}" not found', "SCHEDULE_NOT_FOUND")
        self._check_delivery_idle(schedule_id)
        self._cancel_task(schedule_id)
        self._delivery_locks.pop(schedule_id, None)
        del self._records[schedule_id]
        self._save()
        return True

    async def stop_all(self) -> None:
        """Cancel all active timer tasks without deleting persisted schedules."""
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class ScheduleTaskTool(ToolDefinition):
    """Schedule a one-shot delayed follow-up or recurring 5-field cron task."""

    name = "schedule_task"
    description = "Schedule a one-shot delayed prompt or a recurring 5-field cron prompt for this session."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "Prompt delivered when the schedule triggers."},
            "delaySeconds": {
                "type": "number",
                "minimum": 0.05,
                "description": "Seconds until a one-shot trigger fires.",
            },
            "cronExpression": {
                "type": "string",
                "description": "5-field cron expression (e.g. '*/5 * * * *') for a recurring trigger.",
            },
        },
        "required": ["prompt"],
    }

    def __init__(self, manager: ScheduleManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        delay = payload.get("delaySeconds")
        cron = payload.get("cronExpression")
        record = self._manager.create(
            exec_ctx.session_id,
            str(payload.get("prompt") or ""),
            delay_seconds=float(delay) if delay is not None else None,
            cron_expression=str(cron) if cron is not None else None,
        )
        return {"schedule": record.to_dict()}
