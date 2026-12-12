# DeepSeek Harness → FastAPI + Vue3 复刻工程

把 `D:\notebook\AIGC\deepseek-harness`（TypeScript / Cordis 插件树 / React 19 客户端）
按**前后端分离**的方式复刻为：

- **后端**：Python 3.11 + FastAPI + asyncio（`backend/`）
- **前端**：Vue 3 + Vite + TypeScript + Pinia（`frontend/`）

复刻的判据是**协议与语义 1:1**：会话事件日志、事件类型、`surfaceOp`/`sourceEventSeqs`、
消息词汇、工具 schema 与 TS 版一致；状态机（turn/step）与 TS 源逐条对齐；
UI 组件树按 TSX 一一对应。差异与未覆盖范围见 [docs/01-MAPPING.md](docs/01-MAPPING.md)。

## 目录

```
dsh-fastapi-vue3/
├─ docs/
│   ├─ 01-MAPPING.md            # 可行性评估 + 模块映射表 + 架构差异 + 分期
│   ├─ 02-BACKEND-INTERFACES.md # Python 内部接口契约（core/llm/tools/server）
│   └─ 03-WIRE-API.md           # 前后端 REST/WS 协议 + React→Vue 映射
├─ backend/
│   ├─ pyproject.toml
│   ├─ dsh/
│   │   ├─ contracts/           # 事件 / 消息 / LLM / 工具 词汇（1:1 移植）
│   │   ├─ core/                # Session 日志、surface 投影、AgentLoop
│   │   ├─ llm/                 # LlmRuntime、DeepSeek 适配器、Mock 适配器、流压缩
│   │   ├─ tools/               # 注册表、执行流水线、bash/read/write/edit/glob/grep/todo/web
│   │   ├─ session/             # JSONL 持久化（session.v4.jsonl）
│   │   └─ server/              # FastAPI app、REST 路由、WebSocket
│   └─ tests/                   # pytest（契约 / 会话 / 循环 / 适配器 / 服务端）
└─ frontend/
    ├─ vite.config.ts
    └─ src/{api,stores,views,components,styles}
```

## 运行

### 一键脚本

```powershell
$env:DEEPSEEK_API_KEY='sk-...'   # 不设则自动用 mock 适配器（离线可跑通全链路）
.\scripts\run-backend.ps1        # http://127.0.0.1:8770
.\scripts\run-frontend.ps1       # http://127.0.0.1:5273 （/api 代理到 8770）
```

打开 `http://127.0.0.1:8770/` 即是完整 GUI（Vue3 构建产物由后端托管）。

## 界面

| 浅色 | 暗色 |
|---|---|
| ![浅色聊天](frontend/shots/02-chat.png) | ![暗色聊天](frontend/shots-dark/02-chat-dark.png) |

截图由 `frontend/scripts/shot.mjs` / `shot-dark.mjs`（Playwright）抓取，用于视觉回归。

### 后端

```powershell
cd D:\notebook\AIGC\dsh-fastapi-vue3\backend
C:\Users\Mr.luo\AppData\Local\Programs\Python\Python311\python.exe -m uvicorn dsh.server.app:app --port 8770
```

- 有 `DEEPSEEK_API_KEY` 时用真实 DeepSeek 接口；没有时自动切到 **mock 适配器**（离线可跑通整条链路）。
- 会话落盘在 `~/.dsh-py/sessions/<id>/session.v4.jsonl`。

### Windows Standard 工具装配

FastAPI 启动时由 `build_state()` 读取 `backend/dsh/preset/windows-standard.toml`，并通过已有加载器装配宿主插件。创建会话时指定 `agentPreset: "standard"`，该会话的工具视图按 DSH 0.2.2-rc.5 的名称顺序组装。Windows Standard 暴露 `pwsh`，屏蔽 `bash` 和 `apply_patch`。工作区及审批策略继续用于该会话的工具执行。后续装卸宿主工具插件会反映到下一次请求。

`pwsh` 的每次调用使用独立 PowerShell 进程，接受 `timeoutMs`。当前的超时执行器不提供 DSH 的 PowerShell 后台任务提升行为。

