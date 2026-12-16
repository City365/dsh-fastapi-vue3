# 普通 MCP 服务

对照本机 DSH 0.2.3-alpha.3 的 `packages/mcp/mcp-client`。配置保存在实例目录的 `mcp_servers.json`。工具目录、连接状态、服务端指令和会话加载记录从运行时获取。

## 配置与权限

- 仅接入可信服务。保存启用的 stdio 配置和启动宿主都会执行指定命令。子进程继承有限的系统环境和配置中的 env，仍有宿主用户的文件权限。不要把环境过滤当作操作系统沙箱。
- 同一配置下的已授权会话共用连接和服务自身的状态。可用 sessionIds 指定允许的会话，空数组拒绝全部。需要隔离远端账号时请分别配置服务和凭据。代理预设关闭 MCP 时工具、资源和指令均不可见。
- 管理 API 返回的 args 为空，HTTP URL 只显示来源，env 和 headers 不回显。局部更新只提交要改的字段。更换命令、参数、目录、传输或地址时，未重新指定的 env 和 headers 会清空。本地配置文件中仍有明文，需保护实例目录。
- toolLoading 默认 eager。设为 on-demand 后，只提供精简目录和 `mcp__lab__load_tools({"tools":["status"]})` 一类的加载入口。加载范围限当前活动会话，重新启动后需要重新加载。高级配置通过管理 API 或停机编辑配置文件设置。

## 发现与恢复

- stdio 和 streamable-http 都会初始化并逐页发现工具。收到 tools/list_changed 后刷新，目录校验失败保留前一份。浏览器 MCP 和普通 MCP 共用 list_mcp_resources、list_mcp_resource_templates、read_mcp_resource。指定 server，按 nextCursor 继续列举。资源正文按需读取。
- 当前连接的指令带服务名，默认最多 32768 个 UTF-8 字节，超限拒绝该连接。资源和普通工具的直接文本展示限制为 8192 字节，资源 blob 只显示长度。程序调用仍可取得完整值，使用 run_code 时只 inspect 必需字段。
- reconnect 默认从 500 毫秒开始指数退避，上限 30 秒，最多 10 次。耗尽后移除桥接工具。关闭自动重连时断线后保留工具但调用失败，可手动测试恢复。
- 带有效会话标识的 HTTP 请求收到 404 表示服务拒绝旧会话，仅在首次替换成功后重试一次。普通断流、超时和其他不明确的错误不自动重放。先查询实际结果再决定是否手动重试。取消调用会尝试通知服务，不能撤销远端已完成的操作。
- 回归见 backend/tests/test_mcp_live.py。测试服务 mcp_fixture.py 仅在临时目录记录代次与调用，并可模拟写入后断线。
