"""First-class native plugin adapters for ``dsh-fastapi-vue3``."""

from .context_insights import (
    DEFAULT_CONTEXT_CONFIG,
    apply_context_prompt_sections,
    build_context_overview,
    build_session_context_detail,
    load_context_config,
    save_context_config,
)

__all__ = [
    "DEFAULT_CONTEXT_CONFIG",
    "apply_context_prompt_sections",
    "build_context_overview",
    "build_session_context_detail",
    "load_context_config",
    "save_context_config",
]
