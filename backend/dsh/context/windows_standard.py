"""Durable runtime and clock contributions for Windows Standard requests."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from tzlocal import get_localzone_name

from dsh.context.time_context import build_time_context
from dsh.contracts.messages import ContextSection, TextBlock, UserMessage, create_user_message
from dsh.core.session import Session, now_ms
from dsh.session.projection import ProjectionDefinition, SessionProjectionRegistry
from dsh.skill.loader import StandardSkillLoader, build_skill_pre_step_messages


@dataclass(frozen=True)
class _ContextState:
    runtime_seq: int | None = None
    runtime_sections: tuple[ContextSection, ...] | None = None
    last_message: int | None = None
    last_sample: int | None = None
    turn_sample: int | None = None
    zones: tuple[str, ...] = ()


def _browser_zone(message: UserMessage) -> str | None:
    source = message.source
    if source.kind == "user":
        value = getattr(source, "clientTimeZone", None)
        return value if isinstance(value, str) else None
    return None


def _fold(state: _ContextState, event: Any) -> _ContextState:
    if state.runtime_sections is not None and state.runtime_seq in (getattr(event, "sourceEventSeqs", None) or ()):
        state = replace(state, runtime_sections=None)
    if event.type in ("turn/start", "turn/end"):
        return replace(state, turn_sample=None, zones=())
    if event.type == "user/message":
        source = event.data.source
        if source.kind == "runtime-context":
            return replace(
                state, last_message=event.time, runtime_seq=event.seq, runtime_sections=tuple(source.sections)
            )
        if source.kind == "time-context":
            return replace(state, last_message=event.time, last_sample=event.time, turn_sample=event.time)
        zone = _browser_zone(event.data)
        zones = (*state.zones, zone) if zone is not None and zone not in state.zones else state.zones
        return replace(state, last_message=event.time, zones=zones)
    if event.type in ("assistant/message", "tool/result"):
        return replace(state, last_message=event.time)
    return state


class WindowsStandardContext:
    """Prepare model-visible context from live contributors and committed events."""

    def __init__(self, home: Path, projections: SessionProjectionRegistry) -> None:
        self.skills = StandardSkillLoader(home)
        self._fallback_zone = os.environ.get("DSH_FASTAPI_STANDARD_TIME_ZONE") or get_localzone_name()
        ZoneInfo(self._fallback_zone)
        self._state = projections.register(
            ProjectionDefinition("windowsStandardContext", lambda _header: _ContextState(), _fold)
        )

    def messages(
        self,
        session: Session,
        turn: int,
        step: int,
        claimed: Sequence[UserMessage],
        *,
        policy: str,
        tool_visible: bool,
        first_attempt: bool,
    ) -> list[UserMessage]:
        """Return only new or superseding contributions in request order."""
        state = self._state.state_of(session)
        sections = (
            ContextSection(
                name="working-directory:current",
                text=f"Current working directory: {json.dumps(session.header.cwd, ensure_ascii=False)}.",
            ),
            ContextSection(name="sandbox:policy", text=policy),
        )
        messages: list[UserMessage] = []
        if state.runtime_sections != sections:
            intro = "The following information describes your current session:"
            if state.runtime_seq is not None:
                intro = (
                    "The following information describes your current session. It replaces earlier versions "
                    "of this context, including any retained in conversation summaries."
                )
            body = "\n\n".join(section.text for section in sections)
            body = re.sub(r"</system-reminder\s*>", lambda match: "<\\" + match[0][1:], body, flags=re.I)
            messages.append(create_user_message(
                [TextBlock(text=f"<system-reminder>\n{intro}\n\n{body}\n</system-reminder>")],
                source={"kind": "runtime-context", "form": "snapshot", "sections": list(sections)},
            ))
        if not first_attempt:
            return messages
        messages.extend(build_skill_pre_step_messages(self.skills, session, claimed, tool_visible=tool_visible))
        sample = now_ms()
        if state.last_sample is not None and 0 <= sample - state.last_sample < 600_000:
            return messages
        zones = sorted(set(state.zones).union(zone for message in claimed if (zone := _browser_zone(message))))
        if len(zones) == 1:
            zone = zones[0]
            browser = f"Browser time zone for this request: {zone}. Interpret otherwise-unqualified dates and times in this zone."
        else:
            zone = self._fallback_zone
            reported = f"mixed {json.dumps(zones, separators=(',', ':'))}" if zones else "unavailable"
            browser = f"Browser time zone for this request: {reported}. Ask the user to clarify otherwise-unqualified dates and times."
        previous = state.last_message if step == 1 else state.turn_sample
        reading = build_time_context(
            sample, time_zone=zone, turn=turn, step=step,
            elapsed_ms=None if previous is None else sample - previous,
        )
        stamp, elapsed = reading.split("\n", 1)
        text = f"{stamp}\n{browser}\n{elapsed}"
        messages.append(create_user_message(
            [TextBlock(text=text)],
            source={"kind": "time-context", "form": "snapshot", "sections": [{"name": "time-context", "text": text}]},
        ))
        return messages
