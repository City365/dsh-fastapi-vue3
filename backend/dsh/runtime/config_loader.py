"""Layered profile/bundle/patch composition matching ``cordis.patch.yml`` semantics.

Applies ordered patch layers over an empty entry list:
- ``{"insert": [row, ...]}`` appends new rows;
- ``{"id": "<rowId>", ...}`` replaces the targeted row's config/disabled state;
- Last write wins per row ``id``; disabled rows stay present with ``disabled=True``
  so a later overlay cannot accidentally re-enable an omitted base row.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any


@dataclass
class PluginRow:
    """One declarative plugin entry inside a composed profile tree."""

    id: str
    name: str
    config: dict[str, Any] = field(default_factory=dict)
    disabled: bool = False
    inject: list[str] = field(default_factory=list)
    isolate: list[str] = field(default_factory=list)
    plugins: list["PluginRow"] = field(default_factory=list)


def apply_patch_layers(layers: list[list[dict[str, Any]]]) -> list[PluginRow]:
    """Compose ordered patch layers into a flat list of resolved :class:`PluginRow`s.

    :param layers: ordered list of patch documents (base bundle → mode bundle →
        profile patch → home patch → CLI overlays).
    :returns: resolved rows in insertion order.
    """
    order: list[str] = []
    by_id: dict[str, PluginRow] = {}

    def apply_item(item: dict[str, Any]) -> None:
        if "insert" in item and isinstance(item["insert"], list):
            for raw in item["insert"]:
                if not isinstance(raw, dict):
                    continue
                row_id = str(raw.get("id") or "")
                name = str(raw.get("name") or "")
                if not row_id or not name:
                    continue
                row = PluginRow(
                    id=row_id,
                    name=name,
                    config=deepcopy(raw.get("config")) if isinstance(raw.get("config"), dict) else {},
                    disabled=bool(raw.get("disabled", False)),
                    inject=list(raw.get("inject") or []),
                    isolate=list(raw.get("isolate") or []),
                )
                if row_id not in by_id:
                    order.append(row_id)
                by_id[row_id] = row
            return

        target_id = item.get("id")
        if not isinstance(target_id, str) or target_id not in by_id:
            return
        existing = by_id[target_id]
        if "name" in item and isinstance(item["name"], str):
            existing.name = item["name"]
        if "disabled" in item:
            existing.disabled = bool(item["disabled"])
        if "config" in item and isinstance(item["config"], dict):
            # Matches TS patch semantics: replaces the whole config dict.
            existing.config = deepcopy(item["config"])
        if "inject" in item and isinstance(item["inject"], list):
            existing.inject = list(item["inject"])

    for layer in layers:
        for item in layer:
            if isinstance(item, dict):
                apply_item(item)

    return [by_id[row_id] for row_id in order]
