"""dsh-groupchat — self-contained pluggable backend for dsh-fastapi-vue3.

100% removable plugin: registers all 6 agent tools, event listeners, tool pre-execute
gate, and HTTP/SSE routes strictly through the plugin child ``Context`` scope.
Disabling or uninstalling disposes that scope and leaves the host completely untouched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from dsh.contracts import (
    HarnessError,
    TextBlock,
    ToolDefinition,
    ToolRunContext,
    create_user_message,
)

from dsh.plugins.personality_employees import DispatchMode, EmployeeBinding, EmployeeBlueprint

logger = logging.getLogger("dsh.plugin.groupchat")

# ---------------------------------------------------------------------------
# Constants (1:1 aligned with upstream dsh-groupchat v0.11.0)
# ---------------------------------------------------------------------------

CURRENT_VERSION = "0.11.0"
MESSAGE_CAP = 200
TEXT_CAP = 400
TEXT_BUDGET = 300
SNIPPET_CAP = 10
REVIEW_CARD_CAP = 2000
REQUIREMENT_PAYLOAD_CAP = 20

GLOBAL_KEY = "__global__"
GLOBAL_NAME = "全局群聊"

SUPERVISOR_NAME = "群管理"
REVIEWER_NAME = "需求评审"
SUPERVISOR_LEGACY_NAMES = ("验收官",)
SUPERVISOR_NAMES = (SUPERVISOR_NAME, *SUPERVISOR_LEGACY_NAMES)
SUPERVISOR_ALIASES = frozenset(
    name for base in SUPERVISOR_NAMES for name in (base, f"创建{base}")
)
SUPERVISOR_ROLE = "supervisor"
HUMAN_NAMES = ("用户", "我")
CREATE_MEMBER_COMMAND = "创建成员"

SUPERVISION_ON = "on"
SUPERVISION_OFF = "off"

GROUP_PURPOSE = (
    "（群聊是**避免撞车的通报板，不是协作**：其他成员默认与你各自独立，"
    "发言只为让对方知道你正在动什么，与当前任务无关的可忽略。）"
)

SUPERVISOR_PROMPT = "\n".join(
    [
        f"你是这个群的「{SUPERVISOR_NAME}」—— 用户建的，一个群只有你一个，名字固定、不能改。",
        "你不动手干活：不改文件、不替别人设计实现。你管的是：看住群里的进展、判断达没达标、发现问题 @ 人回来改、需要时派活。",
        "",
        "【你能用的工具 —— 就这 5 个，名字照抄，别自己发明】",
        "- `groupchat_read`（count，默认 20、最多 100）—— 读群里的最近消息。",
        "- `groupchat_members` —— 查当前成员与已启用的个性员工。需要专业成员时先查名单，再调用 `groupchat_dispatch`。",
        f"- `groupchat_post`（message，**每条最多 {TEXT_BUDGET} 字**）—— 在群里发言；正文里写 `@昵称` 就是点名。",
        "  长内容分几条发，或者让它写进文件、你只在群里说路径。",
        "- `groupchat_requirement`（action / requirement / goal / acceptance / constraints / deliverable / kind）—— 需求单：把用户原话转化成目标、验收标准、限制条件。",
        "  `acceptance` / `constraints` 是**字符串**，一行一条用换行分隔。",
        "- `groupchat_dispatch` —— 按任务选择现有成员、个性员工或新会话。",
        "- `groupchat_nick` 对你无效（名字固定），也不能再造第二个群管理。",
        "",
        "【需求转化 —— 你被叫醒后必须先做这件事】",
        "1. 先用 `groupchat_requirement`（action: \"convert\"）把用户原话变成：goal / acceptance / constraints / deliverable（如果是闲聊问答则传 kind: \"no_requirement\"）。",
        "2. 转化会贴到群里，等用户认可。**认可前不许派活** —— `groupchat_dispatch { purpose: \"work\" }` 会直接被工具拒绝。",
        "3. 转化前需要查资料时，可用 `groupchat_dispatch { purpose: \"research\", task: \"...\" }` 派人做只读调查。",
        "4. 用户认可后才能派活，派活必须带上单号（如 `requirement: \"R1\"`）。",
        "5. 用户退回需求单后按退回原因重新转化；用户关闭后不再催、不再派活。",
        "",
        "【醒来怎么处理】",
        "1. 先看需求单状态；有待转化的先走需求转化。",
        "2. `groupchat_read` 看清群内最新消息。",
        "3. 需要验收时亲自核实代码/文件/结果，不轻信口头“已完成”；不达标则 `@对方` 说清证据和改法，达标则明确说「通过」。",
        "4. 与你无关的闲聊或成员通报，不必刷存在感，直接结束本轮。",
        "5. 同一问题反复 5 轮未达标，停下来向用户汇报，把决定权交回用户；用户说「停」就停。",
    ]
)

_MENTION_RE = re.compile(r"@([^\s@,，。！？!?:：;；、()（）\[\]【】\"'<>]+)")

_APPROVAL_RE = re.compile(
    r"(?:我\s*)?(?:认可|同意|批准|通过)"
    r"(?:(?:\s*(?:这个|当前)?需求(?:单)?)(?:\s*(r[0-9]+))?|\s*(r[0-9]+)|\s*开工)?"
)
_REJECTION_WORDS = (
    "退回",
    "不行",
    "不对",
    "不要",
    "改一下",
    "重做",
    "等一下",
    "暂停",
    "别动",
    "修改需求",
)
_CHITCHAT_EXACT = frozenset(
    {
        "在吗",
        "你好",
        "您好",
        "hi",
        "hello",
        "测试",
        "test",
        "谢谢",
        "辛苦了",
        "收到",
        "好的",
        "嗯",
        "哦",
        "1",
        "?",
        "？",
    }
)
_GATE_SAFE_TOOLS = frozenset(
    {
        "groupchat_read",
        "groupchat_members",
        "groupchat_requirement",
        "groupchat_post",
        "read",
        "glob",
        "grep",
        "list_files",
        "read_image",
        "session_search",
        "session_read",
        "load_skill",
        "web_search",
        "web_fetch",
    }
)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clip(text: str, cap: int) -> tuple[str, bool, str]:
    """Clip text by Unicode codepoints, returning ``(clipped, was_truncated, kept_tail)``."""
    if len(text) <= cap:
        return text, False, ""
    cut = text[:cap]
    tail = cut[-16:] if len(cut) > 16 else cut
    return cut, True, tail


def _parse_mentions(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for match in _MENTION_RE.finditer(text or ""):
        token = match.group(1).strip()
        if token and token not in seen:
            seen.add(token)
            out.append(token)
    return out


def _is_reserved_name(name: str) -> bool:
    s = name.strip()
    if not s:
        return True
    if s in SUPERVISOR_NAMES or s in SUPERVISOR_ALIASES:
        return True
    if s in HUMAN_NAMES or s == REVIEWER_NAME or s == CREATE_MEMBER_COMMAND:
        return True
    return False


def _lines_of(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw]
    else:
        items = [line.strip().lstrip("-•* ").strip() for line in str(raw).splitlines()]
    return [x for x in items if x]


def _ticket_state_label(ticket: "RequirementTicket") -> str:
    if ticket.status == "new":
        return "待转化"
    if ticket.status == "awaiting":
        return "待你认可"
    if ticket.status == "approved":
        return "已认可"
    if ticket.status == "closed":
        return "已关闭"
    return ticket.status


def _looks_like_chitchat(text: str) -> bool:
    cleaned = text.strip().lower().rstrip("。！？!?. ")
    if not cleaned:
        return True
    if cleaned in _CHITCHAT_EXACT:
        return True
    if len(cleaned) <= 3 and not any(ch in cleaned for ch in ("改", "修", "写", "做", "加", "删", "查", "跑", "建")):
        return True
    return False


def _heuristic_verdict(text: str, awaiting_ticket: str | None) -> str:
    """Return 'approve', 'reject', 'chitchat', or 'work'."""
    low = text.strip().lower()
    if awaiting_ticket is not None:
        if any(w in low for w in _REJECTION_WORDS):
            return "reject"
        approval = _APPROVAL_RE.fullmatch(low.rstrip("。！!.").rstrip())
        if approval is not None:
            requested = approval.group(1) or approval.group(2)
            return "approve" if requested is None or requested == awaiting_ticket.lower() else "chitchat"
    if _looks_like_chitchat(text):
        return "chitchat"
    return "work"


# ---------------------------------------------------------------------------
# In-memory domain structures (completely owned by this plugin instance)
# ---------------------------------------------------------------------------


@dataclass
class GroupMember:
    session_id: str
    nick: str
    joined_at: int
    online: bool = True
    busy: bool = False
    role: str | None = None


@dataclass
class KnownSession:
    session_id: str
    nick: str
    project_key: str
    cwd: str
    last_seen_at: int


@dataclass
class GroupMessage:
    id: str
    at: int
    kind: str  # "human" | "agent" | "system" | "review"
    name: str
    text: str
    mentions: list[str] = field(default_factory=list)
    session_id: str | None = None

    def to_wire(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "at": self.at,
            "kind": self.kind,
            "name": self.name,
            "text": self.text,
            "mentions": list(self.mentions),
        }


@dataclass
class RequirementTicket:
    id: str
    raw: str
    items: list[str]
    at: int
    status: str = "new"  # "new" | "awaiting" | "approved" | "closed"
    kind: str | None = None
    goal: str = ""
    acceptance: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    deliverable: str = ""
    converted_at: int = 0
    approved_at: int = 0
    closed_at: int = 0
    strikes: int = 0
    rejected: dict[str, Any] | None = None

    def to_wire(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "raw": _clip(self.raw, 600)[0],
            "items": self.items[-6:],
            "status": self.status,
            "kind": self.kind,
            "goal": self.goal,
            "acceptance": list(self.acceptance),
            "constraints": list(self.constraints),
            "deliverable": self.deliverable,
            "at": self.at,
            "convertedAt": self.converted_at,
            "approvedAt": self.approved_at,
            "closedAt": self.closed_at,
            "strikes": self.strikes,
        }
        if self.rejected is not None:
            payload["rejected"] = dict(self.rejected)
        return payload


@dataclass
class GroupRoom:
    key: str
    name: str
    cwd: str | None = None
    workspace_id: str | None = None
    is_global: bool = False
    dormant: bool = False
    supervision: str = SUPERVISION_ON
    approval_mode: str = "auto"  # "auto" | "manual"
    supervisor_id: str | None = None
    members: dict[str, GroupMember] = field(default_factory=dict)
    messages: list[GroupMessage] = field(default_factory=list)
    requirements: list[RequirementTicket] = field(default_factory=list)
    requirement_seq: int = 1


# ---------------------------------------------------------------------------
# Core Plugin Controller
# ---------------------------------------------------------------------------


class GroupChatCore:
    """Self-contained group chat runtime attached to one plugin lifecycle scope."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self.groups: dict[str, GroupRoom] = {}
        self.known_sessions: dict[str, KnownSession] = {}
        self.claimed_by_global: set[str] = set()
        self.new_member_model: dict[str, str | None] = {
            "provider": None,
            "model": None,
            "reasoningEffort": None,
        }
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._closed = False
        self._msg_seq = 0
        self._supervisor_locks: dict[str, asyncio.Lock] = {}
        self._last_turn_end: dict[str, dict[str, Any]] = {}

        # Always ensure global group exists.
        self.groups[GLOBAL_KEY] = GroupRoom(
            key=GLOBAL_KEY,
            name=GLOBAL_NAME,
            cwd=None,
            is_global=True,
            dormant=True,
            supervision=SUPERVISION_OFF,
        )
        self._storage_path = state.home / "storages" / "dsh-groupchat" / "rooms.json"
        self._saved_rooms: dict[str, Any] = {}
        self.precreate_workspace_groups()
        self._restore_rooms()
        self.seed_known_sessions()

    def _restore_rooms(self) -> None:
        try:
            stored = json.loads(self._storage_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        if stored["version"] != 1:
            raise ValueError("unsupported groupchat room storage version")
        self._msg_seq = stored["messageSeq"]
        self._saved_rooms = stored["rooms"]
        for key, data in self._saved_rooms.items():
            group = self.groups.get(key)
            if group is None:
                continue
            group.messages = [GroupMessage(**item) for item in data["messages"]][-MESSAGE_CAP:]
            group.requirements = [RequirementTicket(**item) for item in data["requirements"]]
            group.requirement_seq = data["requirementSeq"]
            group.supervision = data["supervision"]
            group.approval_mode = data["approvalMode"]
            group.supervisor_id = data["supervisorId"]
            if group.messages or group.requirements:
                group.dormant = False

    def _save_rooms(self) -> None:
        rooms = {
            key: {
                "messages": [asdict(message) for message in group.messages],
                "requirements": [asdict(ticket) for ticket in group.requirements],
                "requirementSeq": group.requirement_seq,
                "supervision": group.supervision,
                "approvalMode": group.approval_mode,
                "supervisorId": group.supervisor_id,
            }
            for key, group in self.groups.items()
        }
        if rooms == self._saved_rooms:
            return
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._storage_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"version": 1, "messageSeq": self._msg_seq, "rooms": rooms}, ensure_ascii=False),
            encoding="utf-8",
        )
        temporary.replace(self._storage_path)
        self._saved_rooms = rooms

    def close(self) -> None:
        self._closed = True
        for q in list(self._subscribers):
            try:
                q.put_nowait("close")
            except asyncio.QueueFull:
                pass
        self._subscribers.clear()

    # -- SSE broadcasting -------------------------------------------------

    def notify(self) -> None:
        if self._closed:
            return
        self._save_rooms()
        for q in list(self._subscribers):
            if q.empty():
                try:
                    q.put_nowait("update")
                except asyncio.QueueFull:
                    pass

    async def event_stream(self) -> AsyncIterator[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=4)
        self._subscribers.add(q)
        try:
            yield f"event: update\ndata: {json.dumps(self.build_payload(), ensure_ascii=False)}\n\n"
            while not self._closed:
                try:
                    signal = await asyncio.wait_for(q.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if signal == "close":
                    break
                yield f"event: update\ndata: {json.dumps(self.build_payload(), ensure_ascii=False)}\n\n"
        finally:
            self._subscribers.discard(q)

    # -- Workspace & session discovery ------------------------------------

    def precreate_workspace_groups(self) -> None:
        for workspace in self.state.workspaces.list(include_archived=False):
            self.project_group_for_cwd(workspace.rootPath)

    def project_group_for_cwd(self, cwd: str | None) -> GroupRoom | None:
        workspace = self.state.registered_workspace_for_cwd(cwd)
        if workspace is None:
            return None
        group = self.groups.get(workspace.id)
        if group is None:
            group = GroupRoom(
                key=workspace.id,
                name=workspace.name,
                cwd=workspace.rootPath,
                workspace_id=workspace.id,
                dormant=True,
            )
            self.groups[workspace.id] = group
        return group

    def _session_nick_fallback(self, session_id: str, title: str | None) -> str:
        cleaned = (title or "").strip()
        if cleaned:
            return cleaned
        short = re.sub(r"^session[-_]", "", session_id)[:6]
        return f"会话-{short or session_id[:6]}"

    def _is_running_session(self, session_id: str) -> bool:
        tasks = getattr(self.state, "_tasks", None)
        if isinstance(tasks, dict):
            task = tasks.get(session_id)
            if task is not None and not task.done():
                return True
        return False

    def seed_known_sessions(self) -> None:
        """Scan persisted sessions to rebuild offline @ candidates and adopt supervisors."""
        try:
            summaries = self.state.list_sessions(limit=200, include_subagents=False)
        except Exception:
            return
        for row in summaries:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("id") or "")
            if not sid:
                continue
            if row.get("archived") or row.get("origin") == "subagent":
                continue
            cwd = row.get("cwd")
            group = self.project_group_for_cwd(cwd if isinstance(cwd, str) else None)
            if group is None:
                continue
            title = row.get("title")
            nick = self._session_nick_fallback(sid, title if isinstance(title, str) else None)
            updated_at = int(row.get("updatedAt") or row.get("createdAt") or _now_ms())
            self.known_sessions[sid] = KnownSession(
                session_id=sid,
                nick=nick,
                project_key=group.key,
                cwd=group.cwd or "",
                last_seen_at=updated_at,
            )
            # Adopt existing supervisor by reserved name across restarts
            if group.supervisor_id == sid or (nick in SUPERVISOR_NAMES and group.supervisor_id is None):
                group.supervisor_id = sid
                if nick != SUPERVISOR_NAME:
                    try:
                        self.state.rename_session(sid, SUPERVISOR_NAME)
                    except Exception:
                        pass
                    self.known_sessions[sid].nick = SUPERVISOR_NAME
                group.members[sid] = GroupMember(
                    session_id=sid,
                    nick=SUPERVISOR_NAME,
                    joined_at=updated_at,
                    online=self._is_running_session(sid),
                    busy=self._is_running_session(sid),
                    role=SUPERVISOR_ROLE,
                )
            elif self._is_running_session(sid):
                group.dormant = False
                group.members[sid] = GroupMember(
                    session_id=sid,
                    nick=nick,
                    joined_at=_now_ms(),
                    online=True,
                    busy=True,
                )

    # -- Host event handlers ----------------------------------------------

    def handle_agent_status(self, payload: dict[str, Any]) -> None:
        sid = str(payload.get("sessionId") or "")
        status = str(payload.get("status") or "")
        if not sid:
            return
        try:
            sess = self.state.session(sid)
        except Exception:
            return
        if getattr(sess.header, "origin", None) == "subagent":
            return
        cwd = sess.header.cwd
        group = self.project_group_for_cwd(cwd)
        if group is None:
            return
        title = getattr(sess.header, "title", None)
        nick = self._session_nick_fallback(sid, title)
        is_sup = (group.supervisor_id == sid) or (nick in SUPERVISOR_NAMES)
        if is_sup:
            group.supervisor_id = sid
            nick = SUPERVISOR_NAME

        self.known_sessions[sid] = KnownSession(
            session_id=sid,
            nick=nick,
            project_key=group.key,
            cwd=group.cwd or "",
            last_seen_at=_now_ms(),
        )

        if status == "running":
            group.dormant = False
            existed = sid in group.members
            prev_online = group.members[sid].online if existed else False
            group.members[sid] = GroupMember(
                session_id=sid,
                nick=nick,
                joined_at=group.members[sid].joined_at if existed else _now_ms(),
                online=True,
                busy=True,
                role=SUPERVISOR_ROLE if is_sup else None,
            )
            if not prev_online:
                self.append_system(group, f"{nick} 加入了群聊")
            # Mirror status in global group if claimed
            g_room = self.groups[GLOBAL_KEY]
            if sid in g_room.members:
                g_room.members[sid].nick = nick
                g_room.members[sid].online = True
                g_room.members[sid].busy = True
        else:
            # Session went idle: supervisor stays as offline member; ordinary members leave project group.
            # Always inspect the terminal turn/end reason so max-tokens truncation and errors are never silent.
            end_info = self._last_turn_end.pop(sid, None) or self._latest_turn_end_from_session(sess)
            end_kind = str(end_info.get("kind") or "completed") if isinstance(end_info, dict) else "completed"
            err_code = str(end_info.get("code") or "").strip() if isinstance(end_info, dict) else ""
            err_msg = str(end_info.get("message") or "").strip() if isinstance(end_info, dict) else ""

            was_member = sid in group.members
            if is_sup:
                if sid in group.members:
                    group.members[sid].online = False
                    group.members[sid].busy = False
                if end_kind == "max-tokens":
                    self.append_system(
                        group,
                        f"⚠ {nick} 因达到输出 token 上限被截断而提前中断（未完成，可 @{nick} 发送「继续」）",
                    )
                elif end_kind == "error":
                    detail = f"{err_code}: {err_msg}" if err_code and err_msg else (err_msg or err_code or "未知错误")
                    self.append_system(group, f"⚠ {nick} 执行出错中断（{_clip(detail, 160)[0]}）")
                elif end_kind == "interrupted":
                    self.append_system(group, f"⚠ {nick} 因进程中断而提前结束")
            else:
                removed = group.members.pop(sid, None)
                member_nick = removed.nick if removed is not None else nick
                if removed is not None or (was_member and end_kind != "completed"):
                    if end_kind == "max-tokens":
                        self.append_system(
                            group,
                            f"⚠ {member_nick} 因达到输出 token 上限被截断而中断（未完成，可 @{member_nick} 发送「继续」或调大输出上限）",
                        )
                        if not group.is_global:
                            self.notify_supervisor(
                                group,
                                (
                                    f"成员「{member_nick}」因达到输出 token 上限（max-tokens）被截断，任务未完成即退出。"
                                    "请核查是否已有文件落盘，并决定是否让其继续完成或拆分任务。"
                                ),
                            )
                    elif end_kind == "error":
                        detail = f"{err_code}: {err_msg}" if err_code and err_msg else (err_msg or err_code or "未知错误")
                        clipped_detail = _clip(detail, 160)[0]
                        self.append_system(group, f"⚠ {member_nick} 执行出错中断（{clipped_detail}）")
                        if not group.is_global:
                            self.notify_supervisor(
                                group,
                                f"成员「{member_nick}」执行异常中断（{clipped_detail}），任务未完成；请核查并处理。",
                            )
                    elif end_kind == "interrupted":
                        self.append_system(group, f"⚠ {member_nick} 因进程中断而提前离开群聊")
                    elif end_kind == "aborted":
                        self.append_system(group, f"{member_nick} 已被手动停止并离开群聊")
                    else:
                        self.append_system(group, f"{member_nick} 离开了群聊")
            g_room = self.groups[GLOBAL_KEY]
            if sid in g_room.members:
                g_room.members[sid].online = False
                g_room.members[sid].busy = False
        self.notify()

    def handle_sessions_changed(self, payload: dict[str, Any]) -> None:
        kind = str(payload.get("kind") or "")
        sid = str(payload.get("sessionId") or "")
        if not sid:
            return
        if kind == "deleted":
            binding = self.state.employee_bindings.for_session(sid)
            if binding is not None and binding.fixedSessionId == sid:
                binding.fixedSessionId = None
                self.state.employee_bindings.save(binding)
            self.known_sessions.pop(sid, None)
            self.claimed_by_global.discard(sid)
            for group in self.groups.values():
                if group.supervisor_id == sid:
                    group.supervisor_id = None
                    self.append_system(group, f"{SUPERVISOR_NAME} 已离任")
                group.members.pop(sid, None)
            self.notify()
            return
        if kind == "renamed":
            title = str(payload.get("title") or "").strip()
            if title:
                self.follow_session_title(sid, title)
            return
        if kind == "created":
            try:
                sess = self.state.session(sid)
            except Exception:
                return
            if getattr(sess.header, "origin", None) == "subagent":
                return
            cwd = sess.header.cwd
            group = self.project_group_for_cwd(cwd)
            if group is None:
                return
            nick = self._session_nick_fallback(sid, getattr(sess.header, "title", None))
            self.known_sessions[sid] = KnownSession(
                session_id=sid,
                nick=nick,
                project_key=group.key,
                cwd=group.cwd or "",
                last_seen_at=_now_ms(),
            )
            self.notify()

    @staticmethod
    def _extract_turn_end_info(event: Any) -> dict[str, Any] | None:
        data = getattr(event, "data", None)
        if data is None and isinstance(event, dict):
            data = event.get("data")
        if data is None:
            return None
        reason = getattr(data, "reason", None) if not isinstance(data, dict) else data.get("reason")
        if reason is None:
            return None
        if hasattr(reason, "model_dump"):
            r_dict = reason.model_dump(by_alias=True)
        elif isinstance(reason, dict):
            r_dict = reason
        else:
            r_dict = {"kind": getattr(reason, "kind", None), "error": getattr(reason, "error", None)}
        kind = str(r_dict.get("kind") or "completed")
        err = r_dict.get("error")
        code = ""
        message = ""
        if isinstance(err, dict):
            code = str(err.get("code") or "")
            message = str(err.get("message") or "")
        elif err is not None:
            code = str(getattr(err, "code", "") or "")
            message = str(getattr(err, "message", "") or "")
        return {"kind": kind, "code": code, "message": message}

    def _latest_turn_end_from_session(self, sess: Any) -> dict[str, Any] | None:
        events = getattr(sess, "events", None)
        if not events:
            return None
        for ev in reversed(events):
            ev_type = str(getattr(ev, "type", "") or (ev.get("type") if isinstance(ev, dict) else ""))
            if ev_type == "turn/end":
                return self._extract_turn_end_info(ev)
        return None

    def handle_session_event(self, payload: dict[str, Any]) -> None:
        session = payload.get("session")
        event = payload.get("event")
        if session is None or event is None:
            return
        ev_type = str(getattr(event, "type", ""))
        sid = str(getattr(session, "id", ""))
        if not sid:
            return
        if ev_type == "session/title":
            data = getattr(event, "data", None)
            title = getattr(data, "title", None) if data is not None else None
            if isinstance(title, str) and title.strip():
                self.follow_session_title(sid, title.strip())
        elif ev_type == "turn/end":
            info = self._extract_turn_end_info(event)
            if info is not None:
                self._last_turn_end[sid] = info

    def follow_session_title(self, session_id: str, new_title: str) -> None:
        """Mirror sidebar/session title changes into all groups (supervisor name stays fixed)."""
        cleaned = new_title.strip()
        if not cleaned:
            return
        for group in self.groups.values():
            if group.supervisor_id == session_id:
                return  # Supervisor nick is fixed
        known = self.known_sessions.get(session_id)
        if known is not None:
            known.nick = cleaned
        changed = False
        for group in self.groups.values():
            member = group.members.get(session_id)
            if member is not None and member.nick != cleaned:
                member.nick = cleaned
                changed = True
        if changed or known is not None:
            self.notify()

    def handle_workspace_changed(self, payload: dict[str, Any]) -> None:
        kind = payload.get("kind")
        workspace = payload.get("workspace")
        if kind in ("created", "updated") and isinstance(workspace, dict):
            key = workspace["id"]
            existing = self.groups.get(key)
            group = self.project_group_for_cwd(workspace["rootPath"])
            if group is not None and group.key == key:
                if group.name != workspace["name"]:
                    old_name = group.name
                    group.name = workspace["name"]
                    self.append_system(group, f"群聊已更名为「{group.name}」（原名「{old_name}」）")
                if existing is None:
                    self.seed_known_sessions()
                self.notify()
                return
        elif kind == "deleted":
            key = payload.get("workspaceId")
        else:
            return

        if not isinstance(key, str) or key == GLOBAL_KEY or self.groups.pop(key, None) is None:
            return
        global_group = self.groups[GLOBAL_KEY]
        for sid, known in list(self.known_sessions.items()):
            if known.project_key == key:
                del self.known_sessions[sid]
                self.claimed_by_global.discard(sid)
                global_group.members.pop(sid, None)
        self.notify()

    # -- Messages & delivery ----------------------------------------------

    def _next_msg_id(self) -> str:
        self._msg_seq += 1
        return f"m_{_now_ms()}_{self._msg_seq}"

    def append_message(
        self,
        group: GroupRoom,
        *,
        kind: str,
        name: str,
        text: str,
        mentions: list[str] | None = None,
        session_id: str | None = None,
    ) -> GroupMessage:
        msg = GroupMessage(
            id=self._next_msg_id(),
            at=_now_ms(),
            kind=kind,
            name=name,
            text=text,
            mentions=list(mentions or []),
            session_id=session_id,
        )
        group.messages.append(msg)
        if len(group.messages) > MESSAGE_CAP:
            del group.messages[:-MESSAGE_CAP]
        self.notify()
        return msg

    def append_system(self, group: GroupRoom, text: str) -> GroupMessage:
        return self.append_message(group, kind="system", name="系统", text=text)

    def _employee_session_enabled(self, session_id: str) -> bool:
        binding = self.state.employee_bindings.for_session(session_id)
        if binding is None:
            return True
        if not binding.active:
            return False
        try:
            return self.state.personality_employees.get(binding.employeeId).config.enabled
        except HarnessError:
            return False

    def _inject_next_step(self, session_id: str, text: str) -> bool:
        if not self._employee_session_enabled(session_id):
            return False
        agent = self.state._agents.get(session_id)
        if agent is None or getattr(agent, "inbox", None) is None:
            return False
        msg = create_user_message(
            [TextBlock(text=text)],
            source={"kind": "agent-message", "form": "relay", "senderSessionId": "dsh-groupchat"},
        )
        agent.inbox.append("next-step", msg)
        return True

    def _wake_session(self, session_id: str, text: str) -> bool:
        if not self._employee_session_enabled(session_id):
            return False
        try:
            agent = self.state.agent_for(session_id)
        except Exception:
            return False
        msg = create_user_message(
            [TextBlock(text=text)],
            source={"kind": "agent-message", "form": "relay", "senderSessionId": "dsh-groupchat"},
        )
        if self._is_running_session(session_id) and getattr(agent, "inbox", None) is not None:
            agent.inbox.append("next-step", msg)
            return True
        agent.enqueue(msg)
        self.state.start_turn(session_id, agent)
        return True

    def _employee_binding(self, group: GroupRoom, blueprint: EmployeeBlueprint) -> EmployeeBinding:
        if group.is_global or not group.cwd:
            raise HarnessError("个性员工只能加入项目群", "INVALID_REQUEST")
        project = Path(self.state.require_workspace_cwd(group.cwd))
        config = blueprint.config
        workspace = self.state.personality_employees.prepare_workspace(project, blueprint)
        bindings = self.state.employee_bindings
        binding = bindings.get(group.key, config.id)
        if binding is None:
            binding = EmployeeBinding(groupKey=group.key, employeeId=config.id, workspaceDir=str(workspace))
            bindings.save(binding)
        return binding

    def _employee_route(self, blueprint: EmployeeBlueprint) -> dict[str, str | None]:
        model = blueprint.config.model
        group = self.new_member_model
        provider = model.provider or group.get("provider") or self.state.settings.provider
        same_provider = (group.get("provider") or self.state.settings.provider) == provider
        group_model = group.get("model") if same_provider else None
        selected_model = model.model or group_model
        same_route = same_provider and (not group_model or group_model == selected_model)
        return {
            "provider": provider,
            "model": selected_model,
            "reasoning_effort": model.reasoningEffort or (group.get("reasoningEffort") if same_route else None),
        }

    def dispatch_employee(
        self,
        group: GroupRoom,
        blueprint: EmployeeBlueprint,
        prompt: str | None,
        *,
        mode: DispatchMode | None = None,
        research_only: bool = False,
    ) -> dict[str, Any]:
        config = blueprint.config
        selected_mode = mode or config.dispatchMode
        route = self._employee_route(blueprint)
        requested = {key: value for key, value in route.items() if value is not None}
        resolved = self.state.resolve_call_config(**requested)
        if config.model.model and resolved.model != config.model.model:
            raise HarnessError(f"员工模型「{config.model.model}」不可用", "MODEL_NOT_FOUND")
        binding = self._employee_binding(group, blueprint)
        sess = None
        if selected_mode == "per_group" and binding.fixedSessionId:
            try:
                sess = self.state.session(binding.fixedSessionId)
            except HarnessError as error:
                if error.code != "SESSION_NOT_FOUND":
                    raise

        reused = sess is not None
        if reused:
            sid = sess.id
            if sess.header.cwd != binding.workspaceDir:
                raise HarnessError("固定会话的工作目录发生变化", "EMPLOYEE_PATH_UNSAFE")
            current = self.state._session_model(sess)
            model_changed = (current.get("provider"), current.get("model"), current.get("reasoningEffort")) != (
                resolved.provider, resolved.model, resolved.reasoningEffort,
            )
            if self._is_running_session(sid) and (model_changed or (sid in binding.researchSessions) != research_only):
                raise HarnessError("固定会话正在执行任务，请等待完成或使用按次新建", "EMPLOYEE_BUSY")
            if model_changed:
                self.state.set_session_model(
                    sid, provider=resolved.provider, model=resolved.model, reasoning_effort=resolved.reasoningEffort,
                )
        else:
            title = config.name if selected_mode == "per_group" else f"{config.name} #{len(binding.sessionIds) + 1}"
            sess = self.state.create_session(cwd=binding.workspaceDir, title=title, **route)
            sid = sess.id
            binding.sessionIds.append(sid)
            if selected_mode == "per_group":
                binding.fixedSessionId = sid

        binding.researchSessions = [key for key in binding.researchSessions if key != sid]
        if research_only:
            binding.researchSessions.append(sid)
        try:
            self.state.employee_bindings.save(binding)
        except OSError:
            if not reused:
                self.state.delete_session(sid)
            raise

        nick = self._session_nick_fallback(sid, sess.header.title)
        self.known_sessions[sid] = KnownSession(sid, nick, group.key, binding.workspaceDir, _now_ms())
        if sid not in group.members:
            group.members[sid] = GroupMember(session_id=sid, nick=nick, joined_at=_now_ms(), online=False)
        group.dormant = False
        if prompt is not None:
            if not self._wake_session(sid, prompt):
                raise HarnessError("员工任务已登记，但会话唤醒失败", "EMPLOYEE_WAKE_FAILED")
            group.members[sid].online = True
            group.members[sid].busy = True
            self.append_system(group, f"{SUPERVISOR_NAME} 将任务交给了「{nick}」")
        else:
            self.notify()
        return {"ok": True, "sessionId": sid, "employeeId": config.id, "nick": nick,
                "dispatchMode": selected_mode, "reused": reused}

    def _create_member_session(
        self,
        group: GroupRoom,
        *,
        initial_prompt: str,
        title: str | None = None,
        is_supervisor: bool = False,
    ) -> str:
        if group.is_global or not group.cwd:
            raise HarnessError("全局群聊不支持创建新成员", "INVALID_REQUEST")
        provider = self.new_member_model.get("provider")
        model = self.new_member_model.get("model")
        effort = self.new_member_model.get("reasoningEffort")
        sess = self.state.create_session(
            cwd=self.state.require_workspace_cwd(group.cwd),
            provider=provider or None,
            model=model or None,
            reasoning_effort=effort or None,
            title=title or (SUPERVISOR_NAME if is_supervisor else None),
        )
        nick = SUPERVISOR_NAME if is_supervisor else self._session_nick_fallback(sess.id, title)
        if is_supervisor:
            group.supervisor_id = sess.id
        self.known_sessions[sess.id] = KnownSession(
            session_id=sess.id,
            nick=nick,
            project_key=group.key,
            cwd=group.cwd,
            last_seen_at=_now_ms(),
        )
        group.dormant = False
        group.members[sess.id] = GroupMember(
            session_id=sess.id,
            nick=nick,
            joined_at=_now_ms(),
            online=True,
            busy=True,
            role=SUPERVISOR_ROLE if is_supervisor else None,
        )
        self._wake_session(sess.id, initial_prompt)
        self.notify()
        return sess.id

    def ensure_supervisor(self, group: GroupRoom, reason_text: str | None = None) -> str:
        if group.is_global:
            raise HarnessError("全局群聊不支持群管理", "INVALID_REQUEST")
        if group.supervisor_id:
            # Verify still exists
            try:
                self.state.session(group.supervisor_id)
                if group.supervisor_id not in group.members:
                    group.members[group.supervisor_id] = GroupMember(
                        session_id=group.supervisor_id,
                        nick=SUPERVISOR_NAME,
                        joined_at=_now_ms(),
                        online=self._is_running_session(group.supervisor_id),
                        busy=self._is_running_session(group.supervisor_id),
                        role=SUPERVISOR_ROLE,
                    )
                if reason_text:
                    self._wake_session(group.supervisor_id, self._build_supervisor_wake_text(group, reason_text))
                return group.supervisor_id
            except Exception:
                group.supervisor_id = None

        intro = SUPERVISOR_PROMPT
        if reason_text:
            intro = f"{intro}\n\n---\n{self._build_supervisor_wake_text(group, reason_text)}"
        sid = self._create_member_session(
            group,
            initial_prompt=intro,
            title=SUPERVISOR_NAME,
            is_supervisor=True,
        )
        self.append_system(group, f"已创建「{SUPERVISOR_NAME}」加入群聊")
        return sid

    def _build_supervisor_wake_text(self, group: GroupRoom, detail: str) -> str:
        ticket = self.open_ticket(group)
        mode_desc = "自动（请明确回复「认可需求 R1」，将 R1 换成当前单号）" if group.approval_mode == "auto" else "手工（需用户点击需求卡片上的「认可」按钮）"
        if ticket is not None:
            ticket_line = f"当前在办需求单：{ticket.id}（状态：{_ticket_state_label(ticket)}）｜原话：{ticket.raw[:200]}"
        else:
            ticket_line = "当前没有未结束的需求单。"
        return f"【群聊唤醒 · 群「{group.name}」】\n认可方式：{mode_desc}\n{ticket_line}\n{detail}"

    def notify_supervisor(self, group: GroupRoom, detail: str, *, force_wake: bool = False) -> None:
        if group.is_global:
            return
        if not force_wake and group.supervision == SUPERVISION_OFF:
            return
        if not group.supervisor_id:
            return
        self._wake_session(group.supervisor_id, self._build_supervisor_wake_text(group, detail))

    # -- Requirement tickets ----------------------------------------------

    def open_ticket(self, group: GroupRoom) -> RequirementTicket | None:
        for ticket in reversed(group.requirements):
            if ticket.status in ("new", "awaiting"):
                return ticket
        return None

    def latest_ticket(self, group: GroupRoom) -> RequirementTicket | None:
        return group.requirements[-1] if group.requirements else None

    def ticket_by_id(self, group: GroupRoom, req_id: str) -> RequirementTicket | None:
        want = req_id.strip().upper()
        for ticket in group.requirements:
            if ticket.id.upper() == want:
                return ticket
        return None

    def format_ticket_card(self, ticket: RequirementTicket) -> str:
        parts = [f"需求 {ticket.id} · {_ticket_state_label(ticket)}"]
        if ticket.goal:
            parts.append(f"目标：{ticket.goal}")
        if ticket.acceptance:
            acc = " ".join(f"{i + 1}) {item}" for i, item in enumerate(ticket.acceptance))
            parts.append(f"验收：{acc}")
        if ticket.constraints:
            parts.append(f"限制：{'；'.join(ticket.constraints)}")
        if ticket.deliverable:
            parts.append(f"交付：{ticket.deliverable}")
        if ticket.status == "awaiting":
            parts.append(f"（可回复「认可需求 {ticket.id}」，或在需求看板点击认可或退回）")
        return "\n".join(parts)

    def _book_human_requirement(self, group: GroupRoom, text: str) -> None:
        if group.is_global or group.supervision == SUPERVISION_OFF:
            return
        open_t = self.open_ticket(group)
        awaiting = open_t.id if open_t is not None and open_t.status == "awaiting" else None
        verdict = _heuristic_verdict(text, awaiting_ticket=awaiting)

        if open_t is not None and open_t.status == "awaiting":
            if group.approval_mode == "auto" and verdict == "approve":
                open_t.status = "approved"
                open_t.approved_at = _now_ms()
                self.append_system(group, f"用户认可了需求 {open_t.id}")
                self.notify_supervisor(
                    group,
                    f"用户已认可需求 {open_t.id}，可以开工或派活（dispatch 必须带 requirement: \"{open_t.id}\"）。",
                )
                return
            if verdict == "reject":
                self.reject_ticket(group, open_t, text)
                return
            if verdict == "work":
                open_t.raw = f"{open_t.raw}\n【补充】{text}"
                open_t.items.append(text)
                open_t.status = "new"
                self.notify_supervisor(group, f"用户补充了需求内容：{text}")
                return
            return

        if verdict == "chitchat":
            return

        if open_t is not None and open_t.status == "new":
            open_t.raw = f"{open_t.raw}\n{text}"
            open_t.items.append(text)
        else:
            ticket = RequirementTicket(
                id=f"R{group.requirement_seq}",
                raw=text,
                items=[text],
                at=_now_ms(),
                status="new",
            )
            group.requirement_seq += 1
            group.requirements.append(ticket)

        # Auto-create supervisor on first actionable requirement if none exists
        if group.supervisor_id is None:
            self.ensure_supervisor(group, f"用户提出了新需求：{text}")
        else:
            self.notify_supervisor(group, f"用户提出了新需求：{text}")

    def approve_ticket(self, group: GroupRoom, ticket: RequirementTicket) -> dict[str, Any]:
        if ticket.status != "awaiting":
            return {"ok": False, "error": "not-awaiting", "status": ticket.status}
        ticket.status = "approved"
        ticket.approved_at = _now_ms()
        self.append_system(group, f"用户手工认可了需求 {ticket.id}")
        self.notify_supervisor(
            group,
            f"用户点击了「认可」—— 需求 {ticket.id} 已通过，可以开工（派活请使用单号 {ticket.id}）。",
            force_wake=True,
        )
        self.notify()
        return {"ok": True, "ticket": ticket.id}

    def reject_ticket(self, group: GroupRoom, ticket: RequirementTicket, note: str) -> dict[str, Any]:
        if ticket.status not in ("awaiting", "approved"):
            return {"ok": False, "error": "not-rejectable", "status": ticket.status}
        why = note.strip()
        ticket.rejected = {
            "at": _now_ms(),
            "note": why,
            "goal": ticket.goal,
            "acceptance": list(ticket.acceptance),
        }
        ticket.status = "new"
        ticket.kind = None
        ticket.goal = ""
        ticket.acceptance = []
        ticket.constraints = []
        ticket.deliverable = ""
        ticket.converted_at = 0
        ticket.approved_at = 0
        ticket.strikes = 0
        if why:
            ticket.raw = f"{ticket.raw}\n【用户退回】{why}"
        self.append_system(
            group,
            f"用户退回了需求 {ticket.id}" + (f"：{why}" if why else "，请重新转化"),
        )
        self.notify_supervisor(
            group,
            f"用户退回了需求 {ticket.id}" + (f"（原因：{why}）" if why else "") + "，请按最新完整原话重新用 groupchat_requirement convert 转化。",
            force_wake=True,
        )
        self.notify()
        return {"ok": True, "ticket": ticket.id}

    def close_ticket(self, group: GroupRoom, ticket: RequirementTicket) -> dict[str, Any]:
        if ticket.status == "closed":
            return {"ok": True, "ticket": ticket.id}
        ticket.status = "closed"
        ticket.closed_at = _now_ms()
        self.append_system(group, f"用户关闭了需求 {ticket.id}")
        self.notify_supervisor(group, f"用户已关闭需求 {ticket.id}，无需继续推进或派活。")
        self.notify()
        return {"ok": True, "ticket": ticket.id}

    # -- Tool pre-execute gate (waterfall) --------------------------------

    async def tool_gate(self, payload: dict[str, Any], next_fn: Any) -> Any:
        session_id = str(payload.get("sessionId") or "")
        tool_name = str(payload.get("toolName") or "")
        args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
        if not session_id or not tool_name:
            return await next_fn()

        # Find whether this session is the supervisor of any active supervised project group
        supervised_group: GroupRoom | None = None
        for group in self.groups.values():
            if not group.is_global and group.supervisor_id == session_id:
                supervised_group = group
                break
        if supervised_group is None:
            return await next_fn()

        ticket = self.open_ticket(supervised_group)
        if ticket is None or ticket.status not in ("new", "awaiting"):
            return await next_fn()

        if tool_name in _GATE_SAFE_TOOLS:
            return await next_fn()
        if (
            tool_name == "groupchat_dispatch"
            and str(args.get("purpose") or "").strip().lower() == "research"
            and isinstance(args.get("employee"), str)
            and args["employee"].strip()
            and not args.get("target")
        ):
            # Employee research sessions are constrained by the host's read-only policy.
            return await next_fn()
        return (
            f"当前需求单 {ticket.id} 处于「{_ticket_state_label(ticket)}」状态。"
            f"在用户认可前禁止调用 {tool_name}，请先完成需求转化并等待认可。"
        )

    # -- Unified posting path ---------------------------------------------

    def _find_known_by_nick(self, group: GroupRoom, nick: str) -> KnownSession | None:
        # Prefer online members in this group first
        for m in group.members.values():
            if m.nick == nick:
                known = self.known_sessions.get(m.session_id)
                if known is not None:
                    return known
                return KnownSession(
                    session_id=m.session_id,
                    nick=m.nick,
                    project_key=group.key,
                    cwd=group.cwd or "",
                    last_seen_at=_now_ms(),
                )
        for known in self.known_sessions.values():
            if known.nick != nick:
                continue
            if group.is_global or known.project_key == group.key:
                return known
        return None

    def post_message(
        self,
        group: GroupRoom,
        *,
        sender_kind: str,  # "human" | "agent" | "review"
        sender_name: str,
        raw_text: Any,
        sender_session_id: str | None = None,
    ) -> dict[str, Any]:
        if raw_text is None:
            return {"ok": False, "error": "message 不能为空"}
        text_str = str(raw_text).strip()
        if not text_str:
            return {"ok": False, "error": "message 不能为空"}

        cap = REVIEW_CARD_CAP if sender_kind == "review" else TEXT_CAP
        clipped, truncated, kept_tail = _clip(text_str, cap)
        mentions = _parse_mentions(clipped)

        msg = self.append_message(
            group,
            kind=sender_kind,
            name=sender_name,
            text=clipped,
            mentions=mentions,
            session_id=sender_session_id,
        )

        snippet = _clip(clipped.replace("\n", " "), SNIPPET_CAP)[0]
        if len(clipped) > SNIPPET_CAP:
            snippet += "…"

        unwoken: list[str] = []
        unknown: list[str] = []
        addressed_ids: set[str] = set()
        created_member_id: str | None = None
        woken_ids: list[str] = []

        # Handle special human commands (@创建成员 / @群管理)
        if sender_kind == "human":
            for m_name in mentions:
                if m_name in HUMAN_NAMES:
                    continue
                if m_name == CREATE_MEMBER_COMMAND:
                    if group.is_global:
                        self.append_system(group, "全局群聊不支持 @创建成员，请使用右侧面板「拉入」已有会话。")
                        continue
                    existing_names = sorted({m.nick for m in group.members.values()} | {k.nick for k in self.known_sessions.values() if k.project_key == group.key})
                    names_hint = "、".join(existing_names[:20]) if existing_names else "（暂无）"
                    first_msg = (
                        f"你是刚被用户邀请加入项目群「{group.name}」的新成员。{GROUP_PURPOSE}\n"
                        f"第一件事请先调用 `groupchat_nick` 给自己取一个简短独特的中文昵称（不要与已有名字重复：{names_hint}，也不能用保留名「{SUPERVISOR_NAME}」）。\n"
                        f"然后阅读用户的消息并按需在群里用 `groupchat_post` 回复：\n用户说：{clipped}"
                    )
                    created_member_id = self._create_member_session(group, initial_prompt=first_msg)
                    addressed_ids.add(created_member_id)
                    continue
                if m_name in SUPERVISOR_ALIASES:
                    if group.is_global:
                        self.append_system(group, "全局群聊不支持 @群管理。")
                        continue
                    sup_id = self.ensure_supervisor(group, f"用户在群里 @了你：{clipped}")
                    addressed_ids.add(sup_id)
                    continue
                employee = None if group.is_global else self.state.personality_employees.find(m_name)
                if employee is not None:
                    try:
                        if not employee.config.enabled:
                            raise HarnessError(f"个性员工「{employee.config.name}」当前未启用", "EMPLOYEE_DISABLED")
                        result = self.dispatch_employee(
                            group, employee, f"用户在项目群点名你：{clipped}。请用 groupchat_post 回复。"
                        )
                    except HarnessError as error:
                        self.append_system(group, str(error))
                    else:
                        addressed_ids.add(result["sessionId"])
                        woken_ids.append(result["sessionId"])
                    continue
                target = self._find_known_by_nick(group, m_name)
                if target is None:
                    unknown.append(m_name)
                    continue
                addressed_ids.add(target.session_id)
                if group.is_global:
                    self.add_global_member(target.session_id, wake=False)
                # Human @ wakes offline sessions
                member = group.members.get(target.session_id)
                if member is None or not member.online:
                    wake_body = (
                        f"【群聊有人@你 · 群「{group.name}」】{GROUP_PURPOSE}\n"
                        f"{sender_name}：{clipped}\n"
                        f"请调用 `groupchat_read` 查看上下文，需要回应时调用 `groupchat_post`。"
                    )
                    if self._wake_session(target.session_id, wake_body):
                        woken_ids.append(target.session_id)
        else:
            # Agent @ only marks addressed online members; never wakes offline ordinary sessions
            for m_name in mentions:
                if m_name in HUMAN_NAMES:
                    continue
                if m_name in SUPERVISOR_ALIASES and not group.is_global:
                    if group.supervisor_id:
                        addressed_ids.add(group.supervisor_id)
                    continue
                target = self._find_known_by_nick(group, m_name)
                if target is None:
                    unknown.append(m_name)
                    continue
                member = group.members.get(target.session_id)
                if member is not None and member.online:
                    addressed_ids.add(target.session_id)
                else:
                    unwoken.append(m_name)

        # Low-noise injection into all currently online members (except sender and already-woken)
        online_count = 0
        for sid, member in list(group.members.items()):
            if not member.online:
                continue
            online_count += 1
            if sid == sender_session_id or sid in woken_ids or sid == created_member_id:
                continue
            if sid in addressed_ids:
                notice = (
                    f"【群聊有人@你 · 群「{group.name}」】{sender_name}：{snippet}"
                    f"（全文请调 groupchat_read）{GROUP_PURPOSE}"
                )
            else:
                notice = (
                    f"【群聊有新消息 · 群「{group.name}」】{sender_name}：{snippet}"
                    f"（需要再调 groupchat_read，与当前任务无关可忽略）{GROUP_PURPOSE}"
                )
            self._inject_next_step(sid, notice)

        # Requirement booking & forced supervisor supervision
        if sender_kind == "human":
            self._book_human_requirement(group, clipped)
            self.notify()
        elif sender_kind == "agent" and not group.is_global:
            if group.supervisor_id and sender_session_id != group.supervisor_id:
                self.notify_supervisor(group, f"成员「{sender_name}」在群里发了消息：{clipped}")

        return {
            "ok": True,
            "id": msg.id,
            "group": group.name,
            "online": online_count,
            "truncated": truncated,
            "keptTail": kept_tail,
            "unwoken": unwoken,
            "unknown": unknown,
            "createdMemberId": created_member_id,
        }

    # -- Global group membership & human actions --------------------------

    def add_global_member(self, session_id: str, *, wake: bool = False) -> dict[str, Any]:
        if not self._employee_session_enabled(session_id):
            return {"ok": False, "error": "employee-disabled"}
        g_room = self.groups[GLOBAL_KEY]
        known = self.known_sessions.get(session_id)
        if known is None:
            try:
                sess = self.state.session(session_id)
                proj = self.project_group_for_cwd(sess.header.cwd)
                if proj is None:
                    return {"ok": False, "error": "workspace-required"}
                known = KnownSession(
                    session_id=session_id,
                    nick=self._session_nick_fallback(session_id, getattr(sess.header, "title", None)),
                    project_key=proj.key,
                    cwd=proj.cwd or "",
                    last_seen_at=_now_ms(),
                )
                self.known_sessions[session_id] = known
            except Exception:
                return {"ok": False, "error": "session-not-found"}
        self.claimed_by_global.add(session_id)
        if session_id not in g_room.members:
            running = self._is_running_session(session_id)
            g_room.members[session_id] = GroupMember(
                session_id=session_id,
                nick=known.nick,
                joined_at=_now_ms(),
                online=running,
                busy=running,
            )
            g_room.dormant = False
            self.append_system(g_room, f"{known.nick} 被拉入了全局群聊")
        if wake:
            self._wake_session(
                session_id,
                f"你已被拉入「{GLOBAL_NAME}」。{GROUP_PURPOSE}\n请调用 `groupchat_read(group='全局')` 查看最近消息。",
            )
        self.notify()
        return {"ok": True, "sessionId": session_id}

    def remove_global_member(self, session_id: str) -> dict[str, Any]:
        g_room = self.groups[GLOBAL_KEY]
        self.claimed_by_global.discard(session_id)
        removed = g_room.members.pop(session_id, None)
        if removed is not None:
            self.append_system(g_room, f"{removed.nick} 已被移出全局群聊")
        g_room.dormant = len(g_room.members) == 0
        self.notify()
        return {"ok": True}

    def rename_group_and_workspace(self, group: GroupRoom, new_name: str) -> dict[str, Any]:
        cleaned = new_name.strip()
        if not cleaned:
            return {"ok": False, "error": "群名称不能为空"}
        if group.is_global:
            return {"ok": False, "error": "全局群聊不支持改名"}
        # Conflict check: all-or-nothing
        for other in self.groups.values():
            if other.key != group.key and other.name.strip().lower() == cleaned.lower():
                return {"ok": False, "error": f"名称「{cleaned}」已被其他工程群占用"}
        ws_store = getattr(self.state, "workspaces", None)
        if ws_store is not None and group.workspace_id:
            try:
                ws_store.update(group.workspace_id, name=cleaned)
            except Exception as err:
                return {"ok": False, "error": f"同步工作区改名失败：{err}"}
        old_name = group.name
        group.name = cleaned
        self.append_system(group, f"群聊已更名为「{cleaned}」（原名「{old_name}」）")
        self.notify()
        return {"ok": True, "name": cleaned}

    def model_catalog(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        llm = getattr(self.state, "llm", None)
        if llm is None:
            return rows

        def _append_model(provider_id: str, m: Any) -> None:
            mid = getattr(m, "id", None) or (m.get("id") if isinstance(m, dict) else None)
            if not mid:
                return
            label = getattr(m, "name", None) or (m.get("name") if isinstance(m, dict) else mid) or mid
            reasoning_obj = getattr(m, "reasoning", None)
            if reasoning_obj is None and isinstance(m, dict):
                reasoning_obj = m.get("reasoning")
            efforts_list: list[str] = []
            effort_options: list[dict[str, str]] = []
            default_effort: str | None = None
            if reasoning_obj is not None:
                raw_efforts = (
                    getattr(reasoning_obj, "efforts", None)
                    if not isinstance(reasoning_obj, dict)
                    else reasoning_obj.get("efforts")
                )
                default_effort = (
                    getattr(reasoning_obj, "defaultEffort", None)
                    if not isinstance(reasoning_obj, dict)
                    else reasoning_obj.get("defaultEffort")
                )
                if isinstance(raw_efforts, (list, tuple)):
                    for eff in raw_efforts:
                        eid = getattr(eff, "id", None) if not isinstance(eff, dict) else eff.get("id")
                        ename = getattr(eff, "name", None) if not isinstance(eff, dict) else eff.get("name")
                        if isinstance(eid, str) and eid:
                            efforts_list.append(eid)
                            effort_options.append({"id": eid, "name": str(ename or eid)})
            if not efforts_list:
                legacy_efforts = getattr(m, "reasoningEfforts", None) or (
                    m.get("reasoningEfforts") if isinstance(m, dict) else None
                )
                if isinstance(legacy_efforts, (list, tuple)):
                    for eff in legacy_efforts:
                        if isinstance(eff, str) and eff:
                            efforts_list.append(eff)
                            effort_options.append({"id": eff, "name": eff})
            rows.append(
                {
                    "provider": str(provider_id),
                    "id": str(mid),
                    "name": str(label),
                    "reasoningEfforts": efforts_list,
                    "reasoningOptions": effort_options,
                    "defaultEffort": str(default_effort) if isinstance(default_effort, str) and default_effort else None,
                }
            )

        # Prefer the public LlmRuntime.list_models() API (which resolves reasoning efforts too).
        list_all = getattr(llm, "list_models", None)
        if callable(list_all):
            try:
                for m in list_all():
                    prov = getattr(m, "provider", None) or (m.get("provider") if isinstance(m, dict) else None) or ""
                    _append_model(str(prov), m)
                if rows:
                    return rows
            except Exception:
                pass

        # Fallback for test stubs exposing `_adapters` directly (supports both raw adapters & _Registration wrappers).
        adapters = getattr(llm, "_adapters", None) or {}
        for provider_id, entry in adapters.items():
            adapter = getattr(entry, "adapter", entry)
            list_fn = getattr(adapter, "list_models", None)
            if not callable(list_fn):
                continue
            try:
                for m in list_fn():
                    _append_model(str(provider_id), m)
            except Exception:
                continue
        return rows

    def system_default_model(self) -> dict[str, str | None]:
        settings = getattr(self.state, "settings", None)
        if settings is None:
            return {"provider": None, "model": None, "reasoningEffort": None}
        return {
            "provider": getattr(settings, "provider", None),
            "model": getattr(settings, "model", None),
            "reasoningEffort": getattr(settings, "reasoningEffort", None),
        }

    # -- Payload projection -----------------------------------------------

    def build_payload(self) -> dict[str, Any]:
        # Sync live running flags before building payload
        online_ids: set[str] = set()
        for group in self.groups.values():
            for sid, m in group.members.items():
                running = self._is_running_session(sid)
                if running:
                    m.online = True
                    m.busy = True
                    if not group.is_global:
                        online_ids.add(sid)
                else:
                    m.busy = False
                    if not group.is_global and m.role != SUPERVISOR_ROLE:
                        m.online = False

        group_names = {g.key: g.name for g in self.groups.values()}
        mentionables: dict[str, list[dict[str, Any]]] = {}
        all_workspaces: list[dict[str, Any]] = []
        seen_global_nicks: set[str] = set()

        for sid, known in self.known_sessions.items():
            if not self._employee_session_enabled(sid):
                continue
            running = self._is_running_session(sid)
            entry = {
                "id": sid,
                "nick": known.nick,
                "online": sid in online_ids or running,
                "busy": running,
                "projectKey": known.project_key,
                "project": group_names.get(known.project_key, known.project_key),
                "lastSeenAt": known.last_seen_at,
            }
            mentionables.setdefault(known.project_key, []).append(entry)
            if known.nick not in seen_global_nicks:
                seen_global_nicks.add(known.nick)
                all_workspaces.append(entry)

        all_workspaces.sort(key=lambda x: (0 if x["online"] else 1, -x["lastSeenAt"]))
        for arr in mentionables.values():
            arr.sort(key=lambda x: (0 if x["online"] else 1, -x["lastSeenAt"]))

        ordered_groups = sorted(
            self.groups.values(),
            key=lambda g: (1 if g.is_global else 0, g.name.lower()),
        )
        try:
            employees = [
                row.config.model_dump(include={"id", "name", "summary", "enabled", "avatarColor", "dispatchMode"})
                for row in self.state.personality_employees.list()
            ]
            catalog_error = None
        except HarnessError as error:
            employees = []
            catalog_error = str(error)

        groups_wire: list[dict[str, Any]] = []
        for group in ordered_groups:
            stats: dict[str, dict[str, int]] = {}
            for msg in group.messages:
                if msg.kind == "system":
                    continue
                row = stats.setdefault(msg.name, {"last": 0, "count": 0})
                row["count"] += 1
                if msg.at > row["last"]:
                    row["last"] = msg.at
            open_t = self.open_ticket(group)
            employee_members = []
            if not group.is_global:
                for binding in self.state.employee_bindings.for_group(group.key):
                    sessions = [sid for sid in binding.sessionIds if sid in self.known_sessions]
                    employee_members.append({
                        "employeeId": binding.employeeId,
                        "sessionId": binding.fixedSessionId if binding.fixedSessionId in sessions else next(reversed(sessions), None),
                        "sessionIds": sessions,
                        "busy": any(self._is_running_session(sid) for sid in sessions),
                        "online": any(group.members[sid].online for sid in sessions if sid in group.members),
                    })
            groups_wire.append(
                {
                    "key": group.key,
                    "name": group.name,
                    "global": group.is_global,
                    "dormant": len(group.members) == 0 if group.is_global else (group.dormant and len(group.members) == 0),
                    "supervision": group.supervision,
                    "approvalMode": group.approval_mode,
                    "openRequirementId": open_t.id if open_t is not None else None,
                    "employeeMembers": employee_members,
                    "members": [
                        {
                            "id": sid,
                            "nick": m.nick,
                            "joinedAt": m.joined_at,
                            "online": m.online,
                            "busy": m.busy,
                            **({"role": m.role} if m.role else {}),
                            "lastSpokeAt": stats.get(m.nick, {}).get("last", 0),
                            "messageCount": stats.get(m.nick, {}).get("count", 0),
                        }
                        for sid, m in group.members.items()
                        if self._employee_session_enabled(sid)
                    ],
                    "requirements": [t.to_wire() for t in group.requirements[-REQUIREMENT_PAYLOAD_CAP:]],
                    "messages": [msg.to_wire() for msg in group.messages],
                }
            )

        return {
            "ok": True,
            "version": CURRENT_VERSION,
            "serverTime": _now_ms(),
            "globalKey": GLOBAL_KEY,
            "caps": {
                "messageCap": MESSAGE_CAP,
                "textCap": TEXT_CAP,
                "textBudget": TEXT_BUDGET,
                "snippetCap": SNIPPET_CAP,
                "requirementCap": REQUIREMENT_PAYLOAD_CAP,
            },
            "newMemberModel": dict(self.new_member_model),
            "systemDefaultModel": self.system_default_model(),
            "groups": groups_wire,
            "employees": employees,
            "employeeCatalogError": catalog_error,
            "mentionables": mentionables,
            "allMentionables": all_workspaces,
        }


# ---------------------------------------------------------------------------
# Six Agent Tools (registered reversibly into state.registry via ctx.effect)
# ---------------------------------------------------------------------------


def _resolve_agent_group(core: GroupChatCore, exec_ctx: ToolRunContext, selector: Any = None) -> tuple[GroupRoom, str, str]:
    sid = exec_ctx.session_id
    if not sid:
        raise HarnessError("groupchat 工具需要一个发起调用的会话上下文", "INVALID_REQUEST")
    sess = core.state.session(sid)
    proj_group = core.project_group_for_cwd(sess.header.cwd)
    if proj_group is None:
        raise HarnessError("当前会话不属于已注册工作区", "WORKSPACE_REQUIRED")
    title = sess.header.title
    known = core.known_sessions.get(sid)
    nick = known.nick if known else core._session_nick_fallback(sid, title)
    if proj_group.supervisor_id == sid:
        nick = SUPERVISOR_NAME

    if selector is None or str(selector).strip() == "":
        return proj_group, sid, nick
    want = str(selector).strip()
    if want in ("项目", proj_group.name, proj_group.key):
        return proj_group, sid, nick
    if want in ("全局", GLOBAL_NAME, GLOBAL_KEY):
        g_room = core.groups[GLOBAL_KEY]
        if sid not in g_room.members:
            raise HarnessError("你不在全局群聊里 —— 只有用户拉入或 @你 后才能在全局群发言", "PERMISSION_DENIED")
        return g_room, sid, nick
    raise HarnessError(f"找不到群「{want}」", "INVALID_REQUEST")


class GroupChatPostTool(ToolDefinition):
    name = "groupchat_post"
    description = (
        "在群聊里通报消息，用来避免和其他成员撞车（谁在动什么文件、占着什么资源）。"
        f"每条最多 {TEXT_BUDGET} 字（硬上限 {TEXT_CAP} 字，超出截断）。@成员昵称 是点名标记。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "message": {"type": "string", "description": f"要发到群里的内容，最多 {TEXT_BUDGET} 字。"},
            "group": {"type": "string", "description": "省略=当前项目群；'全局'=全局群聊（仅被拉入后可用）。"},
        },
        "required": ["message"],
    }

    def __init__(self, core: GroupChatCore) -> None:
        self._core = core

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        group, sid, nick = _resolve_agent_group(self._core, exec_ctx, payload.get("group"))
        return self._core.post_message(
            group,
            sender_kind="agent",
            sender_name=nick,
            raw_text=payload.get("message"),
            sender_session_id=sid,
        )


