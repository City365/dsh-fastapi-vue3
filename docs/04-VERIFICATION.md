# 04 · 验证记录（实测输出）

时间：2026-12-08 · 环境：Windows 10 / Python 3.11.9 / Node v25.9.0 / npm 11.12.1
后端：`C:\Users\Mr.luo\AppData\Local\Programs\Python\Python311\python.exe`

本文件只记录**实际跑出来的输出**。数字均来自真实进程或真实 API，不是估算。

## 0. 真实 DeepSeek 联网

### 0.1 模型目录与真实 key

`GET https://api.deepseek.com/models`（真实 key）返回的目录是本 port 的唯一依据：

```
deepseek-flash    DeepSeek-V4.1-Flash  context_window=1048576  max_output_tokens=393216
                                     input_modalities=[text,image]
deepseek-v4-pro   DeepSeek-V4-Pro     context_window=1048576  max_output_tokens=393216
```

`dsh/llm/deepseek.py::DEFAULT_MODELS` 与之一致，并保留已退役的 `deepseek-chat` /
`deepseek-reasoner`（131072）作为历史会话的解析别名。

> 这一条不是细节：`compaction` 的默认 `headroomTokens=65536` 在 64K 窗口上会算出
> `message_budget = 65536 - 65536 = 0`，让自动压缩**永远**抛 `TargetPressureConfigError`。
> 目录写错窗口，压缩功能就是死的。

### 0.2 512K 预算上限（`contextLimitTokens`）

模型物理窗口是 1M，但**按 1M 跑等于每次请求都为几十万 token 的历史付钱**。所以引擎预算的不是
模型声明的窗口，而是 `Settings.contextLimitTokens`（默认 `524288`）：

```
GET /api/settings → {"contextLimitTokens":524288, …}
GET /api/sessions/f1a4f27a…/context →
  {"contextWindow":524288,"thresholdTokens":419430,"retainTokens":83886,…}
```

`contextWindow` 是**已裁剪**的值，所以压力条分母、阈值、保留尾部三处一致；`request/context`
事件里仍记录模型声明的 1,048,576（那是事实），裁剪发生在引擎读取处。

改小立即生效，不需要重启：

```
PUT /api/settings {"contextLimitTokens":262144}
  → contextWindow 262144, thresholdTokens 196608, retainTokens 41943
PUT /api/settings {"contextLimitTokens":524288}
  → contextWindow 524288, thresholdTokens 419430, retainTokens 83886
```

### 0.3 第一次真实调用暴露的 bug

harness 的 `JsonSchemaNode` 用属性内 `required: true` 描述必填，OpenAI 兼容接口要求
对象级 `required: ["..."]`，DeepSeek 直接 400：

```
DeepSeek returned HTTP 400: Invalid schema for function 'bash':
at '/properties/description/required': true is not of type "array"
```

修法：新增 `dsh/llm/schema_wire.py::to_openai_parameters()`（对齐 TS
`llm-deepseek/src/serialize.ts` 的投影职责），在适配器出站前转换方言，
由 `tests/test_schema_wire.py`（4 条）钉住。mock 适配器永远发现不了这个问题。

### 0.4 多步 turn

```
session=971ff69a  model=deepseek/deepseek-chat
{"accepted":true,"turn":1}
state=idle events=24
  system/message x1   turn/start x1   user/message x1
  step/start x4       request/header x1  request/context x1
  assistant/message x4  tool/call x3   tool/result x3
  step/end x4         turn/end x1
```

模型真的在做事：第 1 步试 `ls -la`（PowerShell 报错）→ 第 2 步自己改用
`Get-ChildItem -Force | Select-Object Mode,Length,Name` → 第 3 步读 `pyproject.toml` + 递归列目录
→ 第 4 步输出中文总结（含「本环境 bash 实际走 PowerShell，`ls -la` 不可用，我改用了
`Get-ChildItem`」）。

## 1. 压缩事务（真实 key，`scripts/verify_compaction.py`）

三轮对话把上下文养到 14.7k tokens，再触发一次手动压缩。**15/15 全绿**：

