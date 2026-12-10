# 03 · 前后端分离后的 Wire API

后端：FastAPI，默认 `http://127.0.0.1:8770`。前端：Vite dev server（`http://127.0.0.1:5273`）通过
`/api` 代理到后端，生产由后端 `StaticFiles` 托管 `frontend/dist`。

所有 JSON 字段沿用 TS 源命名（camelCase）。所有响应为**无损 JSON**：会话事件按
`SessionEvent`（`{type, seq, time, data, surfaceOp?, sourceEventSeqs?, ignorable?}`）原样传输。

## 1. 会话（REST）

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/api/health` | — | `{ok: true, version, sessionFormatVersion}` |
| GET | `/api/catalog` | — | `{providers: [{id,name}], models: [LlmResolvedModelInfo], agents?, tools: [{name,description}]}` |
| GET | `/api/sessions` | `?limit=50&offset=0` | `{sessions: SessionSummary[]}` |
| POST | `/api/sessions` | `{cwd?, model?, provider?, title?}` | `{session: Snapshot}` |
| GET | `/api/sessions/{id}` | — | `Snapshot` |
| DELETE | `/api/sessions/{id}` | — | `{ok: true}` |
| GET | `/api/sessions/{id}/events` | `?after=seq` | `{events: SessionEvent[]}` |
| POST | `/api/sessions/{id}/messages` | `{text: string}` | `{accepted: true, turn: number}` |
| POST | `/api/sessions/{id}/title` | `{title: string}` | `{title: string}`（已 normalize：去控制字符、单行、≤80 字节；空标题 400） |
| POST | `/api/sessions/{id}/interrupt` | — | `{ok: true}` |
| GET | `/api/sessions/{id}/export` | — | `text/plain`（JSONL） |
| GET | `/api/settings` | — | `Settings` |
| PUT | `/api/settings` | `Settings`（部分字段） | `Settings` |

### Snapshot

```json
{
  "header": { "version": 4, "id": "...", "createdAt": 0, "cwd": "D:/work", "isSeeded": false, "title": "..." },
  "events": [ SessionEvent, ... ],
  "messages": [ Message, ... ],      // derive_messages() 结果，前端可直接渲染
  "status": { "turn": 0, "step": 0, "state": "idle" },
  "model": { "provider": "deepseek", "model": "deepseek-chat" }
}
```

### 会话标题

`header.title` 由后端在**首条 `user/message` 落库时**自动生成（移植 `session-title/src/normalize.ts`：
`fallbackMaxWords=5`、`fallbackMaxBytes=40`、`maxTitleBytes=80`，超长补 `…`）。历史会话在 `GET /api/sessions`
时按日志里首条人类消息补写，因此**侧栏标题在第一条用户消息之后才会出现**——客户端需在收到
`user/message` 或 `turn/end` 后重新拉一次 `/api/sessions`。用户可经 `POST /api/sessions/{id}/title` 覆写。

`messages` 是服务端投影（等价 TS 的 `deriveMessages()`），前端**优先**用它渲染；
`events` 用于工具卡、turn rail、统计等细粒度视图。

## 2. 实时流（WebSocket）

`GET /api/sessions/{id}/stream`（ws）

连接后立即推送：

```json
{"type":"snapshot","payload": Snapshot}
```

之后服务端推送三种帧：

```json
{"type":"event","event": SessionEvent}
{"type":"stream","frame":{"frame":"start","turn":0,"step":0}}
{"type":"stream","frame":{"frame":"chunk","index":0,"kind":"text","text":"你"}}
{"type":"stream","frame":{"frame":"end","turn":0,"step":0}}
{"type":"status","status":{"turn":0,"step":0,"state":"running"}}
{"type":"error","error":{"code":"...","message":"..."}}
```

客户端可发送：

```json
{"type":"ping"}
{"type":"message","text":"..."}
{"type":"interrupt"}
```

心跳：服务端每 25s 发送 `{"type":"ping"}`，客户端可回 `{"type":"pong"}`。

## 3. 工具卡契约（`tool/result.data.meta`）

`meta` 是**唯一**的工具卡数据源（`present_result` 的视图不上 wire）。`card` 由
`ToolPipeline` 从 `ToolDefinition.result_card` 注入，客户端按它分发，不再从工具名派生。

| 工具 | `meta.card` | `meta` 其余字段 |
|---|---|---|
| `bash` | `terminal` | `output`, `exitCode`, `cwd`（`exitCode` 缺失 = 被信号杀掉） |
| `read` | `read` | `lines[{number,text}]`, `lang`, `path`, `offset`, `totalLines` |
| `write` | `diff` | `operation`（`create`/`update`）, `diffs[{path,oldText,newText}]`, `path` |
| `edit` | `diff` | `diffs[...]`, `path` |
| `glob` | `search` | `paths[]`, `shape:"paths"`, `total`, `truncated` |
| `grep` | `search` | `files[{path,matches[{lineNumber,line}]}]`, `shape`, `total`, `truncated` |
| `todo_write` | `generic` | `title`, `kind`, `todos[{content, status}]`, `counts{pending,inProgress,completed}` |
| `web_search` | `web` | `answer`, `sources[]`, `truncated` |
| `web_fetch` | `web` | `snippet`, `url`, `truncated` |

读取顺序建议：`meta.card` → `meta.presentation?.card`（旧日志兼容）→ 按工具名派生。

**状态字符串**：`todos[].status` 的取值是 **snake_case** 三值 `pending | in_progress | completed`（与工具入参、模型可见 schema 同源，见 `dsh/tools/todo.py:STATUSES`），**不做**下划线归一化；`counts` 的键是 **camelCase**（`pending` / `inProgress` / `completed`）。客户端展示层可同时容忍两种拼写，但不得改写原始字符串。

### 失败的工具调用

失败与成功在 wire 上结构不同，客户端按这三条判断：

1. **`meta` 键缺失 = 失败**（成功一定有 `meta.card`）。
2. `data.error` 是 **`{name, code}`**（对齐 TS `ToolErrorInfo`）；`reason` 只在没有结构化身份的兜底分支出现，**平时不存在**。
3. 人类可读文案只存在于 `data.message.content[0].text`，带固定 `Error: ` 前缀。

```json
{"type":"tool/result","surfaceOp":"append","sourceEventSeqs":[2],
 "data":{"turn":1,"step":1,
  "message":{"role":"tool","isError":true,"toolCallId":"…",
             "content":[{"type":"text","text":"Error: invalid arguments: at most one task may be in_progress (got 2)"}]},
  "error":{"name":"ToolArgsError","code":"INVALID_ARGS"}}}