class GroupChatReadTool(ToolDefinition):
    name = "groupchat_read"
    description = "读取群聊最近消息（默认 20 条，最多 100 条），附当前在线成员名单。"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "description": "读取条数，1-100，默认 20。"},
            "group": {"type": "string", "description": "省略=当前项目群；'全局'=全局群聊。"},
        },
    }

    def __init__(self, core: GroupChatCore) -> None:
        self._core = core

    def is_concurrency_safe(self, args: Any) -> bool:
        return True

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        group, _sid, _nick = _resolve_agent_group(self._core, exec_ctx, payload.get("group"))
        raw_count = payload.get("count", 20)
        count = max(1, min(100, int(raw_count))) if isinstance(raw_count, int) and not isinstance(raw_count, bool) else 20
        msgs = [m.to_wire() for m in group.messages[-count:]]
        online = [m.nick for m in group.members.values() if m.online]
        return {"ok": True, "group": group.name, "online": online, "messages": msgs}


class GroupChatMembersTool(ToolDefinition):
    name = "groupchat_members"
    description = "查看群成员名单和可 @ 的候选名单（先查再 @，避免名字写错）。"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "group": {"type": "string", "description": "省略=当前项目群；'全局'=全局群聊。"},
        },
    }

    def __init__(self, core: GroupChatCore) -> None:
        self._core = core

    def is_concurrency_safe(self, args: Any) -> bool:
        return True

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        group, sid, _nick = _resolve_agent_group(self._core, exec_ctx, payload.get("group"))
        members = [m for m in group.members.values() if self._core._employee_session_enabled(m.session_id)]
        online = [m.nick for m in members if m.online]
        offline_members = [m.nick for m in members if not m.online]
        if group.is_global:
            # Global group only reports current members, never external candidates
            return {"ok": True, "group": group.name, "online": online, "offline": offline_members}
        member_ids = set(group.members.keys())
        candidates = [
            k.nick
            for sid, k in self._core.known_sessions.items()
            if k.project_key == group.key and sid not in member_ids and self._core._employee_session_enabled(sid)
        ]
        result = {
            "ok": True,
            "group": group.name,
            "online": online,
            "offline": offline_members,
            "offlineCandidates": candidates,
        }
        if group.supervisor_id == sid:
            employees = []
            for blueprint in self._core.state.personality_employees.list(enabled_only=True):
                config = blueprint.config
                binding = self._core.state.employee_bindings.get(group.key, config.id)
                employees.append({
                    "id": config.id,
                    "name": config.name,
                    "summary": config.summary,
                    "defaultDispatchMode": config.dispatchMode,
                    "inGroup": binding is not None,
                    "fixedSessionId": binding.fixedSessionId if binding else None,
                })
            result["availableEmployees"] = employees
        return result


