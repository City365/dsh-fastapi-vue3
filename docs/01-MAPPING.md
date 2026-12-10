# 01 · 可行性评估与 1:1 映射表

## 0. 一句话结论

**能实现，但必须把「1:1」定义清楚**：协议层、状态机、组件树可以做到 1:1；1.5M 行 TS 的**全部**插件
生态不可能在一个工程里逐行等价，也不该那么做——Harness 是 Cordis 插件树，一个插件就是一个可替换能力，
移植的正确单位是**能力（seam）**，不是文件。

本工程已完成的是：**核心纵向切片 + 完整契约**。即「一个会话从创建、发消息、流式生成、工具调用、
落盘、回放到前端渲染」这条主线，在 Python + Vue3 上是可运行的，且与 TS 版**共用同一份会话日志格式与事件语义**。

## 1. 规模事实（源码实测）

| 层 | 文件数 | 行数 | 说明 |
|---|---:|---:|---|
| `packages/core/session` | 13 | ~150K 字符 | 事件日志 + surface 投影（**1:1 移植对象**） |
| `packages/core/agent-loop` | 6 | ~90K 字符 | turn/step 状态机（**1:1 移植对象**） |
| `packages/core/tools` | 16 | ~200K 字符 | 注册表 + 执行流水线 + JSON Schema |
| `packages/llm/llm` | 14 | ~165K 字符 | 消息/流/装配/失败词汇 |
| `packages/llm/llm-deepseek` | 25 | ~150K 字符 | DeepSeek 适配器（SSE、文件、图片、定价） |
| `packages/session/*` | 23 个包 | — | 持久化 JSONL/SQLite、迁移链 v0→v4、投影缓存、标题、统计 |
| `packages/client/*` | 80+ 个包 | 440K 行 | React 组件与客户端服务 |
| `packages/api/*` | 10 个包 | 68K 行 | typert RPC 网关、控制器 |
| 全仓 TS/TSX | 8470 | **1,729,898** | 不含 docs 与 vendor |

结论：整仓逐行等价 = 6~12 人月级别的重写；**纵向切片 1:1** = 本次交付（约 5~8K 行 Python + 4~6K 行 Vue/TS）。

## 2. 「1:1」的四个层面与本次判定

| 层面 | 判据 | 本次 |
|---|---|---|
| **① 数据/协议 1:1** | 会话日志字段、事件类型、`surfaceOp`/`sourceEventSeqs`、消息 vocab、工具 schema 与 TS 版一致，可互读同一份 `session.v4.jsonl` | ✅ 已完成（`backend/dsh/contracts/`） |
| **② 状态机 1:1** | turn/step 生命周期、请求头、工具流水线、取消与失败结算顺序 | ✅ 已完成（`dsh/core/agent_loop.py`） |
| **③ 组件树 1:1** | 每个 TSX 组件在 Vue 中有对应文件、同样的 props 语义与渲染分支（card 判别、turn rail、折叠行） | ✅ 主体完成（`frontend/src/components`） |
| **④ 内核算法 1:1** | compaction、token 计量与计费、LLM 标题、沙箱、子代理/团队、插件市场、SQLite 持久化、会话迁移链 | compaction 与 token 计费**已实现并真实 key 验证**；沙箱/子代理/插件市场/SQLite/迁移链仍留接口（见 §5） |

## 3. 模块映射表

### 3.1 后端

| TypeScript 源 | Python 目标 | 说明 |
|---|---|---|
| `packages/core/session/src/types.ts` | `dsh/contracts/{brand,messages,events}.py` | 事件/消息/品牌类型 |
| `packages/core/session/src/index.ts` | `dsh/core/session.py` | `Session`、`SessionStore`、`append/derive/subscribe` |
| `packages/core/session/src/surface.ts` | `dsh/core/surface.py` | 有序 surface 与 replace 语义 |
| `packages/core/session/src/repair.ts` | `dsh/core/session.py` | 未闭合 turn 修复 |
| `packages/core/agent-loop/src/index.ts` | `dsh/core/agent_loop.py` | turn/step 驱动 |
| `packages/core/agent-loop/src/agent.ts` | `dsh/core/agent.py` | `Agent` 句柄与状态 |
| `packages/core/agent-loop/src/inbox.ts` | `dsh/core/inbox.py` | 消息队列与 claim |
| `packages/core/system-prompt/src` | `dsh/core/system_prompt.py` | prompt 分段装配 |
| `packages/core/tools/src/contracts.ts` | `dsh/contracts/tools.py` | `ToolDefinition` 等 |
| `packages/core/tools/src/{registry,pipeline}.ts` | `dsh/tools/{registry,pipeline}.py` | 注册与执行流水线 |
| `packages/llm/llm/src/types.ts` | `dsh/contracts/llm.py` | 请求/流/计费词汇 |
| `packages/llm/llm/src/assistant-stream.ts` | `dsh/llm/stream_records.py` | 流压缩/展开 |
| `packages/llm/llm/src/index.ts` | `dsh/llm/runtime.py` | 适配器注册与规范化 |
| `packages/llm/llm-deepseek/src/*` | `dsh/llm/deepseek.py`、`translate.py` | SSE + 消息投影 |
| `packages/session/session-persistence-jsonl` | `dsh/session/persistence_jsonl.py` | `session.v4.jsonl` 读写 |
| `packages/api/gateway` | `dsh/server/{app,ws}.py` | typert RPC → REST + WS |
| `packages/api/session-controller` | `dsh/server/routes_sessions.py` | 会话 CRUD/事件/导出 |
| `packages/shell/tool-bash` | `dsh/tools/bash.py` | 命令执行 |
| `packages/fs/tool-fs`、`tool-fs-search`、`tool-str-replace-editor` | `dsh/tools/fs.py` | read/write/edit/glob/grep |
| `packages/todo/tool-todo` | `dsh/tools/todo.py` | 任务清单 |
| `packages/web/tool-web` | `dsh/tools/web.py` | 搜索/抓取 |

