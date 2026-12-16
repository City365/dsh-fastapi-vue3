"""Dynamic Plugin Runtime ("万物皆可插件") for ``dsh-fastapi-vue3``.

Provides a real manifest-driven plugin loader so both first-party adapted
plugins (like ``dsh-context``) and user/agent-converted plugins placed under
``<home>/plugins/<plugin-id>/`` can contribute:

- FastAPI routes (mounted under ``/api/plugins/<id>/...``)
- Slash commands (registered into ``SlashCommandRegistry``)
- System prompt prefix/suffix hooks
- Frontend UI extension slots (``sidebarPanels``, ``conversationViews``,
  ``dockTabs``, ``slashCommands``, ``settingsSchema``, optional ``uiAssetUrl``)

Also supports importing an official Node/Cordis DSH plugin directory
(reading its ``package.json`` / ``icon.svg`` / ``locale/zh.json``) and
generating a ready-to-run ``dsh-plugin.json`` + Python/ESM adapter scaffold
inside ``<home>/plugins/<id>/``.
"""

from __future__ import annotations

import asyncio
import html
import importlib.util
import inspect
import json
import logging
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI

from dsh.contracts import HarnessError

from . import node
from .scopes import Plane

logger = logging.getLogger("dsh.plugins")

try:
    from .connectors import CATALOG
except ImportError:
    CATALOG = {}  # A distribution may omit the optional connector adapters.


__all__ = [
    "PluginManifest",
    "PluginRecord",
    "PluginRegistry",
    "convert_official_dsh_plugin",
    "load_builtin_manifests",
]

STATE_FILENAME = "plugins-state.json"
MANIFEST_FILENAME = "dsh-plugin.json"

_DSH_CONTEXT_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024">'
    '<path d="M899.984 19.873h-3.452c-26.123 0-47.296 21.172-47.296 47.296v888.508c0 26.127 21.173 47.298 47.296 47.298h3.452c26.119 0 47.297-21.171 47.297-47.298V67.169c0-26.124-21.177-47.296-47.297-47.296z" fill="#4A5699"/>'
    '<path d="M132.643 19.873h-3.449c-26.12 0-47.296 21.172-47.296 47.296v888.508c0 26.127 21.177 47.298 47.296 47.298h3.449c26.123 0 47.299-21.171 47.299-47.298V67.169c0-26.124-21.176-47.296-47.299-47.296z" fill="#C45FA0"/>'
    '<path d="M899.463 19.873H129.194c-26.12 0-47.296 21.172-47.296 47.296v3.377c0 26.12 21.177 47.299 47.296 47.299h770.269c26.123 0 47.296-21.179 47.296-47.299v-3.377c0-26.124-21.173-47.296-47.296-47.296z" fill="#6277BA"/>'
    '<path d="M899.463 905.006H129.194c-26.12 0-47.296 21.17-47.296 47.29v3.381c0 26.127 21.177 47.298 47.296 47.298h770.269c26.123 0 47.296-21.171 47.296-47.298v-3.381c0-26.12-21.173-47.29-47.296-47.29z" fill="#C45FA0"/>'
    '<path d="M717.962 543.153H542.047c-26.121 0-47.298 21.175-47.298 47.297v3.724c0 26.123 21.177 47.293 47.298 47.293h175.915c26.121 0 47.297-21.17 47.297-47.293v-3.724c0-26.122-21.176-47.297-47.297-47.297z" fill="#E5594F"/>'
    '<path d="M689.268 198.849H513.355c-26.122 0-47.298 21.175-47.298 47.297v3.722c0 26.12 21.176 47.297 47.298 47.297h175.912c26.122 0 47.298-21.177 47.298-47.297v-3.722c0-26.122-21.175-47.297-47.297-47.297z" fill="#F0D043"/>'
    '<path d="M757.789 353.081H261.17c-26.121 0-47.297 21.172-47.297 47.296v3.377c0 26.121 21.177 47.299 47.297 47.299h496.619c26.121 0 47.296-21.178 47.296-47.299v-3.377c0-26.125-21.175-47.296-47.296-47.296z" fill="#E5594F"/>'
    '<path d="M762.638 726.225h-496.62c-26.12 0-47.294 21.18-47.294 47.301v3.377c0 26.12 21.174 47.3 47.294 47.3h496.62c26.122 0 47.296-21.18 47.296-47.3v-3.377c0-26.122-21.174-47.301-47.296-47.301z" fill="#6277BA"/>'
    '<path d="M355.734 543.328H281.41c-26.122 0-47.297 21.17-47.297 47.293v3.378c0 26.118 21.175 47.297 47.297 47.297h74.324c26.123 0 47.296-21.179 47.296-47.297v-3.378c0-26.123-21.174-47.293-47.296-47.293z" fill="#F39A2B"/>'
    '<path d="M334.85 248.006m-48.986 0a48.986 48.986 0 1 0 97.972 0 48.986 48.986 0 1 0-97.972 0Z" fill="#F39A2B"/>'
    "</svg>"
)


