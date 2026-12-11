"""Wire request/response models for the FastAPI transport.

Field names stay ``camelCase`` exactly as the TypeScript wire types spell them
(``sessionFormatVersion``, ``apiKey``, ``maxTokens``), so a Vue client generated
from the TS sources reads the same keys.

Deviation: ``packages/api/*`` exposes a typert type-graph RPC (``/api/remote.mux``
plus generated endpoint descriptors). This port replaces that seam with plain
REST resources and one WebSocket per session, so the wire vocabulary is declared
here by hand instead of being generated from the Host type graph.

Deviation: durable payloads (``SessionEvent``/``Message`` objects and adapter
catalog rows) travel as lossless JSON objects rather than as response models
re-validated by this module. Those types already own their validation in
``dsh.contracts``; re-declaring them here would fork the session format.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_serializer, model_validator

from dsh.contracts import HarnessError


class WireModel(BaseModel):
    """Base for every wire model: tolerant on input, camelCase on the wire."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ErrorBody(WireModel):
    """The only error payload shape this transport emits."""

    code: str
    message: str


class ErrorEnvelope(WireModel):
    """Body of every non-2xx response."""

    error: ErrorBody


# ---------------------------------------------------------------------------
# Health and catalogue
# ---------------------------------------------------------------------------


class HealthResponse(WireModel):
    """Liveness probe; version facts let the client refuse a stale session log."""

    ok: bool = True
    version: str
    sessionFormatVersion: int


class ToolInfo(WireModel):
    """One registered tool as the settings/UI layer needs it."""

    name: str
    description: str = ""


class CatalogResponse(WireModel):
    """Providers, models, tools, and agent presets the client may choose."""

    providers: list[dict[str, Any]] = Field(default_factory=list)
    models: list[dict[str, Any]] = Field(default_factory=list)
    agents: list[dict[str, Any]] = Field(default_factory=list)
    tools: list[ToolInfo] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


class SessionStatus(WireModel):
    """Where the loop currently stands in the session."""

    turn: int = 0
    step: int = 0
    state: str = "idle"


class ModelRef(WireModel):
    """The provider route and optional reasoning effort a session last used."""

    provider: str = ""
    model: str = ""
    reasoningEffort: str | None = None

    @model_serializer(mode="plain")
    def _serialize(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"provider": self.provider, "model": self.model}
        if isinstance(self.reasoningEffort, str) and self.reasoningEffort:
            payload["reasoningEffort"] = self.reasoningEffort
        if self.model_extra:
            for key, value in self.model_extra.items():
                if key not in payload and value is not None:
                    payload[key] = value
        return payload


class Snapshot(WireModel):
    """Complete render-ready state of one session.

    ``messages`` is the server-side surface projection (``derive_messages``), so
    the client renders history without replaying ``events`` itself.
    """

    header: dict[str, Any] = Field(default_factory=dict)
    events: list[dict[str, Any]] = Field(default_factory=list)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    status: SessionStatus = Field(default_factory=SessionStatus)
    model: ModelRef = Field(default_factory=ModelRef)
    hasMore: bool = False
    oldestSeq: int | None = None
    projections: dict[str, Any] = Field(default_factory=dict)


class CreateSessionRequest(WireModel):
    """Start a new conversation."""

    cwd: str | None = None
    model: str | None = None
    provider: str | None = None
    reasoningEffort: str | None = None
    title: str | None = None
    agentPreset: str | None = None
    preset: str | None = None


class SessionResponse(WireModel):
    """One session plus its full snapshot."""

    session: Snapshot


class SessionListResponse(WireModel):
    """Paginated conversation list."""

    sessions: list[dict[str, Any]] = Field(default_factory=list)


class RenameSessionRequest(WireModel):
    """Rename one conversation."""

    title: str


class RenameSessionResponse(WireModel):
    """The stored title after normalization."""

    title: str


class UpdateSessionModelRequest(WireModel):
    """Switch one session's active provider/model route and optional reasoning effort."""

    provider: str | None = None
    model: str | None = None
    reasoningEffort: str | None = None


class ForkSessionRequest(WireModel):
    """Fork one session at an optional turn or event sequence boundary."""

    atSeq: int | None = Field(None, strict=True, ge=0, le=9_007_199_254_740_991)
    upToTurn: int | None = None
    upToSeq: int | None = None
    origin: Literal["side"] | None = None
    title: str | None = None

    @model_validator(mode="after")
    def validate_boundary(self) -> "ForkSessionRequest":
        if self.atSeq is not None and (self.upToSeq is not None or self.upToTurn is not None):
            raise ValueError("atSeq cannot be combined with upToSeq or upToTurn")
        return self


