"""Interactive slash command registry and dispatcher."""

from .slash import CommandHandler, SlashCommandEntry, SlashCommandRegistry

__all__ = [
    "CommandHandler",
    "SlashCommandEntry",
    "SlashCommandRegistry",
]
