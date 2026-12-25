import json
from collections.abc import Callable
from typing import Any

import pytest

from flowforge.core.definition import (
    MAX_CHOICES,
    MAX_FLOWS,
    MAX_FORM_FIELDS,
    MAX_NODES,
    MAX_REPORTED,
    MAX_TEXT_LENGTH,
    ProcessDefinition,
    parse_definition,
)
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.examples import load_example

Raw = dict[str, Any]


def paths_of(raw: Any) -> list[list[int | str]]:
    with pytest.raises(DomainError) as caught:
        parse_definition(raw)
    assert caught.value.code == ErrorCode.INVALID_INPUT
    assert caught.value.details is not None
    issues = json.loads(json.dumps(caught.value.details))["issues"]
    assert all(issue.keys() == {"path", "message"} and issue["message"] for issue in issues)
    return [issue["path"] for issue in issues]


@pytest.mark.parametrize("key", ["purchase_approval", "equipment_request"])
def test_examples_parse_and_survive_a_round_trip(key: str) -> None:
    defn = parse_definition(load_example(key))
    assert defn.key == key
    assert parse_definition(defn.model_dump(mode="json")) == defn


@pytest.mark.parametrize(
    ("mutate", "path"),
    [
        (lambda d: d.update(key="Purchase Approval"), ["key"]),
        (lambda d: d["nodes"][0].update(type="approval"), ["nodes", 0, "type"]),
        (lambda d: d["nodes"][0].pop("type"), ["nodes", 0, "type"]),
        (lambda d: d["nodes"][0].pop("name"), ["nodes", 0, "name"]),
        (lambda d: d["nodes"][0].update(colour="red"), ["nodes", 0, "colour"]),
        (lambda d: d["nodes"].insert(0, "start"), ["nodes", 0]),
        (
            lambda d: d["nodes"][1].update(assignee={"kind": "team"}),
            ["nodes", 1, "assignee", "kind"],
        ),
        (
            lambda d: d["nodes"][1].update(assignee={"kind": "applicant"}),
            ["nodes", 1, "assignee", "kind"],
        ),
        (
            lambda d: d["nodes"][3].update(assignee={"kind": "role"}),
            ["nodes", 3, "assignee", "role"],
        ),
        (
            lambda d: d["nodes"][4].update(recipients={"kind": "user", "user_id": 7}),
            ["nodes", 4, "recipients", "user_id"],
        ),
        (lambda d: d["flows"][0].pop("target"), ["flows", 0, "target"]),
    ],
)
def test_a_path_names_the_place_in_the_input(
    mutate: Callable[[Raw], Any], path: list[int | str]
) -> None:
    raw = load_example("purchase_approval")
    mutate(raw)
    assert paths_of(raw) == [path]


def test_input_that_is_not_an_object_has_an_empty_path() -> None:
    assert paths_of([]) == [[]]


def test_every_malformed_place_is_reported() -> None:
    raw = load_example("purchase_approval")
    raw["key"] = ""
    raw["nodes"][3]["type"] = "approval"
    raw["flows"][2]["condition"]["op"] = ">"
    assert paths_of(raw) == [["key"], ["nodes", 3, "type"], ["flows", 2, "condition", "op"]]


@pytest.mark.parametrize(
    "field",
    [
        {"name": "size", "type": "enum"},
        {"name": "size", "type": "enum", "options": []},
        {"name": "size", "type": "string", "options": ["small"]},
        {"name": "size", "type": "number", "options": []},
    ],
)
def test_options_go_with_enum_and_only_with_enum(field: Raw) -> None:
    raw = load_example("purchase_approval")
    raw["form_fields"].append(field)
    assert paths_of(raw) == [["form_fields", 3, "options"]]


def test_field_names_are_unique() -> None:
    raw = load_example("purchase_approval")
    raw["form_fields"].append({"name": "item", "type": "number"})
    assert paths_of(raw) == [["form_fields"]]


@pytest.mark.parametrize(
    ("op", "value"),
    [("gt", [5000]), ("eq", []), ("in", 5000), ("eq", None), ("eq", {"a": 1}), ("in", [1, [2]])],
)
def test_a_list_value_goes_with_in_and_only_with_in(op: str, value: Any) -> None:
    raw = load_example("purchase_approval")
    raw["flows"][2]["condition"] = {"field": "amount", "op": op, "value": value}
    assert paths_of(raw) == [["flows", 2, "condition", "value"]]


@pytest.mark.parametrize(("op", "value"), [("in", [1, 2.5]), ("eq", True), ("eq", 1)])
def test_a_condition_value_keeps_its_json_type(op: str, value: Any) -> None:
    raw = load_example("purchase_approval")
    raw["flows"][2]["condition"] = {"field": "amount", "op": op, "value": value}
    condition = parse_definition(raw).flows[2].condition
    assert condition is not None
    assert json.dumps(condition.value) == json.dumps(value)


def sized(path: list[int | str], size: int) -> Raw:
    """The purchase example with `size` items or characters at `path`."""
    raw = load_example("purchase_approval")
    raw["form_fields"].append({"name": "size", "type": "enum", "options": ["small"]})
    raw["flows"][2]["condition"] = {"field": "size", "op": "in", "value": ["small"]}
    *parents, last = path
    place: Any = raw
    for key in parents:
        place = place[key]
    match place[last]:
        case [{"id": _} as first, *_]:
            place[last] = [{**first, "id": f"e{i}"} for i in range(size)]
        case [{"name": _} as first, *_]:
            place[last] = [{**first, "name": f"f{i}"} for i in range(size)]
        case [*_]:
            place[last] = [f"v{i}" for i in range(size)]
        case _:
            place[last] = "x" * size
    return raw


