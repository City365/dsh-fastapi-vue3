"""Interactive user-question manager and ``ask_user_question`` tool.

Provides a 1:1 backend implementation of DSH's ``ask-user-question`` flow:
a tool call suspends on an ``asyncio.Future`` while the UI renders structured
single/multi-select or free-text questions and posts the user's answers back.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from dsh.contracts import ContentBlock, HarnessError, TextBlock, ToolDefinition, ToolRunContext

logger = logging.getLogger("dsh.interaction.ask_user")

QuestionStatus = Literal["pending", "answered", "dismissed"]
AnswerValue = str | list[str]
Subscriber = Callable[[dict[str, Any]], Any]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _normalize_questions(raw_questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate and normalize question items into the canonical wire shape."""
    if not isinstance(raw_questions, list) or not raw_questions:
        raise HarnessError(
            "questions must be a non-empty list",
            "INVALID_REQUEST",
        )
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(raw_questions):
        if not isinstance(item, dict):
            raise HarnessError(
                f"question at index {index} must be an object",
                "INVALID_REQUEST",
            )
        prompt = item.get("question")
        if not isinstance(prompt, str) or not prompt.strip():
            raise HarnessError(
                f"question at index {index} is missing a non-empty 'question' field",
                "INVALID_REQUEST",
            )
        raw_id = item.get("id")
        qid = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else f"q{index + 1}"
        header = item.get("header")
        header_str = header.strip() if isinstance(header, str) else ""
        multi_select = bool(item.get("multiSelect", False))
        raw_options = item.get("options")
        options: list[dict[str, Any]] = []
        if isinstance(raw_options, list):
            for opt in raw_options:
                if isinstance(opt, dict):
                    label = opt.get("label")
                    if isinstance(label, str) and label.strip():
                        entry: dict[str, Any] = {"label": label.strip()}
                        desc = opt.get("description")
                        if isinstance(desc, str) and desc.strip():
                            entry["description"] = desc.strip()
                        options.append(entry)
                elif isinstance(opt, str) and opt.strip():
                    options.append({"label": opt.strip()})
        normalized.append(
            {
                "id": qid,
                "header": header_str,
                "question": prompt.strip(),
                "options": options,
                "multiSelect": multi_select,
            }
        )
    return normalized


@dataclass
class PendingQuestion:
    """One interactive question batch awaiting user input."""

    id: str
    sessionId: str
    callId: str
    questions: list[dict[str, Any]]
    status: QuestionStatus = "pending"
    createdAt: int = field(default_factory=_now_ms)
    answers: dict[str, AnswerValue] = field(default_factory=dict)
    resolvedAt: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "sessionId": self.sessionId,
            "callId": self.callId,
            "questions": self.questions,
            "status": self.status,
            "createdAt": self.createdAt,
            "answers": self.answers,
            "resolvedAt": self.resolvedAt,
        }