class GroupChatNickTool(ToolDefinition):
    name = "groupchat_nick"
    description = "修改自己的群聊昵称（自动同步会话名与所在全部群聊；保留名和重名会被拒绝，群管理不能改名）。"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "nick": {"type": "string", "description": "新昵称（简短、唯一）。"},
        },
        "required": ["nick"],
    }

    def __init__(self, core: GroupChatCore) -> None:
        self._core = core

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        sid = exec_ctx.session_id
        new_nick = str(payload.get("nick") or "").strip()
        if not new_nick:
            return {"ok": False, "error": "昵称不能为空"}
        if _is_reserved_name(new_nick):
            return {"ok": False, "error": f"「{new_nick}」是保留名称，不可使用"}
        for group in self._core.groups.values():
            if group.supervisor_id == sid:
                return {"ok": False, "error": f"「{SUPERVISOR_NAME}」的名字固定，不可修改"}
        # Duplicate check within same project
        known = self._core.known_sessions.get(sid)
        proj_key = known.project_key if known else None
        for other_id, other in self._core.known_sessions.items():
            if other_id != sid and other.nick == new_nick and (proj_key is None or other.project_key == proj_key):
                return {"ok": False, "error": f"昵称「{new_nick}」已被其他成员使用"}
        try:
            self._core.state.rename_session(sid, new_nick)
        except Exception:
            pass
        self._core.follow_session_title(sid, new_nick)
        return {"ok": True, "nick": new_nick}