@pytest.mark.parametrize(
    ("path", "limit"),
    [
        (["nodes"], MAX_NODES),
        (["flows"], MAX_FLOWS),
        (["form_fields"], MAX_FORM_FIELDS),
        (["form_fields", 3, "options"], MAX_CHOICES),
        (["flows", 2, "condition", "value"], MAX_CHOICES),
        (["key"], MAX_TEXT_LENGTH),
        (["name"], MAX_TEXT_LENGTH),
        (["form_fields", 0, "name"], MAX_TEXT_LENGTH),
        (["form_fields", 3, "options", 0], MAX_TEXT_LENGTH),
        (["nodes", 0, "id"], MAX_TEXT_LENGTH),
        (["nodes", 0, "name"], MAX_TEXT_LENGTH),
        (["nodes", 2, "default_flow"], MAX_TEXT_LENGTH),
        (["nodes", 3, "assignee", "role"], MAX_TEXT_LENGTH),
        (["nodes", 4, "recipients", "user_id"], MAX_TEXT_LENGTH),
        (["flows", 0, "id"], MAX_TEXT_LENGTH),
        (["flows", 0, "source"], MAX_TEXT_LENGTH),
        (["flows", 0, "target"], MAX_TEXT_LENGTH),
        (["flows", 2, "condition", "field"], MAX_TEXT_LENGTH),
    ],
)
def test_a_definition_has_a_size_limit_everywhere(path: list[int | str], limit: int) -> None:
    parse_definition(sized(path, limit))
    assert paths_of(sized(path, limit + 1)) == [path]


@pytest.mark.parametrize(("op", "wrap"), [("eq", False), ("in", True)])
def test_a_condition_text_has_a_length_limit(op: str, wrap: bool) -> None:
    raw = load_example("purchase_approval")
    text = "x" * (MAX_TEXT_LENGTH + 1)
    value = [text] if wrap else text
    raw["flows"][2]["condition"] = {"field": "item", "op": op, "value": value}
    assert paths_of(raw) == [["flows", 2, "condition", "value"]]


def test_a_report_lists_a_limited_number_of_places() -> None:
    raw = load_example("purchase_approval")
    raw.update({f"extra_{i}": 1 for i in range(1_000)})
    with pytest.raises(DomainError) as caught:
        parse_definition(raw)
    assert "1000" in caught.value.message
    assert caught.value.details is not None
    assert len(caught.value.details["issues"]) == MAX_REPORTED


def test_every_list_and_text_in_the_json_schema_shows_its_limit() -> None:
    def unlimited(schema: Any, where: str = "") -> list[str]:
        if isinstance(schema, list):
            return [found for item in schema for found in unlimited(item, where)]
        if not isinstance(schema, dict):
            return []
        limit = {"array": "maxItems", "string": "maxLength"}.get(str(schema.get("type")))
        is_open = (
            limit is not None and limit not in schema and not schema.keys() & {"enum", "const"}
        )
        inside = [
            found for key, value in schema.items() for found in unlimited(value, f"{where}/{key}")
        ]
        return [where, *inside] if is_open else inside

    assert unlimited(ProcessDefinition.model_json_schema()) == []


def test_the_json_schema_generates() -> None:
    schema = ProcessDefinition.model_json_schema()
    json.dumps(schema)
    assert set(schema["properties"]) == {
        "key", "name", "resubmission", "form_fields", "nodes", "flows",
    }  # fmt: skip


@pytest.mark.parametrize(
    "field",
    [
        {"name": "size", "type": "string", "min": 1},
        {"name": "size", "type": "date", "min": 0},
        {"name": "size", "type": "number", "min": "1"},
        {"name": "size", "type": "number", "min": True},
        {"name": "size", "type": "number", "min": float("nan")},
        {"name": "size", "type": "number", "min": float("inf")},
    ],
)
def test_a_minimum_is_a_number_and_goes_only_with_number(field: Raw) -> None:
    raw = load_example("purchase_approval")
    raw["form_fields"].append(field)
    assert paths_of(raw) == [["form_fields", 3, "min"]]


@pytest.mark.parametrize("minimum", [1, 1.0, 0, -2.5, 10**400])
def test_a_minimum_keeps_its_json_type(minimum: float) -> None:
    raw = load_example("purchase_approval")
    raw["form_fields"][1]["min"] = minimum
    stored = parse_definition(raw).model_dump(mode="json")["form_fields"][1]["min"]
    assert json.dumps(stored) == json.dumps(minimum)


def test_completion_is_any_or_all() -> None:
    raw = load_example("purchase_approval")
    raw["nodes"][3]["completion"] = "both"
    assert paths_of(raw) == [["nodes", 3, "completion"]]


@pytest.mark.parametrize("key", ["purchase_approval", "equipment_request", "supplier_onboarding"])
def test_every_number_in_the_examples_has_to_be_above_zero(key: str) -> None:
    numbers = [f for f in parse_definition(load_example(key)).form_fields if f.type == "number"]
    assert numbers and all(field.min is not None and field.min > 0 for field in numbers)


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize(("op", "wrap"), [("gt", False), ("in", True)])
def test_a_condition_compares_with_finite_numbers_only(op: str, wrap: bool, number: float) -> None:
    raw = load_example("purchase_approval")
    value = [5000, number] if wrap else number
    raw["flows"][2]["condition"] = {"field": "amount", "op": op, "value": value}
    with pytest.raises(DomainError) as caught:
        parse_definition(raw)
    assert caught.value.code == ErrorCode.INVALID_INPUT
    assert caught.value.details is not None
    [issue] = caught.value.details["issues"]
    assert issue["path"] == ["flows", 2, "condition", "value"]
    assert "finite" in issue["message"]