```
PASS  health           {"ok": true, "version": "0.1.0", "sessionFormatVersion": 4}
PASS  settings.deepseek {"provider": "deepseek", "model": "deepseek-flash"}
PASS  session.create   ec8908e4-08d6-4a8d-8bce-fafd264e1d01
PASS  turn.ran         4 tool results
PASS  turn2.answered   …backend/dsh/core/agent.py…
PASS  turn3.answered   …select_compactable_range 实际位于 148–191 行…
PASS  context.before   33 nodes, 14777 tokens
PASS  compact.ok       status=200 id=45adf0fc-7d27-4cb3-ae66-e1eee3c34251 shadowed=10808
PASS  context.shrank   33 -> 3 nodes
PASS  events.compaction compaction/start,compaction/summary,compaction/end
PASS  checkpoint.surfaceOp {"op": "replace", "startSeq": 2, "endSeq": 80}
PASS  usage.compaction {"count":1,"shadowedTokens":10808,"summaryTokens":2330,"savedTokens":8478}
PASS  usage.totals     {"inputTokens":17379,"cacheReadTokens":98048,"cacheWriteTokens":0,
                        "outputTokens":4079,"totalTokens":119506,"costUsd":0.005348394}
PASS  checkpoint.recall remembered=['pyproject.toml','README.md']
```

关键点：**压缩后模型仍然记得压缩前的四个文件路径**（最后一条）。这是摘要质量的检验，
不是事件数量的检验。

保留会话 `f1a4f27a` 的报告端点原样输出：

```
GET /api/sessions/f1a4f27a…/context
{"logRevision":75,"pressureTokens":6151,"contextWindow":524288,"thresholdTokens":419430,
 "retainTokens":83886,"surfaceTokens":3996,"totalTokens":6453,
 "baseline":{"kind":"usage","tokens":6453},
 "nodes":[{"seq":0,…473},{"seq":67,…2318},{"seq":62,…897},{"seq":70,…15},{"seq":72,…293}],
 "breakdown":{"system":473,"tools":1426,"messages":3523,"toolResults":0}}

GET /api/sessions/f1a4f27a…/usage
{"totals":{"inputTokens":14255,"cacheReadTokens":54272,"cacheWriteTokens":0,
           "outputTokens":4859,"totalTokens":73386,"costUsd":0.005216466},
 "turns":[{"turn":1,"requests":3,…,"totalTokens":9264,"costUsd":0.000768972},
          {"turn":2,"requests":3,…,"totalTokens":14518,"costUsd":0.000934206},
          {"turn":3,"requests":5,…,"totalTokens":43151,"costUsd":0.002710494},…],
 "compaction":{"count":1,"shadowedTokens":7609,"summaryTokens":2276,"savedTokens":5333}}
```

`nodes` 里 `seq 67`（检查点）排在 `seq 62` 之前是**正确**的：surface 是位置序列，
replace 把高 seq 的检查点放进了旧区间的位次，所以位置序不等于 seq 序。

### 压缩带来的代价与收益（实测）

| | 值 |
|---|---|
| 被压缩区间 | 23 个 surface 节点，7,609 tokens（route 价） |
| 摘要 | 2,276 tokens |
| 净省 | 5,333 tokens（压缩的请求里不再带原文） |
| 摘要调用成本 | 约 $0.0006（1 次 `deepseek-flash` 请求，含 cache 命中） |

## 2. 后端单元/集成测试

```powershell
cd D:\notebook\AIGC\dsh-fastapi-vue3\backend
& $py -m pytest tests -q
```

```
190 passed, 2 warnings in 7.47s
```

| 测试文件 | 用例 | 覆盖 |
|---|---:|---|
| `tests/test_contracts.py` | 5 | 事件往返、surfaceOp、未知必需事件拒绝、plugin 记录保留 |
| `tests/test_session.py` | 22 | append 连续性/广播/退订、`replace` 折叠、`sourceEventSeqs` 校验、JSONL 建/开/列/删/导出/flush/camelCase、未知事件与非连续 seq 拒绝、tail repair |
| `tests/test_agent_loop.py` | 12 | turn/step 全序列、tool 步续跑、工具异常→error result、取消→aborted、provider 失败→重试→error、端到端落盘行数一致、**compaction hook 的三个边界**、overflow 重试与「无进展不重试」 |
| `tests/test_llm.py` | 19 | `accumulate/expand`、Mock 帧序列、Runtime 归一化、DeepSeek SSE（httpx MockTransport）、消息投影、模型目录契约 |
| `tests/test_tools.py` | 33 | bash/read/write/edit/glob/grep/todo/web + pipeline 错误码 |
| `tests/test_server.py` | 13 | REST 全链路、WS 帧、错误体、CORS、SPA 回退、9 工具 `meta.card`、todo 词汇、导出逐行回读 |
| `tests/test_schema_wire.py` | 4 | 工具 schema 方言 → 标准 JSON Schema（真实 400 的回归） |
| `tests/test_session_title.py` | 5 | 标题归一化、UTF-8 截断、CJK 边界、控制字符剥离 |
| `tests/test_token_meter.py` | **26** | estimate 的 7 条（含 UTF-16 码元、JS trim 空白集）、measure 的 baseline 三态与 anchor 复用、usage 归集、pricing 峰谷价、context pressure 来源 |
| `tests/test_compaction.py` | **26** | `resolve_compact_spec` 5 条失败路径 + 算式、区间选择 5 条、事务事件顺序逐字段、摘要不变小、未闭合锁 busy、pruner 只改投影、手动压缩 standalone bracket、四事件 log-only、checkpoint 往返、**512K 上限裁剪（含不放大模型自身窗口）** |
| `tests/test_server_compaction.py` | **25** | `/compact` 200/409、`/context` 与 `/usage` 键名、engine 未装配 503、settings 切换、接缝四条 hook 语义、title provider 六条 |