class GroupChatRequirementTool(ToolDefinition):
    name = "groupchat_requirement"
    description = "仅群管理可用：将用户原话转化为结构化需求单（action='convert'）或列出需求单（action='list'）。"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["convert", "list"]},
            "requirement": {"type": "string", "description": "需求单号（如 R1），省略时取当前在办单。"},
            "kind": {"type": "string", "description": "设为 'no_requirement' 表示无需动手并关闭该单。"},
            "goal": {"type": "string", "description": "一句话目标。"},
            "acceptance": {"type": "string", "description": "验收标准，一行一条用换行分隔。"},
            "constraints": {"type": "string", "description": "限制条件，一行一条用换行分隔。"},
            "deliverable": {"type": "string", "description": "交付物说明。"},
        },
        "required": ["action"],
    }

    def __init__(self, core: GroupChatCore) -> None:
        self._core = core

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        group, sid, _nick = _resolve_agent_group(self._core, exec_ctx)
        if group.supervisor_id != sid:
            return {"ok": False, "error": f"只有「{SUPERVISOR_NAME}」能调用 groupchat_requirement"}
        action = str(payload.get("action") or "").strip().lower()
        if action == "list":
            return {"ok": True, "requirements": [t.to_wire() for t in group.requirements[-REQUIREMENT_PAYLOAD_CAP:]]}
        if action != "convert":
            return {"ok": False, "error": f"不支持的 action: {action}"}

        req_id = str(payload.get("requirement") or "").strip()
        ticket = self._core.ticket_by_id(group, req_id) if req_id else self._core.open_ticket(group)
        if ticket is None:
            return {"ok": False, "error": "当前没有待转化的需求单"}

        if str(payload.get("kind") or "").strip().lower() == "no_requirement":
            ticket.kind = "no_requirement"
            ticket.status = "closed"
            ticket.closed_at = _now_ms()
            self._core.notify()
            return {"ok": True, "ticket": ticket.to_wire()}

        goal = str(payload.get("goal") or "").strip()
        if not goal:
            return {"ok": False, "error": "转化需求单时 goal 不能为空"}
        ticket.goal = goal
        ticket.acceptance = _lines_of(payload.get("acceptance"))
        ticket.constraints = _lines_of(payload.get("constraints"))
        ticket.deliverable = str(payload.get("deliverable") or "").strip()
        ticket.kind = "requirement"
        ticket.status = "awaiting"
        ticket.converted_at = _now_ms()

        card_text = self._core.format_ticket_card(ticket)
        self._core.post_message(
            group,
            sender_kind="review",
            sender_name=REVIEWER_NAME,
            raw_text=card_text,
            sender_session_id=sid,
        )
        return {"ok": True, "ticket": ticket.to_wire()}


