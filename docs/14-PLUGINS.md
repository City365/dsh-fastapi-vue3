# 第三方插件运行与验收

对照本机 DSH 0.2.3-alpha.3 的 `packages/boot/plugin-manager/src/install-spec.ts`、Cordis 教程、`packages/skill/tool-workspace-dependencies` 和 `packages/preset/persona`。以下范围针对当前 FastAPI 服务实例，插件会影响该实例中可访问相应工具或动态提示词的会话。

## 安装与更新

1. 仅选经过审查的本地目录。在插件页选择「添加插件」，填写该目录的绝对路径和可选的初始配置 JSON 对象。插件配置保存在服务 home 的 `plugins-state.json`，不要在这里写入密钥。
2. `dsh-plugin.json` 走现有 Python / UI 加载器。`package.json` 的兼容入口用 esbuild 打包，再由独立 Node 进程加载。宿主需有支持权限参数的 Node 25+（本机验证 25.9）和完整前端依赖（含 esbuild）。源包依赖须已就绪，安装过程不会执行 npm 生命周期脚本。原版 Office 技能包会随安装复制 assets。其他运行期资源需单独提供。
3. 「仅元数据」表示没有识别到可运行入口。声明了入口但文件缺失、依赖缺失、工具重名或激活失败会拒绝安装。同名安装不会覆盖旧插件。修改源码后需卸载并重新安装。
4. 「配置插件」按顶层键合并，省略字段会保留原值。运行中的 Cordis 插件先在候选进程应用配置，注册成功并通过冲突检查后替换。替换、禁用、卸载会终止旧实例的在途调用。禁用保留配置，卸载移除安装副本和保存的配置，源目录不变。
5. 工具抛出普通异常时可继续调用。手动停止或超时时只取消当前调用。进程退出或无法处理取消时才撤下该进程的工具，重新启用可创建新进程。显式重载会重新扫描插件。已加载插件如在下次启动缺少入口，会在插件页显示错误，仍可卸载。

## 兼容与隔离边界

- 支持 Cordis `apply`、静态 `tools.register`、JSON 工具值、文本 `output.render` 和附加的静态 `systemPrompt.section`。同一进程可并发处理多个会话，启动限时 6 秒，单次工具调用默认 30 秒，最长 60 秒，单条响应最多 1 MiB。单插件最多注册 128 个工具、32 KiB 提示词。
- 进程只继承少量系统环境变量。Node 权限参数允许读取插件安装目录及前端依赖。需要额外只读数据时，可在启动服务前把指定数据目录的绝对路径加入 `DSH_PLUGIN_READ_ROOTS`（Windows 用分号分隔）。该授权只对全局 Node 插件生效，避免指向用户主目录或凭据目录。
- 进程隔离主要控制故障范围。仅运行可信代码。原生 Python 插件仍在宿主进程内执行，必须自行使用 `ctx.effect` 登记清理。宿主能处理常见加载和回收异常，无法撤销插件私自写入的文件、外部副作用或强制退出宿主的操作。
- 尚未覆盖原版 pnpm 注册表、Git、远端压缩包、构建审批、按 profile 分派及完整的组合补丁语法、React 客户端扩展、完整提示词替换和模板求值，以及依赖其他 Host 服务的插件。已适配的内置连接器仍走专用适配器。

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
- 插件可以在 `apply` 内以 `ctx.provide('example', { async read() { ... } })` 发布服务。使用方用 `inject = ['example']` 声明依赖，随后 `await ctx.example.read()`。先安装提供方。服务名只在相同安装范围内解析，不能跨预设借用。跨进程支持对象方法、类原型上的公开方法及异步回调和长期订阅，普通参数和返回值需可序列化为 JSON。具体边界见下文。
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

## 自定义预设、对象与回调

本机对照版本为 DSH 0.2.3-alpha.3，主要参考 `packages/preset/agent-preset/skills/dsh-doc/references/compositions.md`、`composition-reference.md`、`packages/preset/agent-preset-registry/src/mount.ts` 和 `packages/core/tools/src/contracts.ts`。

### 安装与行为

1. 在可信本地包的 `package.json` 中用 `dsh.bundle.patch` 指向一个补丁文件。当前支持一次插入一个 `@deepseek-ai/dsh-agent-preset`，预设 ID 必须唯一。插件页选择全局安装，注册后的工具仅供清单指定的预设使用。新建会话前在模式菜单选择该预设。完整示例见 `backend/tests/test_plugin_trees.py`。
2. 支持嵌套 `cordis:group`、本地 `cordis:include`、布尔禁用、服务隔离与拦截。相对入口和包含文件限制在包内。编译时模块依赖由本地 esbuild 解析，只应安装已审查且依赖就绪的包。单个清单上限 512000 字符，最多 128 个生效节点，最多 12 层嵌套。
3. 同一预设包在一个 Node 进程内共享 Cordis 上下文。服务通过原生对象提供，支持类私有状态、异步回调、并行通知、串行短路和 waterfall 拦截。挂载完成后检查未隔离服务、未满足依赖和工具冲突。组间隔离的是服务实例，组内代码仍共享同一进程和文件授权。
4. 单独安装的插件仍按进程隔离。跨进程仅代理公开方法，保留服务端接收对象。支持按实例管理的回调、异步流和只读引用，边界详见下节。自定义树内的事件不会转发到其他预设或整个 Python 宿主。
5. 插件页展开「预设组合」可查看生效节点路径。更新配置时以叶节点路径为键提供该节点完整配置，例如 `{"nested/components/provider":{"label":"PINE"}}`。候选树通过检查后替换整棵旧树，内存计数会重置。停用或卸载会撤销预设、工具及其进程。已有会话仍能收发普通消息，缺失预设不会回退到全局工具集。

