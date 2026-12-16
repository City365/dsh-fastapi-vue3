# 第三方插件运行与验收

对照本机 DSH 0.2.3-alpha.3 的 `packages/boot/plugin-manager/src/install-spec.ts`、Cordis 教程、`packages/skill/tool-workspace-dependencies` 和 `packages/preset/persona`。以下范围针对当前 FastAPI 服务实例，插件会影响该实例中可访问相应工具或动态提示词的会话。

## 安装与更新

1. 仅选经过审查的本地目录。在插件页选择「添加插件」，填写该目录的绝对路径和可选的初始配置 JSON 对象。插件配置保存在服务 home 的 `plugins-state.json`，不要在这里写入密钥。
2. `dsh-plugin.json` 走现有 Python / UI 加载器。`package.json` 的兼容入口用 esbuild 打包，再由独立 Node 进程加载。宿主需有支持权限参数的 Node 25+（本机验证 25.9）和完整前端依赖（含 esbuild）。源包依赖须已就绪，安装过程不会执行 npm 生命周期脚本。原版 Office 技能包会随安装复制 assets。其他运行期资源需单独提供。
3. 「仅元数据」表示没有识别到可运行入口。声明了入口但文件缺失、依赖缺失、工具重名或激活失败会拒绝安装。同名安装不会覆盖旧插件。修改源码后需卸载并重新安装。
4. 「配置插件」按顶层键合并，省略字段会保留原值。运行中的 Cordis 插件先在候选进程应用配置，注册成功并通过冲突检查后替换。替换、禁用、卸载会终止旧实例的在途调用。禁用保留配置，卸载移除安装副本和保存的配置，源目录不变。
5. 工具抛出普通异常时可继续调用。进程退出、超时或执行中取消时撤下该进程的工具，重新启用可创建新进程。显式重载会重新扫描插件。已加载插件如在下次启动缺少入口，会在插件页显示错误，仍可卸载。

## 兼容与隔离边界

- 支持 Cordis `apply`、静态 `tools.register`、JSON 工具值、文本 `output.render` 和附加的静态 `systemPrompt.section`。每进程串行调用，启动限时 6 秒，单次工具调用默认 30 秒，最长 60 秒，单条响应最多 1 MiB。单插件最多注册 128 个工具、32 KiB 提示词。
- 进程只继承少量系统环境变量。Node 权限参数允许读取插件安装目录及前端依赖。需要额外只读数据时，可在启动服务前把指定数据目录的绝对路径加入 `DSH_PLUGIN_READ_ROOTS`（Windows 用分号分隔）。该授权只对全局 Node 插件生效，避免指向用户主目录或凭据目录。
- 进程隔离主要控制故障范围。仅运行可信代码。原生 Python 插件仍在宿主进程内执行，必须自行使用 `ctx.effect` 登记清理。宿主能处理常见加载和回收异常，无法撤销插件私自写入的文件、外部副作用或强制退出宿主的操作。
- 尚未覆盖原版 pnpm 注册表、Git、远端压缩包、构建审批、按 profile 分派与自定义预设完整组合树、React 客户端扩展、完整提示词替换和模板求值，以及依赖其他 Host 服务的插件。已适配的内置连接器仍走专用适配器。

## 验收记录

- 内置 Preview 在隔离服务中安装原版 `@deepseek-ai/dsh-tool-workspace-dependencies`。分别将 `source` 指向两份受控的运行时清单。真实 DeepSeek 在同一会话通过 `run_code` 调用 `load_workspace_dependencies`，四次 `tool/ptc-dispatch` 依次读到测试标记 1.2.31、无效配置被拒后的 1.2.31、更新后的 2.4.67、重启后的 2.4.67。本项仅验证清单读取和工具执行，没有安装或运行清单中的 Python。
- 卸载后同会话 `typeof tools.load_workspace_dependencies` 返回 `undefined`，普通算术问答返回 972。刷新后六轮记录保留，插件状态文件为空对象。
- 在临时 home 同时载入原版 persona 与上述工具包。静态前后缀注册、热改前缀、拒绝完整提示词替换、卸载 persona 后保留另一插件的同一工具实例均通过。此项为后端集成验证。
- 可重复回归位于 `backend/tests/test_external_plugins.py`，使用专用测试包和本机 Node，不需要 DeepSeek 密钥。
## 按智能体预设隔离 Cordis 插件