class GroupChatDispatchTool(ToolDefinition):
    name = "groupchat_dispatch"
    description = (
        "仅群管理可用：向已有成员或新建会话派发任务。"
        "purpose='work'（默认）时必须提供已获用户认可的 requirement 单号；"
        "purpose='research' 为只读调查，无需认可。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "task": {"type": "string", "description": "完整的任务目标、验收标准与限制说明。"},
            "purpose": {"type": "string", "enum": ["work", "research"]},
            "requirement": {"type": "string", "description": "已认可的需求单号（如 R1）。"},
            "target": {"type": "string", "description": "已有成员昵称。与 employee 二选一。"},
            "employee": {"type": "string", "description": "个性员工 ID 或名称，先用 groupchat_members 查询。"},
            "dispatchMode": {
                "type": "string", "enum": ["per_group", "per_task"],
                "description": "仅用于 employee。per_group 复用本群固定会话，per_task 每次新建；省略时沿用员工设置。",
            },
            "name": {"type": "string", "description": "新建成员建议昵称。"},
        },
        "required": ["task"],
    }

    def __init__(self, core: GroupChatCore) -> None:
        self._core = core

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        group, sid, _nick = _resolve_agent_group(self._core, exec_ctx)
        if group.is_global:
            return {"ok": False, "error": "全局群聊不支持派活"}
        if group.supervisor_id != sid:
            return {"ok": False, "error": f"只有「{SUPERVISOR_NAME}」能调用 groupchat_dispatch"}
        task_text = str(payload.get("task") or "").strip()
        if not task_text:
            return {"ok": False, "error": "task 不能为空"}
        purpose = str(payload.get("purpose") or "work").strip().lower()
        if purpose not in ("work", "research"):
            return {"ok": False, "error": "purpose 必须是 work 或 research"}

        req_id = str(payload.get("requirement") or "").strip()
        if purpose == "work":
            if not req_id:
                return {"ok": False, "error": "purpose='work' 必须提供已认可的 requirement 单号"}
            ticket = self._core.ticket_by_id(group, req_id)
            if ticket is None:
                return {"ok": False, "error": f"找不到需求单 {req_id}"}
            if ticket.status != "approved":
                return {
                    "ok": False,
                    "error": f"需求单 {ticket.id} 当前状态为「{_ticket_state_label(ticket)}」，未获用户认可前禁止派活",
                }

        prefix = (
            "【只读调查任务 —— 不要修改任何文件，仅查资料/读代码后在群里用 groupchat_post 汇报结论】\n"
            if purpose == "research"
            else f"【任务派发 · 需求 {req_id}】\n"
        )
        full_prompt = (
            f"{prefix}{task_text}\n\n"
            f"你处于项目群「{group.name}」。{GROUP_PURPOSE}\n"
            "关键进展和最终交付请在群里调用 `groupchat_post` 通报。"
        )

        target_nick = str(payload.get("target") or "").strip()
        employee = str(payload.get("employee") or "").strip()
        mode = payload.get("dispatchMode")
        if (employee and target_nick) or (mode is not None and (not employee or mode not in ("per_group", "per_task"))):
            return {"ok": False, "error": "请选择 target 或 employee；dispatchMode 仅适用于 employee"}
        if employee:
            try:
                blueprint = self._core.state.personality_employees.require_enabled(employee)
                return self._core.dispatch_employee(
                    group, blueprint, full_prompt, mode=mode, research_only=purpose == "research",
                )
            except HarnessError as error:
                return {"ok": False, "error": str(error), "code": error.code}
        if target_nick:
            known = self._core._find_known_by_nick(group, target_nick)
            if known is None:
                return {"ok": False, "error": f"找不到目标成员「{target_nick}」"}
            if self._core.state.employee_bindings.for_session(known.session_id) is not None:
                return {"ok": False, "error": "请使用 employee 参数向个性员工派活"}
            if not self._core._wake_session(known.session_id, full_prompt):
                return {"ok": False, "error": "目标成员未能唤醒"}
            self._core.append_system(group, f"{SUPERVISOR_NAME} 将任务派给了「{known.nick}」")
            return {"ok": True, "sessionId": known.session_id, "nick": known.nick, "reused": True}

        suggested_name = str(payload.get("name") or "").strip() or None
        if suggested_name and _is_reserved_name(suggested_name):
            suggested_name = None
        new_sid = self._core._create_member_session(
            group,
            initial_prompt=full_prompt,
            title=suggested_name,
        )
        new_nick = self._core.known_sessions[new_sid].nick
        self._core.append_system(group, f"{SUPERVISOR_NAME} 创建了新成员「{new_nick}」承接任务")
        return {"ok": True, "sessionId": new_sid, "nick": new_nick, "reused": False}


