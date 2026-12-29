"""JSON Schema inference, normalization and validation utilities for tools."""

from __future__ import annotations

import copy
import inspect
import math
import re
import types
import typing
from collections.abc import Callable, Iterator
from dataclasses import MISSING, asdict, fields, is_dataclass
from enum import Enum
from typing import Any, get_args, get_origin, get_type_hints

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_core import to_jsonable_python

from protolink.core.tool_errors import ToolOutputError

JSON_SCHEMA_KEYS = {
    "$defs",
    "$ref",
    "$schema",
    "additionalProperties",
    "allOf",
    "anyOf",
    "const",
    "default",
    "description",
    "enum",
    "examples",
    "format",
    "items",
    "oneOf",
    "properties",
    "required",
    "title",
    "type",
}


def _safe_get_type_hints(func: Callable[..., Any]) -> dict[str, Any]:
    """Safely extract type hints from a callable.

    Python callable instances store their annotations on ``__call__``. Their original signature still determines the
    accepted argument names and defaults. Unresolvable annotations fall back to schema inference from the signature.
    """
    target = func
    if callable(func) and not inspect.isroutine(func) and not inspect.isclass(func):
        call_method = func.__call__
        if inspect.ismethod(call_method) or inspect.isfunction(call_method):
            target = call_method
    try:
        return get_type_hints(target, include_extras=True)
    except Exception:
        return {}


def _is_typed_dict(tp: Any) -> bool:
    """Check if a type is a TypedDict."""
    return isinstance(tp, type) and hasattr(tp, "__total__") and hasattr(tp, "__annotations__")


def _is_pydantic_model(tp: Any) -> bool:
    """Return whether an annotation is a Pydantic BaseModel class."""
    return isinstance(tp, type) and issubclass(tp, BaseModel)


