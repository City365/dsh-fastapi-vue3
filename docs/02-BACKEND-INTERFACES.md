# 02 · 后端内部接口契约（Python）

> 本文件是三个后端工人（core / llm+tools / server）之间**唯一的接口约定**。
> 任何一方改签名，必须先改本文件。

## 0. 命名与风格

| TypeScript | Python |
|---|---|
| `camelCase` 字段（持久化 JSON、wire） | **保持 camelCase**（日志/协议 1:1，不转 snake_case） |
| 函数/方法 | `snake_case` |
| `interface` | `Protocol` 或 `dataclass`/`pydantic` |
| `async function` | `async def` |
| `AbortSignal` | `asyncio.Event`（set 即取消） |
| `ctx.effect()` 注册 | 返回 `Callable[[], None]` 的注销函数 |

字段名一律沿用 TS 源，保证 `session.v4.jsonl` 与 wire 帧可与 TS 版互读。

## 1. `dsh.core.session`

```python
@dataclass(frozen=True)
class SessionHeader:
    version: int          # 4
    id: str
    createdAt: int        # epoch ms
    cwd: str | None = None
    parentSession: str | None = None
    isSeeded: bool = False
    origin: str | None = None          # 'subagent' | 'side'
    delegationDepth: int | None = None
    agentPreset: str | None = None
    title: str | None = None           # 端口扩展：列表页显示用

class Session:
    id: str
    header: SessionHeader

    @property
    def events(self) -> list[SessionEvent]: ...

    @property
    def last_seq(self) -> int: ...      # 空日志返回 -1

    def append(
        self,
        type: str,
        data: BaseModel,
        *,
        surface_op: str | ReplaceSurfaceOp = "append",
        source_event_seqs: list[int] | None = None,
        ignorable: bool = False,
    ) -> SessionEvent:
        """分配 seq=last_seq+1 与 time=now_ms，校验后追加并广播。"""

    def derive_messages(self) -> list[Message]:
        """surface.ts 的 1:1 投影：按 surfaceOp 折叠，产出模型可见历史。"""

    def subscribe(self, listener: Callable[[SessionEvent], None]) -> Callable[[], None]:
        """注册事件观察者，返回注销函数。"""

class SessionSummary(BaseModel):
    id: str
    title: str | None
    createdAt: int
    updatedAt: int
    cwd: str | None
    turnCount: int
    eventCount: int
    model: str | None
    origin: str | None

class SessionStore(Protocol):
    def create(self, *, cwd: str, model: str, title: str | None = None,
               header_meta: dict | None = None) -> Session: ...
    def open(self, session_id: str) -> Session | None: ...
    def get(self, session_id: str) -> Session: ...        # 不存在抛 SessionNotFoundError
    def list(self, *, limit: int = 50, offset: int = 0) -> list[SessionSummary]: ...
    def delete(self, session_id: str) -> None: ...
    def export_jsonl(self, session_id: str) -> str: ...
```

`dsh/session/persistence_jsonl.py`：

```python
class JsonlSessionStore:
    def __init__(self, root: Path, *, clock: Callable[[], int] = now_ms): ...
```

- 目录：`<root>/<sessionId>/session.v4.jsonl`（每行一个事件，`{type,seq,time,data,...}`）
- 头部：`<root>/<sessionId>/header.json`
- 写：追加 + `flush()`；读：逐行 `parse_event`
- 与 TS 版差异（写进 README「差异表」）：不压缩、不做 generation 迁移链，仅读 v4

## 2. `dsh.core.agent` / `dsh.core.agent_loop`

```python
class AgentStatus(str, Enum):
    idle = "idle"; running = "running"; cancelled = "cancelled"

class Agent:
    session: Session
    status: AgentStatus

    def enqueue(self, message: UserMessage) -> None:
        """把一条用户/注入消息放进 inbox。"""

    async def run(self) -> None:
        """驱动 turn：claim → step/start → LLM → tool/call* → step/end → turn/end。"""

    def cancel(self) -> None:
        """取消当前 turn（写 turn/end reason=aborted）。"""

    def subscribe(self, sink: Callable[[dict], None]) -> Callable[[], None]:
        """实时帧订阅（不进日志）：
        {"type":"agent/status","status":"running","turn":0,"step":0}
        {"type":"agent/assistant-stream","frame":"start"|"chunk"|"end", ...}
        """

class AgentLoop:
    def __init__(
        self,
        *,
        store: SessionStore,
        llm: LlmRuntime,
        tools: ToolRegistry,
        pipeline: ToolPipeline,
        prompt: SystemPromptAssembler,
        config: LoopConfig,
    ) -> None: ...

    def create_agent(self, session: Session, *, model: LlmCallConfig | None = None) -> Agent: ...
    def agent_for(self, session_id: str) -> Agent: ...
```

`LoopConfig`（dataclass）：`model: LlmCallConfig`、`max_steps: int = 64`、`retry_limit: int = 2`。

