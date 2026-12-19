"""Registry of supported websites, in the spirit of gallery-dl's extractor modules.

To add a website: create supportedsites/<name>.py with a module level SITE, add "<name>" to ENABLED below and add
a row to docs/supportedsites.md.
"""
from __future__ import annotations

from importlib import import_module

from bot.src.supportedsites.common import Site, Subscription

ENABLED = ["twitter", "danbooru"]
SITES: list[Site] = [import_module(f"{__name__}.{name}").SITE for name in ENABLED]


def get_site(category: str) -> Site:
    for site in SITES:
        if site.category == category:
            return site
    raise KeyError(category)


def match_site(text: str) -> tuple[Site, Subscription] | None:
    """The site that owns this link or handle, with the normalised subscription.

    Returns None when no site recognises the text. A site that recognises it but finds it invalid
    raises ValueError with a message for the user.
    """
    for site in SITES:
        subscription = site.parse(text)
        if subscription is not None:
            return site, subscription
    return None


def supported_labels() -> str:
    return ", ".join(site.label for site in SITES)
