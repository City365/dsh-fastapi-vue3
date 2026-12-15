# Browser Use 验收与使用范围

基线为本机 dsh-v0.2.3-alpha.3 的 docs/subsystems/browser-use.zh.md 和 packages/experimental/browser-use-playwright-mcp。当前移植覆盖 Playwright MCP 0.0.80 启动独立 Chromium 的路径。

## 开启

1. 在 frontend 目录安装锁文件依赖，保留 optionalDependencies。后端运行环境需要 Node 及 frontend/scripts/browser-use.cjs 和对应依赖。指定 DSH_BROWSER_EXECUTABLE 指向专用 Chromium 的绝对路径，或预先准备该 MCP 所用 Playwright 版本的默认浏览器。
2. 在启动服务的环境中设置 DSH_BROWSER_ORIGINS，例如 `http://127.0.0.1:18893;https://example.org`。只填可信站点的协议、主机名和端口。不接受通配符、路径、账号密码。未设置时不探测 Node，也不注册工具。加载失败写入启动警告，常规聊天可以继续。
3. 在允许 MCP 的普通用户会话内请求打开目标页面。首次操作时检查审批卡上的全部站点。批准会允许模型在本次连接中访问这些站点、读取页面和截图、填表并提交。后续操作不会逐项询问。可从「子智能体与团队」关闭隔离浏览器。
4. 使用 `mcp__playwright-mcp__browser_navigate` 导航后，显式调用 `browser_snapshot` 读取可访问性树。点击和输入使用最新的 target 编号。导航后可能出现 f1e2 这类带帧前缀的编号。截图复用 MCP 附件处理，PTC 程序值只拿引用。

## 权限和中断

- 每个运行中的会话独占一条串行连接。前端刷新可以继续使用服务端的活跃连接。分支和服务重启不继承浏览器状态。计划模式、子智能体、员工目录和非用户来源不能使用。旧会话对象不能使用同 ID 的新会话连接。
- 停止、主动关闭、删除会话和服务关闭会释放连接。未执行的排队操作随连接取消。超时和断连不自动重放。已送达的点击、输入或提交无法撤销，恢复前请先查实际回执。
- 只暴露 16 个工具，涵盖前进到指定地址、后退、标签页、页面结构、截图、输入、点击、悬停、拖放、选择、表单、按键、对话框、调整尺寸、等待与关闭。排除任意脚本、文件上传及模型指定输出路径。禁止下载保存、Service Worker、页面 WebSocket 和 HTTP 跳转。跨站资源需分别列入许可范围。依赖单点登录跳转、长连接或未授权 CDN 的站点可能无法正常使用。
- 站点过滤只覆盖本适配器的浏览器请求，不提供操作系统级网络隔离。网页内容按不可信输入处理。请勿将后台管理接口或带真实登录态的敏感服务加入测试范围。其他 MCP、终端和网络工具各自遵循原有权限策略。

## 与原版的差异和复验

当前使用宿主环境配置和首次调用审批，启动时只读取工具目录。原版按 profile/preset 激活并在创建 Agent 时初始化客户端。尚未接入外部浏览器附加模式、Chrome DevTools MCP、Stagehand、浏览器 MCP 资源和服务端指令。

回归命令为在 backend 目录设置 DSH_BROWSER_EXECUTABLE 后运行 `python -m pytest -q tests/test_browser_use.py`。未设置浏览器路径时跳过真实 Chromium 用例。真实用例自行启动环回测试站点，验证页面存储隔离、表单提交次数、截图引用、直接越界与重定向拦截、取消等待和排队、撤销与删除。

内置 Preview 验收使用复刻版 PTC 会话与真实 DeepSeek。由模型导航、读取控件、跨轮填写测试码并点击一次，独立服务核对提交计数。等待中点停止后重新请求并拒绝，刷新检查历史，再重启服务并手动关闭新批准的连接，确认下一次请求重新审批。
