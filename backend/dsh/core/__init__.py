"""Core domain layer: sessions, surface folding, inbox, agent, and prompting.

The modules here own the conversation model the HTTP layer projects onto the
wire. Everything is derived from the append-only session log; nothing in this
package talks to a network or a database.
"""

from __future__ import annotations

__all__ = [
    "agent",
    "agent_loop",
    "inbox",
    "session",
    "surface",
    "system_prompt",
]