class AskUserQuestionManager:
    """Tracks pending interactive questions per session and resolves futures."""

    def __init__(self) -> None:
        self._pending: dict[
            str, dict[str, tuple[PendingQuestion, asyncio.Future[dict[str, Any]]]]
        ] = {}
        self._subscribers: list[Subscriber] = []

    def _notify(self, event: dict[str, Any]) -> None:
        for callback in list(self._subscribers):
            try:
                callback(event)
            except Exception:  # noqa: BLE001 - subscriber errors must not break interaction flow
                logger.debug("ask_user subscriber raised", exc_info=True)

    def subscribe(self, callback: Subscriber) -> Callable[[], None]:
        """Subscribe to question asked/answered/dismissed notifications."""
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            try:
                self._subscribers.remove(callback)
            except ValueError:
                pass

        return _unsubscribe

    async def ask(
        self,
        session_id: str,
        call_id: str,
        questions: list[dict[str, Any]],
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Post questions for ``session_id`` and suspend until answered or dismissed."""
        normalized = _normalize_questions(questions)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        question_id = f"qst_{uuid.uuid4().hex[:12]}"
        pending = PendingQuestion(
            id=question_id,
            sessionId=session_id,
            callId=call_id,
            questions=normalized,
            status="pending",
            createdAt=_now_ms(),
        )
        self._pending.setdefault(session_id, {})[question_id] = (pending, future)
        self._notify(
            {
                "type": "question/asked",
                "sessionId": session_id,
                "question": pending.to_dict(),
            }
        )

        try:
            if timeout_s is not None and timeout_s > 0:
                return await asyncio.wait_for(future, timeout=timeout_s)
            return await future
        except asyncio.TimeoutError:
            self._remove_pending(session_id, question_id)
            pending.status = "dismissed"
            pending.resolvedAt = _now_ms()
            payload = {
                "questionId": question_id,
                "status": "dismissed",
                "questions": pending.questions,
                "answers": {},
                "reason": "question timed out",
            }
            self._notify(
                {
                    "type": "question/dismissed",
                    "sessionId": session_id,
                    "question": pending.to_dict(),
                }
            )
            return payload
        except asyncio.CancelledError:
            self._remove_pending(session_id, question_id)
            pending.status = "dismissed"
            pending.resolvedAt = _now_ms()
            self._notify(
                {
                    "type": "question/dismissed",
                    "sessionId": session_id,
                    "question": pending.to_dict(),
                }
            )
            raise

    def answer(
        self,
        session_id: str,
        question_id: str,
        answers: dict[str, AnswerValue],
    ) -> dict[str, Any]:
        """Submit structured answers for a pending question and wake the caller."""
        pending, future = self._pop_pending(session_id, question_id)
        cleaned: dict[str, AnswerValue] = {}
        for key, value in answers.items():
            if isinstance(value, list):
                cleaned[str(key)] = [str(item) for item in value]
            else:
                cleaned[str(key)] = str(value)

        pending.status = "answered"
        pending.answers = cleaned
        pending.resolvedAt = _now_ms()
        payload = {
            "questionId": question_id,
            "status": "answered",
            "questions": pending.questions,
            "answers": cleaned,
        }
        if not future.done():
            future.set_result(payload)
        self._notify(
            {
                "type": "question/answered",
                "sessionId": session_id,
                "question": pending.to_dict(),
                "answers": cleaned,
            }
        )
        return payload

    def dismiss(
        self,
        session_id: str,
        question_id: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Dismiss a pending question without answers and wake the caller."""
        pending, future = self._pop_pending(session_id, question_id)
        pending.status = "dismissed"
        pending.answers = {}
        pending.resolvedAt = _now_ms()
        payload = {
            "questionId": question_id,
            "status": "dismissed",
            "questions": pending.questions,
            "answers": {},
            "reason": reason,
        }
        if not future.done():
            future.set_result(payload)
        self._notify(
            {
                "type": "question/dismissed",
                "sessionId": session_id,
                "question": pending.to_dict(),
                "reason": reason,
            }
        )
        return payload

    def list_pending(self, session_id: str) -> list[dict[str, Any]]:
        """List all pending questions for ``session_id``."""
        bucket = self._pending.get(session_id)
        if not bucket:
            return []
        return [item.to_dict() for item, _ in bucket.values()]

    def _pop_pending(
        self, session_id: str, question_id: str
    ) -> tuple[PendingQuestion, asyncio.Future[dict[str, Any]]]:
        bucket = self._pending.get(session_id)
        if not bucket or question_id not in bucket:
            raise HarnessError(
                f'question "{question_id}" not found for session "{session_id}"',
                "QUESTION_NOT_FOUND",
                details={"sessionId": session_id, "questionId": question_id},
            )
        pair = bucket.pop(question_id)
        if not bucket:
            self._pending.pop(session_id, None)
        return pair

    def _remove_pending(self, session_id: str, question_id: str) -> None:
        bucket = self._pending.get(session_id)
        if not bucket:
            return
        bucket.pop(question_id, None)
        if not bucket:
            self._pending.pop(session_id, None)


class AskUserQuestionTool(ToolDefinition):
    """Tool allowing the model to ask structured clarifying questions."""

    name = "ask_user_question"
    result_card = "question"
    description = (
        "Ask the user one or more structured clarifying questions with optional choices "
        "and wait for their response."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "questions": {
                "type": "array",
                "minItems": 1,
                "description": "Ordered list of questions to present to the user.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": "string",
                            "description": "Optional stable identifier for the question.",
                        },
                        "header": {
                            "type": "string",
                            "description": "Short label summarizing the question.",
                        },
                        "question": {
                            "type": "string",
                            "description": "The full question text shown to the user.",
                        },
                        "multiSelect": {
                            "type": "boolean",
                            "description": "Whether the user may select multiple options.",
                        },
                        "options": {
                            "type": "array",
                            "description": "Suggested choices for the user.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "label": {"type": "string"},
                                    "description": {"type": "string"},
                                },
                                "required": ["label"],
                            },
                        },
                    },
                    "required": ["question"],
                },
            }
        },
        "required": ["questions"],
    }

    def __init__(self, manager: AskUserQuestionManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        """Suspend execution until the user answers or dismisses the questions."""
        if not isinstance(args, dict):
            raise HarnessError("ask_user_question arguments must be an object", "INVALID_REQUEST")
        questions = args.get("questions")
        if not isinstance(questions, list) or not questions:
            raise HarnessError(
                "ask_user_question requires a non-empty 'questions' array",
                "INVALID_REQUEST",
            )
        return await self._manager.ask(exec_ctx.session_id, exec_ctx.call_id, questions)

    def render(self, args: Any, value: Any) -> list[ContentBlock]:
        """Render the user's answers into clean text for the model."""
        if not isinstance(value, dict):
            return super().render(args, value)
        status = value.get("status")
        if status == "dismissed":
            reason = value.get("reason")
            suffix = f" ({reason})" if isinstance(reason, str) and reason else ""
            return [TextBlock(text=f"User dismissed the question prompt without answering{suffix}.")]

        questions = value.get("questions") if isinstance(value.get("questions"), list) else []
        answers = value.get("answers") if isinstance(value.get("answers"), dict) else {}
        lines: list[str] = ["User answers:"]
        seen_keys: set[str] = set()
        for q in questions:
            if not isinstance(q, dict):
                continue
            qid = str(q.get("id") or "")
            header = str(q.get("header") or "").strip()
            prompt = str(q.get("question") or "").strip()
            label = f"{header}: {prompt}" if header else prompt
            ans: Any = None
            for candidate in (qid, prompt, header):
                if candidate and candidate in answers:
                    ans = answers[candidate]
                    seen_keys.add(candidate)
                    break
            if isinstance(ans, list):
                rendered = ", ".join(str(x) for x in ans) if ans else "(no selection)"
            elif ans is not None and str(ans).strip():
                rendered = str(ans).strip()
            else:
                rendered = "(no answer)"
            lines.append(f"- {label} -> {rendered}")

        for key, ans in answers.items():
            if key in seen_keys:
                continue
            rendered = ", ".join(str(x) for x in ans) if isinstance(ans, list) else str(ans)
            lines.append(f"- {key} -> {rendered}")

        return [TextBlock(text="\n".join(lines))]

    def presentation_meta(self, args: Any, value: Any) -> dict[str, Any] | None:
        """Return replayable question/answer metadata for the UI card."""
        if not isinstance(value, dict):
            return None
        return {
            "questionId": value.get("questionId"),
            "status": value.get("status"),
            "questions": value.get("questions", []),
            "answers": value.get("answers", {}),
        }


__all__ = [
    "AnswerValue",
    "AskUserQuestionManager",
    "AskUserQuestionTool",
    "PendingQuestion",
    "QuestionStatus",
]
