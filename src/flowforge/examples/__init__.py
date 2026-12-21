import json
from importlib.resources import files
from typing import Any


def load_example(key: str) -> dict[str, Any]:
    """Raw JSON of the example definition with this key.

    The demo has the agent write `purchase_approval` and `equipment_request` itself, so the tools
    only show `supplier_onboarding`.
    """
    raw: dict[str, Any] = json.loads(files(__name__).joinpath(f"{key}.json").read_text("utf-8"))
    return raw
