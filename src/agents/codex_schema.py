"""Strict decision schema and lossless, non-textual tool argument transport.

The adapter owns JSON/envelope parsing and whole-batch validation. This module
only compiles function declarations and converts already-parsed argument dicts.
Open maps use entry objects (not pair arrays), so arbitrary JSON objects remain
unambiguous even when they contain literal keys named ``entries`` or ``value``.
"""

from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, NoReturn

_ANNOTATIONS = {"description", "title"}
_KEYWORDS = {
    "string": {"minLength", "maxLength"},
    "integer": {"minimum", "maximum"},
    "number": {"minimum", "maximum"},
    "boolean": set(),
    "null": set(),
    "array": {"items", "minItems", "maxItems"},
    "object": {"properties", "required", "additionalProperties"},
}


def _closed(properties: dict, **keywords: Any) -> dict:
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False, **keywords}


def _map_wire(value_schema: dict) -> dict:
    return _closed({"entries": {
        "type": "array", "items": _closed({
            "key": {"type": "string"}, "value": value_schema,
        }),
    }})


def _json_definition() -> dict:
    reference = {"$ref": "#/$defs/JSONValue"}
    return {"anyOf": [
        {"type": "string"}, {"type": "number"}, {"type": "boolean"},
        {"type": "null"}, {"type": "array", "items": reference},
        _map_wire(reference),
    ]}


def _fail(path: str, reason: str) -> NoReturn:
    # Never include argument values, unknown property names, or map keys.
    raise ValueError(f"{path}: {reason}")


def _is_type(value: Any, kind: str) -> bool:
    if kind == "number":
        return type(value) in (int, float) and (
            type(value) is int or math.isfinite(value))
    return type(value) is {
        "string": str, "integer": int, "boolean": bool, "null": type(None),
        "array": list, "object": dict,
    }[kind]


def _object(value: Any, path: str) -> dict:
    if type(value) is not dict:
        _fail(path, "expected object")
    if any(type(key) is not str for key in value):
        _fail(path, "object keys must be strings")
    return value


def _fields(value: Any, expected: dict, path: str) -> dict:
    value = _object(value, path)
    for key in expected:
        if key not in value:
            _fail(f"{path}.{key}", "required wire field is missing")
    if value.keys() - expected.keys():
        _fail(path, "additional properties are not allowed")
    return value


def _validate_json(value: Any, path: str, active: set[int] | None = None) -> None:
    """Validate free JSON without accepting NaN, non-string keys, or cycles."""
    if type(value) in (str, int, bool, type(None)):
        return
    if type(value) is float:
        if not math.isfinite(value):
            _fail(path, "expected finite JSON number")
        return
    if type(value) not in (dict, list):
        _fail(path, "expected JSON value")
    active = set() if active is None else active
    identity = id(value)
    if identity in active:
        _fail(path, "cyclic JSON value is not supported")
    active.add(identity)
    try:
        if type(value) is dict:
            _object(value, path)
            children = value.values()
            label = "entry"
        else:
            children = value
            label = "item"
        for index, child in enumerate(children):
            _validate_json(child, f"{path}[{label} {index}]", active)
    finally:
        active.remove(identity)


