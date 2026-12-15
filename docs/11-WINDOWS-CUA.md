# Windows 窗口观察与授权

本次对照本机 DSH 0.2.3-alpha.3 的 `packages/experimental/cua/src/protocol.ts`、
`cua-windows/README.zh.md` 和 `native/entry/WindowCapture.cs`。迁移范围为指定应用的窗口观察。
复刻版用独立的 Python 进程调用 Win32 和 Windows Graphics Capture，未打包原版 .NET helper。

## 启用

在 Windows 后端环境安装可选依赖 `pip install -e '.[desktop]'`。启动前将
`DSH_WINDOWS_APPS` 设为允许观察的 EXE 绝对路径，多个路径用分号分隔，程序名不能重复。
默认关闭。配置文件或依赖不可用时，检查启动警告。只在可信本机使用，保护后端数据目录，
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

## 差异和验证范围

仅支持 `getCapabilities`、`listApps`、`findApps`、`getApp`、`listWindows`、`screenshot`。
没有枚举整个 StartApps、AUMID 关联、自动启动、窗口激活、UI Automation 树或键鼠输入。
原版 .NET 10 helper 未在本机运行。使用专用 WinForms 测试程序实测单屏窗口识别、重启保留授权、停止和撤销。
多屏负坐标、相邻屏幕交界和画面缺口用几何测试验证，混合 DPI 的实体双屏与锁屏切换仍需硬件验收。