class ProviderProfilesUpdateRequest(WireModel):
    """Replace the user-defined multi-provider profile set."""

    profiles: list[dict[str, Any]] = Field(default_factory=list)


class CredentialSetRequest(WireModel):
    """Store one secret credential value."""

    value: str


class EventsResponse(WireModel):
    """Incremental or paginated session events."""

    events: list[dict[str, Any]] = Field(default_factory=list)
    hasMore: bool = False


class OkResponse(WireModel):
    """Generic acknowledgement for destructive or control endpoints."""

    ok: bool = True


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------


class SendMessageRequest(WireModel):
    """One user turn's prompt, optionally carrying uploaded attachment ids."""

    text: str = ""
    mode: Literal["next-turn", "next-step"] = "next-turn"
    attachments: list[str] = Field(default_factory=list)
    clientTimeZone: str | None = None


class MessageAcceptedResponse(WireModel):
    """The turn the accepted message will run in."""

    accepted: bool = True
    turn: int = 0


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class SettingsModel(WireModel):
    """Effective runtime settings; ``apiKey`` is always masked on read."""

    provider: str = "deepseek"
    model: str = "deepseek-flash"
    reasoningEffort: str | None = None
    apiKey: str | None = None
    temperature: float | None = None
    maxTokens: int | None = None
    cwd: str | None = None
    titleProvider: str = "fallback"
    contextLimitTokens: int = 524_288
    compaction: dict[str, Any] | None = None


class SettingsUpdateRequest(WireModel):
    """Partial update; omitted fields keep their stored value."""

    provider: str | None = None
    model: str | None = None
    reasoningEffort: str | None = None
    apiKey: str | None = None
    temperature: float | None = None
    maxTokens: int | None = None
    cwd: str | None = None
    titleProvider: str | None = None
    contextLimitTokens: int | None = None


# ---------------------------------------------------------------------------
# Compaction, context pressure, and usage
# ---------------------------------------------------------------------------


class ShadowedRange(WireModel):
    """Surface sequence range one compaction replaced."""

    start: int = 0
    end: int = 0


class CompactResponse(WireModel):
    """The committed manual compaction transaction."""

    compactionId: str = ""
    startSeq: int = 0
    summarySeq: int = 0
    endSeq: int = 0
    summary: list[dict[str, Any]] = Field(default_factory=list)
    shadowedRange: ShadowedRange = Field(default_factory=ShadowedRange)
    shadowedSeqs: list[int] = Field(default_factory=list)
    shadowedTokenCount: int = 0


class ContextBaseline(WireModel):
    """Where the measured total came from."""

    kind: str = "none"
    tokens: int = 0


class ContextNode(WireModel):
    """One measured surface node."""

    seq: int = 0
    tokens: int = 0
    heuristicTokens: int = 0


class ContextBreakdown(WireModel):
    """Measured tokens grouped by what the model sees."""

    system: int = 0
    tools: int = 0
    messages: int = 0
    toolResults: int = 0


class ContextResponse(WireModel):
    """Context pressure and per-node measurement of one session."""

    logRevision: int = 0
    pressureTokens: int | None = None
    contextWindow: int | None = None
    thresholdTokens: int | None = None
    retainTokens: int | None = None
    surfaceTokens: int = 0
    totalTokens: int = 0
    baseline: ContextBaseline = Field(default_factory=ContextBaseline)
    nodes: list[ContextNode] = Field(default_factory=list)
    breakdown: ContextBreakdown = Field(default_factory=ContextBreakdown)


class UsageTotals(WireModel):
    """Token totals for one session."""

    inputTokens: int = 0
    cacheReadTokens: int = 0
    cacheWriteTokens: int = 0
    outputTokens: int = 0
    totalTokens: int = 0
    costUsd: float | None = None


class TurnUsageRow(WireModel):
    """Token totals for one turn."""

    turn: int = 0
    requests: int = 0
    inputTokens: int = 0
    cacheReadTokens: int = 0
    cacheWriteTokens: int = 0
    outputTokens: int = 0
    totalTokens: int = 0
    costUsd: float | None = None


class CompactionUsage(WireModel):
    """What compaction has cost and saved in one session."""

    count: int = 0
    shadowedTokens: int = 0
    summaryTokens: int = 0
    savedTokens: int = 0