```

客户端取值顺序：`data.error.reason ?? stripErrorPrefix(data.message.content[0].text)`，卡型按工具名派生（失败时没有 `meta.card`，不得判定为具体卡型）。

## 4. 前端渲染映射（React → Vue）

| TS 源 | Vue3 目标 |
|---|---|
| `apps/web/src/main.ts` | `src/main.ts` |
| `packages/client/ui-layout` | `components/layout/AppShell.vue`, `SidebarRail.vue` |
| `packages/client/ui-sidebar` | `components/sidebar/SessionList.vue`, `SessionListItem.vue` |
| `packages/client/ui-chat/ChatView.tsx` | `components/chat/ChatView.vue` |
| `ui-chat/MessageItem.tsx` + `AssistantMarkdown.tsx` | `components/chat/MessageItem.vue`, `AssistantMarkdown.vue` |
| `ui-chat/ChatNodeSeat.tsx` / `register-node-renderers.ts` | `components/chat/nodeRegistry.ts`（按 event.type 分发） |
| `ui-chat/ContextBody.tsx` + `ContextInjectionRow` | `components/chat/ContextRow.vue` |
| `ui-chat/ReasoningRow.tsx` | `components/chat/ReasoningRow.vue` |
| `ui-chat/StatsPills.tsx` | `components/chat/StatsPills.vue` |
| `ui-tool`（tool card 呈现） | `components/tools/ToolCard.vue` + `TerminalCard.vue` + `DiffCard.vue` |
| `ui-input-trigger` + 输入区 | `components/input/Composer.vue` |
| `ui-session-status` | `components/common/StatusBar.vue` |
| `ui-model-selection` | `components/input/ModelPicker.vue` |
| `ui-settings` | `views/SettingsView.vue` |
| `client/store`（Cordis 服务） | `stores/*.ts`（Pinia） |
| `client/connection` | `api/connection.ts`（fetch + WebSocket 客户端） |

## 5. 状态机（前端）

`stores/session.ts`：

- `snapshot` → `messages`、`events`、`status`、`model`
- WS `event` → 追加 `events`；若为终态事件（`assistant/message`/`tool/result`/`turn/end`）重建 `messages`
- WS `stream.chunk` → 写入 `liveAssistant`（打字机效果，不落库）
- WS `stream.end` → 清空 `liveAssistant`（服务端随后推 `assistant/message`）
- `status.state === 'running'` → 输入框禁用 + 停止按钮

## 6. 错误码

| code | 语义 |
|---|---|
| `SESSION_NOT_FOUND` | 会话不存在 |
| `SESSION_FORMAT_UNSUPPORTED` | 存储版本无法读取 |
| `UNKNOWN_TOOL` | 模型调用了不存在的工具 |
| `INVALID_TOOL_OUTPUT` | 工具输出不满足声明 |
| `ABORTED` / `ABORTED_BEFORE_DISPATCH` | 调用被取消 |
| `LLM_ERROR` | 上游模型失败（含 `status`） |