def _inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline local ``$defs`` references for provider-friendly JSON Schema."""
    defs = schema.get("$defs", {})
    if not isinstance(defs, dict):
        raise ValueError("$defs must be a mapping of schema names")
    if not defs:
        return copy.deepcopy(schema)

    def resolve(value: Any, active: tuple[str, ...] = ()) -> Any:
        if not isinstance(value, dict):
            return value
        ref = value.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref.removeprefix("#/$defs/").replace("~1", "/").replace("~0", "~")
            if name in active:
                raise ValueError(f"Recursive schema reference {ref!r} cannot be inlined")
            if name in defs:
                base = resolve(copy.deepcopy(defs[name]), (*active, name))
                siblings = resolve({key: child for key, child in value.items() if key != "$ref"}, active)
                if not siblings:
                    return base
                # Sibling assertions also apply. Never drop a bound or silently
                # override a conflicting assertion from the referenced schema.
                descriptive = {"title", "description", "default", "examples"}
                if isinstance(base, dict) and not ((base.keys() & siblings.keys()) - descriptive):
                    return {**base, **siblings}
                return {"allOf": [base, siblings]}
        # Only follow schema positions. A literal default/enum can itself
        # contain a "$ref" key and must remain ordinary data.
        value.pop("$defs", None)
        for key in ("properties", "patternProperties", "dependentSchemas"):
            if isinstance(value.get(key), dict):
                value[key] = {name: resolve(child, active) for name, child in value[key].items()}
        for key in ("items", "additionalProperties", "contains", "not", "if", "then", "else", "propertyNames"):
            if key in value:
                value[key] = resolve(value[key], active)
        for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
            if isinstance(value.get(key), list):
                value[key] = [resolve(child, active) for child in value[key]]
        return value

    return resolve(copy.deepcopy(schema))


def _with_title(schema: dict[str, Any], title: str | None) -> dict[str, Any]:
    """Attach a title when one is requested and the schema does not define one."""
    if title and "title" not in schema:
        schema = dict(schema)
        schema["title"] = title
    return schema


def _looks_like_json_schema(schema: dict[str, Any]) -> bool:
    """Return whether a dict is already a JSON Schema object."""
    if "type" in schema:
        valid_types = {"array", "boolean", "integer", "null", "number", "object", "string"}
        type_value = schema["type"]
        if isinstance(type_value, str):
            return type_value in valid_types
        if isinstance(type_value, list):
            return all(isinstance(item, str) and item in valid_types for item in type_value)
        return False
    return bool(JSON_SCHEMA_KEYS.intersection(schema.keys()))


def _annotation_to_schema(
    annotation: Any, *, mode: typing.Literal["validation", "serialization"] = "validation"
) -> dict[str, Any]:
    """Convert a Python type annotation to a JSON schema dictionary."""
    if annotation in (Any, object) or annotation is inspect._empty:
        return {}

    if isinstance(annotation, str):
        string_aliases = {
            "str": {"type": "string"},
            "string": {"type": "string"},
            "int": {"type": "integer"},
            "integer": {"type": "integer"},
            "float": {"type": "number"},
            "number": {"type": "number"},
            "bool": {"type": "boolean"},
            "boolean": {"type": "boolean"},
            "dict": {"type": "object", "additionalProperties": True},
            "object": {"type": "object", "additionalProperties": True},
            "list": {"type": "array", "items": {}},
            "array": {"type": "array", "items": {}},
            "none": {"type": "null"},
            "null": {"type": "null"},
        }
        return string_aliases.get(annotation.strip().lower(), {})

    if annotation is None or annotation is type(None):
        return {"type": "null"}

    if _is_pydantic_model(annotation):
        return _inline_refs(annotation.model_json_schema(mode=mode))

    try:
        generated = TypeAdapter(annotation).json_schema(mode=mode)
    except Exception:
        pass
    else:
        return _inline_refs(generated)

    origin = get_origin(annotation)
    args = get_args(annotation)

    if origin is None:
        if annotation is str:
            return {"type": "string"}
        if annotation is int:
            return {"type": "integer"}
        if annotation is float:
            return {"type": "number"}
        if annotation is bool:
            return {"type": "boolean"}

        if isinstance(annotation, type) and issubclass(annotation, Enum):
            return {"enum": [m.value for m in annotation]}

        if _is_typed_dict(annotation):
            props: dict[str, Any] = {}
            required: list[str] = []
            total = bool(getattr(annotation, "__total__", True))
            for name, ann in getattr(annotation, "__annotations__", {}).items():
                props[name] = _annotation_to_schema(ann, mode=mode)
                if total:
                    required.append(name)
            schema: dict[str, Any] = {"type": "object", "properties": props}
            if required:
                schema["required"] = required
            return schema

        if is_dataclass(annotation):
            props = {f.name: _annotation_to_schema(f.type, mode=mode) for f in fields(annotation)}
            required = [f.name for f in fields(annotation) if f.default is MISSING and f.default_factory is MISSING]
            schema = {"type": "object", "properties": props}
            if required:
                schema["required"] = required
            return schema

        if isinstance(annotation, type) and hasattr(annotation, "__annotations__"):
            props = {
                k: _annotation_to_schema(v, mode=mode) for k, v in getattr(annotation, "__annotations__", {}).items()
            }
            return {"type": "object", "properties": props}

        return {}

    # Union / Optional
    if origin in (typing.Union, types.UnionType):
        variants = [a for a in args if a is not type(None)]
        has_none = len(variants) != len(args)
        any_of = [_annotation_to_schema(v, mode=mode) for v in variants] or [{}]
        if has_none:
            any_of.append({"type": "null"})
        return {"anyOf": any_of}

    # list/tuple/set => array
    if origin in (list, tuple, set):
        item_ann = args[0] if args else Any
        return {"type": "array", "items": _annotation_to_schema(item_ann, mode=mode)}

    # dict => object
    if origin is dict:
        value_ann = args[1] if len(args) == 2 else Any
        return {"type": "object", "additionalProperties": _annotation_to_schema(value_ann, mode=mode)}

    # Literal => enum
    if origin is typing.Literal:
        return {"enum": list(args)}

    return {}


def normalize_schema(schema: Any, title: str | None = None) -> dict[str, Any]:
    """Normalize any supported schema shape into a JSON Schema object.

    Accepted inputs:
    - Full JSON Schema objects.
    - Pydantic models and Python type annotations.
    - Legacy flat maps such as ``{"city": str}`` or ``{"city": {"type": "string", "required": True}}``.
    """
    return _normalize_schema(schema, title, mode="validation")


def _normalize_schema(
    schema: Any, title: str | None = None, *, mode: typing.Literal["validation", "serialization"]
) -> dict[str, Any]:
    if schema is None:
        return _with_title(
            {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            title,
        )

    if isinstance(schema, dict):
        if _looks_like_json_schema(schema):
            normalized = copy.deepcopy(schema)
            if "properties" in normalized and "type" not in normalized:
                normalized["type"] = "object"
            if normalized.get("type") == "object":
                normalized.setdefault("properties", {})
                normalized.setdefault("required", [])
                normalized.setdefault("additionalProperties", False)
            return _with_title(_inline_refs(normalized), title)

        properties: dict[str, Any] = {}
        required: list[str] = []
        for name, definition in schema.items():
            prop_schema: dict[str, Any]
            required_flag: bool | None = None

            if isinstance(definition, dict):
                prop_schema = copy.deepcopy(definition)
                if isinstance(prop_schema.get("required"), bool):
                    required_flag = prop_schema.pop("required")
                if not _looks_like_json_schema(prop_schema):
                    prop_schema = _normalize_schema(prop_schema, mode=mode)
            else:
                prop_schema = _annotation_to_schema(definition, mode=mode)

            if required_flag is None:
                required_flag = "default" not in prop_schema
            if required_flag:
                required.append(str(name))
            properties[str(name)] = prop_schema

        return _with_title(
            {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
            title,
        )

    return _with_title(_annotation_to_schema(schema, mode=mode), title)


def infer_input_schema(func: Callable[..., Any], *, title: str) -> dict[str, Any]:
    """Infer a callable input schema as a JSON Schema object."""
    sig = inspect.signature(func)
    hints = _safe_get_type_hints(func)

    props: dict[str, Any] = {}
    required: list[str] = []

    for name, param in sig.parameters.items():
        if name in {"self", "cls"}:
            continue
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue

        ann = hints.get(name, param.annotation)
        schema = _annotation_to_schema(ann)

        if param.default is not inspect._empty:
            schema["default"] = param.default
        else:
            required.append(name)

        props[name] = schema

    return {
        "type": "object",
        "title": title,
        "properties": props,
        "required": required,
        "additionalProperties": False,
    }


def infer_output_schema(func: Callable[..., Any], *, title: str) -> dict[str, Any]:
    """Infer the output schema for a callable as JSON Schema."""
    hints = _safe_get_type_hints(func)
    ann = hints.get("return", Any)
    return _with_title(_annotation_to_schema(ann), title)


def _coerce_integer(value: Any, path: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{path} must be an integer, got boolean")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped.lstrip("+-").isdigit():
            return int(stripped)
    raise ValueError(f"{path} must be an integer, got {type(value).__name__}")


def _coerce_number(value: Any, path: str) -> int | float:
    if isinstance(value, bool):
        raise ValueError(f"{path} must be a number, got boolean")
    if isinstance(value, int | float):
        return value
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            pass
    raise ValueError(f"{path} must be a number, got {type(value).__name__}")


def _coerce_boolean(value: Any, path: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y", "on"}:
            return True
        if normalized in {"false", "0", "no", "n", "off"}:
            return False
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    raise ValueError(f"{path} must be a boolean, got {type(value).__name__}")


def _validate_json_schema_value(value: Any, schema: Any, path: str = "value", *, strict: bool = False) -> Any:
    """Validate and lightly coerce a value against the JSON Schema subset tools use."""
    if schema in (None, True) or schema == {}:
        return value
    if schema is False:
        raise ValueError(f"{path} is not allowed by schema")
    if not isinstance(schema, dict):
        return value

    if "anyOf" in schema:
        errors = []
        for option in schema["anyOf"]:
            try:
                match = _validate_json_schema_value(value, option, path, strict=strict)
                if not strict:
                    return match
                break
            except ValueError as exc:
                errors.append(str(exc))
        else:
            raise ValueError(f"{path} did not match any allowed schema: {'; '.join(errors)}")

    if "oneOf" in schema:
        matches = []
        for option in schema["oneOf"]:
            try:
                matches.append(_validate_json_schema_value(value, option, path, strict=strict))
            except ValueError:
                pass
        if len(matches) != 1:
            raise ValueError(f"{path} must match exactly one allowed schema, matched {len(matches)}")
        if not strict:
            return matches[0]

    if "allOf" in schema:
        current = value
        for option in schema["allOf"]:
            current = _validate_json_schema_value(current, option, path, strict=strict)
        if not strict:
            return current

    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        errors = []
        for option_type in schema_type:
            option_schema = dict(schema)
            option_schema["type"] = option_type
            try:
                return _validate_json_schema_value(value, option_schema, path, strict=strict)
            except ValueError as exc:
                errors.append(str(exc))
        raise ValueError(f"{path} did not match any allowed type: {'; '.join(errors)}")

    if schema_type is None:
        if "properties" in schema:
            schema_type = "object"
        elif "items" in schema:
            schema_type = "array"

    if schema_type == "null":
        if value is not None:
            raise ValueError(f"{path} must be null")
        coerced = None
    elif schema_type == "boolean":
        if strict and not isinstance(value, bool):
            raise ValueError(f"{path} must be a boolean")
        coerced = _coerce_boolean(value, path)
    elif schema_type == "integer":
        if strict and type(value) is not int:
            raise ValueError(f"{path} must be an integer")
        coerced = _coerce_integer(value, path)
    elif schema_type == "number":
        if strict and type(value) not in (int, float):
            raise ValueError(f"{path} must be a number")
        coerced = _coerce_number(value, path)
    elif schema_type == "string":
        if not isinstance(value, str):
            raise ValueError(f"{path} must be a string, got {type(value).__name__}")
        coerced = value
    elif schema_type == "array":
        if not isinstance(value, list | tuple):
            raise ValueError(f"{path} must be an array, got {type(value).__name__}")
        item_schema = schema.get("items", {})
        prefix = schema.get("prefixItems", []) if strict else []
        coerced = [
            _validate_json_schema_value(
                item, prefix[idx] if idx < len(prefix) else item_schema, f"{path}[{idx}]", strict=strict
            )
            for idx, item in enumerate(value)
        ]
    elif schema_type == "object":
        if isinstance(value, BaseModel):
            value = value.model_dump()
        elif is_dataclass(value) and not isinstance(value, type):
            value = asdict(value)
        if not isinstance(value, dict):
            raise ValueError(f"{path} must be an object, got {type(value).__name__}")

        properties = schema.get("properties", {})
        required = set(schema.get("required", []))
        additional = schema.get("additionalProperties", True)
        coerced = {}

        for name in required:
            if name not in value:
                raise ValueError(f"{path}.{name} is required")

        for name, prop_schema in properties.items():
            if name in value:
                coerced[name] = _validate_json_schema_value(value[name], prop_schema, f"{path}.{name}", strict=strict)
            elif not strict and isinstance(prop_schema, dict) and "default" in prop_schema:
                coerced[name] = copy.deepcopy(prop_schema["default"])

        extras = set(value.keys()) - set(properties.keys())
        if additional is False and extras:
            if strict:
                raise ValueError(f"{path} contains undeclared fields")
            names = ", ".join(sorted(str(name) for name in extras))
            raise ValueError(f"{path} received unexpected field(s): {names}")
        for name in extras:
            if isinstance(additional, dict):
                key_path = f"{path}.*" if strict else f"{path}.{name}"
                coerced[name] = _validate_json_schema_value(value[name], additional, key_path, strict=strict)
            else:
                coerced[name] = value[name]
    else:
        coerced = value

    if strict:
        _check_output_constraints(coerced, schema, path)
        return coerced
    if "const" in schema and coerced != schema["const"]:
        raise ValueError(f"{path} must equal {schema['const']!r}")
    if "enum" in schema and coerced not in schema["enum"]:
        raise ValueError(f"{path} must be one of {schema['enum']!r}")

    return coerced


def _same_json_value(value: Any, expected: Any) -> bool:
    """JSON numbers compare by value, while booleans remain distinct even in containers."""
    if type(value) in (int, float):
        return type(expected) in (int, float) and value == expected
    if type(value) is not type(expected):
        return False
    if isinstance(value, dict):
        return value.keys() == expected.keys() and all(
            _same_json_value(item, expected[key]) for key, item in value.items()
        )
    if isinstance(value, list):
        return len(value) == len(expected) and all(_same_json_value(a, b) for a, b in zip(value, expected, strict=True))
    return value == expected


def _check_output_constraints(value: Any, schema: dict[str, Any], path: str) -> None:
    """Check output constraints without substituting defaults or echoing return values."""
    if "const" in schema and not _same_json_value(value, schema["const"]):
        raise ValueError(f"{path} does not match the declared constant")
    if "enum" in schema and not any(_same_json_value(value, option) for option in schema["enum"]):
        raise ValueError(f"{path} is outside the declared enum")
    if type(value) in (int, float):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{path} must be finite")
        for key, invalid in (
            ("minimum", value < schema.get("minimum", value)),
            ("maximum", value > schema.get("maximum", value)),
            ("exclusiveMinimum", value <= schema.get("exclusiveMinimum", -math.inf)),
            ("exclusiveMaximum", value >= schema.get("exclusiveMaximum", math.inf)),
        ):
            if invalid:
                raise ValueError(f"{path} violates {key}")
    if isinstance(value, str) and "pattern" in schema and not re.search(schema["pattern"], value):
        raise ValueError(f"{path} does not match the declared pattern")
    for kind, suffix in ((list, "Items"), (str, "Length"), (dict, "Properties")):
        if isinstance(value, kind) and not schema.get("min" + suffix, 0) <= len(value) <= schema.get(
            "max" + suffix, math.inf
        ):
            raise ValueError(f"{path} has an invalid length")


def normalize_output_schema(schema: Any, *, title: str, validate: bool) -> dict[str, Any]:
    """Keep malformed JSON Schema declarations out of the legacy field-map path."""
    if not validate:
        return normalize_schema(schema, title=title)
    # Apply the same object defaults on registration and reload. Otherwise
    # serializing an inferred contract changes the durable execution fingerprint.
    if not isinstance(schema, dict):
        schema = _annotation_to_schema(schema, mode="serialization")
    elif "$ref" in schema:
        # A root reference can hide the object type until it is resolved.
        schema = _inline_refs(schema)
        if not isinstance(schema, dict) or not _looks_like_json_schema(schema):
            raise ValueError("output reference must resolve to a concrete schema")
    if not schema:
        raise ValueError("output needs a concrete return annotation or output_schema")
    if isinstance(schema.get("type"), (str, list)) and not _looks_like_json_schema(schema):
        raise ValueError("output has an invalid schema type")
    return _normalize_schema(schema, title, mode="serialization")


_BOUNDS = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"}
_LENGTHS = {"minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties"}


def check_output_schema(schema: Any, path: str = "output", *, conjunct: bool = False) -> None:
    """Reject empty contracts and unsupported assertions before any operation runs."""
    assertions = {"type", "properties", "items", "anyOf", "oneOf", "allOf", "const", "enum"}
    if conjunct:
        assertions |= _BOUNDS | _LENGTHS | {"pattern"}
    if not isinstance(schema, dict) or not schema.keys() & assertions:
        raise ValueError(f"{path} needs a concrete return annotation or output_schema")
    supported = (
        (JSON_SCHEMA_KEYS - {"$ref"})
        | _BOUNDS
        | _LENGTHS
        | {
            "pattern",
            "prefixItems",
            "readOnly",
            "writeOnly",
            "deprecated",
            "$id",
            "$comment",
        }
    )
    if unknown := schema.keys() - supported:
        raise ValueError(f"{path} uses unsupported output constraints: {', '.join(sorted(map(str, unknown)))}")
    if "type" in schema and (not _looks_like_json_schema(schema) or not schema["type"]):
        raise ValueError(f"{path} has an invalid schema type")
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        raise ValueError(f"{path}.enum must be a nonempty list")
    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(name, str) for name in required):
        raise ValueError(f"{path}.required must be a list of property names")
    properties = schema.get("properties", {})
    if not isinstance(properties, dict) or not all(isinstance(name, str) for name in properties):
        raise ValueError(f"{path}.properties must be an object")
    for key in _BOUNDS:
        if key in schema and not (
            type(schema[key]) is int or (isinstance(schema[key], float) and math.isfinite(schema[key]))
        ):
            raise ValueError(f"{path}.{key} must be a finite number")
    for key in _LENGTHS:
        if key in schema and (type(schema[key]) is not int or schema[key] < 0):
            raise ValueError(f"{path}.{key} must be a nonnegative integer")
    if "pattern" in schema:
        if not isinstance(schema["pattern"], str):
            raise ValueError(f"{path}.pattern must be a string")
        try:
            re.compile(schema["pattern"])
        except (re.error, OverflowError) as exc:
            raise ValueError(f"{path} has an invalid pattern") from exc
    for name, child in properties.items():
        if child != {} and not isinstance(child, bool):
            check_output_schema(child, f"{path}.{name}")
    for key in ("items", "additionalProperties"):
        child = schema.get(key, True)
        if child != {} and not isinstance(child, bool):
            check_output_schema(child, f"{path}.{key}")
    for key in ("oneOf", "anyOf", "allOf", "prefixItems"):
        if key in schema and (not isinstance(schema[key], list) or not schema[key]):
            raise ValueError(f"{path}.{key} must contain schemas")
        for child in schema.get(key, ()):
            check_output_schema(child, f"{path}.{key}", conjunct=key == "allOf")


def _check_materialized(name: str, value: Any) -> None:
    """Reject one-shot iterators before a JSON encoder can drain them."""
    if value is None or type(value) in (str, int, bool):
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise ToolOutputError(name, "output contains a non-finite number")
    if isinstance(value, Iterator):
        raise ToolOutputError(name, "return materialized data instead of a one-shot iterator")
    if isinstance(value, BaseModel):
        if value.model_extra:
            _check_materialized(name, value.model_extra)
        value = vars(value)
    if isinstance(value, dict):
        # JSON object keys are strings. Encoding {1: a, "1": b} would silently
        # discard one value before validation, including in a nested result.
        if any(not isinstance(key, str) for key in value):
            encoded_keys = to_jsonable_python(dict.fromkeys(value))
            if len(encoded_keys) != len(value):
                raise ToolOutputError(name, "output contains duplicate JSON object keys")
        for item in value.values():
            _check_materialized(name, item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _check_materialized(name, item)
    elif is_dataclass(value) and not isinstance(value, type):
        for field in fields(value):
            _check_materialized(name, getattr(value, field.name))


def validate_tool_output(name: str, value: Any, schema: dict[str, Any]) -> Any:
    """Return the exact JSON representation checked against the output contract."""
    try:
        _check_materialized(name, value)
        data = to_jsonable_python(value, by_alias=True)
    except ToolOutputError:
        raise
    except Exception:
        raise ToolOutputError(name, "result cannot be represented as JSON") from None
    try:
        _validate_json_schema_value(data, schema, "output", strict=True)
    except ValueError as exc:
        raise ToolOutputError(name, str(exc)) from None
    return data


def _coerce_with_annotation(value: Any, annotation: Any, path: str) -> Any:
    """Coerce one value with a Python annotation when Pydantic can handle it."""
    if annotation in (Any, object, inspect._empty):
        return value
    try:
        adapter = TypeAdapter(annotation)
    except Exception:
        return value
    try:
        return adapter.validate_python(value)
    except ValidationError as exc:
        first_error = exc.errors()[0] if exc.errors() else {}
        message = first_error.get("msg", str(exc))
        raise ValueError(f"{path} failed annotation validation: {message}") from exc


def validate_tool_args(
    args: dict[str, Any] | None,
    input_schema: dict[str, Any] | None,
    *,
    type_hints: dict[str, Any] | None = None,
    signature: inspect.Signature | None = None,
) -> dict[str, Any]:
    """Validate and coerce tool call arguments before execution."""
    raw_args = dict(args or {})
    if input_schema:
        schema = normalize_schema(input_schema)
        raw_args = _validate_json_schema_value(raw_args, schema, "tool args")

    if signature is not None:
        parameters = {
            name: param
            for name, param in signature.parameters.items()
            if name not in {"self", "cls"}
            and param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        }
        accepts_kwargs = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in signature.parameters.values())
        if not accepts_kwargs:
            extras = set(raw_args) - set(parameters)
            if extras:
                names = ", ".join(sorted(extras))
                raise ValueError(f"tool args received unexpected field(s): {names}")
        for name, param in parameters.items():
            if name not in raw_args and param.default is inspect._empty:
                raise ValueError(f"tool args.{name} is required")

    if type_hints:
        for name, annotation in type_hints.items():
            if name == "return" or name not in raw_args:
                continue
            raw_args[name] = _coerce_with_annotation(raw_args[name], annotation, f"tool args.{name}")

    return raw_args
