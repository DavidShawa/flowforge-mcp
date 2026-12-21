"""Definitions that several test files build on."""

from typing import Any

from flowforge.core.definition import Scalar
from flowforge.examples import load_example

PURCHASE = "purchase_approval"


def purchase(threshold: Scalar = 5000, *, countersigned: bool = False) -> dict[str, Any]:
    """Above the threshold, finance reviews it after the manager: one of them, or every one."""
    definition = load_example(PURCHASE)
    [conditional] = [flow for flow in definition["flows"] if "condition" in flow]
    conditional["condition"]["value"] = threshold
    if countersigned:
        [finance] = [node for node in definition["nodes"] if node["id"] == "finance_review"]
        finance["completion"] = "all"
    return definition