Standard 的请求上下文按用户正文、工作目录与权限快照、可用技能目录、采样时间排列。已提交的上下文随历史回放，工作目录和技能变化时才追加新快照，采样时间沿用原版十分钟刷新窗口。技能从项目 `.dsh/skills` 和 `.agents/skills`、`DSH_FASTAPI_STANDARD_SKILL_DIRS` 配置的插件根、服务 home 和共享 Agents home 扫描，Windows 使用分号分隔多个插件根。时间优先采用本轮的唯一浏览器时区，缺省时用宿主时区或 `DSH_FASTAPI_STANDARD_TIME_ZONE`。

运行快照还会读取会话的实际审批策略、代理身份及当前后端的代码位置。同源托管 Vue 时，Web 地址取 ASGI 监听地址。反向代理和前后端独立部署可用 `DSH_FASTAPI_PUBLIC_URL` 声明用户访问的 Web 地址。该地址不含凭据、查询参数或片段。

Windows Standard 的系统提示词按原版段落顺序组装。模型名取当前路由，工具指南依据本次可见目录，计划与团队规则依据会话状态，Web 说明依据实际 GUI。工作目录、权限、技能和采样时间继续由运行上下文记录。

### 前端

```powershell
cd D:\notebook\AIGC\dsh-fastapi-vue3\frontend
npm install
npm run dev      # http://127.0.0.1:5273 ，/api 代理到 8770
npm run build    # 产物 dist/ 由后端 StaticFiles 托管
```

### 测试

```powershell
cd D:\notebook\AIGC\dsh-fastapi-vue3\backend
C:\Users\Mr.luo\AppData\Local\Programs\Python\Python311\python.exe -m pytest tests -q
```

## 已实现的主链路

```
POST /api/sessions            → 建会话（写 header.json）
POST /api/sessions/{id}/messages
        └─ AgentLoop
             turn/start → user/message → step/start
               → [压力压缩检查] → request/header → request/context
               → DeepSeek SSE 流（WS 实时帧：start/chunk/end）
               → assistant/message（含压缩 stream + usage）
               → tool/call → 工具执行 → tool/result
             → step/end → (多步) → turn/end
GET  /api/sessions/{id}       → snapshot（events + 服务端投影 messages）
WS   /api/sessions/{id}/stream → snapshot / event / stream / status 帧
GET  /api/sessions/{id}/export → JSONL（可直接喂给 TS 版做互读验证）

GET  /api/sessions/{id}/context → 上下文压力（pressureTokens / contextWindow / 节点价 / 分项）
GET  /api/sessions/{id}/usage   → 按 turn 的 token 归集、美元成本、压缩节省
POST /api/sessions/{id}/compact → 压缩事务（compaction/start → summary → replace → end）
```

## 压缩与计费（P2）

移植了 TS 的 `packages/compaction/*` 与 `packages/llm/token-meter/*`：

- **计量**：固定密度启发式（4 字符/token、块开销 4、角色开销 4），逐字对齐 `estimate.ts`，
  连 JS 的 UTF-16 码元计数与 `trim()` 空白集都对齐了（emoji 记 2，`\uFEFF` 算空白）。
  `measure()` 走 baseline 三态：路由匹配时复用 provider 报的 usage，否则退回估计值。
- **压缩**：`select_compactable_range` 保留最近尾部预算、不切断 tool-call/result 配对、
  永不包含 `system/message` 头；事务序列 `compaction/start → compaction/summary →
  user/message(replace) → compaction/end`，任何一步失败恰好写一次 `compaction/end(error)`
  且 surface 不动。摘要必须真的比分片小才提交。
- **计费**：`deepseek-flash` / `deepseek-v4-pro` 按官方峰谷价（peak 为 01:00-04:00 与
  06:00-10:00 UTC 工作日，其余时间半价）；未知路由返回 `null`，前端显示 `—`，不编数字。
- **触发**：`step/start` 前的压力检查（阈值 = 窗口 80%）、真实撞 `CONTEXT_WINDOW_EXCEEDED`
  后的压缩重试（必须 `replace_generation` 增长才重试）、手动 `POST /compact`。
- **预算窗口**：模型声明 1M，但引擎按 `contextLimitTokens`（默认 `524288`，即 512K）预算，
  阈值因此是 419,430 而不是 838,860 —— 按 1M 跑等于每次请求都为几十万 token 的历史付钱。
  该值在设置页可改，`PUT /api/settings` 后下一个 step 生效，不需要重启。