循环行为的 1:1 要求（对齐 `docs/architecture.md#turn-flow`）：
1. `turn/start{turn}`
2. claim inbox 一条消息 → `user/message`
3. `step/start{turn, step}`；首次请求写 `request/header{reason}`
4. `system/message`（prompt 装配结果，**每次 assembly 变更才追加**）
5. LLM 流：`agent/assistant-stream` 实时帧；结算时写 `assistant/message`（含压缩后的 `stream` 与 `usage`）
6. 有 tool call：`tool/call` → 执行 → `tool/result`（surfaceOp=append, sourceEventSeqs=[callSeq]）
7. 还有工具欠请求 → `step/end` → 回到 3；否则 `step/end` → inbox 空 → `turn/end{completed}`

## 3. `dsh.llm`

```python
class LlmAdapter(Protocol):
    provider: str
    name: str
    def list_models(self) -> list[LlmResolvedModelInfo]: ...
    def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]: ...

class LlmRuntime:
    def register(self, adapter: LlmAdapter) -> Callable[[], None]: ...
    def list_providers(self) -> list[LlmProviderInfo]: ...
    def list_models(self) -> list[LlmResolvedModelInfo]: ...
    def resolve_model(self, provider: str, model: str) -> LlmResolvedModelInfo: ...
    async def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        """规范化：异常 → finish{reason=error}；取消 → finish{reason=aborted}。"""
```

适配器：
- `DeepSeekAdapter`（`dsh/llm/deepseek.py`）：OpenAI 兼容 `/chat/completions`，`stream=true`，
  `messages` 由 `Message[]` 投影（system/assistant/tool），`tools` 由 `ToolSchema[]` 直接映射。
- `MockAdapter`（`dsh/llm/mock.py`）：无密钥可跑的确定性适配器，按脚本产出文本 + 一次工具调用，
  供离线冒烟与前端联调（`polling` 用）。

`assistant-stream.ts` 的压缩逻辑放到 `dsh/llm/stream_records.py`：
`accumulate(chunks: Iterable[TimedStreamChunk]) -> list[AssistantStreamRecord]` 与
`expand(records) -> list[TimedStreamChunk]`。

## 4. `dsh.tools`

```python
class ToolRegistry:
    def register(self, tool: ToolDefinition) -> Callable[[], None]: ...
    def resolve(self, name: str) -> ToolDefinition | None: ...
    def list(self) -> list[ToolDefinition]: ...
    def schemas(self) -> list[ToolSchema]: ...

class ToolPipeline:
    def __init__(self, registry: ToolRegistry, *, cwd: str,
                 guard: Callable[[ToolDefinition, Any], str | None] | None = None) -> None: ...

    async def execute(
        self,
        *,
        call_id: str,
        name: str,
        arguments: str,      # 模型原始 JSON 字符串
        session_id: str,
        signal: asyncio.Event | None = None,
    ) -> ToolExecutionResult:
        """解析参数 → guard → execute → render → 输出校验 → ToolExecutionResult。"""
```

必备工具（`dsh/tools/*.py`，均继承 `ToolDefinition`）：

| 工具 | 参数（JSON Schema 关键字段） |
|---|---|
| `bash` | `command: str`（必填）, `description: str`（**必填**，与 TS schema 一致，缺失 → `INVALID_ARGS`）, `timeout_ms?: int`, `workdir?: str` |
| `read` | `path: str`, `offset?: int`, `limit?: int` |
| `write` | `path: str`, `content: str` |
| `edit` | `path: str`, `old_string: str`, `new_string: str`, `replace_all?: bool` |
| `glob` | `pattern: str`, `path?: str` |
| `grep` | `pattern: str`, `path?: str`, `include?: str` |
| `todo_write` | `todos: [{content, status}]`；`status` ∈ `pending \| in_progress \| completed`（**蛇形**，enum 强校验）；`content` 非空且唯一；默认最多 1 条 `in_progress`（两条 → `at most one task may be in_progress (got 2)`，`TodoWriteTool(allow_parallel_in_progress=True)` 可放开）。返回的 `meta.counts` 键为**驼峰** `{pending, inProgress, completed}` |
| `web_search` | `queries: [str]`（实现可返回占位 fixture） |

每个工具提供 `present_call`/`present_result`（`terminal` / `diff` / `read` / `generic`），
让前端 tool card 与 TS 版一致。

## 5. `dsh.server`

见 [03-WIRE-API.md](03-WIRE-API.md)。装配根 `dsh/server/state.py`：

```python
class AppState:
    store: SessionStore
    llm: LlmRuntime
    registry: ToolRegistry
    pipeline: ToolPipeline
    loop: AgentLoop
    settings: Settings

def build_state(home: Path | None = None) -> AppState: ...
```

`create_app(state) -> FastAPI`，入口 `dsh.server.app:app`。启动：`uvicorn dsh.server.app:app --port 8770`。
