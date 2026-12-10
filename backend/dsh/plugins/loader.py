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

import importlib.util
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import APIRouter

logger = logging.getLogger("dsh.plugins")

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
        pid = str(raw.get("id") or "").strip()
        if not pid:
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
    loadError: str | None = None
    router: APIRouter | None = None

    def to_wire(self) -> dict[str, Any]:
        return {
            **self.manifest.to_dict(),
            "enabled": self.enabled,
            "config": self.config,
            "directory": str(self.directory) if self.directory else None,
            "loadError": self.loadError,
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

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self.plugins_dir = self.home / "plugins"
        self.state_path = self.home / STATE_FILENAME
        self._records: dict[str, PluginRecord] = {}
        self._persisted: dict[str, dict[str, Any]] = self._read_state()
        self.reload()

    def _read_state(self) -> dict[str, dict[str, Any]]:
        if not self.state_path.is_file():
            return {}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _write_state(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._persisted, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_path)

    def reload(self) -> list[PluginRecord]:
        """Re-scan built-in adapted plugins and ``<home>/plugins/*/dsh-plugin.json``."""
        self._persisted = self._read_state()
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

        # 2. User / Agent / Converted plugins under `<home>/plugins/<id>/dsh-plugin.json`
        if self.plugins_dir.is_dir():
            for child in sorted(self.plugins_dir.iterdir()):
                if not child.is_dir():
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

                # Load inline SVG icon from file if iconSvg is blank and icon.svg exists
                if not manifest.iconSvg and (child / "icon.svg").is_file():
                    try:
                        manifest.iconSvg = (child / "icon.svg").read_text(encoding="utf-8").strip()
                    except OSError:
                        pass

                saved = self._persisted.get(manifest.id, {})
                enabled = bool(saved.get("enabled", True))
                cfg = {**manifest.defaultConfig, **(saved.get("config") or {})}
                rec = PluginRecord(
                    manifest=manifest,
                    directory=child,
                    enabled=enabled,
                    config=cfg,
                )
                if manifest.backendEntry:
                    self._load_python_entry(rec)
                records[manifest.id] = rec

        self._records = records
        return list(records.values())

    def _load_python_entry(self, rec: PluginRecord) -> None:
        if rec.directory is None:
            return
        entry_path = (rec.directory / rec.manifest.backendEntry).resolve()
        if not entry_path.is_file() or rec.directory.resolve() not in entry_path.parents:
            rec.loadError = f"backend entry not found: {rec.manifest.backendEntry}"
            return
        try:
            mod_name = f"dsh_ext_plugin_{re.sub(r'[^a-zA-Z0-9_]', '_', rec.manifest.id)}"
            spec = importlib.util.spec_from_file_location(mod_name, str(entry_path))
            if spec is None or spec.loader is None:
                rec.loadError = "unable to build import spec"
                return
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            router = getattr(module, "router", None)
            if isinstance(router, APIRouter):
                rec.router = router
        except Exception as err:
            rec.loadError = str(err)
            logger.warning("plugin %s backend load error: %s", rec.manifest.id, err)

    def list(self) -> list[dict[str, Any]]:
        return [rec.to_wire() for rec in self._records.values()]

    def get(self, plugin_id: str) -> PluginRecord | None:
        return self._records.get(plugin_id)

    def set_enabled(self, plugin_id: str, enabled: bool, *, state: Any = None) -> dict[str, Any]:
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
            entry = self._persisted.setdefault(plugin_id, {})
            entry["enabled"] = rec.enabled
            self._write_state()
        return rec.to_wire()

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
        else:
            rec.config = {**rec.config, **patch}
            entry = self._persisted.setdefault(plugin_id, {})
            entry["config"] = rec.config
            self._write_state()
        return rec.to_wire()

    def uninstall(self, plugin_id: str) -> bool:
        rec = self._records.get(plugin_id)
        if rec is None or rec.directory is None:
            return False
        shutil.rmtree(rec.directory, ignore_errors=True)
        self._persisted.pop(plugin_id, None)
        self._write_state()
        self.reload()
        return True

    def install_local(self, source_path: str) -> dict[str, Any]:
        """Install a native ``dsh-plugin.json`` plugin OR convert an official Node/Cordis DSH plugin directory."""
        src = Path(source_path).expanduser().resolve()
        if not src.is_dir():
            raise ValueError(f"目录不存在：{src}")

        if (src / MANIFEST_FILENAME).is_file():
            raw = json.loads((src / MANIFEST_FILENAME).read_text(encoding="utf-8"))
            manifest = PluginManifest.from_dict(raw, default_origin="local")
            dest = self.plugins_dir / _safe_dir_name(manifest.id)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(src, dest)
            self.reload()
            rec = self._records.get(manifest.id)
            if rec is None:
                raise RuntimeError("插件安装后未能加载")
            return rec.to_wire()

        if (src / "package.json").is_file():
            converted = convert_official_dsh_plugin(src, self.plugins_dir)
            self.reload()
            rec = self._records.get(converted.id)
            if rec is None:
                raise RuntimeError("转换后的插件未能加载")
            return rec.to_wire()

        raise ValueError(
            "目录中未找到 dsh-plugin.json（原生插件）或 package.json（官方 DSH 插件）。"
        )


def _safe_dir_name(plugin_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", plugin_id.strip().lstrip("@")).strip("-") or "plugin"


def convert_official_dsh_plugin(source_dir: Path, plugins_root: Path) -> PluginManifest:
    """Inspect an official Node/Cordis DSH plugin directory and generate a converted ``dsh-fastapi-vue3`` plugin."""
    pkg = json.loads((source_dir / "package.json").read_text(encoding="utf-8"))
    raw_name = str(pkg.get("name") or source_dir.name)
    plugin_id = _safe_dir_name(raw_name.split("/")[-1])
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
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)

    # Generate an interactive HTML UI page that reads live session & plugin data via `/api`
    ui_html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>{display_name}</title>
  <style>
    body {{ margin: 0; padding: 24px 28px; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif; color: #111827; background: #f9fafb; }}
    .card {{ background: #fff; border: 1px solid #e5e7eb; border-radius: 12px; padding: 18px 20px; max-width: 820px; }}
    h1 {{ margin: 0 0 8px; font-size: 18px; display: flex; align-items: center; gap: 10px; }}
    .badge {{ font-size: 11px; padding: 2px 8px; border-radius: 999px; background: #eef2ff; color: #4338ca; font-weight: 500; }}
    p {{ margin: 0 0 12px; font-size: 13px; color: #4b5563; line-height: 1.6; }}
    pre {{ background: #f3f4f6; padding: 12px; border-radius: 8px; font-size: 12px; overflow-x: auto; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{display_name} <span class="badge">v{version} · 已转换</span></h1>
    <p>{description or "已从官方 DSH 插件目录导入并生成兼容清单。可在创造模式下让 Agent 继续完善其自定义逻辑与界面。"}</p>
    <pre id="meta">正在读取当前会话信息…</pre>
  </div>
  <script>
    const params = new URLSearchParams(location.search);
    const sid = params.get('sessionId') || '';
    document.getElementById('meta').textContent = JSON.stringify({{
      pluginId: {json.dumps(plugin_id)},
      sourcePackage: {json.dumps(raw_name)},
      version: {json.dumps(version)},
      sessionId: sid || '(全局视图)',
      pluginDir: {json.dumps(str(dest))},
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
        description=description or f"从官方 DSH 插件 {raw_name} 转换导入。",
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
