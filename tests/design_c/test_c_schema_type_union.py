"""Parked bridge: JSON-Schema ``type`` unions must never reach agy's Go parser.

agy_acp_server 1.5.2 unmarshals every MCP ``inputSchema`` node into a Go struct
whose ``type`` field is a plain string, so a spec-legal union such as
``"type": ["number", "string"]`` aborts the whole session with ``Agent execution
error: json: cannot unmarshal array into Go struct field .type of type string``.
Hermes' own tool-schema sanitizer rewrites that shape for its provider payloads;
the parked bridge reads the raw registry schema, so ``mcp_tools`` repeats the
rewrite instead of importing Core internals.
"""

import copy

from antigravity_acp_mcp.conversation import mcp_tools


def _schema(params):
    tools = [{"type": "function", "function": {"name": "t", "parameters": params}}]
    return mcp_tools(tools)[0]["inputSchema"]


def test_union_type_becomes_any_of():
    out = _schema({"type": "object", "properties": {"as_of": {"type": ["number", "string"]}}})
    assert out["properties"]["as_of"] == {"anyOf": [{"type": "number"}, {"type": "string"}]}


def test_nullable_type_collapses_to_the_single_kind():
    out = _schema({"type": "object", "properties": {"x": {"type": ["string", "null"]}}})
    assert out["properties"]["x"] == {"type": "string"}


def test_all_null_union_drops_the_key():
    out = _schema({"type": "object", "properties": {"x": {"type": ["null"]}}})
    assert out["properties"]["x"] == {}


def test_plain_schemas_are_unchanged():
    params = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    assert _schema(params) == params


def test_no_input_schema_ever_keeps_an_array_type():
    """Whole-bridge guard: the failure mode is a single node, so sweep the tree."""
    params = {"type": "object", "properties": {
        "a": {"type": ["number", "string"]},
        "b": {"type": ["string", "null"]},
        "c": {"items": {"type": ["boolean", "integer"]}},
        "d": {"type": "string"}}}
    out = _schema(params)
    stack = [out]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            assert not isinstance(node.get("type"), list), node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def test_empty_type_array_drops_the_key():
    out = _schema({"type": "object", "properties": {"x": {"type": []}}})
    assert out["properties"]["x"] == {}


def test_duplicate_kinds_collapse_to_one_type():
    out = _schema({"type": "object", "properties": {
        "a": {"type": ["string", "string"]},
        "b": {"type": ["string", "string", "null"]}}})
    assert out["properties"]["a"] == {"type": "string"}
    assert out["properties"]["b"] == {"type": "string"}


def test_existing_any_of_survives_a_type_union_in_either_key_order():
    new_union = {"anyOf": [{"type": "number"}, {"type": "string"}]}
    expected = {"allOf": [{"anyOf": [{"type": "object", "additionalProperties": True}]}, new_union]}
    assert _schema({"type": ["number", "string"], "anyOf": [{"type": "object"}]}) == expected
    assert _schema({"anyOf": [{"type": "object"}], "type": ["number", "string"]}) == expected


def test_existing_any_of_and_all_of_are_both_extended():
    out = _schema({"type": ["number", "string"], "anyOf": [{"type": "object"}],
                   "allOf": [{"minLength": 1}]})
    assert out == {"allOf": [{"minLength": 1},
                             {"anyOf": [{"type": "object", "additionalProperties": True}]},
                             {"anyOf": [{"type": "number"}, {"type": "string"}]}]}


def test_items_moves_into_the_array_branch_of_the_union():
    out = _schema({"type": ["array", "string"], "items": {"type": "number"}})
    assert out == {"anyOf": [{"type": "array", "items": {"type": "number"}},
                             {"type": "string"}]}


def test_nested_items_are_normalized_before_moving_into_the_array_branch():
    out = _schema({"type": ["array", "string"],
                   "items": {"type": ["array", "null"], "items": {"type": "number"}}})
    assert out == {"anyOf": [{"type": "array",
                              "items": {"type": "array", "items": {"type": "number"}}},
                             {"type": "string"}]}


def test_input_is_never_mutated():
    params = {"type": "object", "properties": {
        "x": {"type": ["array", "string"], "items": {"type": ["array", "null"]}},
        "y": {"type": ["number", "string"], "anyOf": [{"type": "object"}],
              "allOf": [{"minLength": 1}]},
        "m": {"type": "object", "properties": {}, "required": []}}}
    before = copy.deepcopy(params)
    _schema(params)
    assert params == before


def test_freeform_objects_emit_additional_properties_true():
    assert _schema({"type": "object"}) == {"type": "object", "additionalProperties": True}
    assert _schema({"type": "object", "properties": {}}) == {
        "type": "object", "properties": {}, "additionalProperties": True}
    assert _schema({"type": "object", "properties": {}, "required": []}) == {
        "type": "object", "properties": {}, "required": [], "additionalProperties": True}
    assert _schema({"type": ["object", "null"]}) == {
        "type": "object", "additionalProperties": True}


def test_nested_freeform_objects_in_properties_and_items():
    params = {
        "type": "object",
        "properties": {
            "metadata": {"type": "object", "properties": {}, "required": []},
            "entries": {"type": "array", "items": {"type": "object"}},
            "nullable_bag": {"type": ["object", "null"]},
        },
    }
    before = copy.deepcopy(params)
    out = _schema(params)
    assert params == before
    assert "additionalProperties" not in out
    assert out["properties"]["metadata"] == {
        "type": "object", "properties": {}, "required": [], "additionalProperties": True}
    assert out["properties"]["entries"]["items"] == {
        "type": "object", "additionalProperties": True}
    assert out["properties"]["nullable_bag"] == {
        "type": "object", "additionalProperties": True}


def test_explicit_or_constrained_objects_are_preserved():
    cases = [
        {"type": "object", "additionalProperties": False},
        {"type": "object", "additionalProperties": {"type": "string"}},
        {"type": "object", "properties": {}, "additionalProperties": False},
        {"type": "object", "properties": {"a": {"type": "string"}}},
        {"type": "object", "patternProperties": {"^x-": {"type": "string"}}},
        {"type": "object", "allOf": [{"minProperties": 1}]},
        {"type": "object", "anyOf": [{"required": ["a"]}, {"required": ["b"]}]},
        {"type": "object", "oneOf": [{"required": ["a"]}, {"required": ["b"]}]},
    ]
    for case in cases:
        before = copy.deepcopy(case)
        out = _schema(case)
        assert case == before
        assert out == case
