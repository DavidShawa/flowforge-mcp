import json
from collections.abc import Callable
from typing import Any

import pytest

from flowforge.core.definition import ProcessDefinition, parse_definition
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


def test_the_json_schema_generates() -> None:
    schema = ProcessDefinition.model_json_schema()
    json.dumps(schema)
    assert set(schema["properties"]) == {"key", "name", "form_fields", "nodes", "flows"}