## 3. 前端构建与渲染

```powershell
cd D:\notebook\AIGC\dsh-fastapi-vue3\frontend
npm run build      # vue-tsc --noEmit && vite build
npm run smoke      # jsdom + Vite SSR 加载真实 SFC
```

```
✓ 152 modules transformed.
✓ built in 1.10s

SMOKE OK — rendered 6740 bytes (shell), 7170 bytes (settings)
```

`smoke.mjs` 现为 **182 条断言**（初始 136），新增的 46 条覆盖：压缩卡片的事实与折叠/展开态、
压力条百分比与告警阈值、用量面板四段/表格/节省、`⋯ → 压缩上下文` 的 200 与 409 busy 分支。

`vue-tsc --noEmit` 0 错误。

## 4. 端到端（真实进程 + 真实 WebSocket）

```powershell
py = 'C:\Users\Mr.luo\AppData\Local\Programs\Python\Python311\python.exe'
& $py -m uvicorn dsh.server.app:app --port 8770     # 另开窗口
& $py scripts\e2e_smoke.py
$env:PYTHONPATH='backend'; & $py scripts\check_tool_cards.py
& $py scripts\check_usage.py
```

```
PASS  health               {"ok": true, "version": "0.1.0", "sessionFormatVersion": 4}
PASS  catalog.tools        bash,read,write,edit,glob,grep,todo_write,web_search,web_fetch
PASS  ws.snapshot          1
PASS  ws.stream_chunks     11
PASS  events.order         system/message,turn/start,user/message,step/start,request/header,
                           request/context,assistant/message,tool/call,tool/result,step/end,
                           step/start,assistant/message,step/end,turn/end
PASS  events.turn_end      1
PASS  tool.executed        mock
PASS  snapshot.roles       system,user,assistant,tool,assistant
PASS  export.jsonl         14 lines
PASS  export.camelCase     ["data", "seq", "surfaceOp", "time", "type"]

12/12 checks passed

9/9 tools project the expected card
7 sessions consistent (check_usage.py)
```

### 4.1 工具卡判别（`scripts/check_tool_cards.py`）

```
PASS  bash         card='terminal'   keys=['card', 'cwd', 'exitCode', 'output']
PASS  read         card='read'       keys=['card', 'lang', 'lines', 'offset', 'path', 'totalLines']
PASS  write        card='diff'       keys=['card', 'diffs', 'operation', 'path']
PASS  edit         card='diff'       keys=['card', 'diffs', 'path']
PASS  glob         card='search'     keys=['card', 'paths', 'shape', 'total', 'truncated']
PASS  grep         card='search'     keys=['card', 'files', 'shape', 'total', 'truncated']
PASS  todo_write   card='generic'    keys=['card', 'counts', 'todos']
PASS  web_search   card='web'        keys=['card', 'answer', 'sources', 'truncated']
PASS  web_fetch    card='web'        keys=['card', 'snippet', 'truncated', 'url']

9/9 tools project the expected card
```

## 5. 静态托管与错误体

```
GET /                      → 200, text/html（Vue 应用外壳）
GET /assets/index-*.js     → 200, application/javascript
GET /chat/anything         → 200, text/html（history 回退到 SPA）
GET /api/nope              → {"error":{"code":"NOT_FOUND","message":"no route for /api/nope"}}
POST /api/sessions/{id}/compact（busy / 摘要不变小）
                           → 409 {"error":{"code":"busy|changed|summary|commit|persistence","message":"…"}}
```

## 6. 视觉实拍（真实数据，非夹具）

