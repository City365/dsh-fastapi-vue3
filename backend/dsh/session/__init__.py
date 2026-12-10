"""Session persistence backends.

The port ships one backend, :class:`~dsh.session.persistence_jsonl.JsonlSessionStore`,
which stores each session as ``header.json`` plus a ``session.v4.jsonl`` log.
"""

from __future__ import annotations

from dsh.session.persistence_jsonl import JsonlSessionStore

__all__ = ["JsonlSessionStore"]