## 与 TS 版互读

在侧栏底部的「更多」中选择「导入会话 JSONL」。导入会在选定工作区创建一个新会话，保留会话事件和模型上下文，源日志中的队列、权限和模型路由只用于查阅。

支持完整的 V0–V4 JSONL 和 Zstandard 压缩日志。V0–V3 使用固定到 DSH 0.2.3-alpha.3 的官方迁移器，需在服务端安装 Node.js，并在 `frontend` 执行 `npm ci`。V4 可直接读取。日志支持到 32 MiB，跨实例时请同时选择原始附件文件。日志只记录引用，系统校验附件的摘要和大小，在找到完整字节后才发布会话。依赖其他会话文件或本版本无法回放的必需事件会提示导入失败。

`session.v4.jsonl` 每行是一个 `SessionEvent`：`{type, seq, time, data, surfaceOp?, sourceEventSeqs?, ignorable?}`，
字段名保持 camelCase。Python 侧写入的日志字段集合与 `packages/core/session/src/types.ts`
的 `SessionEventMap` 一致，`/export` 的产物可用 TS 版 `Session` 直接重放（v4 且不压缩）。

## 验证状态（实测，非推测）

| 检查 | 命令 | 结果 |
|---|---|---|
| 后端测试 | `pytest tests -q` | **190 passed** |
| 真实 DeepSeek 多步调用 | 真实 key + `POST /messages` | **跑通**：4 step / 3 工具调用 / 中文总结；并修掉工具 schema 方言导致的 HTTP 400 |
| 真实压缩事务 | `python scripts\verify_compaction.py` | **15/15**：33 节点 → 3 节点，7,609 → 2,276 tokens，压缩后仍能答出压缩前的文件路径 |
| token 归集一致性 | `python scripts\check_usage.py` | **7 sessions consistent** |
| 端到端（建会话→WS→发消息→工具执行→导出） | `python scripts\e2e_smoke.py` | **12/12 checks passed** |
| 工具卡判别（9 个工具的 `meta.card`） | `python scripts\check_tool_cards.py` | **9/9 passed** |
| 前端类型 + 构建 | `npm run build` | **通过** |
| 前端无头渲染 + 真实帧回放 | `npm run smoke` | **SMOKE OK**（182 条断言） |
| 界面实拍（真实数据，无路由拦截） | `node scripts/shot.mjs` / `shot-dark.mjs` | 浅色 4 张 + 暗色 4 张，无 console 错误 |
| SPA 托管 / dev 代理 | `GET /`、`GET /assets/*`、`GET :5273/api/health` | 200 / 200 / 200 |

前端夹具（`frontend/scripts/fixtures/`，均从真实后端抓取）：`mock-bash-turn.events.json`、
`deepseek-missing-credential.events.json`（3 × `assistant/attempt` + `turn/end{error}`）、`tool-meta-samples.json`。

细节与已知边界见 [docs/04-VERIFICATION.md](docs/04-VERIFICATION.md)。

## 规模

| 部分 | 文件 | 行数 |
|---|---:|---:|
| 后端源码（`backend/dsh`） | 63 | 18,147 |
| 后端测试（`backend/tests`） | 11 | 5,308 |
| 前端源码（`frontend/src`） | 40 | 9,717 |
| 前端脚本/夹具 | 11 | 3,103 |
| 脚本（`scripts/`） | 10 | 999 |
| 文档（`docs/`） | 5 | 1,347 |
| **合计** | **140** | **38,621** |

随时可用 `python scripts\scale.py` 复算。

## 下一步（P3~P4）

沙箱与审批（`ToolPipeline(guard=...)` 已留钩子）→ subagent、Agent Teams、workflow、
插件市场 → SQLite provider 与 v0→v4 迁移链。分期与判据见 [docs/01-MAPPING.md](docs/01-MAPPING.md) §5。

两处**已实现但未在真实会话触发**的路径见 [docs/04-VERIFICATION.md](docs/04-VERIFICATION.md) §8：
自动压力压缩（阈值 838,860 tokens，需要真的跑满 80 万才触发）与上下文溢出恢复。
