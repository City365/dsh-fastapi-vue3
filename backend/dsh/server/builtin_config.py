"""Persistent configuration for built-in DSH plugins (subagent, web, agent-loop, terminal).

Stored in ``<home>/builtin-plugins.json`` alongside ``settings.json`` and applied live
to the running ``AppState`` capabilities without requiring a server restart.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dsh.contracts import HarnessError

__all__ = [
    "BUILTIN_CONFIG_FILENAME",
    "AgentLoopBuiltinConfig",
    "BuiltinPluginConfig",
    "SubagentBuiltinConfig",
    "TerminalBuiltinConfig",
    "WebSearchBuiltinConfig",
    "load_builtin_config",
    "save_builtin_config",
    "update_builtin_config",
    "web_provider_catalog",
]

logger = logging.getLogger("dsh.server.builtin_config")

BUILTIN_CONFIG_FILENAME = "builtin-plugins.json"

SEARCH_PROVIDER_IDS = ("deepseek-search-api", "disabled")
FETCH_PROVIDER_IDS = ("http", "deepseek-fetch-api", "disabled")

_UNSET = object()


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass
class SubagentBuiltinConfig:
    """Live runtime settings for delegated subagents."""

    maxDepth: int = 3
    maxParallel: int = 8
    defaultModel: str = "inherit"
    allowModelChoice: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "maxDepth": self.maxDepth,
            "maxParallel": self.maxParallel,
            "defaultModel": self.defaultModel,
            "allowModelChoice": self.allowModelChoice,
        }

    @classmethod
    def from_json(cls, raw: Any) -> SubagentBuiltinConfig:
        cfg = cls()
        if not isinstance(raw, dict):
            return cfg
        depth = raw.get("maxDepth")
        if _is_int(depth) and 0 <= depth <= 8:
            cfg.maxDepth = depth
        parallel = raw.get("maxParallel")
        if _is_int(parallel) and 1 <= parallel <= 32:
            cfg.maxParallel = parallel
        model = raw.get("defaultModel")
        if isinstance(model, str) and model.strip():
            cfg.defaultModel = model.strip()
        allow = raw.get("allowModelChoice")
        if isinstance(allow, bool):
            cfg.allowModelChoice = allow
        return cfg


@dataclass
class WebSearchBuiltinConfig:
    """Live runtime settings for web search and web fetch tools."""

    searchProvider: str = "deepseek-search-api"
    searchMaxResults: int = 10
    fetchProvider: str = "http"
    fetchTimeoutMs: int = 30_000

    def to_json(self) -> dict[str, Any]:
        return {
            "searchProvider": self.searchProvider,
            "searchMaxResults": self.searchMaxResults,
            "fetchProvider": self.fetchProvider,
            "fetchTimeoutMs": self.fetchTimeoutMs,
        }

    @classmethod
    def from_json(cls, raw: Any) -> WebSearchBuiltinConfig:
        cfg = cls()
        if not isinstance(raw, dict):
            return cfg
        search_provider = raw.get("searchProvider")
        if isinstance(search_provider, str) and search_provider in SEARCH_PROVIDER_IDS:
            cfg.searchProvider = search_provider
        max_results = raw.get("searchMaxResults")
        if _is_int(max_results) and 1 <= max_results <= 50:
            cfg.searchMaxResults = max_results
        fetch_provider = raw.get("fetchProvider")
        if isinstance(fetch_provider, str) and fetch_provider in FETCH_PROVIDER_IDS:
            cfg.fetchProvider = fetch_provider
        timeout_ms = raw.get("fetchTimeoutMs")
        if _is_int(timeout_ms) and 5_000 <= timeout_ms <= 120_000:
            cfg.fetchTimeoutMs = timeout_ms
        return cfg


@dataclass
class AgentLoopBuiltinConfig:
    """Live runtime settings for the core agent turn loop."""

    maxParallelTools: int = 8
    maxSteps: int | None = None
    autoCompact: bool = True

    def to_json(self) -> dict[str, Any]:
        return {
            "maxParallelTools": self.maxParallelTools,
            "maxSteps": self.maxSteps,
            "autoCompact": self.autoCompact,
        }

    @classmethod
    def from_json(cls, raw: Any) -> AgentLoopBuiltinConfig:
        cfg = cls()
        if not isinstance(raw, dict):
            return cfg
        parallel = raw.get("maxParallelTools")
        if _is_int(parallel) and 1 <= parallel <= 32:
            cfg.maxParallelTools = parallel
        max_steps = raw.get("maxSteps", _UNSET)
        if max_steps is None:
            cfg.maxSteps = None
        elif _is_int(max_steps) and 1 <= max_steps <= 500:
            cfg.maxSteps = max_steps
        auto_compact = raw.get("autoCompact")
        if isinstance(auto_compact, bool):
            cfg.autoCompact = auto_compact
        return cfg


@dataclass
class TerminalBuiltinConfig:
    """Live runtime settings for shell command execution."""

    timeoutMs: int = 120_000
    maxOutputBytes: int = 65_536

    def to_json(self) -> dict[str, Any]:
        return {
            "timeoutMs": self.timeoutMs,
            "maxOutputBytes": self.maxOutputBytes,
        }

    @classmethod
    def from_json(cls, raw: Any) -> TerminalBuiltinConfig:
        cfg = cls()
        if not isinstance(raw, dict):
            return cfg
        timeout_ms = raw.get("timeoutMs")
        if _is_int(timeout_ms) and 1_000 <= timeout_ms <= 3_600_000:
            cfg.timeoutMs = timeout_ms
        max_bytes = raw.get("maxOutputBytes")
        if _is_int(max_bytes) and 1_024 <= max_bytes <= 1_048_576:
            cfg.maxOutputBytes = max_bytes
        return cfg


@dataclass
class BuiltinPluginConfig:
    """Aggregated configuration for all four built-in plugin settings cards."""

    subagent: SubagentBuiltinConfig = field(default_factory=SubagentBuiltinConfig)
    webSearch: WebSearchBuiltinConfig = field(default_factory=WebSearchBuiltinConfig)
    agentLoop: AgentLoopBuiltinConfig = field(default_factory=AgentLoopBuiltinConfig)
    terminal: TerminalBuiltinConfig = field(default_factory=TerminalBuiltinConfig)

    def to_json(self) -> dict[str, Any]:
        return {
            "subagent": self.subagent.to_json(),
            "webSearch": self.webSearch.to_json(),
            "agentLoop": self.agentLoop.to_json(),
            "terminal": self.terminal.to_json(),
        }

    @classmethod
    def defaults_json(cls) -> dict[str, Any]:
        return cls().to_json()

    @classmethod
    def from_json(cls, raw: Any) -> BuiltinPluginConfig:
        if not isinstance(raw, dict):
            return cls()
        return cls(
            subagent=SubagentBuiltinConfig.from_json(raw.get("subagent")),
            webSearch=WebSearchBuiltinConfig.from_json(raw.get("webSearch")),
            agentLoop=AgentLoopBuiltinConfig.from_json(raw.get("agentLoop")),
            terminal=TerminalBuiltinConfig.from_json(raw.get("terminal")),
        )


def load_builtin_config(home: Path) -> BuiltinPluginConfig:
    """Read ``<home>/builtin-plugins.json``, tolerating absence and corruption."""
    path = home / BUILTIN_CONFIG_FILENAME
    if not path.is_file():
        return BuiltinPluginConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        logger.warning("ignoring unreadable %s: %s", path, error)
        return BuiltinPluginConfig()
    return BuiltinPluginConfig.from_json(raw)


def save_builtin_config(home: Path, config: BuiltinPluginConfig) -> None:
    """Persist built-in plugin configuration to ``<home>/builtin-plugins.json``."""
    home.mkdir(parents=True, exist_ok=True)
    path = home / BUILTIN_CONFIG_FILENAME
    path.write_text(json.dumps(config.to_json(), indent=2) + "\n", encoding="utf-8")


def update_builtin_config(current: BuiltinPluginConfig, patch: dict[str, Any]) -> BuiltinPluginConfig:
    """Validate and merge a partial built-in plugin config update.

    :raises HarnessError: with code ``INVALID_REQUEST`` when any supplied value is out of range.
    """
    if not isinstance(patch, dict):
        raise HarnessError("config patch must be a JSON object", "INVALID_REQUEST")

    next_cfg = BuiltinPluginConfig.from_json(current.to_json())

    if "subagent" in patch:
        sub = patch["subagent"]
        if not isinstance(sub, dict):
            raise HarnessError("subagent config must be an object", "INVALID_REQUEST")
        if "maxDepth" in sub:
            val = sub["maxDepth"]
            if not _is_int(val) or not (0 <= val <= 8):
                raise HarnessError("subagent.maxDepth must be an integer between 0 and 8", "INVALID_REQUEST")
            next_cfg.subagent.maxDepth = val
        if "maxParallel" in sub:
            val = sub["maxParallel"]
            if not _is_int(val) or not (1 <= val <= 32):
                raise HarnessError("subagent.maxParallel must be an integer between 1 and 32", "INVALID_REQUEST")
            next_cfg.subagent.maxParallel = val
        if "defaultModel" in sub:
            val = sub["defaultModel"]
            if val is None or (isinstance(val, str) and val.strip() == ""):
                next_cfg.subagent.defaultModel = "inherit"
            elif isinstance(val, str):
                next_cfg.subagent.defaultModel = val.strip()
            else:
                raise HarnessError("subagent.defaultModel must be a string", "INVALID_REQUEST")
        if "allowModelChoice" in sub:
            val = sub["allowModelChoice"]
            if not isinstance(val, bool):
                raise HarnessError("subagent.allowModelChoice must be a boolean", "INVALID_REQUEST")
            next_cfg.subagent.allowModelChoice = val

    if "webSearch" in patch:
        web = patch["webSearch"]
        if not isinstance(web, dict):
            raise HarnessError("webSearch config must be an object", "INVALID_REQUEST")
        if "searchProvider" in web:
            val = web["searchProvider"]
            if not isinstance(val, str) or val not in SEARCH_PROVIDER_IDS:
                raise HarnessError(
                    f"webSearch.searchProvider must be one of {', '.join(SEARCH_PROVIDER_IDS)}",
                    "INVALID_REQUEST",
                )
            next_cfg.webSearch.searchProvider = val
        if "searchMaxResults" in web:
            val = web["searchMaxResults"]
            if not _is_int(val) or not (1 <= val <= 50):
                raise HarnessError("webSearch.searchMaxResults must be an integer between 1 and 50", "INVALID_REQUEST")
            next_cfg.webSearch.searchMaxResults = val
        if "fetchProvider" in web:
            val = web["fetchProvider"]
            if not isinstance(val, str) or val not in FETCH_PROVIDER_IDS:
                raise HarnessError(
                    f"webSearch.fetchProvider must be one of {', '.join(FETCH_PROVIDER_IDS)}",
                    "INVALID_REQUEST",
                )
            next_cfg.webSearch.fetchProvider = val
        if "fetchTimeoutMs" in web:
            val = web["fetchTimeoutMs"]
            if not _is_int(val) or not (5_000 <= val <= 120_000):
                raise HarnessError(
                    "webSearch.fetchTimeoutMs must be an integer between 5000 and 120000",
                    "INVALID_REQUEST",
                )
            next_cfg.webSearch.fetchTimeoutMs = val

    if "agentLoop" in patch:
        loop = patch["agentLoop"]
        if not isinstance(loop, dict):
            raise HarnessError("agentLoop config must be an object", "INVALID_REQUEST")
        if "maxParallelTools" in loop:
            val = loop["maxParallelTools"]
            if not _is_int(val) or not (1 <= val <= 32):
                raise HarnessError("agentLoop.maxParallelTools must be an integer between 1 and 32", "INVALID_REQUEST")
            next_cfg.agentLoop.maxParallelTools = val
        if "maxSteps" in loop:
            val = loop["maxSteps"]
            if val is None or val == "":
                next_cfg.agentLoop.maxSteps = None
            elif _is_int(val) and 1 <= val <= 500:
                next_cfg.agentLoop.maxSteps = val
            else:
                raise HarnessError("agentLoop.maxSteps must be null or an integer between 1 and 500", "INVALID_REQUEST")
        if "autoCompact" in loop:
            val = loop["autoCompact"]
            if not isinstance(val, bool):
                raise HarnessError("agentLoop.autoCompact must be a boolean", "INVALID_REQUEST")
            next_cfg.agentLoop.autoCompact = val

    if "terminal" in patch:
        term = patch["terminal"]
        if not isinstance(term, dict):
            raise HarnessError("terminal config must be an object", "INVALID_REQUEST")
        if "timeoutMs" in term:
            val = term["timeoutMs"]
            if not _is_int(val) or not (1_000 <= val <= 3_600_000):
                raise HarnessError("terminal.timeoutMs must be an integer between 1000 and 3600000", "INVALID_REQUEST")
            next_cfg.terminal.timeoutMs = val
        if "maxOutputBytes" in term:
            val = term["maxOutputBytes"]
            if not _is_int(val) or not (1_024 <= val <= 1_048_576):
                raise HarnessError(
                    "terminal.maxOutputBytes must be an integer between 1024 and 1048576",
                    "INVALID_REQUEST",
                )
            next_cfg.terminal.maxOutputBytes = val

    return next_cfg


def web_provider_catalog() -> dict[str, list[dict[str, str]]]:
    """Return available built-in web search and fetch providers with descriptions."""
    return {
        "search": [
            {
                "id": "deepseek-search-api",
                "label": "DeepSeek Search API",
                "description": "使用 DeepSeek Search API 执行网页检索（需在设置中配置 DeepSeek API Key）。",
            },
            {
                "id": "disabled",
                "label": "禁用网页搜索",
                "description": "对模型隐藏 web_search 工具，不再发起网页搜索请求。",
            },
        ],
        "fetch": [
            {
                "id": "http",
                "label": "本机直接获取",
                "description": "由后端进程直接发起 HTTP(S) 请求并提取正文，内置公网地址与 SSRF 防护。",
            },
            {
                "id": "deepseek-fetch-api",
                "label": "DeepSeek Fetch API",
                "description": "通过 DeepSeek Fetch API 抓取网页 Markdown 正文（需配置 DeepSeek API Key，无法访问内网地址）。",
            },
            {
                "id": "disabled",
                "label": "禁用网页获取",
                "description": "对模型隐藏 web_fetch 工具，不再抓取外部网页内容。",
            },
        ],
    }