@dataclass
class PluginManifest:
    """Declarative metadata + UI slot contributions for one DSH-Py plugin."""

    id: str
    name: str
    version: str = "0.1.0"
    author: str = ""
    homepage: str = ""
    description: str = ""
    origin: str = "adapted"  # "adapted" | "local" | "converted"
    iconSvg: str = ""
    agentPreset: str = ""
    backendEntry: str = ""
    uiEntry: str = ""  # Optional relative HTML/JS file inside plugin dir for iframe/ESM UI
    sidebarPanels: list[dict[str, Any]] = field(default_factory=list)
    conversationViews: list[dict[str, Any]] = field(default_factory=list)
    dockTabs: list[dict[str, Any]] = field(default_factory=list)
    slashCommands: list[dict[str, Any]] = field(default_factory=list)
    settingsSchema: list[dict[str, Any]] = field(default_factory=list)
    defaultConfig: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "author": self.author,
            "homepage": self.homepage,
            "description": self.description,
            "origin": self.origin,
            "iconSvg": self.iconSvg,
            "agentPreset": self.agentPreset,
            "backendEntry": self.backendEntry,
            "uiEntry": self.uiEntry,
            "sidebarPanels": self.sidebarPanels,
            "conversationViews": self.conversationViews,
            "dockTabs": self.dockTabs,
            "slashCommands": self.slashCommands,
            "settingsSchema": self.settingsSchema,
            "defaultConfig": self.defaultConfig,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, default_origin: str = "local") -> "PluginManifest":
        if not isinstance(raw, dict):
            raise ValueError("插件清单必须是对象。")
        pid = str(raw.get("id") or "").strip()
        if not pid or pid in (".", "..") or "/" in pid or chr(92) in pid:
            raise ValueError("Plugin manifest missing required field 'id'")
        return cls(
            id=pid,
            name=str(raw.get("name") or pid),
            version=str(raw.get("version") or "0.1.0"),
            author=str(raw.get("author") or ""),
            homepage=str(raw.get("homepage") or ""),
            description=str(raw.get("description") or ""),
            origin=str(raw.get("origin") or default_origin),
            iconSvg=str(raw.get("iconSvg") or ""),
            agentPreset=str(raw.get("agentPreset") or ""),
            backendEntry=str(raw.get("backendEntry") or ""),
            uiEntry=str(raw.get("uiEntry") or ""),
            sidebarPanels=list(raw.get("sidebarPanels") or []),
            conversationViews=list(raw.get("conversationViews") or []),
            dockTabs=list(raw.get("dockTabs") or []),
            slashCommands=list(raw.get("slashCommands") or []),
            settingsSchema=list(raw.get("settingsSchema") or []),
            defaultConfig=dict(raw.get("defaultConfig") or {}),
        )


@dataclass
class PluginRecord:
    """Loaded runtime record for one plugin."""

    manifest: PluginManifest
    directory: Path | None
    enabled: bool = True
    config: dict[str, Any] = field(default_factory=dict)
    appliedConfig: dict[str, Any] = field(default_factory=dict)
    configApplied: bool = True
    requiresReload: bool = False
    loadError: str | None = None
    waitingFor: tuple[str, ...] = ()
    module: Any = None
    scope: Any = None
    router: APIRouter | None = None
    sub_app: FastAPI | None = None
    routePrefix: str | None = None

    @property
    def metadata_only(self) -> bool:
        """True when imported from an official Node/Cordis plugin without a Python runtime entry."""
        return self.manifest.origin == "converted" and not self.manifest.backendEntry

    @property
    def backend_loaded(self) -> bool:
        """True when a declared Python backend entry has been imported cleanly."""
        if self.manifest.backendEntry == node.ENTRY or (self.directory is None and self.manifest.id in CATALOG):
            return self.scope is not None
        return bool(self.manifest.backendEntry) and self.module is not None and self.loadError is None

    @property
    def runtime_status(self) -> str:
        """Runtime load classification: ``error``, ``metadata_only``, ``disabled``, or ``loaded``."""
        if self.loadError:
            return "error"
        if self.metadata_only:
            return "metadata_only"
        if not self.enabled and self.manifest.backendEntry:
            return "disabled"
        return "loaded"

    def to_wire(self) -> dict[str, Any]:
        return {
            **self.manifest.to_dict(),
            **({"connectorId": self.manifest.id} if self.directory is None and self.manifest.id in CATALOG else {}),
            "enabled": self.enabled,
            "config": self.config,
            "configApplied": self.configApplied,
            "requiresReload": self.requiresReload,
            "directory": str(self.directory) if self.directory else None,
            "loadError": self.loadError,
            "metadataOnly": self.metadata_only,
            "composition": ((self.module.worker.composition or {}).get("paths", [])
                            if self.scope and isinstance(self.module, node.Adapter) else []),
            "requires": (list(self.module.worker.dependencies) if self.scope and isinstance(self.module, node.Adapter)
                         else list(self.waitingFor)),
            "provides": list(self.module.worker.services) if self.scope and isinstance(self.module, node.Adapter) else [],
            "runtime": "cordis" if self.manifest.backendEntry == node.ENTRY else (
                "metadata" if self.metadata_only else "python" if self.directory else "builtin"),
            "loaded": self.runtime_status == "loaded",
            "backendLoaded": self.backend_loaded,
            "runtimeStatus": self.runtime_status,
            "routePrefix": self.routePrefix,
            "routeCount": len(self.router.routes) if self.router is not None else 0,
            "uiAssetUrl": (
                f"/api/plugins/{self.manifest.id}/ui/{self.manifest.uiEntry.lstrip('/')}"
                if self.directory and self.manifest.uiEntry
                else None
            ),
        }


