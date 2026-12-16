"""Opt-in adapters for the three hosted connectors bundled with DSH."""
from dataclasses import dataclass
from urllib.parse import urlsplit

from dsh.contracts import HarnessError
from dsh.mcp.client import McpServerConfig


@dataclass(frozen=True)
class Connector:
    id: str
    name: str
    url: str
    description: str

    @property
    def package(self):
        return "@deepseek-ai/dsh-" + self.id

    def manifest(self):
        from .loader import PluginManifest
        return PluginManifest(id=self.id, name=self.name, version="0.2.3-alpha.3",
                              description=self.description, backendEntry=self.package,
                              defaultConfig={"url": self.url, "toolLoading": "on-demand"})

    def server(self, config):
        if config.keys() - {"url", "toolLoading", "sessionIds"}:
            raise HarnessError("不支持的连接器配置。", "INVALID_REQUEST")
        cfg = McpServerConfig.from_dict(dict(config, id="plugin:" + self.id, name=self.id,
                                            transport="streamable-http",
                                            oauth={"credentialKey": "mcp-client/" + self.id}))
        if urlsplit(cfg.url).query:
            raise HarnessError("请勿在连接器地址中保存查询参数。", "INVALID_REQUEST")
        cfg.owner = self.id
        if self.id == "tencent-docs":
            cfg.resource_scopes = ("docs:read", "docs:write", "docs:manage")
        cfg.guidance = (f"Tools named mcp__{self.id}__* belong to the {self.name} plugin. "
                        f"Call it {self.name} 插件 in Chinese. If its tools are absent, "
                        f"ask the user to connect {self.name} on the Plugins page.")
        return cfg

    def apply(self, scope, state, config):
        cfg = self.server(config)
        scope.effect(state.mcp.register_plugin(cfg), "connector " + self.id)


CATALOG = {c.id: c for c in (
    Connector("notion", "Notion", "https://mcp.notion.com/mcp", "搜索工作区，读取和更新页面与数据库。"),
    Connector("linear", "Linear", "https://mcp.linear.app/mcp", "查询项目进度，管理团队任务和工单。"),
    Connector("tencent-docs", "腾讯文档", "https://docs.qq.com/openapi/mcp", "搜索、读取和编辑腾讯文档。"),
)}