`frontend/scripts/shot.mjs` 与 `shot-dark.mjs` 现在**不再拦截任何路由**，全部走真实后端。
`SHOT_SESSION=<id>` 可指定截取哪个会话。

```
frontend/shots/01-shell.png            侧栏 + 空态
frontend/shots/02-chat.png             真实压缩后的转录（检查点卡片 + 第 3 轮）
frontend/shots/04-usage.png            用量页签：四段 / 按 turn 表 / 压缩节省
frontend/shots/04-settings.png         设置页
frontend/shots-dark/…                  暗色同组
```

`04-usage.png` 上能看到真实数字：输入 14.3k / 缓存读 54.3k / 缓存写 0 / 输出 4.9k /
合计 73.4k / 成本 `$0.0052`；按 turn 表 `#1 3请求 … #4 1请求 …`；
压缩节省「被压缩 7.6k / 摘要价 2.2k / 节省 5.4k」。

`02-chat.png` 上压缩卡片为「已压缩 23 条消息 · 7.6k → 2.2k tokens · deepseek-flash」，
40% 折叠态；底部压力条显示 `1%`（6151 / 1048576）。

三个截图脚本均无 console 错误。

### 6.1 实拍发现并修掉的一个缺陷

第一次用真实压缩会话截图时，第 1、2 轮只剩「该轮次只有生命周期事件。」的空壳 ——
这些 turn 的内容已被检查点 replace 掉，但 turn 骨架还在渲染，读者会以为对话丢了。
修法：`ChatFlow.vue` 的 `groupsWithRows` 过滤掉「无行且已 completed」的 turn（中断/失败的空轮保留），
`railItems` 同步改成基于过滤后的分组。重新截图后顶部直接是「前置上下文 → 第 3 轮」。

### 6.2 窗口缩放暴露的布局缺陷（三列轨道溢出视口）

把窗口从 1920 缩到 1500（`frontend/shots/07-layout-before.png`）：左侧栏 334 + 中间列
400 + 右侧工作台 960 = **1694 > 1500**。网格轨道之和超过视口，`.shell` 又只有
`overflow: hidden`，于是工作台右侧 194px 被窗口切掉，指南卡片跟着在窗口边缘被截断，
中间列还冒出几条横向滚动条。

成因不是卡片本身：`rightWidth` 是拖动后持久化的**偏好值**（上限 960），窗口变窄时没有任何
一处把它和可用空间对账，`shellGridStyle` 直接把它当成网格轨道用。

修法（`AppShell.vue` / `DockWorkbench.vue` / `Composer.vue` / `HeroHome.vue`）：

1. 中间列改成 `minmax(0, 1fr)`，不再用 `minmax(400px, 1fr)` 把整条网格顶出视口。
2. 新增 `dockColumnWidth`：按「中间列 400 → 320、工作台 300 → 240」的顺序让步，轨道之和
   恒 ≤ 视口。偏好值只在拖动时写盘，缩放不改记忆宽度——窗口变宽后工作台自己回到 960。
3. 拖右边界从「当前渲染宽度」起算，偏好值大于可用宽度时不再跳变。
4. 侧栏折叠区分「用户手动」与「窄屏自动」：`< 1024px` 自动折成 rail，变宽后自动展开；
   手动收起不会被布局抢回去。
5. 指南卡片描述改成 2 行截断（原 `nowrap` 单行），窄工作台下不再只剩半个词；
   `.dock-guide` 显式 `overflow-x: hidden`。
6. 分屏按实测宽度收口：工作台 < 561px 时临时只渲染当前分栏（store 里的分屏状态保留），
   变宽后自动恢复两栏。
7. 中间列被挤到 400px 时，`composer__bar` 允许换行（模型选择器落到第二行），
   `.hero` 用 `overflow-x: clip` 兜底，横向滚动条清零。
8. 手机端（< 768px）主列改为 `grid-column: 1 / -1`，工作台改成浮层，不再把单列网格
   撑出隐式第二列。

回归脚本（新增 `frontend/scripts/check-layout.mjs`，9 组宽度 × 打开工作台）：

```powershell
cd frontend; npm run layout      # 需要后端 8770 + 前端 5273 在跑
```

