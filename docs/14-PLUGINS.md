# 第三方插件运行与验收

对照本机 DSH 0.2.3-alpha.3 的 `packages/boot/plugin-manager/src/install-spec.ts`、Cordis 教程、`packages/skill/tool-workspace-dependencies` 和 `packages/preset/persona`。以下范围针对当前 FastAPI 服务实例，插件会影响该实例中可访问相应工具或动态提示词的会话。

## 安装与更新

1. 仅选经过审查的本地目录。在插件页选择「添加插件」，填写该目录的绝对路径和可选的初始配置 JSON 对象。插件配置保存在服务 home 的 `plugins-state.json`，不要在这里写入密钥。
2. `dsh-plugin.json` 走现有 Python / UI 加载器。`package.json` 的兼容入口用 esbuild 打包，再由独立 Node 进程加载。宿主需有支持权限参数的 Node 25+（本机验证 25.9）和完整前端依赖（含 esbuild）。源包依赖须已就绪，安装过程不会执行 npm 生命周期脚本。运行期另读的资源不会自动打入包。
3. 「仅元数据」表示没有识别到可运行入口。声明了入口但文件缺失、依赖缺失、工具重名或激活失败会拒绝安装。同名安装不会覆盖旧插件。修改源码后需卸载并重新安装。
4. 「配置插件」按顶层键合并，省略字段会保留原值。运行中的 Cordis 插件先在候选进程应用配置，注册成功并通过冲突检查后替换。替换、禁用、卸载会终止旧实例的在途调用。禁用保留配置，卸载移除安装副本和保存的配置，源目录不变。
5. 工具抛出普通异常时可继续调用。进程退出、超时或执行中取消时撤下该进程的工具，重新启用可创建新进程。显式重载会重新扫描插件。已加载插件如在下次启动缺少入口，会在插件页显示错误，仍可卸载。

## 兼容与隔离边界

- 支持 Cordis `apply`、静态 `tools.register`、JSON 工具值、文本 `output.render` 和附加的静态 `systemPrompt.section`。每进程串行调用，启动限时 6 秒，单次工具调用默认 30 秒，最长 60 秒，单条响应最多 1 MiB。单插件最多注册 128 个工具、32 KiB 提示词。
- 进程只继承少量系统环境变量。Node 权限参数允许读取插件安装目录及前端依赖。需要额外只读数据时，可在启动服务前把指定数据目录的绝对路径加入 `DSH_PLUGIN_READ_ROOTS`（Windows 用分号分隔）。该授权对本实例所有 Node 插件生效，避免指向用户主目录或凭据目录。
- 进程隔离主要控制故障范围。仅运行可信代码。原生 Python 插件仍在宿主进程内执行，必须自行使用 `ctx.effect` 登记清理。宿主能处理常见加载和回收异常，无法撤销插件私自写入的文件、外部副作用或强制退出宿主的操作。
- 尚未覆盖原版 pnpm 注册表、Git、远端压缩包、构建审批、按 profile / agent 分派的完整作用域、React 客户端扩展、完整提示词替换和模板求值，以及依赖其他 Host 服务的插件。已适配的内置连接器仍走专用适配器。

## 验收记录

- 内置 Preview 在隔离服务中安装原版 `@deepseek-ai/dsh-tool-workspace-dependencies`。分别将 `source` 指向两份受控的运行时清单。真实 DeepSeek 在同一会话通过 `run_code` 调用 `load_workspace_dependencies`，四次 `tool/ptc-dispatch` 依次读到测试标记 1.2.31、无效配置被拒后的 1.2.31、更新后的 2.4.67、重启后的 2.4.67。本项仅验证清单读取和工具执行，没有安装或运行清单中的 Python。
- 卸载后同会话 `typeof tools.load_workspace_dependencies` 返回 `undefined`，普通算术问答返回 972。刷新后六轮记录保留，插件状态文件为空对象。
- 在临时 home 同时载入原版 persona 与上述工具包。静态前后缀注册、热改前缀、拒绝完整提示词替换、卸载 persona 后保留另一插件的同一工具实例均通过。此项为后端集成验证。
- 可重复回归位于 `backend/tests/test_external_plugins.py`，使用专用测试包和本机 Node，不需要 DeepSeek 密钥。