def _validate(value: Any, schema: dict, path: str) -> None:
    """Validate native values against the original, supported schema subset."""
    if not schema:
        _validate_json(value, path)
        return
    kind = schema["type"]
    if not _is_type(value, kind):
        _fail(path, f"expected {kind}" + (" (finite)" if kind == "number" else ""))
    if "enum" in schema and value not in schema["enum"]:
        _fail(path, "value is not in the allowed enum")
    if kind in ("integer", "number"):
        if "minimum" in schema and value < schema["minimum"]:
            _fail(path, "value is below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            _fail(path, "value is above maximum")
    if kind in ("string", "array"):
        lower, upper = (("minLength", "maxLength") if kind == "string"
                        else ("minItems", "maxItems"))
        if lower in schema and len(value) < schema[lower]:
            _fail(path, f"value is shorter than {lower}")
        if upper in schema and len(value) > schema[upper]:
            _fail(path, f"value is longer than {upper}")
    if kind == "array":
        for index, item in enumerate(value):
            _validate(item, schema["items"], f"{path}[{index}]")
    if kind == "object":
        _object(value, path)
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                _fail(f"{path}.{key}", "required native field is missing")
        additional = schema.get("additionalProperties", True)
        for index, (key, item) in enumerate(value.items()):
            if key in properties:
                _validate(item, properties[key], f"{path}.{key}")
            elif additional is False:
                _fail(path, "additional properties are not allowed")
            else:
                _validate(item, additional if type(additional) is dict else {},
                          f"{path}[entry {index}]")


def _json_convert(value: Any, path: str, *, decode: bool,
                  active: set[int] | None = None) -> Any:
    if type(value) not in (dict, list):
        _validate_json(value, path)
        return value
    active = set() if active is None else active
    identity = id(value)
    if identity in active:
        _fail(path, "cyclic JSON value is not supported")
    active.add(identity)
    try:
        if type(value) is dict:
            return _map_convert(value, path, None, decode=decode, active=active)
        return [_json_convert(item, f"{path}[{index}]", decode=decode, active=active)
                for index, item in enumerate(value)]
    finally:
        active.remove(identity)


def _map_convert(value: Any, path: str, item: _Codec | None, *, decode: bool,
                 active: set[int] | None = None) -> dict:
    def convert(child: Any, child_path: str) -> Any:
        if item is None:
            return _json_convert(child, child_path, decode=decode, active=active)
        return item.convert(child, child_path, decode=decode)

    if not decode:
        return {"entries": [
            {"key": key, "value": convert(child, f"{path}.entries[{index}].value")}
            for index, (key, child) in enumerate(value.items())
        ]}
    wrapper = _fields(value, {"entries": None}, path)
    entries = wrapper["entries"]
    if type(entries) is not list:
        _fail(f"{path}.entries", "expected array")
    result = {}
    for index, entry in enumerate(entries):
        entry_path = f"{path}.entries[{index}]"
        entry = _fields(entry, {"key": None, "value": None}, entry_path)
        key = entry["key"]
        if type(key) is not str:
            _fail(f"{entry_path}.key", "expected string")
        if key in result:
            _fail(f"{entry_path}.key", "duplicate map key")
        result[key] = convert(entry["value"], f"{entry_path}.value")
    return result


@dataclass
class _Codec:
    original: dict
    wire: dict
    kind: str
    properties: dict[str, _Codec] = field(default_factory=dict)
    optional: frozenset[str] = frozenset()
    item: _Codec | None = None

    def convert(self, value: Any, path: str, *, decode: bool) -> Any:
        if self.kind == "json":
            return _json_convert(value, path, decode=decode)
        if self.kind == "map":
            return _map_convert(value, path, self.item, decode=decode)
        if self.kind == "object":
            value = (_fields(value, self.properties, path) if decode
                     else _object(value, path))
            result = {}
            for key, codec in self.properties.items():
                if key in self.optional:
                    if decode and value[key] is None:
                        continue
                    if not decode and key not in value:
                        result[key] = None
                        continue
                result[key] = codec.convert(value[key], f"{path}.{key}", decode=decode)
            return result
        if self.kind == "array":
            if type(value) is not list:
                _fail(path, "expected array")
            assert self.item is not None  # Established when compiling array schemas.
            return [self.item.convert(child, f"{path}[{index}]", decode=decode)
                    for index, child in enumerate(value)]
        _validate(value, self.original, path)
        return value


def _compile(schema: dict, path: str, active: set[int]) -> _Codec:
    if type(schema) is not dict:
        _fail(path, "unsupported schema: expected schema object")
    if id(schema) in active:
        _fail(path, "unsupported schema: cyclic source schema")
    active.add(id(schema))
    try:
        return _compile_node(schema, path, active)
    finally:
        active.remove(id(schema))


def _compile_node(schema: dict, path: str, active: set[int]) -> _Codec:
    if not schema:
        return _Codec(schema, {"$ref": "#/$defs/JSONValue"}, "json")
    kind = schema.get("type")
    if type(kind) is not str or kind not in _KEYWORDS:
        _fail(path, "unsupported schema type (an explicit single type is required)")
    if schema.keys() - (_KEYWORDS[kind] | _ANNOTATIONS | {"type", "enum"}):
        _fail(path, "unsupported schema keyword(s): " + ", ".join(
            sorted(str(key) for key in schema.keys()
                   - (_KEYWORDS[kind] | _ANNOTATIONS | {"type", "enum"}))))
    for keyword in _ANNOTATIONS & schema.keys():
        if type(schema[keyword]) is not str:
            _fail(path, f"invalid schema {keyword}: expected string")
    for lower, upper in (("minimum", "maximum"), ("minLength", "maxLength"),
                         ("minItems", "maxItems")):
        for keyword in (lower, upper):
            if keyword not in schema:
                continue
            bound = schema[keyword]
            if lower == "minimum":
                valid = _is_type(bound, "number")
            else:
                valid = type(bound) is int and bound >= 0
            if not valid:
                _fail(path, f"invalid schema {keyword}")
        if lower in schema and upper in schema and schema[lower] > schema[upper]:
            _fail(path, f"invalid schema: {lower} exceeds {upper}")
    if "enum" in schema:
        if kind in ("object", "array"):
            _fail(path, "unsupported schema: container enum")
        values = schema["enum"]
        if type(values) is not list or not values:
            _fail(path, "invalid schema enum: expected nonempty array")
        for index, value in enumerate(values):
            _validate(value, {key: child for key, child in schema.items() if key != "enum"}, path)
            if value in values[:index]:
                _fail(path, "invalid schema enum: duplicate value")
    wire = deepcopy(schema)
    if kind == "array":
        if "items" not in schema:
            _fail(path, "unsupported schema: array items must be explicit")
        item = _compile(schema["items"], f"{path}.items", active)
        wire["items"] = item.wire
        return _Codec(schema, wire, kind, item=item)
    if kind != "object":
        return _Codec(schema, wire, kind)

    properties = schema.get("properties", {})
    if type(properties) is not dict or any(type(key) is not str for key in properties):
        _fail(path, "invalid schema properties: expected string-keyed object")
    required = schema.get("required", [])
    if (type(required) is not list or any(type(key) is not str for key in required)
            or len(required) != len(set(required))):
        _fail(path, "invalid schema required: expected unique field names")
    if set(required) - properties.keys():
        _fail(path, "unsupported schema: required fields without fixed properties")
    additional = schema.get("additionalProperties", True)
    if type(additional) not in (bool, dict):
        _fail(path, "invalid schema additionalProperties")
    if additional is not False:
        if properties:
            _fail(path, "unsupported schema: mixed fixed properties and open map")
        item = _compile(additional if type(additional) is dict else {},
                        f"{path}.additionalProperties", active)
        wire = _map_wire(item.wire)
        wire.update({key: schema[key] for key in _ANNOTATIONS & schema.keys()})
        return _Codec(schema, wire, "map", item=item)
    children = {key: _compile(child, f"{path}.{key}", active)
                for key, child in properties.items()}
    optional = frozenset(properties.keys() - set(required))
    wire["properties"] = {
        key: {"anyOf": [child.wire, {"type": "null"}]} if key in optional else child.wire
        for key, child in children.items()
    }
    wire["required"] = list(properties)
    wire["additionalProperties"] = False
    return _Codec(schema, wire, "object", children, optional)


class DecisionProtocol:
    """Compile host functions into an object-root strict decision protocol.

    ``functions`` accepts OpenAI function declarations, or their ``type/function``
    tool wrappers. No original schema is mutated. Optional fixed fields are
    required nullable on the wire; decoding a null optional field omits it.
    Source unions, references, mixed open/fixed objects and unknown constraints
    are deliberately rejected rather than approximated. JSON text parsing,
    including duplicate envelope member detection, belongs to the caller.
    """

    def __init__(self, functions: list[dict]):
        if type(functions) is not list:
            raise TypeError("functions: expected list of function declarations")
        self._codecs: dict[str, _Codec] = {}
        calls = []
        for index, declaration in enumerate(deepcopy(functions)):
            path = f"functions[{index}]"
            if type(declaration) is not dict:
                _fail(path, "expected function declaration object")
            if "function" in declaration:
                if declaration.get("type") != "function":
                    _fail(path, "unsupported tool declaration type")
                declaration = declaration["function"]
            if type(declaration) is not dict:
                _fail(path, "expected function declaration object")
            name = declaration.get("name")
            if type(name) is not str or not name:
                _fail(path, "function name must be a nonempty string")
            if name in self._codecs:
                _fail(path, "duplicate function name")
            original = declaration.get("parameters")
            if type(original) is not dict or original.get("type") != "object":
                _fail(f"{path}.parameters", "tool arguments must have object schema")
            codec = _compile(original, f"{path}.parameters", set())
            self._codecs[name] = codec
            calls.append(_closed({"name": {"type": "string", "enum": [name]},
                                  "arguments": codec.wire}))
        self.tool_names = frozenset(self._codecs)
        final = _closed({
            "kind": {"type": "string", "enum": ["final"]},
            "content": {"type": "string", "minLength": 1},
            "calls": {"type": "array", "items": {"type": "null"}, "maxItems": 0},
        })
        branches = [final]
        if calls:
            branches.append(_closed({
                "kind": {"type": "string", "enum": ["tool_calls"]},
                "content": {"type": ["string", "null"]},
                "calls": {"type": "array", "minItems": 1, "items": {"anyOf": calls}},
            }))
        self.schema = _closed({"decision": {"anyOf": branches}})
        # Only attach recursive definitions when a compiled argument uses them.
        def uses_json(node: Any) -> bool:
            if type(node) is dict:
                return "$ref" in node or any(uses_json(child) for child in node.values())
            return type(node) is list and any(uses_json(child) for child in node)
        if uses_json(self.schema):
            self.schema["$defs"] = {"JSONValue": _json_definition()}

    def _codec(self, tool_name: str) -> _Codec:
        if type(tool_name) is not str or tool_name not in self._codecs:
            _fail("arguments", "unknown tool name")
        return self._codecs[tool_name]

    def encode_arguments(self, tool_name: str, native_args: dict) -> dict:
        """Validate native arguments and encode maps/absent optional fields."""
        codec = self._codec(tool_name)
        _object(native_args, "arguments")
        _validate(native_args, codec.original, "arguments")
        return codec.convert(native_args, "arguments", decode=False)

    def decode_arguments(self, tool_name: str, wire_args: dict) -> dict:
        """Reject malformed wire arguments, then enforce the original schema."""
        codec = self._codec(tool_name)
        _object(wire_args, "arguments")
        native = codec.convert(wire_args, "arguments", decode=True)
        _validate(native, codec.original, "arguments")
        return native
