# Node PTC、MCP 图片及截图

2026-12-14，在隔离分支 codex/dsh-audit 对照本机 dsh-v0.2.3-alpha.3。本文更新 09-PTC 的运行模式、图片与沙箱部分。对照依据为上游 ptc-runtime-node 的 built-lib.e2e.ts、tool-registry-ptc 的 ptc.ts 和 program-images.ts，以及 experimental/cua 的截图协议。

## 启用方式

在 frontend 目录用 npm ci 安装锁定依赖，后端需要同一检出目录下的 frontend/scripts/ptc-runtime.mjs 和 frontend/node_modules。验证环境使用 Windows 与 Node v25.9.0。选择 PTC 会话，在后端启动前用环境变量选择执行模式。普通会话和独立的 workflow 工具不受此设置影响。

| DSH_PTC_EXECUTION_MODE | 行为 |
| --- | --- |
| quickjs 或未设置 | 保留此前隔离解释器。程序不直接使用 Node API |
| per-call | 每次执行独立的 TypeScript 异步函数体 |
| persistent-in-memory | DSH Node scoped REPL，内存按智能体隔离 |
| vm-script | Node Script，允许顶层 await，不允许顶层 return。默认不保留变量，另设 DSH_PTC_SCRIPT_PERSISTENCE=1 可保留 |

例如在启动服务的 Git Bash 中执行以下命令后按原方式启动后端。

```bash
export DSH_PTC_EXECUTION_MODE=vm-script
export DSH_PTC_SCRIPT_PERSISTENCE=1
```

保留模式下网页刷新不重放程序，服务重启会清空内存。选择 Node 后缺少依赖、无效模式、沙箱启动失败都返回错误。不会改用无约束的执行器。

## 权限和资源

- Python 负责工具可见性、调用上限、并发、审批和取消。Node 桥接进程只处理协议，执行使用原版同版本 @deepseek-ai/dsh-ptc-runtime-node 和 sandbox-local。执行目录、权限模式和附加写入目录从会话传入。外层单次提权使用临时环境，嵌套工具仍独立审批。
- Windows 实测部分限制（partial），界面展开程序可查看。只读测试拒绝直接写文件，工作区模式允许目录内写入并拒绝越界写入。程序可导入 Node 模块，原版文件沙箱不保证隔离所有读取或网络。没有将 Node 设为默认值。员工目录和计划模式的特殊限制无法等价表达，当前会拒绝启动 Node。
- Native 的 inspect 只把选中的文本和图片加入模型输出。展示预算 65536 字节，附件缓存按 64 MiB 控制。真实图片送给模型仍有图片输入成本，前文已展示图片仍可能随请求历史再次发送。
- MCP 图片按内容散列保存，值只保留附件引用。拒绝无效编码、格式不符的图片。只有最终图片均能关联时才批量替换，否则将完整内容作为一次附加上下文。read_image 或可选 cua 的单张截图返回 Image。未安装截图提供方不会自动开放桌面访问。文件内容和图片来源仍受对应工具和提供方的授权约束。

## 内置 Preview 和真实 DeepSeek

隔离实例使用 vm-script 并保留作用域，权限为仅可查看。用 Preview 截取专用测试页的 360×180 区域，将这张 6397 字节的 JPEG 提供给本机 HTTP JSON-RPC MCP 测试服务和隔离的 cua 测试适配器。没有采集用户桌面、连接实际桌面控制驱动或测试第三方服务授权。

| 会话轮次 | 结果 |
| --- | --- |
| VM951 | 导入 node:path 并读取 MCP 的文字、图片、文字，只展示 vm-ok START 360 180 END |
| VM952 | 网页刷新后复用上轮变量，显式展示图片，DeepSeek 读出 VIOLET 68，未重新调用 MCP |
| VM953 | 测试截图工具返回图片长宽及附件 ID。与 MCP 使用同一附件，未把图片本身加入该轮工具输出 |
| VM954 | node:fs/promises 尝试写入测试文件，返回 EPERM，无文件生成 |
| VM955 | 强制结束隔离服务后重启，原会话历史图片仍可打开。旧变量类型为 undefined。重新调用 MCP 后，模型和刷新后的界面均按 START、图片、END 顺序显示 |

5 次 run_code，2 次 MCP 调用，1 次截图适配器调用。会话中的 77 个事件通过官方 V4 行准入及关系校验。只有一份 JPEG 文件，日志没有内嵌 JPEG Base64。真实接口验收覆盖图片识别与回放，原生 Windows 桌面驱动、权限弹窗和多显示器截图仍未验收。
