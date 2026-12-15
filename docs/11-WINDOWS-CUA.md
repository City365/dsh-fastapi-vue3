# Windows 窗口观察、授权和受限控制

本次对照本机 DSH 0.2.3-alpha.3 的 `packages/experimental/cua/src/protocol.ts`、
`cua-windows/README.zh.md` 和 `native/entry/WindowCapture.cs`。另对照 Windows 的 AccessibilityActions、Input、ApplicationAuthorization 和 DesktopSession。
复刻版用独立的 Python 进程调用 Win32 和 Windows Graphics Capture，未打包原版 .NET helper。

## 启用

在 Windows 后端环境安装可选依赖 `pip install -e '.[desktop]'`。启动前将
`DSH_WINDOWS_APPS` 设为允许观察的 EXE 绝对路径，多个路径用分号分隔，程序名不能重复。
默认关闭。更新后重新安装 desktop 依赖，UI Automation 需要 pythonnet 和 Windows .NET Framework 4.x 的 WPF 组件。
控制另需将可信程序的绝对路径加入 `DSH_WINDOWS_CONTROL_APPS`，格式相同，必须为观察名单的子集。
控制名单中的程序在首次选择时会明确申请启动与控制权限。历史截图授权不会自动升级。
请勿列入命令解释器、可执行任意代码的程序或包含敏感数据的应用。此配置控制工具的可见范围，不能替代系统账号或虚拟机隔离。
配置文件或依赖不可用时，检查启动警告。只在可信本机使用，保护后端数据目录，
不要给模型工作区开放对授权文件的写权限。每个数据目录只使用一个后端进程。

## 使用

在交互式会话调用 `cua`。PTC 可用以下块作用域代码，避免持久 vm-script 重复声明。
示例要求已将测试应用加入配置且正在运行。

```ts
{
  const apps = await tools.cua({method:"listApps"})
  const sample = apps.find(app => app.name === "DeskSample")
  if (!sample) throw Error("请先启动测试应用")
  const {appHandle} = await tools.cua({method:"getApp", params:{selector:sample.id}})
  const windows = await tools.cua({method:"listWindows", params:{appHandle}})
  if (windows.length !== 1) throw Error("请明确选择目标窗口")
  inspect(await tools.cua({method:"screenshot", params:{appHandle,windowId:windows[0].windowId}}))
}
```

- `listApps` 仅列有可见窗口的已配置应用。`findApps` 可查已配置但未运行的应用。未授权阶段只返回应用信息，不返回窗口标题。
- `getApp` 要求独立审批。拒绝、普通工具的允许一次、停止均不新增长期授权。允许本会话绑定会话 ID，允许所有会话仅在同一个后端数据目录生效。授权以规范化路径为准，同路径替换程序仍会沿用授权。
- 在“子智能体与团队”展开的面板中撤销授权。撤销会取消进行中的操作并作废相关句柄，已经发送的历史图片仍保留。重启后要重新获取句柄。子智能体、员工目录和最近一条输入来源为定时任务等非用户消息时拒绝调用。
- 枚举和抓取分别启动短生命周期进程。仅接受当前应用和会话生成的窗口 ID，检查 HWND、进程、线程、启动时间和路径。捕获前后复核窗口边界、DPI 和显示器交集。桌面不可访问、窗口最小化、部分离屏、全黑画面、尺寸变化或超时均失败，无整屏回退。
- `bounds` 使用全局物理像素，可有负坐标。`monitors` 为各显示器相交区域，相对截图左上角。图片以附件引用持久化。PTC 通过 `inspect` 才把图片加入模型上下文。截图可能包含该应用的敏感内容，审批前需核对程序和模型。

## 应用选择和输入

- `getApp` 可以按已配置的程序名、路径或运行中窗口的 AUMID 选择。优先取窗口的 AppUserModelID 属性，再查询打包进程标识。AUMID 区分大小写，匹配多个程序则拒绝。保留路径授权边界，跨路径不会共享权限。控制程序还核对文件标识、大小与修改时间，文件变化后需重启并重新审批。这些检查不验证发布者签名。
- 控制授权通过后，没有可见窗口时会尝试直接启动 EXE。启动不接受模型提供的命令行、工作目录或环境。选择前请留意只有托盘图标的程序可能已在运行。进程启动后停止操作不会强行关闭程序。启动结果未知时当前服务进程内阻止重复发起。显式 `launchApp` 对已有可见窗口返回 dispatched=false。
- 通过 `listWindows` 获取不透明窗口 ID。以下观察和操作都需要 appHandle 和 windowId。`activate` 请求前台权限，Windows 拒绝时返回 dispatched=false。必须重新观察，禁止自动重试。
- `getState` 返回 tree、snapshotId、focusedWindowId、truncated 和 hasUnreadableElements。可传 details、maxDepth 和 maxElements。树中的方括号编号是字符串 elementId。跳过密码控件与其他进程的子树。普通控件标题可能包含用户数据。
- `invoke`、元素 `click`、`setValue` 需提供 snapshotId 和 elementId。使用 UIA 的 InvokePattern、ValuePattern，可以对后台窗口分派。派发前重新核对控件运行时标识、角色、名称、焦点、可用性和位置。每次操作消耗观察结果，最长有效 30 秒。
- `typeText` 限定前台焦点 Edit 的可打印文字，`pressKey` 支持 Backspace、Enter、Home、End、Delete 和四个方向键。坐标 `click` 只针对标准按钮，`mouseMove` 和单轴 `scroll` 发送目标窗口消息，不移动系统指针。绝对坐标来自截图，relative=true 使用 0 到 999 的整数，可基于辅助功能树或截图。输入前复核前台、子窗口归属、焦点或命中区域。部分应用会忽略窗口消息，应再次观察效果。
- 停止或撤权取消工作进程。已经送达的操作无法回滚，超时后先查看目标状态。控件树与截图应视为不受信任的输入。

## 差异和验证范围

未开放全局键鼠注入、长按与组合键、拖拽、剪贴板粘贴、完整 UIA 模式集合或通知差异树。
没有 StartApps 全目录、Shell 快捷方式解析或跨 EXE 的自动授权继承。原版 .NET 10 helper 未在本机运行。
使用专用 WinForms 测试程序实测单屏截图、读取树、AUMID 选择、自动启动、元素写入、按钮动作、停止、重启与撤销。
后台前台切换被系统拒绝时没有注入输入。成功的前台按键、坐标点击和滚动仍需实机验收。
多屏负坐标、相邻屏幕交界和画面缺口用几何测试验证，混合 DPI 的实体双屏与锁屏切换仍需硬件验收。
