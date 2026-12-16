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

## OAuth 账号

对照本机 DSH 0.2.3-alpha.3 的 mcp-client、mcp-manager 和 mcp-account。每个普通 HTTP 连接器有一个账号。多个账号使用不同的连接器 ID、服务名、credentialKey 和会话范围，可以指向同一资源服务器。

在插件页启用「连接器」，添加 HTTP 连接器时勾选「使用 OAuth 授权」，选择允许的会话。公开客户端可以填写 client ID，留空时显式授权会尝试动态注册。保存后点击「连接账号」和「打开授权页面」，确认目标服务商及授权范围。服务商需要允许当前宿主源地址下的 `/mcp/oauth/callback` 回调。使用宿主提供的页面，授权和回调使用同一个源。HTTP 明文仅允许本机回环地址。

通过管理 API 配置时，可按以下格式提交。先替换 URL、会话 ID 和凭据键。sessionIds 省略时沿用普通 MCP 的共享规则，空数组对全部会话关闭。多账号请显式配置互不重叠的范围。

```json
{
  "id": "reports-east",
  "name": "reports-east",
  "transport": "streamable-http",
  "url": "https://reports.example.org/mcp",
  "sessionIds": ["replace-with-session-id"],
  "oauth": {
    "credentialKey": "mcp-client/reports-east",
    "scope": "read",
    "requestTimeoutMs": 10000,
    "authorizationTimeoutMs": 600000
  }
}
```

- OAuth 和手工 Authorization、Cookie 或 Proxy-Authorization 请求头不可并用。只在显式授权时发现元数据、注册和打开页面。启动、探测和调用只使用已保存授权，过期时按账号串行刷新。更换资源 URL、客户端 ID、配置的 scope 或连接器 ID 需要重新授权。
- OAuth 记录按键分文件原子更新，位于实例的 `.mcp-accounts`。Windows 使用当前用户的 DPAPI，其他平台使用受限权限文件，内容未加密。请保护整个实例目录。一个实例目录只供一个宿主进程使用。会话隔离控制 MCP 工具、资源和指令的访问，不能防止拥有本机同一用户权限的进程访问凭据。
- 重新授权完成前保留原账号。取消或交换失败不会替换已有令牌。退出登录按原版语义删除本地授权并保留客户端注册。卸载会清除本地记录。
- 「撤销授权」是额外提供的选项，服务商声明撤销端点时显示。先清除本地授权，再请求撤销刷新令牌和访问令牌。请求失败时页面提示远端撤销未确认。需要时到服务商后台核对。服务商可能按账号或整个授权范围处理撤销。
- 若使用已有凭据，在管理 API 指定 `expandTemplates: true`，可在 command、args、cwd、env 值、url、headers 值中引用 `${credential:REF}`。仅向可信服务提供所需的引用。配置保持模板原文，缺失值时等待凭据，管理凭据变更后只重启引用值已变化的连接。手填明文的静态字段仍保存在原配置中。

回归见 `backend/tests/test_mcp_oauth.py`。测试服务 `oauth_fixture.py` 用于受控的 PKCE、令牌轮换、拒绝授权与撤销场景，不配置生产账号。

## 内置连接器插件

对照本机 DSH 0.2.3-alpha.3 的三个 connector 包和 Web 授权测试。插件按需安装，共用宿主的 OAuth、工具调用和资源管理。插件页的「内置连接器」独立于实验性「连接器」标签。

| 插件 | 包名 | 默认资源端点 | 公开工具前缀 |
| --- | --- | --- | --- |
| Notion | @deepseek-ai/dsh-notion | https://mcp.notion.com/mcp | `mcp__notion__` |
| Linear | @deepseek-ai/dsh-linear | https://mcp.linear.app/mcp | `mcp__linear__` |
| 腾讯文档 | @deepseek-ai/dsh-tencent-docs | https://docs.qq.com/openapi/mcp | `mcp__tencent-docs__` |

1. 在插件页展开连接器，确认可用会话和工具加载方式，再点击安装。也可以通过添加插件输入表中的完整包名或原版插件目录。宿主使用内置 Python 适配器，不执行外部包代码。
2. 在账号区点击连接并打开授权页面。未授权前只向有权限的会话提供连接指引。腾讯文档保留授权端点的查询参数，在挑战未指定 scope 时从资源元数据选择声明的 docs:read、docs:write 和 docs:manage。请在授权页核对服务商、账号和权限。
3. 默认按需加载。智能体用 `mcp__服务名__load_tools` 加载当前目录中的原始工具名。腾讯文档的服务名带连字符，程序调用请用方括号。实际工具和读写权限由服务端及账号决定。
4. 停用或卸载会取消待处理授权、关闭连接、移除工具和指引，保留本地授权。恢复相同服务地址、插件和会话范围时可复用授权。更改会话范围后要求重新授权。需要清除授权时，先在插件中退出登录或选择服务商支持的撤销操作。
5. 同一宿主每个内置插件注册一个账号。选择「所有允许 MCP 的会话」会共享该账号。多账号请使用不同的普通连接器名称、凭据键和互不重叠的会话范围。普通连接器无法直接接管已卸载插件的凭据。

插件安装记录归插件管理器所有，不写入普通 MCP 服务列表文件。配置接口支持 url、toolLoading 和 sessionIds，插件与普通服务名称或凭据键冲突时拒绝加载。测试见 `backend/tests/test_connector_plugins.py`。上游回环夹具验证授权和工具发现，项目的专用测试服务另外实现工具调用。两者均不代表生产工作区已授权。