def load_builtin_manifests() -> list[PluginManifest]:
    """Return built-in adapted first-party plugins."""
    return [
        PluginManifest(
            id="dsh-context",
            name="上下文 (dsh-context)",
            version="0.81.0",
            author="bowenliang123",
            homepage="https://github.com/bowenliang123/dsh-context",
            description="上下文洞察与管理插件：提供跨会话的上下文仪表盘、上下文浏览器、上下文动态、/context 命令，看清上下文的构成与演变。",
            origin="adapted",
            iconSvg=_DSH_CONTEXT_ICON_SVG,
            sidebarPanels=[
                {
                    "id": "context-insights",
                    "label": "上下文洞察",
                    "route": "/context-insights",
                    "builtinComponent": "dsh-context:overview",
                }
            ],
            conversationViews=[
                {
                    "id": "context",
                    "label": "上下文",
                    "builtinComponent": "dsh-context:session",
                },
                {
                    "id": "fleet",
                    "label": "编队",
                    "builtinComponent": "dsh-context:fleet",
                },
            ],
            dockTabs=[
                {
                    "id": "context",
                    "label": "上下文",
                    "builtinComponent": "dsh-context:dock",
                }
            ],
            slashCommands=[
                {
                    "name": "context",
                    "label": "上下文",
                    "description": "查看当前会话上下文构成、演变与浏览器",
                }
            ],
            settingsSchema=[
                {
                    "key": "defaultOverviewRange",
                    "label": "默认洞察时间范围",
                    "description": "打开左侧「上下文洞察」面板时默认展示的统计区间。",
                    "type": "select",
                    "options": [
                        {"value": "today", "label": "今天"},
                        {"value": "7d", "label": "最近 7 天"},
                        {"value": "30d", "label": "最近 30 天"},
                        {"value": "all", "label": "全部时间"},
                    ],
                },
                {
                    "key": "promptPrefix",
                    "label": "系统提示词前缀 (promptPrefix)",
                    "description": "注入在系统提示词最前方的自定义指令（留空则不注入）。",
                    "type": "textarea",
                },
                {
                    "key": "promptSuffix",
                    "label": "系统提示词后缀 (promptSuffix)",
                    "description": "附加在系统提示词末尾的自定义指令（留空则不注入）。",
                    "type": "textarea",
                },
            ],
            defaultConfig={
                "defaultOverviewRange": "7d",
                "promptPrefix": "",
                "promptSuffix": "",
            },
        )
    ]


