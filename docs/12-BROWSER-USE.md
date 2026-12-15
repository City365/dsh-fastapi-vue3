# Browser Use 使用范围与复验

基线为本机 dsh-v0.2.3-alpha.3 的 docs/subsystems/browser-use.zh.md 及 packages/experimental/browser-use-*。同一个服务实例只启用一个后端。没有配置站点时不探测 Node，不注册工具。依赖缺失或配置错误进入启动警告，常规会话可继续使用。

## 选择后端

在 frontend 安装锁文件依赖并保留 optionalDependencies。后端运行环境需要 Node、frontend/scripts/browser-*.cjs 和对应的 node_modules。宿主启动前设置以下环境变量。

| 配置 | 含义 |
|---|---|
| DSH_BROWSER_ORIGINS | 可信 HTTP(S) 站点，用分号分隔。例如 `http://127.0.0.1:18896;https://example.org`。不接收通配符、路径或账号密码。 |
| DSH_BROWSER_PROVIDER | 默认 playwright-mcp。可选 chrome-devtools-mcp、stagehand。 |
| DSH_BROWSER_DEBUG_TOOLS | 默认关闭。显式设为 1 时，启用下文限定的浏览器诊断工具。 |
| DSH_BROWSER_MODE | 默认 launch，独立启动临时无头 Chromium。attach 复用专用浏览器已有页面和登录态。 |
| DSH_BROWSER_EXECUTABLE | launch 模式下可指定专用 Chromium 的绝对路径，否则使用依赖所对应的 Playwright Chromium。 |
| DSH_BROWSER_ENDPOINT | 仅 attach 必填。只允许 127.0.0.1 或 localhost 的 HTTP 调试根地址或 WS 浏览器端点，须显式给出端口。禁止页面级端点、远程主机和 HTTP 发现跳转。 |
| DSH_STAGEHAND_MODEL | Stagehand 必填。可选 SDK 支持的原生模型名或本项目扩展的 `deepseek/deepseek-flash`。 |
| DSH_STAGEHAND_MODEL_API_KEY | Stagehand 必填。独立提供，不从主会话自动获取。不要写入版本库或消息。 |

- Playwright MCP 0.0.80 开放 16 个工具。导航后显式调用 browser_snapshot 读取最新控件编号，跨页后编号会变化。
- Chrome DevTools MCP 1.9.0 开放 17 个页面控制工具。用 list_pages 和 take_snapshot 检查当前页，使用快照中的 uid 操作。两个 MCP 工具前缀分别为 `mcp__playwright-mcp__` 与 `mcp__chrome-devtools-mcp__`。
- Stagehand 4.4.0 提供 stagehand_navigate、stagehand_tabs、stagehand_screenshot、stagehand_act、stagehand_observe 和 stagehand_extract。原生配置通过 SDK 扩展发送模型请求。DeepSeek 使用 SDK 的 ClientLLM 文本回调，固定访问官方接口，不支持自定义端点、图片输入或独立工具调用。推理产生额外费用，未计入主会话统计。截图由原有附件机制处理。
- Stagehand 需要支持 Extensions.getExtensions 和加载扩展的 Chromium。启动模式仅允许随包扩展的来源访问调试接口。附加时专用浏览器须已支持该扩展及其调试连接。扩展具有网页访问和调试权限，请勿使用日常浏览器。对扩展加载前已打开的页面，执行 act 前在获准标签页的扩展隔离环境补载随包定位脚本，不刷新原页面。断开不卸载外部浏览器的扩展。

## 权限与中断

1. 在允许 MCP 的普通用户会话里请求浏览器操作。审批卡列出后端、授权站点和登录复用说明。批准后，本次连接可以读取页面、截图、填写并提交表单，后续动作不再逐一询问。计划模式、子智能体、员工目录与非用户来源受限制。
2. launch 连接按会话隔离。attach 只允许单个活跃会话独占专用浏览器，要求仅有一个上下文，且所有标签页均为已许可站点或 about:blank。审批等待期间与断开清理期间也占用连接。其他会话收到 BROWSER_BUSY，不能替所有者断开。互斥仅覆盖当前宿主实例，无法限制其他程序。请勿同时手动操作。
3. 从「子智能体与团队」关闭或断开。点停止、删除会话、关闭服务也触发清理。外部浏览器继续运行，之前的登录、页面修改与已提交的操作保留。中断不保证撤销已送达的动作，已发出的模型请求可能继续计费。先检查页面或回执再决定下一步。超时、断连不自动重放，外部连接清理失败会阻止继续附加，需检查后重启服务。
4. 刷新前端可以继续使用活跃连接。分支和服务重启不从日志恢复授权。重新批准附加后仍能看到外部浏览器的实际状态。
5. 站点检查覆盖适配器的页面和可拦截的网络请求，阻止 HTTP 跳转、页面 WebSocket 和未授权地址。启动时禁用 Service Worker 和下载保存，外部已有扩展、Service Worker 及第三方客户端不在完整管控范围。没有操作系统级网络隔离。勿授权敏感后台或个人资料目录。浏览器接口不开放任意脚本、模型指定输出路径、文件上传或调试端点切换。