### 3.2 前端

| React 源 | Vue 目标 |
|---|---|
| `apps/web/src/main.ts` + `index.html` | `frontend/src/main.ts` + `frontend/index.html` |
| `packages/client/ui-layout` | `components/layout/AppShell.vue`、`SidebarRail.vue` |
| `packages/client/ui-sidebar` | `components/sidebar/SessionList.vue`、`SessionListItem.vue` |
| `ui-chat/ChatView.tsx`、`ChatFlow.tsx` | `views/ChatView.vue`、`components/chat/ChatFlow.vue` |
| `ui-chat/MessageItem.tsx`、`AssistantMarkdown.tsx` | `components/chat/MessageItem.vue`、`AssistantMarkdown.vue` |
| `ui-chat/register-node-renderers.ts` | `components/chat/nodeRegistry.ts` |
| `ui-chat/ReasoningRow.tsx`、`ContextBody.tsx` | `components/chat/ReasoningRow.vue`、`ContextRow.vue` |
| `ui-chat/StatsPills.tsx`、`TurnNavigator.tsx` | `components/chat/StatsPills.vue`、`TurnRail.vue` |
| `ui-tool`（presentation 六种 card） | `components/tools/ToolCard.vue` + 子卡片组件 |
| `ui-input-trigger`、`ui-model-selection` | `components/input/Composer.vue`、`ModelPicker.vue` |
| `ui-session-status` | `components/common/StatusBar.vue` |
| `ui-settings` | `views/SettingsView.vue` |
| `client/store`（Cordis 服务） | `stores/{session,settings,catalog}.ts`（Pinia） |
| `client/connection`（typert 客户端） | `api/connection.ts`（fetch + WebSocket） |

## 4. 架构差异（必须记录的「非 1:1」点）

| TS 机制 | Python/Vue 对应 | 影响 |
|---|---|---|
| Cordis 插件树 + `ctx.effect()` 可逆注册 | 显式装配根 `dsh/server/state.py` + 返回注销函数的 register API | 失去运行时 HMR/热插拔；能力仍是可替换的 |
| typert 类型图 RPC | 手写 Pydantic REST + WS 帧 | 失去自动生成的类型化 wire；用 TS 类型 + Pydantic 双侧手维护 |
| React 渲染器注册表（ConversationNodeDefinition） | `nodeRegistry.ts` 映射表 + `defineAsyncComponent` | 语义等价，扩展点是静态表 |
| JSONL **zstd 压缩 + v0→v4 迁移链** | 纯 JSONL，仅读 v4 | 老会话需要外部工具转档 |
| SQLite 持久化 provider | 仅 JSONL | 可用 `sqlite3` 增补，接口已留 |
| 沙箱（`sandbox`/ACL）、审批流 | pipeline 里留 `guard` 钩子 | 未实现 OS 级隔离 |
| compaction / token 计费 / 标题生成 | **已实现**；标题 LLM 路径默认关闭 | 见 docs/05 与 docs/04 §1 |
| subagent / Agent Teams / 插件市场 | 未移植 | 属于第二期 |
| Electron 桌面壳 | 无（浏览器直连 FastAPI） | 桌面安装包不在本工程范围 |

## 5. 分期计划

| 期 | 内容 | 状态 |
|---|---|---|
| P0 | 契约（事件/消息/工具）+ 目录骨架 | ✅ 本次 |
| P1 | Session 日志、surface 投影、AgentLoop、DeepSeek 适配器、6 个工具、FastAPI + WS、Vue3 全 UI | ✅ 本次 |
| P2 | compaction、token 计费、会话标题 | **已完成**（SQLite provider 与 v0→v4 迁移移至 P3） |
| P3 | 沙箱与审批、权限预设、文件预览/终端侧栏 | 待做 |
| P4 | subagent / Agent Teams / 工作计划(workflow) / 插件市场 | 待做 |

## 6. 验收标准（本项目自己跑的）

```powershell
# 契约
cd D:\notebook\AIGC\dsh-fastapi-vue3\backend
& $py -m pytest tests -q

# 起后端（无密钥自动用 mock 适配器）
& $py -m uvicorn dsh.server.app:app --port 8770

# 前端构建
cd ..\frontend; npm install; npm run build
```