尚未实现覆盖内置预设、多条增量补丁、动态 `!!js` 求值、原版所有宿主服务和逐节点独立热替换。带未支持表达式的清单拒绝加载。自定义预设使用专属工具列表，默认关闭 MCP 与宿主技能。

### 实际验收

在隔离实例通过内置 Preview 安装 Orbit Lab 专用测试包，其中包含原版仓库的 `activation-presets/plugins/preset-tool.js` 和用于验证事件链的测试插件。真实 DeepSeek 调用原版测试工具返回 `original_probe`，异步事件工具返回 `CEDAR-16`。卸载后旧会话算术问答返回 443，刷新仍可见，模式菜单保留四个内置预设。

验收以会话 JSONL 的 `tool/call` 和 `tool/result` 为准。首次热更新后模型分别使用带默认值和空对象的两组参数，实际调用两次，得到 `OAK-16`、`OAK-17`。另一次复验中，模型曾沿用旧答案且没有发起工具请求。明确要求重新调用后得到 `PINE-16`。这两种情况说明模型的自然语言回答不能作为执行次数或执行成功的唯一依据。

## 跨进程服务通道

对照 DSH 0.2.3-alpha.3 的 `packages/api/gateway/src/client/remote-events.ts`、`packages/account/deepseek-account/src/index.ts` 和客户端插件使用的 `ctx.effect` 订阅约定。FastAPI 通过插件进程的标准输入输出转发消息，不依赖客户端网络连接。

- **订阅**　提供方的 `subscribe(fn)` 应返回清理函数。调用方可以用 `ctx.effect(() => ctx.feed.subscribe(listener))` 注册，或保存返回的取消函数并通过其 `.ready` 等待注册完成。工具返回后仍可收到通知。普通方法参数中的临时回调在方法结束后释放。后台回调不会得到正在执行其他请求的智能体上下文。
- **对象同步**　服务方法返回带公开方法或已开放访问器的实例时，通过 `await` 取得只读代理。普通 JSON 返回值仍按值复制。代理保留共享引用、循环、数组和嵌套普通对象，字段限公开、可枚举的自有数据属性，忽略下划线开头的名称和保留名称。嵌套类需在原型显式声明下述标记。服务在响应和通知时附带含版本号的快照，另每 75 毫秒检查一次，仅在变化时推送，断开后停止。后台同步可能合并短暂的中间状态。需要逐条事件时使用订阅。
- **访问器**　例如在提供方声明 `Counter.prototype[Symbol.for('dsh.remote.accessors')] = ['label']`。只开放同一对象或原型上列出的 getter。使用无副作用、同步且返回稳定值的 getter。普通读取 `ref.label` 使用本地镜像，`await ref.$get('label')` 请求刷新。存在配套 setter 时可用 `await ref.$set('label', 'edited')` 写入 JSON 标量。直接赋值被拒绝。避免在公开字段中存放敏感信息。
- **引用传递**　引用可以作为方法的直接参数传回提供方，或交给已绑定相同来源的另一服务。宿主验证发送方和接收方的绑定及提供方进程身份，再为接收方签发独立引用。接收方已有同一对象时复用本地代理。转换期间取消会阻止迟到的方法执行。不要把代理嵌进 JSON 参数传递。
- **流**　返回异步可迭代对象的服务可通过 `for await...of` 逐项读取，普通块需可序列化为 JSON。每次拉取一项，提前退出调用迭代器的 `return()`。服务应接收调用方传入的 AbortSignal，并在阻塞等待时响应取消。调用方断开时宿主通知提供方终止所属流、执行清理并释放引用。不能保证不响应信号的第三方代码立即退出。
- **取消**　对照原版 `packages/guard/timeout-policy/src/index.ts` 的单次调用信号。宿主为每次执行生成独立标识，停止或超时会触发该次 `exec.signal`，关闭该调用的在途服务请求和流，保留插件启动时注册的订阅。插件应自行响应信号并清理本地副作用。异步代码忽略信号时仍可能继续运行，其结果会被丢弃，已取消的调用不能再发起服务请求。若进程阻塞或通道拥塞而无法在 1 秒内确认取消，宿主会关闭该进程，影响共享该实例的会话。
- **权限和上限**　跨进程同步和引用转交是 FastAPI 的兼容扩展。宿主按预设、已绑定服务和进程实例路由。每个服务对每个调用方最多保留 64 个对象引用（含子对象，断开时释放）和 64 项在途调用、订阅及流资源。快照最多 2048 个字段、256 KiB。只在可信插件间使用该通道。
- **验收**　专用服务、转发和调用插件见 `backend/tests/test_plugin_channels.py`。内置 Preview 使用真实 DeepSeek 在两个 Standard 会话同时读取阻塞流。依次停止后，活动流从 2 变为 1 再变为 0，订阅数始终为 1。继续发送事件后只收到一次。另验证了后台更新、循环与共享引用、访问器写入和跨服务身份一致性。重启后重新注册 1 份订阅，调用方卸载后订阅数为 0、累计释放 1 次。验收使用本地测试插件，未连接第三方账户。