## 资源和指令

仅两个 MCP 后端注册三项共享工具。Stagehand 原生调用独立处理。每次资源调用必须提供 server，取值为当前启用的 playwright-mcp 或 chrome-devtools-mcp。资源调用与页面操作使用同一个连接、审批和队列。外部连接被占用时，其他会话看不到相应工具和提示，直接调用同样受阻。

| 工具 | 参数与行为 |
|---|---|
| list_mcp_resources | 可带 cursor，从上一页 nextCursor 原样取得。 |
| list_mcp_resource_templates | 可带 cursor，返回 resourceTemplates。 |
| read_mcp_resource | 传 uri，使用列出的 URI 或已展开模板。在本连接上请求 resources/read，不自行下载 URL。 |

两个固定版本在实测时均未声明 resources 能力，也没提供初始化指令。因此目录和模板返回空数组，对不存在的 URI 读取会报错。浏览器标签、Cookie、日志不会被包装成资源。非空资源及指令由测试协议夹具覆盖。

宿主只从正式连接的初始化结果接收指令，按服务器名标注，保留字面内容并限制在 32,768 UTF-8 字节内。连接释放后停止在新提示中提供该章节，已写入会话的历史不会被删除。资源的程序返回值保留原始 JSON。文本投影用长度说明替代 blob，单次投影最多 8,192 UTF-8 字节。PTC 程序显式输出原始数据时，仍可能把内容带入模型上下文。建议只 inspect 所需字段。

## 可选诊断

- Playwright MCP 可读取 browser_console_messages、browser_network_requests。
- DevTools MCP 可读取 list_console_messages、get_console_message、list_network_requests。列表默认每页 20 条，最多 50 条。仅 launch 可使用 emulate 的 CPU 降速、网络模拟和配色，以及 performance_start_trace、performance_stop_trace、performance_analyze_insight。启动跟踪不自动刷新页面，默认自动停止。若显式设置 autoStop=false，结束时调用停止工具。
- 诊断输出在跨进程前去除 HTTP(S) URL 查询及片段，屏蔽常见凭据标记和长编码串，单次摘要限制为 8,192 字节。日志可能包含未经标记的私密数据，建议仅在受控站点启用。没有开放原始请求头、请求体、脚本执行或本地文件路径。
- PTC 中的 MCP 工具名含连字符，使用方括号语法，例如 `await tools["mcp__chrome-devtools-mcp__list_pages"]({})`。程序调用记录和实际提交给模型的工具消息是两份不同的数据。只输出所需的诊断结论可减少模型上下文开销。

## 与原版的差异

原版按 profile 或 preset 激活并在创建 Agent 时初始化 MCP。此处使用宿主环境配置，启动时只发现工具，首个请求审批通过后才连接。占用释放后，等待方可以主动发起新的审批。未开放远程附加、全部上游调试工具、Stagehand 自定义请求头。专用浏览器验证范围不包括真实第三方账号、多因素认证或跨域单点登录。

## 复验

在 backend 设置 DSH_BROWSER_EXECUTABLE 为支持 Stagehand 扩展的 Chromium 后运行 `python -m pytest -q tests/test_browser_use.py tests/test_browser_mcp.py`。未设置时跳过真实浏览器测试。browser_fixture.cjs 用独立临时资料目录建立测试登录。stagehand_action.cjs 只替换测试中的模型 HTTP 响应，真实扩展在已有页面寻找并点击按钮，断言没有二次加载或重复提交。

另用内置 Preview 通过真实 DeepSeek 依次驱动三个后端。DevTools 读取原会员页并在等待中断开，Stagehand 提取积分、观察控件并完成单次点击，再由 Playwright 在新会话直接读取原页回执。核对独立服务计数、浏览器存活、标签页数和测试登录状态。