class UsageResponse(WireModel):
    """Session usage totals, per-turn rows, and compaction savings."""

    totals: UsageTotals = Field(default_factory=UsageTotals)
    turns: list[TurnUsageRow] = Field(default_factory=list)
    compaction: CompactionUsage = Field(default_factory=CompactionUsage)


# ---------------------------------------------------------------------------
# WebSocket downlink frames
# ---------------------------------------------------------------------------


class SnapshotFrame(WireModel):
    """First frame on every stream: the complete current state."""

    type: Literal["snapshot"] = "snapshot"
    payload: Snapshot


class EventFrame(WireModel):
    """One durable session event appended to the log."""

    type: Literal["event"] = "event"
    event: dict[str, Any]


class StreamFrame(WireModel):
    """One live assistant-stream frame that never enters the log."""

    type: Literal["stream"] = "stream"
    frame: dict[str, Any]


class StatusFrame(WireModel):
    """Loop position change."""

    type: Literal["status"] = "status"
    status: SessionStatus


class PingFrame(WireModel):
    """Server heartbeat; the client may answer with ``pong``."""

    type: Literal["ping"] = "ping"


class PongFrame(WireModel):
    """Reply to a client heartbeat."""

    type: Literal["pong"] = "pong"


class ErrorFrame(WireModel):
    """Stream-level failure that leaves the socket open."""

    type: Literal["error"] = "error"
    error: ErrorBody


# ---------------------------------------------------------------------------
# WebSocket uplink messages
# ---------------------------------------------------------------------------


class ClientMessageFrame(WireModel):
    """Prompt sent over the stream instead of REST."""

    type: Literal["message"] = "message"
    text: str = ""


class ClientInterruptFrame(WireModel):
    """Cancel the live turn."""

    type: Literal["interrupt"] = "interrupt"


class ClientPingFrame(WireModel):
    """Client heartbeat."""

    type: Literal["ping"] = "ping"


class ClientPongFrame(WireModel):
    """Answer to :class:`PingFrame`."""

    type: Literal["pong"] = "pong"


ClientFrame = Annotated[
    Union[ClientMessageFrame, ClientInterruptFrame, ClientPingFrame, ClientPongFrame],
    Field(discriminator="type"),
]
"""Every frame a client may send on the session stream."""

_CLIENT_FRAME_ADAPTER: TypeAdapter[Any] = TypeAdapter(ClientFrame)


def parse_client_frame(raw: str | dict[str, Any]) -> Any:
    """Validate one client frame received on the session stream.

    :param raw: the WebSocket text frame, or an already decoded object.
    :returns: the matching client frame model.
    :raises HarnessError: with code ``INVALID_FRAME`` when the frame is unusable.
    """
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except ValueError as error:
            raise HarnessError(f"stream frame is not JSON: {error}", "INVALID_FRAME") from error
    else:
        decoded = raw
    if not isinstance(decoded, dict):
        raise HarnessError("stream frame must be a JSON object", "INVALID_FRAME")
    try:
        return _CLIENT_FRAME_ADAPTER.validate_python(decoded)
    except ValueError as error:
        raise HarnessError(f"unrecognized stream frame: {error}", "INVALID_FRAME") from error


__all__ = [
    "CatalogResponse",
    "ClientFrame",
    "ClientInterruptFrame",
    "ClientMessageFrame",
    "ClientPingFrame",
    "ClientPongFrame",
    "CompactResponse",
    "CompactionUsage",
    "ContextBaseline",
    "ContextBreakdown",
    "ContextNode",
    "ContextResponse",
    "CreateSessionRequest",
    "ErrorBody",
    "ErrorEnvelope",
    "ErrorFrame",
    "EventFrame",
    "EventsResponse",
    "HealthResponse",
    "MessageAcceptedResponse",
    "ModelRef",
    "OkResponse",
    "PingFrame",
    "PongFrame",
    "SendMessageRequest",
    "SessionListResponse",
    "SessionResponse",
    "SessionStatus",
    "SettingsModel",
    "SettingsUpdateRequest",
    "ShadowedRange",
    "Snapshot",
    "SnapshotFrame",
    "StatusFrame",
    "StreamFrame",
    "ToolInfo",
    "TurnUsageRow",
    "UsageResponse",
    "UsageTotals",
    "WireModel",
    "parse_client_frame",
]
