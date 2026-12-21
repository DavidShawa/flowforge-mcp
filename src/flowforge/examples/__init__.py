import json
from importlib.resources import files
from typing import Any


def load_example(key: str) -> dict[str, Any]:
    """Raw JSON of an example definition: `purchase_approval` or `equipment_request`."""
    raw: dict[str, Any] = json.loads(files(__name__).joinpath(f"{key}.json").read_text("utf-8"))
    return raw
