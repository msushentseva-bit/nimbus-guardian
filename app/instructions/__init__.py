"""Versioned system instructions for the Guardian coordinator and specialists."""

from app.instructions.coordinator import COORDINATOR_INSTRUCTION
from app.instructions.specialists import (
    OFFERS_AGENT_INSTRUCTION,
    SUPPORT_AGENT_INSTRUCTION,
)

__all__ = [
    "COORDINATOR_INSTRUCTION",
    "OFFERS_AGENT_INSTRUCTION",
    "SUPPORT_AGENT_INSTRUCTION",
]
