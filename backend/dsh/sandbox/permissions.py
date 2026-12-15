"""Tool permission policies, session-logged approvals, and interactive queue.

1:1 Python counterpart of ``@deepseek-ai/dsh-user-approval``,
``@deepseek-ai/dsh-sandbox-policy``, and ``@deepseek-ai/dsh-permission-presets``:

- Session-level overrides live durably on the append-only session event log as
  ``permission/preset``, ``sandbox/mode``, and ``approval/policy``.
- Every approval request inside an open turn persists a paired
  ``approval/asked`` and ``approval/decided`` record sharing the same request
  ``id``, with closed outcomes ``allowed-once``, ``rejected``, ``cancelled``,
  or ``unavailable``.
- One-shot approval grants apply only to the requested call (``allowed-once``);
  there is no session-scoped tool allowlist (long-term access is expressed via
  session presets / ``sandbox/mode``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

from dsh.contracts import (
    ApprovalAskedData,
    ApprovalDecidedData,
    ApprovalOutcome,
    ApprovalPolicy,
    ApprovalPolicyData,
    HarnessError,
    PermissionPresetData,
    SandboxMode,
    SandboxModeData,
)

logger = logging.getLogger("dsh.sandbox.permissions")

PermissionPreset = SandboxMode
ToolActionCategory = Literal["read", "write", "execute", "network"]
PolicyOutcome = Literal["allow", "ask", "deny"]
ApprovalDecisionKind = Literal["allow_session", "allow_profile", "allow_once", "allowed-once", "deny", "rejected"]
ApprovalStatus = Literal["pending", "approved", "denied", "cancelled", "timeout"]

PERMISSION_PRESETS: tuple[PermissionPreset, ...] = (
    "read-only",
    "workspace-write",
    "danger-full-access",
)
DEFAULT_PERMISSION_PRESET: PermissionPreset = "workspace-write"
APPROVAL_POLICIES: tuple[ApprovalPolicy, ...] = ("ask", "never")
DEFAULT_APPROVAL_POLICY: ApprovalPolicy = "ask"
APPROVAL_OUTCOMES: tuple[ApprovalOutcome, ...] = (
    "allowed-once",
    "rejected",
    "cancelled",
    "unavailable",
)

_READ_TOOLS: frozenset[str] = frozenset(
    {
        "read",
        "read_image",
        "glob",
        "grep",
        "todo_write",
        "ask_user_question",
        "enter_plan_mode",
        "exit_plan_mode",
        "job_list",
        "job_output",
        "job_kill",
        "workflow",
        "present",
        "team_task_list",
        "team_task_get",
        "list_agents",
        "team_task_create",
        "team_task_update",
        "load_skill",
        "update_goal",
        "get_goal",
        "create_goal",
        "invoke_subagent",
        "wait_agent",
        "send_agent_message",
        "send_message",
        "interrupt_agent",
        "stop_agent",
        "session_search",
        "session_event_search",
        "session_trace",
        "session_event_trace",
        "session_event_read",
    }
)
_WRITE_TOOLS: frozenset[str] = frozenset({"write", "edit", "apply_patch"})
_NETWORK_TOOLS: frozenset[str] = frozenset({"web_search", "web_fetch"})

_DECISION_TO_OUTCOME: dict[str, tuple[Literal["allow_once", "deny"], ApprovalOutcome]] = {
    "allow_once": ("allow_once", "allowed-once"),
    "allowed-once": ("allow_once", "allowed-once"),
    "deny": ("deny", "rejected"),
    "rejected": ("deny", "rejected"),
}

Subscriber = Callable[[dict[str, Any]], Any]
SessionResolver = Callable[[str], Any | None]


def _now_ms() -> int:
    return int(time.time() * 1000)


def session_turn_open(session: Any) -> bool:
    """Fold ``turn/start`` and ``turn/end`` to check whether a turn is open.

    Mirrors ``approvalStateDefinition`` in ``packages/interaction/user-approval/src/index.ts``.
    """
    turn_open = False
    for event in getattr(session, "events", ()) or ():
        ev_type = getattr(event, "type", None)
        if ev_type == "turn/start":
            turn_open = True
        elif ev_type == "turn/end":
            turn_open = False
    return turn_open


def session_sandbox_mode_override(session: Any) -> PermissionPreset | None:
    """Return the last ``sandbox/mode`` (or valid ``permission/preset``) logged on ``session``."""
    mode: PermissionPreset | None = None
    for event in getattr(session, "events", ()) or ():
        ev_type = getattr(event, "type", None)
        data = getattr(event, "data", None)
        if ev_type == "sandbox/mode":
            val = getattr(data, "mode", None) if not isinstance(data, dict) else data.get("mode")
            if val in PERMISSION_PRESETS:
                mode = val
        elif ev_type == "permission/preset":
            val = getattr(data, "preset", None) if not isinstance(data, dict) else data.get("preset")
            if val in PERMISSION_PRESETS:
                mode = val
    return mode


def session_approval_policy_override(session: Any) -> ApprovalPolicy | None:
    """Return the last ``approval/policy`` logged on ``session``."""
    policy: ApprovalPolicy | None = None
    for event in getattr(session, "events", ()) or ():
        if getattr(event, "type", None) == "approval/policy":
            data = getattr(event, "data", None)
            val = getattr(data, "policy", None) if not isinstance(data, dict) else data.get("policy")
            if val in APPROVAL_POLICIES:
                policy = val
    return policy


def classify_tool_action(
    tool_name: str, arguments: dict[str, Any] | None = None
) -> ToolActionCategory:
    """Classify a tool invocation into its coarse permission category."""
    _ = arguments
    if tool_name in _READ_TOOLS:
        return "read"
    if tool_name in _WRITE_TOOLS:
        return "write"
    if tool_name in _NETWORK_TOOLS:
        return "network"
    return "execute"


def _extract_target_paths(arguments: dict[str, Any]) -> list[str]:
    """Extract target file paths from write/edit/apply_patch arguments."""
    paths: list[str] = []
    for key in ("path", "file_path", "filePath", "target", "filename"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            paths.append(value.strip())
    patch_text = arguments.get("patch") or arguments.get("input")
    if isinstance(patch_text, str) and "*** " in patch_text:
        for line in patch_text.splitlines():
            for prefix in ("*** Update File:", "*** Add File:", "*** Delete File:", "*** Move to:"):
                if line.startswith(prefix):
                    candidate = line[len(prefix) :].strip()
                    if candidate:
                        paths.append(candidate)
    return paths


def _extract_target_path(arguments: dict[str, Any]) -> str | None:
    """Extract a target file path from common write-tool argument keys."""
    paths = _extract_target_paths(arguments)
    return paths[0] if paths else None


def render_policy_context(
    preset: PermissionPreset,
    workspace_root: str | None = None,
    additional_writable_roots: Sequence[str] | None = None,
) -> str:
    """Render the active DSH file policy for the model's context (1:1 ``sandbox-policy``)."""
    if preset == "read-only":
        return (
            "Current DSH file policy: read-only. Any available operation enforced by the DSH "
            "file sandbox cannot modify files in the standing mode. Do not refuse a required "
            "modification from this policy alone: try an available tool normally and follow any "
            "denial and escalation guidance it returns."
        )
    if preset == "workspace-write":
        root_str = json.dumps(workspace_root) if workspace_root else '""'
        extra = ""
        if additional_writable_roots:
            extra = (
                f" Additional writable directories: {json.dumps(list(additional_writable_roots))}. "
                "On Windows, these additional grants apply to file tools only, not sandboxed processes."
            )
        return (
            "Current DSH file policy: workspace-write. Any available operation enforced by the DSH "
            f"file sandbox may modify files under the session workspace: {root_str}.{extra} "
            "Some platform temporary areas may also be writable."
        )
    return (
        "Current DSH file policy: danger-full-access. The DSH file sandbox does not restrict "
        "file modifications by available operations."
    )


