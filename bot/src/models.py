"""Small data classes shared by the sender and the site adapters."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Prepared:
    """One post ready to send: downloaded media in order, then the text message(s)."""
    media: list = field(default_factory=list)     # list of (kind, Path)
    messages: list = field(default_factory=list)  # HTML strings
    link_preview: bool = False                    # True lets Telegram build a preview of the link in the text