class PluginRegistry:
    """Manages discovery, persistence, lifecycle, and dynamic loading of plugins."""

    def __init__(self, home: Path, *, state: Any = None) -> None:
        self.home = Path(home)
        self.plugins_dir = self.home / "plugins"
        self.state_path = self.home / STATE_FILENAME
        self._state: Any = state
        self.planes = {}
        self.mutations = asyncio.Lock()
        self._records: dict[str, PluginRecord] = {}
        self._persisted: dict[str, dict[str, Any]] = self._read_state()
        self.reload()

    def plane(self, preset=""):
        if preset not in self.planes:
            self.planes[preset] = Plane(self._state, preset)
        return self.planes[preset]

    def _visible_planes(self, session):
        if session is not None and not self._state._is_employee_directory(session):
            preset = self._state._session_preset(session)
            if preset and preset.allowSkills:
                yield self.plane(preset.id)
            if preset is None or preset.allowSkills:
                yield self.plane()

    async def load_skill(self, name, session):
        for plane in self._visible_planes(session):
            worker = plane.skills.get(name)
            if worker:
                value = await asyncio.to_thread(worker.request, dict(op="skill", name=name), 6)
                if worker.closed:
                    raise HarnessError("技能已卸载。", "PLUGIN_CLOSED")
                return value
        return None

    def bind_state(self, state: Any) -> None:
        """Bind the live ``AppState`` and activate enabled plugins that declare ``apply``."""
        self._state = state
        for rec in self._records.values():
            if rec.enabled and rec.loadError is None and rec.scope is None and rec.module is not None:
                self._activate_record(rec)

    def dispose_all(self) -> None:
        """Dispose all active plugin child scopes cleanly on shutdown."""
        for rec in list(self._records.values()):
            self._deactivate_record(rec)

    def _read_state(self) -> dict[str, dict[str, Any]]:
        if not self.state_path.is_file():
            return {}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {k: v for k, v in raw.items() if isinstance(v, dict) and isinstance(v.get("config", {}), dict)}

    def _write_state(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._persisted, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_path)

    def reload(self) -> list[PluginRecord]:
        """Re-scan built-in adapted plugins and ``<home>/plugins/*/dsh-plugin.json``."""
        self._persisted = self._read_state()
        kept = {}
        for key, rec in self._records.items():
            saved = self._persisted.get(key, {})
            if (key in CATALOG and rec.directory is None and isinstance(saved, dict) and saved.get("installed")
                    and isinstance(saved.get("config", {}), dict)
                    and not rec.loadError and rec.enabled == saved.get("enabled", True)
                    and rec.config == {**rec.manifest.defaultConfig, **saved.get("config", {})}):
                kept[key] = rec
            else:
                self._deactivate_record(rec)
        records: dict[str, PluginRecord] = {}

        # 1. Built-in adapted plugins (e.g., dsh-context)
        from .context_insights import load_context_config

        for manifest in load_builtin_manifests():
            saved = self._persisted.get(manifest.id, {})
            if manifest.id == "dsh-context":
                ctx_cfg = load_context_config(self.home)
                enabled = bool(ctx_cfg.get("enabled", True))
                cfg = {
                    "defaultOverviewRange": ctx_cfg.get("defaultOverviewRange", "7d"),
                    "promptPrefix": ctx_cfg.get("promptPrefix", ""),
                    "promptSuffix": ctx_cfg.get("promptSuffix", ""),
                }
            else:
                enabled = bool(saved.get("enabled", True))
                cfg = {**manifest.defaultConfig, **(saved.get("config") or {})}
            records[manifest.id] = PluginRecord(
                manifest=manifest,
                directory=None,
                enabled=enabled,
                config=cfg,
            )

        for key, adapter in CATALOG.items():
            saved = self._persisted.get(key, {})
            if not isinstance(saved, dict) or not saved.get("installed"):
                continue
            if key in kept:
                records[key] = kept[key]
                continue
            manifest = adapter.manifest()
            config = saved.get("config")
            rec = PluginRecord(manifest=manifest, module=adapter, directory=None,
                               enabled=bool(saved.get("enabled", True)),
                               config={**manifest.defaultConfig, **(config if isinstance(config, dict) else {})})
            self._activate_record(rec)
            records[key] = rec

        # 2. User / Agent / Converted plugins under `<home>/plugins/<id>/dsh-plugin.json`
        if self.plugins_dir.is_dir():
            for child in sorted(self.plugins_dir.iterdir()):
                if not child.is_dir() or child.resolve().parent != self.plugins_dir.resolve():
                    continue
                manifest_file = child / MANIFEST_FILENAME
                if not manifest_file.is_file():
                    continue
                try:
                    raw = json.loads(manifest_file.read_text(encoding="utf-8"))
                    manifest = PluginManifest.from_dict(raw, default_origin="local")
                except Exception as err:
                    logger.warning("skipping invalid plugin manifest %s: %s", manifest_file, err)
                    continue

                if manifest.id in records:
                    continue

                # Load inline SVG icon from file if iconSvg is blank and icon.svg exists
                if not manifest.iconSvg and (child / "icon.svg").is_file():
                    try:
                        manifest.iconSvg = (child / "icon.svg").read_text(encoding="utf-8").strip()
                    except (OSError, UnicodeError):
                        pass

                saved = self._persisted.get(manifest.id, {})
                enabled = bool(saved.get("enabled", True))
                cfg = {**manifest.defaultConfig, **(saved.get("config") or {})}
                rec = PluginRecord(
                    manifest=manifest,
                    directory=child,
                    enabled=enabled,
                    config=cfg,
                    appliedConfig=dict(cfg),
                    configApplied=True,
                    requiresReload=False,
                )
                if rec.enabled and manifest.backendEntry:
                    self._load_python_entry(rec)
                    if rec.enabled and rec.loadError is None:
                        self._activate_record(rec)
                records[manifest.id] = rec

        self._records = records
        self._restore_dependents()
        return list(records.values())

    def _attach_router(self, rec: PluginRecord, router: APIRouter) -> None:
        rec.router = router
        sub_app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
        raw_prefix = (router.prefix or "").strip()
        if raw_prefix == "/api" or raw_prefix.startswith("/api/"):
            sub_app.include_router(router)
            rec.routePrefix = raw_prefix
        else:
            base_prefix = f"/api/plugins/{rec.manifest.id}"
            sub_app.include_router(router, prefix=base_prefix)
            rec.routePrefix = f"{base_prefix}{raw_prefix}"
        rec.sub_app = sub_app

    def _load_python_entry(self, rec: PluginRecord) -> None:
        if rec.directory is None:
            return
        if rec.manifest.backendEntry == node.ENTRY:
            rec.module = node.Adapter(rec.directory, self.plane(rec.manifest.agentPreset) if self._state else None)
            return
        entry_path = (rec.directory / rec.manifest.backendEntry).resolve()
        if not entry_path.is_file() or rec.directory.resolve() not in entry_path.parents:
            rec.loadError = f"backend entry not found: {rec.manifest.backendEntry}"
            rec.enabled = False
            rec.module = None
            rec.router = None
            rec.sub_app = None
            rec.routePrefix = None
            return
        try:
            mod_name = f"dsh_ext_plugin_{re.sub(r'[^a-zA-Z0-9_]', '_', rec.manifest.id)}"
            plugin_dir_str = str(rec.directory.resolve())
            inserted_sys_path = False
            if plugin_dir_str not in sys.path:
                sys.path.insert(0, plugin_dir_str)
                inserted_sys_path = True
            try:
                spec = importlib.util.spec_from_file_location(mod_name, str(entry_path))
                if spec is None or spec.loader is None:
                    rec.loadError = "unable to build import spec"
                    rec.enabled = False
                    return
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                spec.loader.exec_module(module)
            finally:
                if inserted_sys_path and plugin_dir_str in sys.path:
                    sys.path.remove(plugin_dir_str)
            rec.module = module
            router = getattr(module, "router", None)
            if isinstance(router, APIRouter):
                self._attach_router(rec, router)
        except (Exception, SystemExit) as err:
            sys.modules.pop(mod_name, None)
            rec.loadError = str(err) or type(err).__name__
            rec.enabled = False
            rec.module = None
            rec.router = None
            rec.sub_app = None
            rec.routePrefix = None
            logger.warning("plugin %s backend load error: %s", rec.manifest.id, err)

    def _activate_record(self, rec: PluginRecord) -> None:
        """Mount a plugin's ``apply(ctx, state, config)`` into a dedicated reversible child scope."""
        if not rec.enabled or rec.loadError is not None or rec.module is None:
            return
        if self._state is None or rec.scope is not None:
            return
        apply_fn = getattr(rec.module, "apply", None)
        if not callable(apply_fn):
            return
        if isinstance(rec.module, node.Adapter):
            rec.module.plane = self.plane(rec.manifest.agentPreset)
            needs = self._persisted.get(rec.manifest.id, {}).get("requires", [])
            if not isinstance(needs, list) or not all(isinstance(k, str) for k in needs):
                rec.loadError = "插件依赖清单无效。"
                rec.enabled = False
                return
            if needs and not all(k in rec.module.plane.services for k in needs):
                rec.waitingFor = tuple(needs)
                rec.loadError = "依赖服务不可用：" + ", ".join(needs)
                rec.enabled = False
                return
        root_ctx = getattr(self._state, "ctx", None)
        if root_ctx is None or not hasattr(root_ctx, "fork"):
            return
        scope = root_ctx.fork(label=f"plugin:{rec.manifest.id}")
        try:
            params = list(inspect.signature(apply_fn).parameters.values())
            arity = len(params)
            if inspect.iscoroutinefunction(apply_fn):
                raise ValueError("Python apply 必须同步注册插件贡献")
            if arity >= 3:
                result = apply_fn(scope, self._state, dict(rec.config))
            elif arity == 2:
                result = apply_fn(scope, self._state)
            else:
                result = apply_fn(scope)
            rec.scope = scope
            rec.appliedConfig = dict(rec.config)
            rec.configApplied = True
            rec.requiresReload = False
            if isinstance(result, APIRouter):
                self._attach_router(rec, result)
            elif isinstance(result, dict) and isinstance(result.get("router"), APIRouter):
                self._attach_router(rec, result["router"])
        except (Exception, SystemExit) as err:
            scope.dispose()
            rec.scope = None
            rec.loadError = f"plugin apply failed: {err}"
            rec.enabled = False
            rec.configApplied = False
            rec.requiresReload = False
            rec.router = None
            rec.sub_app = None
            rec.routePrefix = None
            logger.exception("plugin %s apply() failed", rec.manifest.id)

    def _deactivate_record(self, rec: PluginRecord) -> None:
        """Unwind a plugin's child scope so every registered tool, listener, and gate disappears."""
        if rec.scope is not None:
            try:
                rec.scope.dispose()
            except Exception:  # noqa: BLE001 - teardown isolates each plugin
                logger.exception("plugin %s dispose failed", rec.manifest.id)
            rec.scope = None
        if rec.module is not None and callable(getattr(rec.module, "apply", None)):
            if getattr(rec.module, "router", None) is None:
                rec.router = None
                rec.sub_app = None
                rec.routePrefix = None

    def enabled_sub_apps(self) -> list[FastAPI]:
        """Return FastAPI sub-apps for all currently enabled plugins with loaded routers."""
        return [
            rec.sub_app
            for rec in self._records.values()
            if rec.enabled and rec.loadError is None and rec.sub_app is not None
        ]

    def _reap(self):
        for rec in list(self._records.values()):
            if rec.scope and isinstance(rec.module, node.Adapter):
                worker = rec.module.worker
                if worker.closed or worker.proc.poll() is not None:
                    self._deactivate_record(rec)
                    rec.enabled = False
                    rec.loadError = "Cordis 插件进程已停止，可重新启用。"
                    if any(p.closed for p in worker.dependencies.values()):
                        rec.waitingFor = tuple(worker.dependencies)
                        rec.loadError = "依赖服务不可用：" + ", ".join(worker.dependencies)

    def _restore_dependents(self):
        self._reap()
        while True:
            restored = False
            for rec in self._records.values():
                if not rec.waitingFor:
                    continue
                saved = self._persisted.get(rec.manifest.id, {})
                if not saved.get("enabled", True) or not isinstance(rec.module, node.Adapter):
                    continue
                if not all(k in rec.module.plane.services for k in rec.waitingFor):
                    continue
                rec.enabled, rec.loadError, rec.waitingFor = True, None, ()
                self._activate_record(rec)
                restored |= rec.scope is not None
            if not restored:
                break

    def prompt_sections(self, session=None):
        self._reap()
        result = []
        selected = self._state._session_preset(session) if session else None
        for rec in self._records.values():
            if selected and not selected.builtin and not rec.manifest.agentPreset:
                continue
            if rec.scope and isinstance(rec.module, node.Adapter):
                if not rec.manifest.agentPreset or rec.module.plane.accepts(session):
                    result.extend(rec.module.worker.sections)
        for plane in self._visible_planes(session):
            for name, worker in plane.skills.items():
                result.append(f"Skill {name} (use skill with this name): {worker.skills[name]}")
        return result

    def list(self) -> list[dict[str, Any]]:
        self._reap()
        return [rec.to_wire() for rec in self._records.values()]

    def get(self, plugin_id: str) -> PluginRecord | None:
        return self._records.get(plugin_id)

    def set_enabled(self, plugin_id: str, enabled: bool, *, state: Any = None) -> dict[str, Any]:
        self._reap()
        rec = self._records.get(plugin_id)
        if rec is None:
            raise KeyError(plugin_id)
        rec.enabled = bool(enabled)
        if plugin_id == "dsh-context":
            from .context_insights import apply_context_prompt_sections, save_context_config

            save_context_config(self.home, {"enabled": rec.enabled})
            if state is not None:
                apply_context_prompt_sections(state)
        else:
            if state is not None and self._state is None:
                self._state = state
            entry = self._persisted.setdefault(plugin_id, {})
            entry["enabled"] = rec.enabled
            if rec.waitingFor:
                rec.loadError, rec.waitingFor = None, ()
            self._write_state()
            if rec.enabled:
                rec.loadError = None
                if rec.module is None and rec.manifest.backendEntry:
                    self._load_python_entry(rec)
                self._activate_record(rec)
            else:
                self._deactivate_record(rec)
            self._restore_dependents()
        return rec.to_wire()

    async def configure(self, key, patch):
        self._reap()
        rec = self._records[key]
        if not self._state or not rec.enabled or rec.manifest.backendEntry != node.ENTRY:
            return self.update_config(key, patch, state=self._state)
        config = {**rec.config, **patch}
        candidate = await node.prepare(rec.directory, config, rec.module.plane)
        try:
            if not rec.enabled or rec.module.worker.closed:
                raise ValueError("原插件已停止，请先重新启用。")
            candidate.check(rec.module.plane.registry, rec.module.worker)
            old = self._persisted.get(key, {})
            self._persisted[key] = {**old, "config": config, "requires": list(candidate.dependencies)}
            try:
                self._write_state()
            except OSError:
                self._persisted[key] = old
                raise
            self._deactivate_record(rec)
            rec.module.worker = candidate
            rec.config = config
            self._activate_record(rec)
            self._restore_dependents()
            return rec.to_wire()
        except BaseException:
            candidate.close()
            raise

    def update_config(
        self, plugin_id: str, patch: dict[str, Any], *, state: Any = None
    ) -> dict[str, Any]:
        rec = self._records.get(plugin_id)
        if rec is None:
            raise KeyError(plugin_id)
        if plugin_id == "dsh-context":
            from .context_insights import apply_context_prompt_sections, save_context_config

            updated = save_context_config(self.home, patch)
            rec.enabled = bool(updated.get("enabled", True))
            rec.config = {
                "defaultOverviewRange": updated.get("defaultOverviewRange", "7d"),
                "promptPrefix": updated.get("promptPrefix", ""),
                "promptSuffix": updated.get("promptSuffix", ""),
            }
            if state is not None:
                apply_context_prompt_sections(state)
                rec.appliedConfig = dict(rec.config)
                rec.configApplied = True
                rec.requiresReload = False
            else:
                rec.configApplied = False
                rec.requiresReload = True
        else:
            if state is not None and self._state is None:
                self._state = state
            if rec.directory is None and plugin_id in CATALOG:
                CATALOG[plugin_id].server({**rec.config, **patch})
            previous = rec.config
            was_enabled = rec.enabled
            rec.config = {**previous, **patch}
            self._apply_live_config(rec)
            if was_enabled and rec.loadError and rec.directory and rec.module:
                reason = rec.loadError
                rec.config, rec.enabled, rec.loadError = previous, True, None
                self._apply_live_config(rec)
                raise ValueError(reason)
            entry = self._persisted.setdefault(plugin_id, {})
            entry["config"] = rec.config
            self._write_state()
        return rec.to_wire()

    def _apply_live_config(self, rec: PluginRecord) -> None:
        """Apply updated ``rec.config`` to a running plugin or report ``requiresReload``."""
        if not rec.enabled or not rec.manifest.backendEntry:
            rec.appliedConfig = dict(rec.config)
            rec.configApplied = True
            rec.requiresReload = False
            return

        if rec.module is None:
            self._load_python_entry(rec)
        if rec.loadError is not None or rec.module is None:
            rec.configApplied = False
            rec.requiresReload = False
            return

        on_update = getattr(rec.module, "on_config_update", None)
        if callable(on_update):
            try:
                params = list(inspect.signature(on_update).parameters.values())
                if inspect.iscoroutinefunction(on_update):
                    raise ValueError("Python 配置更新钩子必须同步执行")
                if len(params) >= 2:
                    on_update(self._state, dict(rec.config))
                else:
                    on_update(dict(rec.config))
                rec.appliedConfig = dict(rec.config)
                rec.configApplied = True
                rec.requiresReload = False
                return
            except (Exception, SystemExit) as err:
                rec.loadError = f"plugin config update failed: {err}"
                rec.configApplied = False
                rec.requiresReload = True
                logger.exception("plugin %s on_config_update() failed", rec.manifest.id)
                return

        apply_fn = getattr(rec.module, "apply", None)
        if callable(apply_fn):
            root_ctx = getattr(self._state, "ctx", None) if self._state is not None else None
            if self._state is not None and root_ctx is not None and hasattr(root_ctx, "fork"):
                self._deactivate_record(rec)
                rec.loadError = None
                self._activate_record(rec)
                return
            rec.configApplied = False
            rec.requiresReload = True
            return

        # Static router-only backend without apply()/on_config_update() cannot hot-apply config.
        rec.configApplied = False
        rec.requiresReload = True

    def uninstall(self, plugin_id: str) -> bool:
        rec = self._records.get(plugin_id)
        if rec and rec.directory is None and plugin_id in CATALOG:
            self._deactivate_record(rec)
            self._records.pop(plugin_id)
            self._persisted.pop(plugin_id, None)
            self._write_state()
            return True
        if rec is None or rec.directory is None:
            return False
        if rec.directory.resolve().parent != self.plugins_dir.resolve():
            return False
        self._deactivate_record(rec)
        self._reap()
        if rec.module and not isinstance(rec.module, node.Adapter):
            sys.modules.pop(rec.module.__name__, None)
        try:
            shutil.rmtree(rec.directory)
        except OSError:
            rec.enabled = False
            rec.loadError = "插件文件清理失败，请重试。"
            self._persisted.setdefault(plugin_id, {})["enabled"] = False
            self._write_state()
            return False
        self._records.pop(plugin_id)
        self._persisted.pop(plugin_id, None)
        self._write_state()
        return True

    def install_connector(self, key, config):
        if key not in CATALOG or key in self._records:
            raise ValueError("连接器不存在或插件 ID 已占用。")
        adapter = CATALOG[key]
        manifest = adapter.manifest()
        cfg = {**manifest.defaultConfig, **config}
        adapter.server(cfg)
        rec = PluginRecord(manifest=manifest, directory=None, module=adapter, config=cfg, enabled=True)
        self._activate_record(rec)
        if rec.loadError:
            raise ValueError(rec.loadError)
        self._persisted[key] = dict(installed=True, enabled=True, config=cfg)
        try:
            self._write_state()
        except Exception:
            self._deactivate_record(rec)
            self._persisted.pop(key)
            raise
        self._records[key] = rec
        return rec.to_wire()

    async def install(self, source_path, config, preset=""):
        if preset:
            if not self._state.presets.get(preset).builtin:
                raise ValueError("自定义预设请通过组合包管理。")
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", preset):
                raise ValueError("无效的预设 ID。")
        raw_input = source_path.strip()
        for adapter in CATALOG.values():
            if raw_input == adapter.package:
                if preset:
                    raise ValueError("内置连接器使用宿主作用域。")
                return self.install_connector(adapter.id, config)
        if not raw_input or re.match(r"^(?:https?://|ssh://|git@|github:)", raw_input, re.I):
            raise ValueError("请选择已下载的可信本地插件目录。")
        src = Path(raw_input).expanduser().resolve()
        if not src.is_dir() or src == self.plugins_dir.resolve() or src in self.plugins_dir.resolve().parents:
            raise ValueError("本地插件目录不存在或包含宿主插件目录。")
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.home, prefix=".install-") as scratch:
            stage = Path(scratch)
            if (src / MANIFEST_FILENAME).is_file():
                manifest = PluginManifest.from_dict(json.loads((src / MANIFEST_FILENAME).read_text(encoding="utf8")))
                if preset or manifest.agentPreset:
                    raise ValueError("预设安装仅支持 Cordis 包目录。")
                staged = stage / _safe_dir_name(manifest.id)
                await asyncio.to_thread(shutil.copytree, src, staged, ignore=shutil.ignore_patterns("__pycache__"))
            elif (src / "package.json").is_file():
                pkg = json.loads((src / "package.json").read_text(encoding="utf8"))
                if not isinstance(pkg, dict):
                    raise ValueError("package.json 必须是对象。")
                for adapter in CATALOG.values():
                    if adapter.package == pkg.get("name"):
                        if preset:
                            raise ValueError("内置连接器使用宿主作用域。")
                        return self.install_connector(adapter.id, config)
                manifest = await asyncio.to_thread(convert_official_dsh_plugin, src, stage)
                staged = stage / manifest.id
                if preset:
                    if manifest.agentPreset:
                        raise ValueError("组合包已声明独立预设，请选择全局安装。")
                    if manifest.backendEntry != node.ENTRY:
                        raise ValueError("缺少可运行的 Cordis 入口。")
                    manifest.agentPreset = preset
                    manifest.id += "--" + preset
                    (staged / MANIFEST_FILENAME).write_text(json.dumps(manifest.to_dict()), encoding="utf8")
                    staged = staged.rename(stage / manifest.id)
            else:
                raise ValueError("插件目录中需要 package.json 或 dsh-plugin.json。")
            pid = manifest.id
            dest = self.plugins_dir / staged.name
            if dest.exists() or pid in self._records or pid in CATALOG:
                raise ValueError("同名插件或目录已存在，请先卸载旧版本。")
            staged.rename(dest)
        cfg = {**manifest.defaultConfig, **config}
        rec = PluginRecord(manifest=manifest, directory=dest, config=cfg, appliedConfig=dict(cfg))
        try:
            if manifest.backendEntry:
                self._load_python_entry(rec)
                if self._state and isinstance(rec.module, node.Adapter):
                    rec.module.worker = await node.prepare(dest, cfg, rec.module.plane)
                self._activate_record(rec)
            if rec.loadError:
                raise ValueError(rec.loadError)
            self._persisted[pid] = dict(enabled=True, config=cfg)
            if isinstance(rec.module, node.Adapter) and rec.module.worker:
                self._persisted[pid]["requires"] = list(rec.module.worker.dependencies)
            self._write_state()
            self._records[pid] = rec
            self._restore_dependents()
            return rec.to_wire()
        except BaseException:
            self._deactivate_record(rec)
            self._persisted.pop(pid, None)
            if rec.module and not isinstance(rec.module, node.Adapter):
                sys.modules.pop(rec.module.__name__, None)
            if dest.resolve().parent == self.plugins_dir.resolve():
                shutil.rmtree(dest)
            raise

    def install_local(self, source_path: str) -> dict[str, Any]:
        """Blocking entry for scripts. HTTP callers use install()."""
        return asyncio.run(self.install(source_path, {}))