def _is_plan_file_write(
    arguments: dict[str, Any], plan_path: str | Path | None = None
) -> bool:
    """Determine whether a write tool call targets the session's plan file."""
    target = _extract_target_path(arguments)
    if not target:
        return False
    target_path = Path(target)
    if plan_path is not None:
        expected = Path(plan_path)
        try:
            return target_path.resolve(strict=False) == expected.resolve(strict=False)
        except OSError:
            return str(target_path) == str(expected)
    return target_path.name == "plan.md"


@dataclass
class PolicyEvaluation:
    """Detailed result of evaluating a tool call against the active policy."""

    outcome: PolicyOutcome
    action: ToolActionCategory
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "action": self.action,
            "reason": self.reason,
        }


@dataclass
class ApprovalDecision:
    """Resolved outcome for one pending approval request."""

    decision: Literal["allow_once", "deny"]
    allowed: bool
    outcome: ApprovalOutcome = "rejected"
    note: str = ""
    approvalId: str = ""
    resolvedAt: int = field(default_factory=_now_ms)
    scope: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "approvalId": self.approvalId,
            "decision": self.decision,
            "outcome": self.outcome,
            "allowed": self.allowed,
            "note": self.note,
            "resolvedAt": self.resolvedAt,
        }


@dataclass
class ApprovalRequest:
    """A tool call awaiting explicit human approval."""

    id: str
    sessionId: str
    callId: str
    toolName: str
    arguments: dict[str, Any]
    reason: str = ""
    createdAt: int = field(default_factory=_now_ms)
    status: ApprovalStatus = "pending"
    decision: Literal["allow_once", "deny"] | None = None
    outcome: ApprovalOutcome | None = None
    note: str = ""
    resolvedAt: int | None = None

    def to_dict(self) -> dict[str, Any]:
        action = classify_tool_action(self.toolName, self.arguments)
        risk_level: Literal["low", "medium", "high"] = (
            "high" if action == "execute" else ("medium" if action == "write" else "low")
        )
        command = self.arguments.get("command") if isinstance(self.arguments, dict) else None
        payload: dict[str, Any] = {
            "id": self.id,
            "sessionId": self.sessionId,
            "callId": self.callId,
            "toolName": self.toolName,
            "arguments": self.arguments,
            "reason": self.reason,
            "riskLevel": risk_level,
            "createdAt": self.createdAt,
            "status": self.status,
            "decision": self.decision,
            "outcome": self.outcome,
            "note": self.note,
            "resolvedAt": self.resolvedAt,
        }
        if isinstance(command, str) and command.strip():
            payload["command"] = command
        return payload