对照原版 `pluginInventory/list` 的宿主与预设分组、`packages/core/tools/src/registry.ts`、`packages/skill/skill-office/src/index.ts` 和 `packages/skill/tool-skill/src/index.ts`。此处的隔离单位是预设。同一预设的多个会话共享插件实例和服务状态。需要跨会话保密的数据仍应按会话单独存储。

- 插件页「安装范围」默认为全局。选择 `standard` 或 `ptc` 等已有预设可安装独立副本。API 在 `POST /api/plugins/install` 接受 `agentPreset`，返回实例 ID，启停、更新和卸载均使用该 ID。原生 Python 和内置连接器不会接受预设安装。
- 每个预设的工具视图包含原有宿主工具及本预设工具。预设工具在策略检查和实际执行时都要符合会话限制。极简模式不会因为装了新插件就绕过其白名单。PTC 生成嵌套调用声明和真正分派时使用同一个视图。不同预设的同名工具可以并存。
- 额外读取授权由宿主环境指定。预设不继承全局 `DSH_PLUGIN_READ_ROOTS`。可设置 `DSH_PLUGIN_PRESET_READ_ROOTS` 为 JSON 对象，例如 `{"ptc":["D:/lab/a"],"standard":["D:/lab/b"]}`。权限对该预设中所有受信的 Node 插件生效。返回当前工作目录的路径不会自动授予文件访问权。
- 插件可以在 `apply` 内以 `ctx.provide('example', { async read() { ... } })` 发布服务。使用方用 `inject = ['example']` 声明依赖，随后 `await ctx.example.read()`。先安装提供方。服务名只在相同安装范围内解析，不能跨预设借用。仅支持对象自身可枚举的方法，跨进程传递 JSON 参数和返回值。同步引用、类实例、流、事件回调和任意 Cordis 对象代理尚未适配。
- 依赖缺失会拒绝新安装。已安装的调用方在提供者退出、禁用或卸载时撤回贡献，在依赖恢复后重新挂载。主动停用的调用方保持停用。提供者热更新会重建受影响的调用方，其他预设继续使用原实例。
- `agents.get/list` 仅暴露当前工具调用所属智能体的只读标识及会话目录。`workingDirectory.get/ensure` 只接受当前会话或智能体。尚未开放创建、接管、枚举其他会话以及任意宿主文件系统、子进程和模型服务。
- `skills.registerProvider` 在激活时读取可供模型调用的候选项，经内置 `skill` 按名读取完整内容。当前支持静态技能目录，目录变化需要重新加载。预设技能优先于同名全局插件技能。跨进程工作目录发现和完整资源执行流程尚未覆盖。

### 双预设验收

| 环境 | 验证结果 |
| --- | --- |
| Preview 与真实 DeepSeek，原版工作区依赖工具 | PTC 嵌套调用读到 1.2.31，Standard 直接调用读到 2.4.67。卸载 PTC 后查询工具得到 undefined，Standard 再调用和服务重启后仍读到 2.4.67 |
| Preview 与真实 DeepSeek，原版 Office 技能 | PTC 加载结果为 dsh-office，正文 1384 字符。同机 Standard 调用返回 SKILL_NOT_FOUND。仅验证技能加载，未运行 Office 脚本 |
| Preview 与真实 DeepSeek，专用提供方与调用方 | 同名服务分别返回 NUBE-517 和 AZUL-638，计数均从 1 开始。卸载 PTC 提供方后，依赖行提示不可用，工具变为 undefined。Standard 仍为 AZUL-638，计数变为 2 |
| 自动回归 | 两级插件依赖、反向目录顺序冷启动、热更新、停用再恢复、崩溃后手动停用、重装、预设权限与文件授权、技能可见性、无效预设拒绝 |
