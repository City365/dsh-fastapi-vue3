# 05 — Compaction 与用量计费移植规格

本文件是 **P2 内核缺口补齐** 的唯一接口权威。四名实现者并行工作时，任何跨模块调用都必须严格按本文件签名编码；不需要等待对方文件存在即可先写自己的实现与测试（用本文件的 Protocol/dataclass 定义做替身）。

对应 TS 源（只读参考，位于 `D:\notebook\AIGC\deepseek-harness\packages\`）：

| TypeScript | Python 目标 |
|---|---|
| `llm/token-meter/src/estimate.ts` | `backend/dsh/llm/token_meter/estimate.py` |
| `llm/token-meter/src/types.ts` | `backend/dsh/llm/token_meter/types.py` |
| `llm/token-meter/src/index.ts` + `measurement-projection.ts` + `surface-fold.ts` + `route-pricing.ts` | `backend/dsh/llm/token_meter/meter.py` |
| `llm/token-meter/src/turn-usage.ts` + `usage-projection.ts` | `backend/dsh/llm/token_meter/usage.py` |
| `compaction/compaction/src/{types,checkpoint,tool-pairing}.ts` | `backend/dsh/compaction/{types,checkpoint,tool_pairing}.py` |
| `compaction/compaction-basic/src/{config,region,summarizer,index}.ts` | `backend/dsh/compaction/{config,region,summarizer,engine}.py` |
| `compaction/compaction-tool-result-pruner/src/*` | `backend/dsh/compaction/tool_result_pruner.py` |

---

## 0. 写作用域（互不重叠）

| 所有者 | 独占写入路径 |
|---|---|
| py-llm-tools | `backend/dsh/llm/token_meter/**`、`backend/dsh/llm/pricing.py`、`backend/tests/test_token_meter.py`、`scripts/check_usage.py` |
| py-core | `backend/dsh/compaction/**`、`backend/dsh/contracts/events.py`、`backend/dsh/core/session.py`、`backend/dsh/core/surface.py`、`backend/tests/test_compaction.py` |
| py-server | `backend/dsh/server/**`、`backend/dsh/core/agent_loop.py`、`backend/dsh/session/title_llm.py`、`backend/dsh/session/persistence_jsonl.py`、`backend/tests/test_server_compaction.py` |
| vue-web | `frontend/src/**`、`frontend/scripts/**` |

---

## 1. `dsh.llm.token_meter` — 精确计量

### 1.1 `estimate.py`（纯函数，逐字移植 `estimate.ts`）

```python
CHARS_PER_TOKEN = 4
BLOCK_OVERHEAD = 4
ROLE_OVERHEAD = 4

def estimate_structural_block(block: dict[str, Any]) -> int: ...
def estimate_content(blocks: Sequence[dict[str, Any]]) -> int: ...
def estimate_system_message(message: Message) -> int: ...
def estimate_message(message: Message) -> int: ...
def estimate_tools_tokens(header: EpochHeader | None) -> int: ...
```

必须逐字复刻的规则：

- 文本/reasoning 块：`ceil(len(text)/4) + 4`
- `tool-call` 块：`ceil(len(name)/4) + ceil(len(arguments)/4) + 4`（`arguments` 是序列化后的字符串）
- 其他块（含 `image`、未知扩展块）：`4 + ceil(len(json.dumps(block, separators=(',',':'), ensure_ascii=False))/4)`；`image` 块先剔除 `offloaded` 字段再序列化
- system 消息：块文本 `strip()` 后按 `\n\n`（即 JS 里的 `characters += 2` 分隔符）拼接，仅累计非空块；字符数为 0 → 返回 0；否则 `ceil(chars/4) + 4`
- 非 system 消息：`estimate_content(content) + 4`
- tools：`ceil(len(json.dumps(tools, separators=(',',':'), ensure_ascii=False))/4) + 4`，缺失或空 → 0

JSON 序列化必须与 JS `JSON.stringify` 对齐：紧凑分隔符、不转义非 ASCII、保持键序（Python dict 保序）。

### 1.2 `types.py`

```python
@dataclass(frozen=True, slots=True)
class TokenSurfaceNode:
    seq: int
    tokens: int            # 按当前路由定价的请求压力
    heuristic_tokens: int  # 路由无关的固定启发式价

@dataclass(frozen=True, slots=True)
class TokenMeasurement:
    log_revision: int
    baseline_kind: Literal["none", "estimated", "usage"]
    baseline_tokens: int
    baseline_usage: TokenUsage | None
    surface_delta_tokens: int
    total_tokens: int
    surface_tokens: int
    nodes: tuple[TokenSurfaceNode, ...]

@dataclass(frozen=True, slots=True)
class ContextPressure:
    pressure_tokens: int | None
    context_window: int | None
```

### 1.3 `meter.py`

```python
class TokenMeter:
    def measure(self, session: Session, request_header: EpochHeader | None = None) -> TokenMeasurement: ...
    def estimate_message(self, message: Message) -> int: ...
    def context_pressure(self, session: Session) -> ContextPressure: ...
```

`measure()` 语义（与 `TokenMeter.measure` 等价，允许全量重放，Python 侧不实现增量 checkpoint 优化）：

1. 从 `session.events()` 重放，维护 `surface: list[_MeterSurfaceNode]`（seq、heuristic_tokens、images/files 计数——DeepSeek 无图像定价，images 恒为空，可省略）与 `header: EpochHeader | None`。
2. `request/header` 事件更新 `header`（用规范化 dict 比较，等价 `headerEquals`）。
3. `assistant/message` 事件：先把当前 surface 快照为 `anchor_nodes`、当前 header 记为 `anchor_header`，再提交该事件后的 surface（`anchor.assistant_tokens` 为该消息按 `estimate_message` 的价格）。
4. 定价：`price_surface()`。DeepSeek 路由不声明 image pricing，因此 `tokens == heuristic_tokens`；函数签名保留 `pricing` 参数以便未来扩展。
5. baseline 选择：
   - `anchor` 存在且 anchor header 与当前 header 等价 →
     `anchor_surface = sum(anchor_nodes.tokens) + anchor.assistant_tokens`；
     `estimated_anchor = estimate_tools_tokens(header) + anchor_surface`；
     若 `anchor.usage` 存在且 `usage_tokens(usage) >= estimated_anchor` → `baseline=usage`（tokens=`usage_tokens`），否则 `baseline=estimated`（tokens=`estimated_anchor`）；
     `surface_delta_tokens = surface.surface_tokens - anchor_surface`
   - header 为 None 且 surface 为空 → `baseline=none`, tokens=0, delta=0
   - 否则 → `baseline=estimated`, tokens=`estimate_tools_tokens(header) + surface.surface_tokens`, delta=0
6. `total_tokens = max(0, baseline_tokens + surface_delta_tokens)`；`log_revision = session.last_seq + 1`
7. surface 节点必须与 `session.surface_nodes()` 逐位一致，否则抛 `ValueError("token meter: surface mismatch")`。

`usage_tokens(usage) = inputTokens + cacheReadTokens + cacheWriteTokens + outputTokens`（不重复计 reasoning 输出）。

`context_pressure()` 从日志尾部读：最近一条 `assistant/message` 的 `data.usage` 之和为 `pressure_tokens`，最近一条 `request/header` 的 `data.header.context.contextWindow`（若存在）为 `context_window`。字段缺失返回 `None`。

### 1.4 `usage.py` + `pricing.py`

```python
@dataclass(frozen=True, slots=True)
class TurnUsage:
    turn: int
    requests: int
    input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int
    total_tokens: int
    cost_usd: float | None

@dataclass(frozen=True, slots=True)
class SessionUsage:
    turns: tuple[TurnUsage, ...]
    input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int
    total_tokens: int
    cost_usd: float | None
    compaction_count: int
    compaction_shadowed_tokens: int
    compaction_summary_tokens: int
    compaction_saved_tokens: int   # shadowed - summary，<=0 记 0

def turn_usage(session: Session) -> list[TurnUsage]: ...
def session_usage(session: Session) -> SessionUsage: ...
```

归集规则：按事件顺序把 `assistant/message` 的 usage 累加到其所属 `turn`（用最近的 `turn/start` 的 `data.turn`；没有则 `turn=0`）；`requests` 每个带 usage 的 assistant 消息 +1。`assistant/attempt` 不单独计费。

```python
# pricing.py
@dataclass(frozen=True, slots=True)
class ModelPrice:
    cache_read_per_mtok: float   # USD / 1M tokens
    cache_write_per_mtok: float
    input_per_mtok: float
    output_per_mtok: float

DEEPSEEK_PRICES: dict[str, ModelPrice]
def price_for(provider: str, model: str) -> ModelPrice | None: ...
def cost_of(price: ModelPrice | None, *, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens) -> float | None: ...
```

价格表用 `deepseek-flash` / `deepseek-v4-pro` 与两条退役路由的公开美金单价，按峰谷时段取值
（peak = 01:00-04:00 与 06:00-10:00 UTC 工作日，其余半价）；未知路由返回 `None`，`cost_usd`
随之为 `None`（前端显示 "—"，不虚构数字）。

---

## 2. `dsh.compaction` — 压缩引擎

### 2.1 事件契约（py-core 写入 `contracts/events.py`）

四个**非 surface**事件（必须没有 `surfaceOp`），字段名保持 camelCase：

```python
class CompactionStartData(_Open):
    compactionId: str
    sourceCommandId: str | None = None
    turn: int | None = None            # None = 独立手动事务

class CompactionSummaryData(_Open):
    compactionId: str
    sourceCommandId: str | None = None
    summary: list[dict[str, Any]]
    rawOutput: list[dict[str, Any]] | None = None
    llmStreamCall: bool | None = None
    shadowedRange: dict[str, int]      # {"start": int, "end": int}
    shadowedSeqs: list[int]
    shadowedTokenCount: int
    provider: str
    model: str
    maxTokens: int | None = None
    usage: dict[str, Any] | None = None

class CompactionEndData(_Open):
    compactionId: str
    sourceCommandId: str | None = None
    turn: int | None = None
    error: str | None = None

class CompactionPruneData(_Open):
    shadowedRange: dict[str, int]
    shadowedSeqs: list[int]
    shadowedTokenCount: int
```

- 注册这 4 个 `type` 到事件表，`is_surface_eligible` 对它们返回 False。
- `SESSION_FORMAT_VERSION` **不变**（仍是 4）。
- `MessageSource` 扩展：`{"kind": "compact-checkpoint", "compactionId": str, "sourceCommandId": str | None}`。

同时补两个 `Session` 能力：

```python
Session.surface              # 需暴露 replace_generation: int（每次 replace 提交后 +1）
Session.tool_history()       # list[dict]，按表面顺序展开 assistant tool-call 与 tool/result
Session.request_header()     # EpochHeader | None，最近一条 request/header
Session.derive_event_message(event) -> Message | None   # 已有 derive_event_message 的单事件入口
```

### 2.2 `checkpoint.py`

```python
COMPACT_CHECKPOINT_KIND = "compact-checkpoint"
SUMMARY_OPEN_TAG = "<compacted-summary>"
SUMMARY_CLOSE_TAG = "</compacted-summary>"
CHECKPOINT_PREAMBLE = "This is an automatically generated checkpoint condensing an earlier span of the conversation to free up context. Treat the captured context as established background and build on it without restating it. Continue the task directly from the messages that follow, without acknowledging this checkpoint."

def compact_checkpoint_source(compaction_id: str, source_command_id: str | None = None) -> dict[str, Any]: ...
def is_compact_checkpoint_source(source: Any) -> bool: ...
def frame_summary(summary: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """[text(PREAMBLE + "\n\n" + OPEN), *summary, text(CLOSE)]"""
```

### 2.3 `tool_pairing.py`

```python
def tool_pairing_balanced_before(session: Session, seq: int) -> bool: ...
def tool_pairing_balanced_after(session: Session, seq: int) -> bool: ...
```

平衡折叠：`assistant/message` 的 delta = 其 `content` 里 `tool-call` 块数量；`tool/result` 的 delta = −1；其他 0。累计值 `< 0` 抛 `ValueError("tool-pairing balance: tool/result at surface seq N has no matching tool-call")`。`cut_balanced[i]` 表示「第 i 个节点之前的切点是否平衡」，长度 = N+1。seq 不在当前 surface 抛 `ValueError`。

允许每次调用全量重算（O(surface)），不做 generation 缓存。

### 2.4 `config.py`（逐字移植 compaction-basic/config.ts）

```python
DEFAULT_THRESHOLD_RATIO = 0.8
DEFAULT_RETAIN_RATIO = 0.16
DEFAULT_HEADROOM_TOKENS = 65_536
DEFAULT_MAX_TOKENS = 65_536        # = headroomTokens
DEFAULT_COMPACTION_RETRIES = 1
DEFAULT_MAX_OVERFLOW_RETRIES = 1

class TargetPressureConfigError(Exception):
    target_key: str

@dataclass(frozen=True, slots=True)
class ResolvedConfig: ...        # thresholdRatio, headroomTokens, retainRatio|retainTokens, summarizationProvider, summarizationModel, maxTokens, compactionRetries, maxOverflowRetries, modelPolicies, auto
@dataclass(frozen=True, slots=True)
class ResolvedTargetPolicy: ...  # + target: {"provider","model"}
@dataclass(frozen=True, slots=True)
class ResolvedCompactSpec: ...   # + contextWindow, thresholdTokens, retainTokens

def resolve_config(config: dict[str, Any] = {}) -> ResolvedConfig: ...
def resolve_target_policy(config: ResolvedConfig, target: dict[str, str]) -> ResolvedTargetPolicy: ...
def resolve_compact_spec(policy: ResolvedTargetPolicy, context_window: int, reserved_completion_tokens: int) -> ResolvedCompactSpec: ...
```

校验必须保持 TS 的 fail-loud 行为：未知键、`retainRatio`+`retainTokens` 互斥、ratio ∈ (0,1]、正整数约束、`summarizationProvider`/`summarizationModel` 必须成对（同为空或同非空）、重复 modelPolicies 拒绝、`retainRatio < thresholdRatio`。

`resolve_compact_spec` 的算式（必须照抄）：

```
message_budget   = context_window - reserved_completion_tokens
pressure_budget  = message_budget - headroom_tokens
threshold_tokens = floor(min(context_window * threshold_ratio, pressure_budget))
retain_tokens    = retain_tokens if 显式 else floor(message_budget * retain_ratio)
require retain_tokens < threshold_tokens
```

`reserved_completion_tokens = header.config.maxTokens or adapter_default_max_tokens or 0`。

### 2.5 `region.py`

```python
@dataclass(frozen=True, slots=True)
class CompactionResult:
    compaction_id: str
    source_command_id: str | None
    start_seq: int
    summary_seq: int
    end_seq: int
    summary: list[dict[str, Any]]
    shadowed_range: dict[str, int]
    shadowed_seqs: list[int]
    shadowed_token_count: int

class ManualCompactionError(Exception):
    code: Literal["busy","changed","summary","commit","persistence"]

def select_compactable_range(session, measurement, retain_tokens: int) -> tuple[int, int] | None: ...
async def compact_surface_region(
    deps: RegionDependencies, session, start: int, end: int, agent,
    *, owner: int | None, stability: Literal["whole-surface","selected-span"],
    flush: Callable[[], Awaitable[None]] | None = None,
    source_command_id: str | None = None, signal=None,
) -> CompactionResult: ...
def assert_no_active_compaction(session, stage: str) -> None: ...
```

`select_compactable_range` 必须复刻：跳过 `system/message` 头部（`first_idx=1` 当且仅当 surface 节点 0 是 system/message）；从尾部向前累加 `node.tokens` 直到 `>= retain_tokens` 得 `keep_from_idx`；再向前回退到 `tool_pairing_balanced_before(keep_from_idx)` 为真；`keep_from_idx <= first_idx` → `None`；返回 `(surface[first_idx], surface[keep_from_idx-1])`。

`compact_surface_region` 事务序列（顺序契约，不可调整）：

```
1. validate_surface_region(start, end)   # 存在性、start<=end、不覆盖受保护 system、前后平衡
2. inspect_compaction_entry_state()      # open_turn / unmatched compaction/start / latest end-seed
3. assert_compaction_inactive()          # 未闭合的 compaction/start → ManualCompactionError("busy")
4. owner=null 时要求 open_turn 为 None（否则 busy）；owner="current-turn" 时要求 open_turn 非 None
5. append("compaction/start", {compactionId, sourceCommandId?, turn})
6. prepare: measure() → shadowedTokenCount = Σ heuristic_tokens；shadowed_route_token_count = Σ tokens；build_summarization_input()
7. summarize（可重试一次经 recover 钩子），再 assert_stable
8. frame_summary → estimate_message(checkpoint) 必须 < shadowed_route_token_count，否则抛错（不产生 surface 变更）
9. append("compaction/summary", {...})
10. append("user/message", checkpoint, surface_op={"op":"replace","startSeq":start,"endSeq":end},
           source_event_seqs=[start_seq, summary_seq, *shadowed_seqs])
11. append("compaction/end", lifecycle)   → 成功
    任一步失败：恰好一次 append("compaction/end", {..., error}) 后重新抛出
12. flush（若提供）
```

`build_summarization_input()`：`{"tools": header.tools (若存在), "messages": [system_message (若 surface node 0 是 system), *被压缩区间的 derived messages]}`。

`assert_whole_surface_unchanged`：重新 `measure()`，nodes 与 prepared 的 nodes 不相等 → `SurfaceChangedError`。

### 2.6 `summarizer.py`

逐字移植 `COMPACTION_INSTRUCTION`（含 8 个小节标题与 Rules 五条）与 `frame_summary`、`summarize_with_llm`：

```python
async def summarize_with_llm(runtime, config, input_, agent, conversation, signal=None) -> SummaryResult: ...
```

- 路由：`configured（summarizationProvider/Model 非空） or conversation`
- 两者皆无 → `RuntimeError("no provider/model available for summarization: ...")`
- 请求消息 = `input.messages + [user(COMPACTION_INSTRUCTION)]`，复用 conversation 的 tools 以命中 KV cache
- `purpose="compaction"`、`maxTokens=config.maxTokens`
- 流式装配；`finish.reason == "error"/"aborted"` → 抛对应失败；`"max-tokens"` → 抛 `code="MAX_TOKENS"` 的错
- 输出含 image 块 → `UNSUPPORTED_CONTENT`
- 摘要经 `strip()` 后为空 → `RuntimeError("summarization produced no text summary content")`

### 2.7 `engine.py`

```python
class BasicCompactionEngine:
    def __init__(self, *, meter: TokenMeter, runtime, config: dict | ResolvedConfig | None = None,
                 resolve_model_info=None, pruner: ToolResultPruner | None = None): ...

    async def compact_if_needed(self, agent, trigger: Literal["pressure","context-overflow"], signal) -> CompactionResult | None: ...
    async def compact_region(self, start: int, end: int, agent, *, signal=None) -> CompactionResult: ...
    async def compact_now(self, agent, signal, source_command_id: str | None = None) -> CompactionResult | None: ...
    def context_report(self, session) -> dict[str, Any]: ...
```

`compact_if_needed('pressure')` 流程：

```
header = session.request_header(); 无 header 或无完整路由 → None
policy  = resolve_target_policy(config, header.config route)
measurement = meter.measure(session, header)
info    = runtime.resolve_model(provider, model)      # 提供 contextWindow / defaultMaxTokens
window  = min(info.context.contextWindow, context_limit_tokens)   # 运营上限，见下
spec    = resolve_compact_spec(policy, window, reserved)
若 info.context 缺失 → TargetPressureConfigError(f"{provider}/{model}: no context capacity ...")
若 measurement.total_tokens < spec.threshold_tokens → None
pruner.prune_session(session)（若装配）→ 重新 measure
若仍低于阈值 → None
for attempt in range(compaction_retries + 1):
    range = select_compactable_range(session, measurement, spec.retain_tokens)
    若 range 为 None → 首次且非 require_below 时 None，否则抛错
    result = await compact_region(range, agent, signal)
    重新 measure；低于阈值 → 返回 result
final → 抛 "compaction still above threshold after N compaction attempts"
```

`compact_region()` 使用 `owner="current-turn"`（自动）或 `owner=None`（手动，经 `compact_now`）。

`compact_now()`：要求 agent 空闲（`agent.status == "idle"` 且无排队 turn），`retain_tokens=0` 选择区间，`owner=None`、`stability="selected-span"`、`flush=` 立即落盘；忙碌 → `ManualCompactionError("busy")`。

### 2.8 `tool_result_pruner.py`

逐字移植 `compaction-tool-result-pruner`：

```python
@dataclass(frozen=True, slots=True)
class PruneConfig:
    maxResultTokens: int = 4096
    keepRecentResults: int = 4

class ToolResultPruner:
    def prune_session(self, session: Session) -> int:
        """对超过 maxResultTokens 且不在最近 keepRecentResults 内的 tool/result
        追加一条 replace 的 compaction/prune + 截断 replacements 消息；返回节省的 token 数。"""
```

被截断的结果必须保留首尾各 N 行与 `[... truncated N lines ...]` 标记，且**只改模型可见投影**，不修改既有日志事件。

---

## 3. Agent loop 接入（py-server）

三个接入点，全部通过 `engine` 而非内联逻辑：

1. **pre-step 压力**：`step/start` 之前调用 `await engine.compact_if_needed(agent, "pressure", signal)`；异常只记 warning，不中断 turn（`TargetPressureConfigError` 同一 target 只警告一次）。
2. **context-overflow 恢复**：`runtime.stream` 抛 `CONTEXT_WINDOW_EXCEEDED` 时，若 `overflow_retries < maxOverflowRetries` 且 `session.surface.replace_generation` 增加，则重试该 step；重试计数在 `assistant/message` 成功或 agent 转 idle 时清零。
3. **手动命令**：`POST /api/sessions/{id}/compact`。

---

## 4. REST / WS 契约（py-server）

```
POST /api/sessions/{id}/compact
  200  { compactionId, startSeq, summarySeq, endSeq, summary, shadowedRange:{start,end},
         shadowedSeqs, shadowedTokenCount }
  404  { error: { code: "not_found", message } }
  409  { error: { code: "busy"|"changed"|"summary"|"commit"|"persistence", message } }

GET /api/sessions/{id}/context
  200  { logRevision, pressureTokens?, contextWindow?, thresholdTokens?, retainTokens?,
         surfaceTokens, totalTokens, baseline: {kind, tokens},
         nodes: [{seq, tokens, heuristicTokens}],
         breakdown: { system, tools, messages, toolResults } }

GET /api/sessions/{id}/usage
  200  { totals: {inputTokens, cacheReadTokens, cacheWriteTokens, outputTokens, totalTokens, costUsd},
         turns: [{turn, requests, inputTokens, cacheReadTokens, cacheWriteTokens, outputTokens, totalTokens, costUsd}],
         compaction: {count, shadowedTokens, summaryTokens, savedTokens} }
```

WS：`session/event` 推送保持现状即可，但 `compaction/*` 必须透传（前端需要实时更新压力条与用量面板）。`GET /api/settings` 增加 `{ titleProvider: "fallback"|"llm", contextLimitTokens: 524288, compaction: {...resolved} }`。

### 4.1 `contextLimitTokens` —— 运营窗口上限

`BasicCompactionEngine(context_limit_tokens=...)` 在读取适配器声明的窗口后取 `min`：

- `context_report()` 的 `contextWindow` 返回**裁剪后**的值，因此压力条分母、`thresholdTokens`、
  `retainTokens` 三处一致；`request/context` 事件仍记录模型声明的真实值。
- 默认 `524_288`（512K）：`deepseek-flash` 声明 1,048,576，按 1M 跑等于每次请求都为几十万
  token 的历史付费；512K 让阈值落在 419,430 而不是 838,860。
- 上限**只降不升**：设成比模型窗口更大的值时保留模型自己的窗口。
- `PUT /api/settings {contextLimitTokens}` 直接写回 `engine.context_limit_tokens`，下一个 step
  生效，不需要重启；必须是正整数，否则 400 `INVALID_REQUEST`。

标题 provider（`session/title_llm.py`）：

```python
class LlmTitleProvider:
    def __init__(self, runtime, *, provider: str, model: str, max_tokens: int = 32)
    async def generate(self, session, first_user_text: str) -> str | None
```

- 一次非流式/流式调用即可，system 指令要求「只输出标题本身，≤ 40 字符，不加引号、不加句号」
- 输出经 `normalize_session_title()` 清洗，失败或空串返回 `None`（调用方回退 `fallback_session_title()`）
- `titleSource` 仍为 `"fallback"`；`titleProvider` 只在设置里记录用了哪条路径

---

## 5. 前端（vue-web）

三件新东西 + 一处改造：

1. `components/CompactionCard.vue` — 渲染 `source.kind === "compact-checkpoint"` 的用户消息：折叠卡片，标题「已压缩 N 条消息」，副行 `12.3k → 1.8k tokens · deepseek-flash`，展开显示 markdown 摘要。折叠态高度 ≤ 44px。
2. `components/ContextPressureBar.vue` — Composer 上方 2px 细条 + 右侧百分比文字；`pressure/contextWindow` ≥ `thresholdRatio` 转警示色；无数据时不渲染。
3. `views/UsagePanel.vue` — 右侧面板「用量」页签：合计四段（输入/缓存读/缓存写/输出）、按 turn 表格、压缩节省行。
4. `⋯` 菜单增加「压缩上下文」（调 `POST /compact`，busy 时禁用并提示），完成后刷新 `/context` 与 `/usage`。

视觉规则沿用现状：正文 15px/1.78、`max-width:76ch`、卡片圆角 8px、`1px` 描边、暗色语义色对齐。

---

## 6. 验收标准

| 层 | 命令 | 期望 |
|---|---|---|
| 单元 | `pytest tests -q` | 全绿，新增 `test_token_meter.py` / `test_compaction.py` 覆盖下文清单 |
| 集成 | `python scripts\e2e_smoke.py` | 12/12 且新增压缩事务 1 条 |
| 契约 | `python scripts\check_tool_cards.py` | 9/9 |
| 前端 | `npm run build` / `npm run smoke` | 通过 / ≥136 断言（新增压缩卡片与压力条断言） |
| 真实 key | `scripts\verify_compaction.py` | 长会话触发一次真实压缩，日志出现 `compaction/start|summary|end`，surface 节点数下降，第二轮回答仍引用压缩前事实 |

必须覆盖的单元测试（最低集合）：

1. `estimate_message` 对空 system → 0；对 CJK 文本按字符数而非字节数计价。
2. `measure` 在 anchor 匹配时复用 provider usage，不匹配时退回 estimated。
3. `resolve_compact_spec` 的 5 条失败路径（窗口非正、reserved 为负、message budget ≤0、pressure budget ≤0、retain ≥ threshold）。
4. `select_compactable_range` 跳过 system 头、不切断 tool 配对、retain=0 时压缩到 system 之后全部。
5. `compact_surface_region` 成功路径事件顺序与 `surface_op` 载荷逐字段断言。
6. 摘要不比分片小 → 抛错且 surface 完全不变：日志只增加 `compaction/start` + `compaction/end(error)` 两条，**不写** `compaction/summary`、**不写** `user/message`（TS 在 append summary 之前的 `summarizeCompaction` 里比对，summary 与 replace 必须严格相邻）。
7. 未闭合 `compaction/start` → 第二次压缩 `ManualCompactionError("busy")`。
8. `tool_result_pruner` 只改投影，原日志事件不变。
9. `session_usage` 按 turn 归集、cache 三类不重复计入 input。
10. REST `/compact` 在会话空闲时 200、有 open turn 时 409 busy。