class PermissionManager:
    """Manages per-session sandbox/approval policies and turn-logged one-shot approvals."""

    def __init__(
        self,
        home: Path | None = None,
        *,
        default_preset: PermissionPreset = DEFAULT_PERMISSION_PRESET,
        default_approval_policy: ApprovalPolicy = DEFAULT_APPROVAL_POLICY,
        additional_writable_roots: Sequence[str] = (),
        session_resolver: SessionResolver | None = None,
    ) -> None:
        if default_preset not in PERMISSION_PRESETS:
            raise HarnessError(
                f"invalid default permission preset: {default_preset}",
                "INVALID_PERMISSION_PRESET",
            )
        if default_approval_policy not in APPROVAL_POLICIES:
            raise HarnessError(
                f"invalid default approval policy: {default_approval_policy}",
                "INVALID_APPROVAL_POLICY",
            )
        self.home = Path(home) if home is not None else None
        self.default_preset: PermissionPreset = default_preset
        self.default_approval_policy: ApprovalPolicy = default_approval_policy
        self._additional_writable_roots: tuple[str, ...] = tuple(dict.fromkeys(additional_writable_roots))
        self._session_extra_roots: dict[str, list[str]] = {}
        self._session_resolver: SessionResolver | None = session_resolver
        self._presets: dict[str, PermissionPreset] = {}
        self._approval_policies: dict[str, ApprovalPolicy] = {}
        self._pending: dict[
            str, dict[str, tuple[ApprovalRequest, asyncio.Future[ApprovalDecision]]]
        ] = {}
        self._subscribers: list[Subscriber] = []
        self._load_persisted()

    def set_session_resolver(self, resolver: SessionResolver | None) -> None:
        """Attach a resolver returning the live :class:`Session` for a session id."""
        self._session_resolver = resolver

    def _resolve_session(self, session_id: str) -> Any | None:
        if not session_id or self._session_resolver is None:
            return None
        try:
            return self._session_resolver(session_id)
        except Exception:  # noqa: BLE001 - synthetic or unattached session ids fall back cleanly
            return None

    def register_additional_writable_root(self, session_id: str, directory: str) -> Callable[[], None]:
        """Register one runtime-only additional writable directory for ``session_id``."""
        bucket = self._session_extra_roots.setdefault(session_id, [])
        bucket.append(directory)

        def _dispose() -> None:
            try:
                bucket.remove(directory)
            except ValueError:
                pass
            if not bucket:
                self._session_extra_roots.pop(session_id, None)

        return _dispose

    def get_additional_writable_roots(self, session_id: str | None = None) -> tuple[str, ...]:
        """Return configured + session-registered additional writable directories."""
        combined = list(self._additional_writable_roots)
        if session_id:
            combined.extend(self._session_extra_roots.get(session_id, ()))
        return tuple(dict.fromkeys(combined))

    @property
    def _storage_path(self) -> Path | None:
        if self.home is None:
            return None
        return self.home / "permissions.json"

    def _load_persisted(self) -> None:
        path = self._storage_path
        if path is None or not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            logger.warning("ignoring unreadable %s: %s", path, error)
            return
        if not isinstance(raw, dict):
            return
        presets = raw.get("presets", raw)
        if isinstance(presets, dict):
            for sid, preset in presets.items():
                if isinstance(sid, str) and preset in PERMISSION_PRESETS:
                    self._presets[sid] = preset
        policies = raw.get("approvalPolicies")
        if isinstance(policies, dict):
            for sid, policy in policies.items():
                if isinstance(sid, str) and policy in APPROVAL_POLICIES:
                    self._approval_policies[sid] = policy

    def _save_persisted(self) -> None:
        path = self._storage_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload: dict[str, Any] = {"presets": dict(self._presets)}
            if self._approval_policies:
                payload["approvalPolicies"] = dict(self._approval_policies)
            path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        except OSError as error:
            logger.warning("failed to persist %s: %s", path, error)

    def _notify(self, event: dict[str, Any]) -> None:
        for callback in list(self._subscribers):
            try:
                callback(event)
            except Exception:  # noqa: BLE001 - subscriber errors must not break policy flow
                logger.debug("permission subscriber raised", exc_info=True)

    def subscribe(self, callback: Subscriber) -> Callable[[], None]:
        """Subscribe to permission and approval lifecycle events."""
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            try:
                self._subscribers.remove(callback)
            except ValueError:
                pass

        return _unsubscribe

    def get_preset(self, session_id: str, *, session: Any | None = None) -> PermissionPreset:
        """Return the effective sandbox mode / permission preset for ``session_id``."""
        sess = session if session is not None else self._resolve_session(session_id)
        if sess is not None:
            logged = session_sandbox_mode_override(sess)
            if logged is not None:
                return logged
        return self._presets.get(session_id, self.default_preset)

    def set_preset(
        self,
        session_id: str,
        preset: str,
        *,
        session: Any | None = None,
        source: Literal["delegation"] | None = None,
    ) -> PermissionPreset:
        """Set and persist the permission preset / sandbox mode for ``session_id``."""
        if preset not in PERMISSION_PRESETS:
            raise HarnessError(
                f'permission preset must be one of: {", ".join(PERMISSION_PRESETS)}',
                "INVALID_PERMISSION_PRESET",
                details={"preset": preset, "allowed": list(PERMISSION_PRESETS)},
            )
        typed_preset: PermissionPreset = preset  # type: ignore[assignment]
        self._presets[session_id] = typed_preset
        self._save_persisted()

        sess = session if session is not None else self._resolve_session(session_id)
        if sess is not None and callable(getattr(sess, "append", None)):
            if source is None:
                sess.append("permission/preset", PermissionPresetData(preset=typed_preset))
            sess.append("sandbox/mode", SandboxModeData(mode=typed_preset, source=source))

        self._notify(
            {
                "type": "permission/preset_changed",
                "sessionId": session_id,
                "preset": typed_preset,
            }
        )
        return typed_preset

    def get_approval_policy(
        self, session_id: str, *, session: Any | None = None
    ) -> ApprovalPolicy:
        """Return the effective approval policy (``'ask'`` or ``'never'``) for ``session_id``."""
        sess = session if session is not None else self._resolve_session(session_id)
        if sess is not None:
            logged = session_approval_policy_override(sess)
            if logged is not None:
                return logged
        return self._approval_policies.get(session_id, self.default_approval_policy)

    def set_approval_policy(
        self,
        session_id: str,
        policy: str,
        *,
        session: Any | None = None,
        source: Literal["delegation"] | None = None,
    ) -> ApprovalPolicy:
        """Set and log the approval policy override for ``session_id``."""
        if policy not in APPROVAL_POLICIES:
            raise HarnessError(
                'approval policy must be one of: ask, never',
                "INVALID_APPROVAL_POLICY",
                details={"policy": policy, "allowed": list(APPROVAL_POLICIES)},
            )
        typed_policy: ApprovalPolicy = policy  # type: ignore[assignment]
        self._approval_policies[session_id] = typed_policy
        self._save_persisted()
        sess = session if session is not None else self._resolve_session(session_id)
        if sess is not None and callable(getattr(sess, "append", None)):
            sess.append("approval/policy", ApprovalPolicyData(policy=typed_policy, source=source))
        return typed_policy

    def get_state(self, session_id: str, *, session: Any | None = None) -> dict[str, Any]:
        """Return a serializable snapshot of permission settings for ``session_id``."""
        return {
            "sessionId": session_id,
            "preset": self.get_preset(session_id, session=session),
            "approvalPolicy": self.get_approval_policy(session_id, session=session),
            "presets": list(PERMISSION_PRESETS),
        }

    def evaluate_policy(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        plan_mode: bool = False,
        plan_path: str | Path | None = None,
        cwd: str | Path | None = None,
    ) -> PolicyEvaluation:
        """Evaluate plan-mode gating for one tool invocation.

        In DSH, filesystem and shell sandbox enforcement happens inside the
        enforcing capabilities (``fs-sandbox`` / ``windows-acl``) under the
        session's standing ``sandbox/mode``, with explicit one-shot escalation
        via ``sandbox_permissions`` + ``justification``. Plan mode remains a
        deterministic pre-dispatch deny gate.
        """
        _ = (session_id, cwd)
        args = arguments if isinstance(arguments, dict) else {}
        action = classify_tool_action(tool_name, args)

        if plan_mode:
            if action == "read" or tool_name == "run_code":  # Each guest binding is gated separately.
                return PolicyEvaluation(outcome="allow", action=action)
            if action == "write" and _is_plan_file_write(args, plan_path=plan_path):
                return PolicyEvaluation(
                    outcome="allow",
                    action=action,
                    reason="plan file writes are permitted in plan mode",
                )
            if action == "write":
                return PolicyEvaluation(
                    outcome="deny",
                    action=action,
                    reason=(
                        f'tool "{tool_name}" is blocked in plan mode; '
                        "only read operations and writes to the session plan file are allowed"
                    ),
                )
            if action == "execute":
                return PolicyEvaluation(
                    outcome="deny",
                    action=action,
                    reason=(
                        f'tool "{tool_name}" is blocked in plan mode; '
                        "command execution is disabled until the plan is approved"
                    ),
                )

        return PolicyEvaluation(outcome="allow", action=action)

    def check_policy(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        plan_mode: bool = False,
        plan_path: str | Path | None = None,
        cwd: str | Path | None = None,
    ) -> PolicyOutcome:
        """Return ``"allow"``, ``"ask"``, or ``"deny"`` for one tool call."""
        return self.evaluate_policy(
            session_id,
            tool_name,
            arguments,
            plan_mode=plan_mode,
            plan_path=plan_path,
            cwd=cwd,
        ).outcome

    async def request_approval(
        self,
        session_id: str,
        call_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        reason: str = "",
        timeout_s: float = 300.0,
        session: Any | None = None,
        signal: asyncio.Event | None = None,
        require_open_turn: bool = True,
    ) -> ApprovalDecision:
        """Ask for one-shot approval and persist ``approval/asked`` + ``approval/decided``.

        Mirrors ``ApprovalService.request()`` in ``packages/interaction/user-approval/src/index.ts``.
        """
        sess = session if session is not None else self._resolve_session(session_id)
        if sess is not None and require_open_turn and not session_turn_open(sess):
            raise HarnessError(
                "approval.request() outside an open turn: the approval/asked + approval/decided "
                "audit pair must be turn-enclosed (a bare event between turns is crash-tail garbage "
                "on reload). Ask from inside the turn that needs the decision.",
                "APPROVAL_OUTSIDE_TURN",
            )

        approval_id = str(uuid.uuid4())
        req = ApprovalRequest(
            id=approval_id,
            sessionId=session_id,
            callId=call_id,
            toolName=tool_name,
            arguments=dict(arguments) if isinstance(arguments, dict) else {},
            reason=reason,
            createdAt=_now_ms(),
            status="pending",
        )

        if sess is not None and callable(getattr(sess, "append", None)):
            sess.append(
                "approval/asked",
                ApprovalAskedData(
                    id=approval_id,
                    toolName=tool_name,
                    callId=call_id or None,
                    reason=reason or None,
                ),
            )

        decided_committed = False

        def _commit_decided(outcome: ApprovalOutcome) -> None:
            nonlocal decided_committed
            if decided_committed:
                return
            decided_committed = True
            if sess is not None and callable(getattr(sess, "append", None)):
                sess.append(
                    "approval/decided",
                    ApprovalDecidedData(id=approval_id, outcome=outcome),
                )

        if signal is not None and signal.is_set():
            req.status = "cancelled"
            req.decision = "deny"
            req.outcome = "cancelled"
            req.resolvedAt = _now_ms()
            _commit_decided("cancelled")
            self._notify(
                {
                    "type": "approval/cancelled",
                    "sessionId": session_id,
                    "approval": req.to_dict(),
                }
            )
            return ApprovalDecision(
                decision="deny",
                outcome="cancelled",
                allowed=False,
                approvalId=approval_id,
                resolvedAt=req.resolvedAt,
            )

        if self.get_approval_policy(session_id, session=sess) == "never":
            req.status = "denied"
            req.decision = "deny"
            req.outcome = "rejected"
            req.note = 'approval policy is "never"'
            req.resolvedAt = _now_ms()
            _commit_decided("rejected")
            decision = ApprovalDecision(
                decision="deny",
                outcome="rejected",
                allowed=False,
                note=req.note,
                approvalId=approval_id,
                resolvedAt=req.resolvedAt,
            )
            self._notify(
                {
                    "type": "approval/resolved",
                    "sessionId": session_id,
                    "approval": req.to_dict(),
                    "decision": decision.to_dict(),
                }
            )
            return decision

        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalDecision] = loop.create_future()
        session_bucket = self._pending.setdefault(session_id, {})
        session_bucket[approval_id] = (req, future)
        self._notify(
            {
                "type": "approval/requested",
                "sessionId": session_id,
                "approval": req.to_dict(),
            }
        )

        abort_task: asyncio.Task[bool] | None = (
            asyncio.create_task(signal.wait()) if signal is not None else None
        )
        try:
            if abort_task is not None:
                done, pending = await asyncio.wait(
                    {future, abort_task},
                    timeout=timeout_s if timeout_s > 0 else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    raise asyncio.TimeoutError()
                if abort_task in done and not future.done():
                    self._remove_pending(session_id, approval_id)
                    req.status = "cancelled"
                    req.decision = "deny"
                    req.outcome = "cancelled"
                    req.resolvedAt = _now_ms()
                    _commit_decided("cancelled")
                    self._notify(
                        {
                            "type": "approval/cancelled",
                            "sessionId": session_id,
                            "approval": req.to_dict(),
                        }
                    )
                    return ApprovalDecision(
                        decision="deny",
                        outcome="cancelled",
                        allowed=False,
                        approvalId=approval_id,
                        resolvedAt=req.resolvedAt,
                    )
                result = future.result()
                _commit_decided(result.outcome)
                return result
            if timeout_s > 0:
                result = await asyncio.wait_for(future, timeout=timeout_s)
            else:
                result = await future
            _commit_decided(result.outcome)
            return result
        except asyncio.TimeoutError:
            self._remove_pending(session_id, approval_id)
            req.status = "timeout"
            req.decision = "deny"
            req.outcome = "unavailable"
            req.note = "approval timed out"
            req.resolvedAt = _now_ms()
            _commit_decided("unavailable")
            decision = ApprovalDecision(
                decision="deny",
                outcome="unavailable",
                allowed=False,
                note=req.note,
                approvalId=approval_id,
                resolvedAt=req.resolvedAt,
            )
            self._notify(
                {
                    "type": "approval/resolved",
                    "sessionId": session_id,
                    "approval": req.to_dict(),
                    "decision": decision.to_dict(),
                }
            )
            return decision
        except asyncio.CancelledError:
            self._remove_pending(session_id, approval_id)
            req.status = "cancelled"
            req.decision = "deny"
            req.outcome = "cancelled"
            req.resolvedAt = _now_ms()
            _commit_decided("cancelled")
            self._notify(
                {
                    "type": "approval/cancelled",
                    "sessionId": session_id,
                    "approval": req.to_dict(),
                }
            )
            raise
        finally:
            if abort_task is not None and not abort_task.done():
                abort_task.cancel()
                try:
                    await abort_task
                except BaseException:
                    pass

    def resolve(
        self,
        session_id: str,
        approval_id: str,
        decision: ApprovalDecisionKind,
        note: str = "",
    ) -> ApprovalDecision:
        """Resolve a pending approval request with a one-shot decision and wake the awaiter."""
        scope = {"allow_session": "session", "allow_profile": "profile"}.get(decision)
        if scope:
            pending = self._pending.get(session_id, {}).get(approval_id)
            if not pending or pending[0].toolName != "cua.getApp":
                raise HarnessError("Invalid desktop approval", "INVALID_DECISION")
            decision = "allow_once"
            note = f"Desktop grant ({scope})"
        mapped = _DECISION_TO_OUTCOME.get(decision)
        if mapped is None:
            raise HarnessError(
                'decision must be one of: allow_once, allowed-once, deny, rejected',
                "INVALID_DECISION",
                details={"decision": decision},
            )
        canonical_decision, outcome = mapped
        bucket = self._pending.get(session_id)
        if not bucket or approval_id not in bucket:
            raise HarnessError(
                f'approval "{approval_id}" not found for session "{session_id}"',
                "APPROVAL_NOT_FOUND",
                details={"sessionId": session_id, "approvalId": approval_id},
            )

        req, future = bucket.pop(approval_id)
        if not bucket:
            self._pending.pop(session_id, None)

        allowed = outcome == "allowed-once"
        now = _now_ms()
        req.status = "approved" if allowed else "denied"
        req.decision = canonical_decision
        req.outcome = outcome
        req.note = note
        req.resolvedAt = now

        result = ApprovalDecision(
            scope=scope,
            decision=canonical_decision,
            outcome=outcome,
            allowed=allowed,
            note=note,
            approvalId=approval_id,
            resolvedAt=now,
        )
        if not future.done():
            future.set_result(result)

        self._notify(
            {
                "type": "approval/resolved",
                "sessionId": session_id,
                "approval": req.to_dict(),
                "decision": result.to_dict(),
            }
        )
        return result

    def list_pending(self, session_id: str) -> list[dict[str, Any]]:
        """List all pending approval requests for ``session_id``."""
        bucket = self._pending.get(session_id)
        if not bucket:
            return []
        return [req.to_dict() for req, _ in bucket.values()]

    def _remove_pending(self, session_id: str, approval_id: str) -> None:
        bucket = self._pending.get(session_id)
        if not bucket:
            return
        bucket.pop(approval_id, None)
        if not bucket:
            self._pending.pop(session_id, None)


__all__ = [
    "APPROVAL_OUTCOMES",
    "APPROVAL_POLICIES",
    "ApprovalDecision",
    "ApprovalDecisionKind",
    "ApprovalOutcome",
    "ApprovalPolicy",
    "ApprovalRequest",
    "ApprovalStatus",
    "DEFAULT_APPROVAL_POLICY",
    "DEFAULT_PERMISSION_PRESET",
    "PERMISSION_PRESETS",
    "PermissionManager",
    "PermissionPreset",
    "PolicyEvaluation",
    "PolicyOutcome",
    "SessionResolver",
    "Subscriber",
    "ToolActionCategory",
    "classify_tool_action",
    "render_policy_context",
    "session_approval_policy_override",
    "session_sandbox_mode_override",
    "session_turn_open",
]
