from typing import Any

import pytest

from flowforge.core.definition import Condition, FormField
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.form import holds, parse_form

VALID: dict[str, list[Any]] = {
    "string": ["laptop", ""],
    "number": [0, -3, 12.5, 10**400],
    "boolean": [True, False],
    "date": ["2026-12-31", "2028-02-29"],
    "enum": ["red", "blue"],
}
INVALID: dict[str, list[Any]] = {
    "string": [5, True, ["laptop"]],
    "number": ["5", True, False, float("nan"), float("inf"), float("-inf")],
    "boolean": [0, 1, "true"],
    "date": [
        "2026-02-30",
        "2027-02-29",
        "2026-1-5",
        "20260105",
        "2026-W01-1",
        "2026-01-05T00:00:00",
        "tomorrow",
        "",
        20260105,
    ],
    "enum": ["green", "RED", "", 1, ["red"]],
}


def field(type_: str, *, name: str = "x", required: bool = True) -> FormField:
    options = ["red", "blue"] if type_ == "enum" else None
    return FormField.model_validate(
        {"name": name, "type": type_, "required": required, "options": options}
    )


def issue_paths(fields: list[FormField], raw: dict[str, Any]) -> list[str]:
    with pytest.raises(DomainError) as caught:
        parse_form(fields, raw)
    assert caught.value.code is ErrorCode.INVALID_INPUT
    assert caught.value.details is not None
    issues = caught.value.details["issues"]
    assert all(issue.keys() == {"path", "message"} and issue["message"] for issue in issues)
    return sorted(issue["path"] for issue in issues)


@pytest.mark.parametrize(("type_", "value"), [(t, v) for t, vs in VALID.items() for v in vs])
def test_a_fitting_value_is_kept_as_submitted(type_: str, value: Any) -> None:
    parsed = parse_form([field(type_)], {"x": value})
    assert parsed == {"x": value}
    assert type(parsed["x"]) is type(value)


@pytest.mark.parametrize(("type_", "value"), [(t, v) for t, vs in INVALID.items() for v in vs])
def test_a_value_of_the_wrong_type_is_an_issue(type_: str, value: Any) -> None:
    assert issue_paths([field(type_)], {"x": value}) == ["x"]


def test_every_problem_is_reported_at_once() -> None:
    fields = [
        field("string", name="item"),
        field("number", name="amount"),
        field("date", name="needed_by", required=False),
        field("enum", name="colour"),
    ]
    raw = {"amount": "many", "needed_by": "soon", "colour": "red", "extra": 1}
    assert issue_paths(fields, raw) == ["amount", "extra", "item", "needed_by"]


@pytest.mark.parametrize("raw", [{}, {"x": None}])
def test_a_field_without_a_value_is_an_issue_only_when_required(raw: dict[str, Any]) -> None:
    assert issue_paths([field("number")], raw) == ["x"]
    assert parse_form([field("number", required=False)], raw) == {}


@pytest.mark.parametrize(
    ("op", "below", "same", "above"),
    [
        ("eq", False, True, False),
        ("ne", True, False, True),
        ("gt", False, False, True),
        ("gte", False, True, True),
        ("lt", True, False, False),
        ("lte", True, True, False),
    ],
)
@pytest.mark.parametrize(
    ("value", "low", "high"),
    [(5000, 4999.99, 5000.01), ("2026-10-01", "2026-09-30", "2027-01-01")],
)
def test_comparison_operators(
    op: str, below: bool, same: bool, above: bool, value: Any, low: Any, high: Any
) -> None:
    condition = Condition.model_validate({"field": "x", "op": op, "value": value})
    assert [holds(condition, {"x": x}) for x in (low, value, high)] == [below, same, above]


def test_in_holds_for_listed_values_only() -> None:
    condition = Condition(field="x", op="in", value=["red", "blue"])
    assert holds(condition, {"x": "blue"})
    assert not holds(condition, {"x": "green"})


@pytest.mark.parametrize("op", ["eq", "ne", "gt", "gte", "lt", "lte", "in"])
def test_a_condition_on_an_absent_field_is_false(op: str) -> None:
    value = [1] if op == "in" else 1
    condition = Condition.model_validate({"field": "x", "op": op, "value": value})
    assert not holds(condition, {"y": 1})


@pytest.mark.parametrize(
    ("minimum", "accepted", "refused"),
    [(0.01, [0.01, 5, 10**400], [0, -3, 0.009, -(10**400)]), (-2, [-2, 0], [-2.5]), (0, [0], [-1])],
)
def test_a_number_below_the_minimum_is_an_issue(
    minimum: float, accepted: list[Any], refused: list[Any]
) -> None:
    limited = FormField(name="x", type="number", min=minimum)
    for value in accepted:
        assert parse_form([limited], {"x": value}) == {"x": value}
    for value in refused:
        with pytest.raises(DomainError) as caught:
            parse_form([limited], {"x": value})
        assert caught.value.code is ErrorCode.INVALID_INPUT and caught.value.details
        [issue] = caught.value.details["issues"]
        assert issue["path"] == "x" and str(minimum) in issue["message"]


def test_an_optional_number_with_a_minimum_can_be_left_out() -> None:
    assert parse_form([FormField(name="x", type="number", required=False, min=1)], {}) == {}