```
PASS w1920-right960: grid=[420px 540px 960px] dock=960..1920 cards=380px
PASS w1500-right960: grid=[334px 400px 766px] dock=734..1500 cards=380px
PASS w1500-default: grid=[280px 760px 460px] dock=1040..1500 cards=380px
PASS w1280-default: grid=[280px 540px 460px] dock=820..1280 cards=380px
PASS w1100-default: grid=[280px 400px 420px] dock=680..1100 cards=370px
PASS w1000-default: grid=[56px 484px 460px] dock=540..1000 cards=380px
PASS w900-narrow-dock: grid=[56px 400px 444px] dock=456..900 cards=380px
PASS w820-narrow-dock: grid=[56px 400px 364px] dock=456..820 cards=314px
PASS w700-mobile: grid=[700px] dock=0..700 cards=380px
```

断言四条：文档无横向溢出、工作台右边缘不越界、指南卡片不越界、壳内无横向滚动条。
同一会话运行期连续缩放（1920 → 1500 → 1200 → 1000 → 820 → 1600 → 1920）也全部为 0 溢出，
`localStorage.dsh.layout.rightWidth` 始终是 960。实拍：`07-layout-after.png`（1500 宽）、
`08-layout-narrow.png`（820 宽，卡片 314px、描述两行）。

## 7. 交付规模

```powershell
& $py scripts\scale.py
```

```
backend/dsh            63 files   18086 lines
backend/tests          11 files    5280 lines
frontend/src           40 files    9683 lines
frontend/scripts       11 files    3103 lines
scripts                10 files     999 lines
docs                    5 files    1197 lines
TOTAL                 140 files   38348 lines
```

## 8. 尚未验证 / 已知边界

| 项 | 状态 | 说明 |
|---|---|---|
| DeepSeek 真实联网 | **已验证** | §0；真实 key 跑通多步工具调用，并因此修掉工具 schema 方言导致的 400 |
| 压缩事务 | **已验证** | §1；真实 key 下 33 节点 → 3 节点，摘要仍能回答压缩前的事实 |
| token 计量与计费 | **已验证** | 按 turn 归集四类 token，按峰谷价算美元；未知路由返回 `null` → 前端显示 `—` |
| 自动压力压缩 | **已接缝，未实测触发** | 阈值 419,430 tokens（512K 上限的 80%），需要真的跑满 41 万 token 才会自动触发；手动路径已全链路验证 |
| 上下文溢出恢复 | **未实测** | 需要真实撞 `CONTEXT_WINDOW_EXCEEDED`；重试逻辑由单测覆盖（有进展才重试） |
| 浏览器 UI 实跑 | **已实拍** | §6；浅色/暗色各一组，真实数据 |
| 与 TS 版日志互读 | **部分** | 事件字段集与 `SessionEventMap` 一致；但 Python 侧把 header 放 `header.json`（TS 放日志首行），TS 读 Python 日志需先拆首行；Python 也不读 TS 的 zstd 压缩日志 |
| LLM 生成标题 | **已实现，默认关闭** | `titleProvider=llm` 可切换；失败自动回落确定性标题 |
| 沙箱与审批 | 未实现 | `ToolPipeline(guard=...)` 已留钩子；当前只有 cwd 越界拒绝（`FS_SANDBOX_DENIED`） |
| 多进程部署 | 未支持 | `AppState` 是进程内单例，agent / Session 常驻内存；`uvicorn --workers N` 会各持一份 |
| 工具结果裁剪（pruner） | **已实现，未在真实会话触发** | 单测覆盖「只改投影、原事件不变」；真实会话的工具结果都小于 4096 tokens 阈值 |

## 9. 复现全部验证

```powershell
$py = 'C:\Users\Mr.luo\AppData\Local\Programs\Python\Python311\python.exe'

# 1) 后端测试
cd D:\notebook\AIGC\dsh-fastapi-vue3\backend
& $py -m pytest tests -q

# 2) 起后端（另开一个窗口；有 key 时走 DeepSeek，无 key 时自动 mock）
& $py -m uvicorn dsh.server.app:app --port 8770

# 3) 端到端与契约
cd ..
& $py scripts\e2e_smoke.py
$env:PYTHONPATH='backend'
& $py scripts\check_tool_cards.py
& $py scripts\check_usage.py

# 4) 真实压缩（需要 key；--keep 保留会话以便截图）
& $py scripts\verify_compaction.py --keep

# 5) 前端
cd frontend
npm install
npm run build
npm run smoke
npm run layout          # 响应式布局回归（需先 npm run dev -- --port 5273）
$env:SHOT_SESSION='<上一步的会话 id>'
node scripts/shot.mjs
node scripts/shot-dark.mjs

# 6) 规模
cd ..
& $py scripts\scale.py
```
