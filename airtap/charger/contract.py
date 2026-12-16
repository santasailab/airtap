"""Validate the generated command schema without a second handwritten contract."""

import json
import math
from copy import deepcopy
from pathlib import Path


class ContractError(ValueError):
    pass


_CONTRACT = json.loads(Path(__file__).with_name("device-contract.json").read_text())
if _CONTRACT.get("schemaVersion") != 1 or _CONTRACT.get("protocolVersion") != "1":
    raise RuntimeError("Unsupported generated device contract")
CONTRACT_VERSION = str(_CONTRACT["contractVersion"])


def command_schema():
    """Return a copy so a caller cannot mutate later validation or discovery."""
    return deepcopy(_CONTRACT["commandSchema"])


def _matches_type(value, name):
    if name == "null":
        return value is None
    if name == "object":
        return isinstance(value, dict)
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and math.isfinite(value) and value.is_integer())
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "array":
        return isinstance(value, list)
    raise RuntimeError("Unsupported generated schema type")


def _validate(value, schema, path):
    # The generator emits this small JSON Schema subset. Unknown schema features
    # fail closed instead of accidentally accepting a future validation rule.
    supported = {"type", "properties", "required", "additionalProperties", "oneOf", "anyOf", "enum", "const",
                 "minimum", "maximum", "minLength", "maxLength", "items", "minItems", "maxItems"}
    if set(schema) - supported:
        raise RuntimeError("Unsupported generated schema keyword")
    for keyword in ("oneOf", "anyOf"):
        if keyword in schema:
            matches = 0
            for variant in schema[keyword]:
                try:
                    _validate(value, variant, path)
                    matches += 1
                except ContractError:
                    pass
            if (keyword == "oneOf" and matches != 1) or not matches:
                raise ContractError(path + " does not match a supported command variant")
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_matches_type(value, kind) for kind in kinds):
            raise ContractError(path + " has an invalid type")
    if "const" in schema and value != schema["const"]:
        raise ContractError(path + " has an invalid value")
    if "enum" in schema and value not in schema["enum"]:
        raise ContractError(path + " has an unsupported value")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        if not set(schema.get("required", [])).issubset(value):
            raise ContractError(path + " is missing required fields")
        if schema.get("additionalProperties") is False and set(value) - set(properties):
            raise ContractError(path + " contains unexpected fields")
        for key, child in value.items():
            if key in properties:
                _validate(child, properties[key], path + "." + key)
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", math.inf):
            raise ContractError(path + " has an invalid number of items")
        if "items" in schema:
            for index, item in enumerate(value):
                _validate(item, schema["items"], f"{path}[{index}]")
    if isinstance(value, str):
        # JSON Schema and the pinned Zod version count Unicode code points.
        length = len(value)
        if length < schema.get("minLength", 0) or length > schema.get("maxLength", math.inf):
            raise ContractError(path + " has an invalid length")
    if isinstance(value, (float, int)) and not isinstance(value, bool):
        if (isinstance(value, float) and not math.isfinite(value)) or value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf):
            raise ContractError(path + " is outside the supported range")


# The hosted MCP splits a run for transport. Local MCP can keep one receipt
# and compare every tap to the original screen without a network hop.
LOCAL_TAP_RUN_MAX = 100
_LOCAL_COMMAND = command_schema()
_LOCAL_COMMAND["properties"]["action"]["oneOf"] = [
    variant for variant in _LOCAL_COMMAND["properties"]["action"]["oneOf"]
    if variant["properties"]["kind"]["const"] not in ("type_secret", "type_private")
]
_LOCAL_COMMAND["properties"]["then"]["maxItems"] = LOCAL_TAP_RUN_MAX


def validate_command(value, *, local_run=False):
    _validate(value, _LOCAL_COMMAND if local_run else _CONTRACT["commandSchema"], "command")
    # Detach the accepted command from its caller before queuing or dispatch.
    return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))
