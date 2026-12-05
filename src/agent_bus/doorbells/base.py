"""Base doorbell interface and structured delivery result."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass
class DoorbellResult:
    """Outcome of one delivery attempt.

    ok      : the message reached the recipient's inbox/doorbell (durable).
    pushed  : an active wakeup was injected into a live runtime.
    method  : which transport actually ran ("uds", "fifo", "file", ...).
    error   : human-readable failure reason, if any.
    """

    ok: bool
    pushed: bool
    method: str
    error: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "pushed": self.pushed,
            "method": self.method,
            "error": self.error,
        }


class BaseDoorbell(ABC):
    @abstractmethod
    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        """Deliver a message and optionally wake the target runtime."""
        raise NotImplementedError
