"""Find the adapter that parses a source, by the name a run manifest records."""

from __future__ import annotations

from typing import Callable, Dict, Optional

from scrapingstore.sources.base import SourceAdapter
from scrapingstore.sources.itch import ItchFeedAdapter
from scrapingstore.sources.mock_market import MockMarketAdapter
from scrapingstore.sources.oxylabs import OxylabsAdapter
from scrapingstore.sources.recipe import JsonLdAdapter

ADAPTERS: Dict[str, Callable[[], SourceAdapter]] = {
    "oxylabs": OxylabsAdapter,
    "jsonld": JsonLdAdapter,
    "itch": ItchFeedAdapter,
    "mock_market": MockMarketAdapter,
}


def adapter_for_source(source_name: Optional[str]) -> SourceAdapter:
    """The adapter that collected a run, so `reparse` reads its archive the same way.

    Manifests written before source names were recorded default to the sandbox adapter. A
    name this build does not know (a TOML recipe, say) is an error rather than a guess.
    """
    if not source_name:
        return OxylabsAdapter()
    factory = ADAPTERS.get(source_name)
    if factory is None:
        known = ", ".join(sorted(ADAPTERS))
        raise ValueError(
            f"run was collected with source {source_name!r}, which reparse cannot rebuild "
            f"(known sources: {known})"
        )
    return factory()
