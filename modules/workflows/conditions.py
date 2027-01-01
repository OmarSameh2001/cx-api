"""Which way a condition node goes (E3.3)."""

from dataclasses import dataclass
from typing import Any, Optional

from common.services.rules import evaluate, truthy

from .context import with_links
from .document import ConditionNode


@dataclass(frozen=True)
class Choice:
    port: str  # the port to leave by
    branch_index: Optional[int] = None  # None: no branch held, "default"


def choose(node: ConditionNode, data: dict[str, Any]) -> Choice:
    """The first branch, in order, whose rule holds. A missing answer reads as
    null, so it never fails: the rule just doesn't hold, or tests for it."""
    for i, branch in enumerate(node.config.branches):
        if branch.when is not None and truthy(evaluate(with_links(branch.when), data)):
            return Choice(branch.id, i)
    return Choice("default")
