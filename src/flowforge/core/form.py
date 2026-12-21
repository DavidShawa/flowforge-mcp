import operator
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date
from typing import Any

from flowforge.core.definition import Condition, FormField, Scalar, is_number
from flowforge.core.errors import DomainError, ErrorCode

MAX_LISTED = 10

# ISO dates order the same as text and as dates, so they need no entry of their own.
_OPERATORS: Mapping[str, Callable[[Any, Any], bool]] = {
    "eq": operator.eq,
    "ne": operator.ne,
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
    "in": lambda value, allowed: value in allowed,
}


def parse_form(fields: Sequence[FormField], raw: Mapping[str, Any]) -> dict[str, Scalar]:
    """Check submitted data against the form. Raises INVALID_INPUT with `details.issues`."""
    form: dict[str, Scalar] = {}
    problems: list[tuple[str, str]] = []
    for field in fields:
        value = raw.get(field.name)
        if value is None:
            if field.required:
                problems.append((field.name, "This field is required."))
        elif expected := mismatch(field, value):
            problems.append((field.name, f"Expected {expected}."))
        elif field.min is not None and value < field.min:
            problems.append((field.name, f"Expected {field.min} or more."))
        else:
            form[field.name] = value

    known = {field.name for field in fields}
    problems += [(name, "The form has no such field.") for name in raw if name not in known]
    if problems:
        raise DomainError(
            ErrorCode.INVALID_INPUT,
            "The form data is not valid, so nothing was changed. details.issues lists every "
            "problem. Get the right values from the user, then call this tool again with the whole "
            "form.",
            {"issues": [{"path": path, "message": message} for path, message in problems]},
        )
    return form


def holds(condition: Condition, form: Mapping[str, Scalar]) -> bool:
    """Evaluate a condition. A condition on a field the applicant left out is false."""
    if condition.field not in form:
        return False
    return _OPERATORS[condition.op](form[condition.field], condition.value)


def mismatch(field: FormField, value: Any) -> str | None:
    """Describe what the field expects, or return None when the value fits."""
    match field.type:
        case "string":
            return None if isinstance(value, str) else "a string"
        case "number":
            return None if is_number(value) else "a finite number"
        case "boolean":
            return None if isinstance(value, bool) else "true or false"
        case "date":
            return None if _is_date(value) else "a calendar date as YYYY-MM-DD"
        case "enum":
            options = field.options or []
            return None if value in options else f"one of: {listed(options)}"


def listed(items: Iterable[str], separator: str = ", ") -> str:
    """Join items for a message, which stays short however many there are."""
    every = list(items)
    more = len(every) - MAX_LISTED
    shown = every if more <= 0 else [*every[:MAX_LISTED], f"and {more} more"]
    return separator.join(shown) or "none"


def _is_date(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        # fromisoformat also accepts 20260131 and 2026-W05-6. Only YYYY-MM-DD survives the trip.
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False
