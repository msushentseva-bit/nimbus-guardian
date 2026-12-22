"""Knowledge base and runbook retrieval package for Nimbus Connect Guardian."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.knowledge.runbook_retriever import (
        RetrievedChunk,
        RunbookRetriever,
        get_default_retriever,
    )

__all__ = ["RetrievedChunk", "RunbookRetriever", "get_default_retriever"]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from app.knowledge import runbook_retriever

        return getattr(runbook_retriever, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
