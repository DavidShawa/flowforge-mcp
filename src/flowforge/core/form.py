from collections.abc import Mapping, Sequence
from typing import Any

from flowforge.core.definition import Condition, FormField, Scalar


def parse_form(fields: Sequence[FormField], raw: Mapping[str, Any]) -> dict[str, Scalar]:
    """Check submitted data against the form. Raises INVALID_INPUT with `details.issues`."""
    raise NotImplementedError


def holds(condition: Condition, form: Mapping[str, Scalar]) -> bool:
    """Evaluate a condition. A condition on a field the applicant left out is false."""
    raise NotImplementedError