def _safe_dir_name(plugin_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", plugin_id.strip().lstrip("@")).strip("-") or "plugin"


def convert_official_dsh_plugin(source_dir: Path, plugins_root: Path) -> PluginManifest:
    """Inspect an official Node/Cordis DSH plugin directory and generate a converted ``dsh-fastapi-vue3`` plugin."""
    pkg = json.loads((source_dir / "package.json").read_text(encoding="utf-8"))
    raw_name = str(pkg.get("name") or source_dir.name)
    plugin_id = _safe_dir_name(raw_name.split("/")[-1])
    if plugin_id in (".", ".."):
        raise ValueError("无效的插件包名。")
    version = str(pkg.get("version") or "0.1.0")
    author_raw = pkg.get("author")
    author = author_raw.get("name", "") if isinstance(author_raw, dict) else str(author_raw or "")
    description = str(pkg.get("description") or "")
    homepage = str(pkg.get("homepage") or "")
    display_name = raw_name

    # Read optional zh locale metadata if present (e.g. locale/zh.json)
    for loc_rel in ("locale/zh.json", "locales/zh.json", "zh.json"):
        loc_path = source_dir / loc_rel
        if loc_path.is_file():
            try:
                loc = json.loads(loc_path.read_text(encoding="utf-8"))
                if isinstance(loc, dict):
                    if isinstance(loc.get("title"), str) and loc["title"].strip():
                        display_name = f"{loc['title'].strip()} ({plugin_id})"
                    if isinstance(loc.get("description"), str) and loc["description"].strip():
                        description = loc["description"].strip()
            except (OSError, json.JSONDecodeError):
                pass
            break

    icon_svg = ""
    if (source_dir / "icon.svg").is_file():
        try:
            icon_svg = (source_dir / "icon.svg").read_text(encoding="utf-8").strip()
        except OSError:
            pass

    dest = plugins_root / plugin_id
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.mkdir(parents=True, exist_ok=False)
    if isinstance(pkg.get("dsh"), dict) and pkg["dsh"].get("bundle"):
        info = node.compile_preset(source_dir, dest)
        manifest = PluginManifest(id=plugin_id, name=display_name, version=version, author=author,
                                  description=info["description"], origin="converted", backendEntry=node.ENTRY,
                                  agentPreset=info["id"])
        (dest / MANIFEST_FILENAME).write_text(json.dumps(manifest.to_dict()), encoding="utf8")
        return manifest
    if node.bundle(source_dir, dest, pkg):
        manifest = PluginManifest(id=plugin_id, name=display_name, version=version, author=author,
                                  description=description, origin="converted", backendEntry=node.ENTRY)
        (dest / MANIFEST_FILENAME).write_text(json.dumps(manifest.to_dict()), encoding="utf8")
        return manifest

    # Generate a read-only metadata preview page; original Node/Cordis JS entrypoints are not executed in Python.
    ui_html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>{html.escape(display_name)}</title>
  <style>
    body {{ margin: 0; padding: 24px 28px; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif; color: #111827; background: #f9fafb; }}
    .card {{ background: #fff; border: 1px solid #e5e7eb; border-radius: 12px; padding: 18px 20px; max-width: 820px; }}
    h1 {{ margin: 0 0 8px; font-size: 18px; display: flex; align-items: center; gap: 10px; }}
    .badge {{ font-size: 11px; padding: 2px 8px; border-radius: 999px; background: #fef3c7; color: #92400e; font-weight: 500; }}
    p {{ margin: 0 0 12px; font-size: 13px; color: #4b5563; line-height: 1.6; }}
    .notice {{ margin: 0 0 12px; padding: 10px 12px; border-radius: 8px; background: #fffbeb; border: 1px solid #fde68a; color: #92400e; font-size: 12px; line-height: 1.5; }}
    pre {{ background: #f3f4f6; padding: 12px; border-radius: 8px; font-size: 12px; overflow-x: auto; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{html.escape(display_name)} <span class="badge">v{html.escape(version)} · 仅导入元数据</span></h1>
    <div class="notice">当前仅导入了官方插件的元数据与预览页，原始 Node/Cordis JS 入口未在 Python 运行时中加载。如需启用后端路由或工具能力，请在插件目录补充 <code>backendEntry</code>（Python 入口）。</div>
    <p>{html.escape(description) or "已从官方 DSH 插件目录导入元数据与预览页。"}</p>
    <pre id="meta">正在读取当前会话信息…</pre>
  </div>
  <script>
    const params = new URLSearchParams(location.search);
    const sid = params.get('sessionId') || '';
    document.getElementById('meta').textContent = JSON.stringify({{
      pluginId: {json.dumps(plugin_id)},
      sourcePackage: {json.dumps(raw_name).replace("<", chr(92)+"u003c")},
      version: {json.dumps(version).replace("<", chr(92)+"u003c")},
      runtimeStatus: "metadata_only",
      metadataOnly: true,
      sessionId: sid || '(全局视图)',
    }}, null, 2);
  </script>
</body>
</html>
"""
    (dest / "ui.html").write_text(ui_html, encoding="utf-8")

    manifest = PluginManifest(
        id=plugin_id,
        name=display_name,
        version=version,
        author=author,
        homepage=homepage,
        description=description or f"从官方 DSH 插件 {raw_name} 导入元数据（未加载原始 JS 入口）。",
        origin="converted",
        iconSvg=icon_svg,
        uiEntry="ui.html",
        conversationViews=[
            {
                "id": f"plugin:{plugin_id}",
                "label": plugin_id,
                "uiEntry": "ui.html",
            }
        ],
        sidebarPanels=[],
        dockTabs=[],
        slashCommands=[],
        settingsSchema=[],
        defaultConfig={},
    )
    (dest / MANIFEST_FILENAME).write_text(
        json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if icon_svg:
        (dest / "icon.svg").write_text(icon_svg, encoding="utf-8")
    return manifest