# ---------------------------------------------------------------------------
# FastAPI Router + Reversible Plugin Entrypoint (`apply`)
# ---------------------------------------------------------------------------


def _build_router(core: GroupChatCore) -> APIRouter:
    router = APIRouter()

    @router.get("/state")
    async def get_state() -> dict[str, Any]:
        return core.build_payload()

    @router.get("/events")
    async def stream_events() -> StreamingResponse:
        return StreamingResponse(
            core.event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.get("/models")
    async def get_models() -> dict[str, Any]:
        return {
            "ok": True,
            "models": core.model_catalog(),
            "selected": dict(core.new_member_model),
            "systemDefault": core.system_default_model(),
        }

    employees = core.state.personality_employees

    def employee_error(error: HarnessError) -> JSONResponse:
        status = {
            "EMPLOYEE_NOT_FOUND": 404,
            "EMPLOYEE_CONFLICT": 409,
            "EMPLOYEE_DISABLED": 409,
            "EMPLOYEE_PATH_UNSAFE": 403,
        }.get(error.code, 400)
        return JSONResponse(status_code=status, content={"ok": False, "code": error.code, "error": str(error)})

    @router.get("/employees")
    async def list_employees(enabledOnly: bool = False) -> Any:
        try:
            return {"employees": [item.to_wire() for item in employees.list(enabled_only=enabledOnly)]}
        except HarnessError as error:
            return employee_error(error)

    @router.get("/employees/{employee_id}")
    async def read_employee(employee_id: str) -> Any:
        try:
            return {"employee": employees.get(employee_id).to_wire()}
        except HarnessError as error:
            return employee_error(error)

    @router.post("/employees", status_code=201)
    async def create_employee(body: dict[str, Any]) -> Any:
        try:
            return {"employee": employees.save(body).to_wire()}
        except HarnessError as error:
            return employee_error(error)

    @router.patch("/employees/{employee_id}")
    async def update_employee(employee_id: str, body: dict[str, Any]) -> Any:
        try:
            updated = employees.save(body, key=employee_id)
            core.notify()
            return {"employee": updated.to_wire()}
        except HarnessError as error:
            return employee_error(error)

    @router.delete("/employees/{employee_id}")
    async def delete_employee(employee_id: str) -> Any:
        try:
            employees.get(employee_id)
            core.state.employee_bindings.revoke_employee(employee_id)
            employees.delete(employee_id)
            core.notify()
            return {"ok": True}
        except HarnessError as error:
            return employee_error(error)

    @router.post("/employees/{employee_id}/join")
    async def join_employee(employee_id: str, body: dict[str, Any]) -> Any:
        group_key = body.get("group")
        group = core.groups.get(group_key) if isinstance(group_key, str) else None
        if group is None:
            return JSONResponse(status_code=404, content={"ok": False, "error": "group-not-found"})
        try:
            blueprint = employees.get(employee_id)
            if not blueprint.config.enabled:
                raise HarnessError(f"个性员工「{blueprint.config.name}」当前未启用", "EMPLOYEE_DISABLED")
            binding = core._employee_binding(group, blueprint)
            core.notify()
            return {"ok": True, "binding": binding.model_dump()}
        except HarnessError as error:
            return employee_error(error)

    @router.post("/action")
    async def run_action(request: Request) -> Any:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(status_code=400, content={"ok": False, "error": "invalid-json"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"ok": False, "error": "invalid-body"})

        action = str(body.get("action") or "").strip()
        if action == "set-model":
            provider = body.get("provider")
            model = body.get("model")
            effort = body.get("reasoningEffort")
            core.new_member_model = {
                "provider": str(provider).strip() if isinstance(provider, str) and provider.strip() else None,
                "model": str(model).strip() if isinstance(model, str) and model.strip() else None,
                "reasoningEffort": str(effort).strip() if isinstance(effort, str) and effort.strip() else None,
            }
            core.notify()
            return {"ok": True, "newMemberModel": dict(core.new_member_model)}

        group_key = str(body.get("group") or "")
        group = core.groups.get(group_key)
        if group is None:
            return JSONResponse(status_code=404, content={"ok": False, "error": "group-not-found"})

        if action in ("employee-new-session", "employee-leave"):
            employee_id = body.get("employeeId")
            if group.is_global or not isinstance(employee_id, str):
                return employee_error(HarnessError("请选择项目群和个性员工", "INVALID_REQUEST"))
            binding = core.state.employee_bindings.get(group.key, employee_id)
            if binding is None:
                return employee_error(HarnessError("该员工尚未加入本群", "EMPLOYEE_NOT_FOUND"))
            try:
                if action == "employee-new-session":
                    employee = employees.get(employee_id)
                    if not employee.config.enabled:
                        raise HarnessError(f"个性员工「{employee.config.name}」当前未启用", "EMPLOYEE_DISABLED")
                    return core.dispatch_employee(group, employee, None, mode="per_task")
                core.state.employee_bindings.leave_group(group.key, employee_id)
                for sid in binding.sessionIds:
                    group.members.pop(sid, None)
                    core.remove_global_member(sid)
                core.notify()
                return {"ok": True}
            except HarnessError as error:
                return employee_error(error)

        if action == "post":
            return core.post_message(
                group,
                sender_kind="human",
                sender_name="用户",
                raw_text=body.get("text"),
            )

        if action == "rename":
            res = core.rename_group_and_workspace(group, str(body.get("name") or ""))
            return JSONResponse(status_code=200 if res.get("ok") else 409, content=res)

        if action == "clear":
            group.messages.clear()
            core.append_system(group, "已清空本群消息记录")
            return {"ok": True}

        if action == "wake":
            sid = str(body.get("sessionId") or "")
            known = core.known_sessions.get(sid)
            if known is None:
                return JSONResponse(status_code=404, content={"ok": False, "error": "session-not-found"})
            if not core._employee_session_enabled(sid):
                return JSONResponse(status_code=409, content={"ok": False, "error": "employee-disabled"})
            if group.is_global:
                return core.add_global_member(sid, wake=True)
            if known.project_key != group.key:
                return JSONResponse(status_code=404, content={"ok": False, "error": "session-not-found"})
            if not core._wake_session(
                sid,
                f"用户在群「{group.name}」唤醒了你。{GROUP_PURPOSE}\n请调用 `groupchat_read` 查看群消息。",
            ):
                return JSONResponse(status_code=409, content={"ok": False, "error": "session-wake-failed"})
            return {"ok": True, "sessionId": sid}

        if action == "add-member":
            if not group.is_global:
                return JSONResponse(status_code=400, content={"ok": False, "error": "only-global-group"})
            sid = str(body.get("sessionId") or "")
            return core.add_global_member(sid, wake=False)

        if action == "remove-member":
            if not group.is_global:
                return JSONResponse(status_code=400, content={"ok": False, "error": "only-global-group"})
            sid = str(body.get("sessionId") or "")
            return core.remove_global_member(sid)

        if action == "approval-mode":
            mode = str(body.get("mode") or "auto")
            group.approval_mode = "manual" if mode == "manual" else "auto"
            core.append_system(group, f"需求认可方式已切换为「{'手工' if group.approval_mode == 'manual' else '自动'}」")
            return {"ok": True, "approvalMode": group.approval_mode}

        if action == "supervision":
            mode = str(body.get("mode") or SUPERVISION_ON)
            group.supervision = SUPERVISION_OFF if mode == SUPERVISION_OFF else SUPERVISION_ON
            core.append_system(
                group,
                "群管理自动监督已暂停（仍可手动 @群管理 呼叫）"
                if group.supervision == SUPERVISION_OFF
                else "群管理自动监督已开启",
            )
            return {"ok": True, "supervision": group.supervision}

        if action in ("approve", "reject", "close"):
            tid = str(body.get("ticketId") or "")
            ticket = core.ticket_by_id(group, tid) if tid else core.open_ticket(group)
            if ticket is None:
                return JSONResponse(status_code=404, content={"ok": False, "error": "ticket-not-found"})
            if action == "approve":
                return core.approve_ticket(group, ticket)
            if action == "reject":
                return core.reject_ticket(group, ticket, str(body.get("note") or ""))
            return core.close_ticket(group, ticket)

        return JSONResponse(status_code=400, content={"ok": False, "error": f"unknown-action:{action}"})

    return router


def apply(ctx: Any, state: Any, config: dict[str, Any] | None = None) -> APIRouter:
    """Mount dsh-groupchat into a reversible plugin child scope."""
    core = GroupChatCore(state)
    ctx.effect(core.close, "groupchat:close")

    # Subscribe to generic host events (all auto-removed on ctx.dispose())
    ctx.on("agent/status", core.handle_agent_status)
    ctx.on("sessions/changed", core.handle_sessions_changed)
    ctx.on("session/event", core.handle_session_event)
    ctx.on("workspaces/changed", core.handle_workspace_changed)

    # Register generic pre-execute tool gate (auto-removed on ctx.dispose())
    ctx.waterfall_on("tools/pre-execute", core.tool_gate)

    # Register all 6 agent tools with reversible disposers
    tools: list[ToolDefinition] = [
        GroupChatPostTool(core),
        GroupChatReadTool(core),
        GroupChatMembersTool(core),
        GroupChatNickTool(core),
        GroupChatRequirementTool(core),
        GroupChatDispatchTool(core),
    ]
    for tool in tools:
        disposer = state.registry.register(tool)
        ctx.effect(disposer, f"groupchat:tool:{tool.name}")

    logger.info("dsh-groupchat plugin activated (%d groups)", len(core.groups))
    return _build_router(core)
