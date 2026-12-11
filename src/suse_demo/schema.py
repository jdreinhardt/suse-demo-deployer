"""JSON Schemas for environment files and component definitions.

A component's `inputs:` block is a small type language (string, int, bool,
list, map, object, enum, image). It is turned into JSON Schema here, so one
validator checks the environment file, and Phase 4's wizard can be generated
from the same definitions.
"""

from __future__ import annotations

import copy
import re
from typing import Any

import jsonschema

from .errors import ValidationError

# <catalog key>[:<arch>][@<ami id>]; the same pattern catalog/resolver uses.
IMAGE_PATTERN = r"^([a-z0-9][a-z0-9.-]*)(?::(x86_64|amd64|amd|arm64|aarch64|arm))?(?:@(ami-[0-9a-f]{8,17}))?$"
ENV_NAME_PATTERN = r"^[a-z]([a-z0-9-]{0,9}[a-z0-9])?$"
SECRET_REF_PATTERN = r"^(env:[A-Za-z_][A-Za-z0-9_]*|op://.+|file:.+)$"
CIDR_PATTERN = r"^\d{1,3}(\.\d{1,3}){3}/\d{1,2}$"

FIELD_KEYS = {
    "type",
    "default",
    "optional",
    "description",
    "items",
    "values",
    "properties",
    "min",
    "max",
    "images",
    "only_with",
    "suggestions",
    "suggestion_extras",
    "suggest_from",
}
# Keys a suggestions file entry may carry that mean something to the wizard
# whatever the component: a note shown beside it, and the entries it needs.
SUGGESTION_KEYS = {"note", "requires"}
TYPES = {"string", "int", "number", "bool", "list", "map", "object", "enum", "image"}


# --- Component input definitions -> JSON Schema ------------------------------


def field_schema(spec: dict, where: str) -> dict:
    """One input definition as JSON Schema. Raises ValueError for a bad definition."""
    if not isinstance(spec, dict):
        raise ValueError(f"{where}: expected a mapping with at least 'type'")
    unknown = set(spec) - FIELD_KEYS
    if unknown:
        raise ValueError(f"{where}: unknown keys {sorted(unknown)}")
    kind = spec.get("type")
    if kind not in TYPES:
        raise ValueError(f"{where}: type must be one of {sorted(TYPES)}, not {kind!r}")

    schema: dict[str, Any]
    if kind == "string":
        schema = {"type": "string"}
    elif kind == "int":
        schema = {"type": "integer"}
    elif kind == "number":
        schema = {"type": "number"}
    elif kind == "bool":
        schema = {"type": "boolean"}
    elif kind == "image":
        schema = {"type": "string", "format": "demo-image"}
        if "images" in spec:
            images = spec["images"]
            if not isinstance(images, list) or not images or not all(isinstance(i, str) for i in images):
                raise ValueError(f"{where}: images must be a non-empty list of catalog keys")
            schema["pattern"] = "^(?:" + "|".join(re.escape(i) for i in images) + ")(?:[:@]|$)"
            schema["x-images"] = list(images)
    elif kind == "enum":
        values = spec.get("values")
        if not isinstance(values, list) or not values:
            raise ValueError(f"{where}: an enum needs a non-empty 'values' list")
        schema = {"enum": values}
    elif kind == "list":
        schema = {"type": "array"}
        if "items" in spec:
            schema["items"] = field_schema(spec["items"], f"{where}.items")
    elif kind == "map":
        schema = {"type": "object"}
        if "values" in spec:
            schema["additionalProperties"] = field_schema(spec["values"], f"{where}.values")
    else:  # object
        schema = object_schema(spec.get("properties") or {}, where)

    if "images" in spec and kind != "image":
        raise ValueError(f"{where}: images is for an image input")
    if "only_with" in spec:
        only = spec["only_with"]
        if not isinstance(only, list) or not all(isinstance(i, str) for i in only):
            raise ValueError(f"{where}: only_with must be a list of component names")
    if "suggestions" in spec and (not isinstance(spec["suggestions"], str) or kind not in ("list", "map", "string")):
        raise ValueError(f"{where}: suggestions is a file in the component's folder, for a list, map or string")
    if "suggestion_extras" in spec:
        _check_extras(spec, kind, where)
    if "suggest_from" in spec:
        refs_ = spec["suggest_from"]
        if not isinstance(refs_, list) or not all(
            isinstance(r, str) and re.match(r"^[a-z][a-z0-9_-]*\.[a-z_][a-z0-9_.]*$", r) for r in refs_
        ):
            raise ValueError(f"{where}: suggest_from must be a list of <component>.<input>")
    if "min" in spec:
        schema["minItems" if kind == "list" else "minimum"] = spec["min"]
    if "max" in spec:
        schema["maxItems" if kind == "list" else "maximum"] = spec["max"]
    if "description" in spec:
        schema["description"] = spec["description"]
    if "default" in spec:
        schema["default"] = spec["default"]
    if spec.get("optional") and "default" not in spec:
        # Optional with no default: may be absent, or explicitly null.
        schema = {"anyOf": [schema, {"type": "null"}], **({"description": spec["description"]} if "description" in spec else {})}
    return schema


def _check_extras(spec: dict, kind: str, where: str) -> None:
    """suggestion_extras: for a list with suggestions, each key a text label
    and total, and none of them a key with a meaning of its own."""
    extras = spec["suggestion_extras"]
    if kind != "list" or "suggestions" not in spec:
        raise ValueError(f"{where}: suggestion_extras is for a list input with suggestions")
    if not isinstance(extras, dict) or not all(
        isinstance(key, str) and isinstance(how, dict) and set(how) <= {"label", "total"} and all(isinstance(t, str) for t in how.values())
        for key, how in extras.items()
    ):
        raise ValueError(f"{where}: suggestion_extras maps a key in the suggestions file to its label and total texts")
    own = set(((spec.get("items") or {}).get("properties")) or {})
    clash = sorted(set(extras) & (own | SUGGESTION_KEYS))
    if clash:
        raise ValueError(
            f"{where}: suggestion_extras {clash} are not extras: the input's own keys go in the file, and note and requires have a meaning of their own"
        )


def object_schema(fields: dict, where: str) -> dict:
    """A closed object from a {name: definition} block; dotted names nest."""
    nested: dict[str, Any] = {}
    for name, spec in fields.items():
        head, _, rest = name.partition(".")
        if rest:
            nested.setdefault(head, {}).setdefault("__dotted__", {})[rest] = spec
        else:
            nested[head] = spec

    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, spec in nested.items():
        if isinstance(spec, dict) and "__dotted__" in spec:
            sub = object_schema(spec["__dotted__"], f"{where}.{name}")
            properties[name] = sub
            # A group is required only if something inside it is.
            if sub.get("required"):
                required.append(name)
            else:
                properties[name]["default"] = {}
        else:
            properties[name] = field_schema(spec, f"{where}.{name}")
            if not spec.get("optional") and "default" not in spec:
                required.append(name)
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = sorted(required)
    return schema


# Keys every components.<name> entry may carry besides the component's inputs.
RESERVED_ENTRY_KEYS = {"enabled", "source", "version", "sha256", "terraform_vars"}


def component_entry_schema(inputs: dict, name: str) -> dict:
    """What `components.<name>` in an environment file may contain."""
    schema = object_schema({k: v for k, v in inputs.items() if k not in RESERVED_ENTRY_KEYS}, f"{name}.inputs")
    schema["properties"]["enabled"] = {"type": "boolean", "default": True}
    schema["properties"]["source"] = {"type": "string"}
    schema["properties"]["terraform_vars"] = {
        "type": "object",
        "description": "Terraform variables the inputs do not cover, passed to every terraform stage that declares them",
        "default": {},
    }
    return schema


# --- Environment file ---------------------------------------------------------

TTL_PATTERN = r"^(\d+d)?(\d+h)?(\d+m)?(\d+s)?$"
TTL_RULE = "a duration such as 30m, 8h, 2d or 1d12h"
NOTIFY_RULE = "the webhook's URL, as a reference, never the value: env:NAME, op://vault/item/field or file:path"

ENV_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["name", "aws", "network", "components"],
    "properties": {
        "name": {
            "type": "string",
            "pattern": ENV_NAME_PATTERN,
            "description": "lowercase letters, digits and hyphens, starting with a letter, 11 characters at most (it prefixes account-wide AWS names)",
        },
        "aws": {
            "type": "object",
            "additionalProperties": False,
            "required": ["region", "keypair", "private_key"],
            "properties": {
                "region": {"type": "string"},
                "profile": {"type": "string"},
                "keypair": {"type": "string", "description": "EC2 key pair name in the region"},
                "private_key": {"type": "string", "description": "Local path to that key pair's private key"},
            },
        },
        "state": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "backend": {"type": "string", "default": "s3"},
                "config": {"type": "object", "default": {}},
            },
            "default": {"backend": "s3", "config": {}},
        },
        "tags": {"type": "object", "additionalProperties": {"type": "string"}, "default": {}},
        "network": {
            "type": "object",
            "additionalProperties": False,
            "required": ["domain", "admin_cidrs"],
            "properties": {
                "domain": {"type": "string"},
                "admin_cidrs": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string", "pattern": CIDR_PATTERN, "description": "a CIDR such as 203.0.113.4/32"},
                },
            },
        },
        "secrets": {
            "type": "object",
            "additionalProperties": {
                "type": "string",
                "pattern": SECRET_REF_PATTERN,
                "description": "a reference, never the value: env:NAME, op://vault/item/field or file:path",
            },
            "default": {},
        },
        "components": {"type": "object", "additionalProperties": {"type": ["object", "null"]}},
        "ttl": {
            "anyOf": [
                {"type": "string", "pattern": TTL_PATTERN, "description": TTL_RULE},
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["after"],
                    "properties": {
                        "after": {"type": "string", "pattern": TTL_PATTERN, "description": TTL_RULE},
                        "teardown": {
                            "enum": ["aws", "local"],
                            "description": "who tears it down: aws (the default with the s3 backend) or local",
                        },
                        "warn": {
                            "type": "string",
                            "pattern": TTL_PATTERN,
                            "description": "how long before the expiry to warn, such as 1h (the default) or 30m",
                        },
                        "notify": {
                            "anyOf": [
                                {"type": "string", "pattern": SECRET_REF_PATTERN, "description": NOTIFY_RULE},
                                {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["url"],
                                    "properties": {
                                        "url": {"type": "string", "pattern": SECRET_REF_PATTERN, "description": NOTIFY_RULE},
                                        "format": {
                                            "enum": ["slack", "discord", "ntfy", "json"],
                                            "description": "the body to send; by default told from the URL, else json",
                                        },
                                    },
                                },
                            ],
                            "description": "a webhook (Slack, Discord, ntfy or any that takes JSON) told of the warning and the "
                            "teardown's outcome; needs teardown: aws",
                        },
                    },
                },
            ],
            "description": "how long the environment lives from its first up, such as 8h or 2d",
        },
    },
}


# --- Component definition (component.yaml) -----------------------------------
#
# Also published as a JSON Schema file for editors: 'suse-demo component schema'
# prints it, and docs/component.schema.json is that output. The checks that
# need more than one file (an after: naming a real stage, a module folder
# that exists) are in model.load_component.

NAME_PATTERN = r"^[a-z][a-z0-9-]*$"
STAGE_PATTERN = r"^[a-z][a-z0-9_-]*$"
STAGE_NAME_RULE = "a stage name is lowercase letters, digits, _ and -, starting with a letter"
REFERENCE = "a ${{ ... }} reference, or text containing some"
DURATION_PATTERN = r"^(\d+h)?(\d+m)?(\d+s)?$"
QUOTA_KEYS = ["eips", "vpcs"]  # the keys of aws.QUOTA_CODES

# One input definition: the small type language field_schema turns into JSON
# Schema for the environment file. 'values' means the allowed values of an
# enum, and the definition of each value of a map.
_INPUT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["type"],
    "properties": {
        "type": {"enum": sorted(TYPES), "description": "image is a catalog key such as sles-16.0, with optional :arch and @ami-id"},
        "description": {"type": "string", "description": "Shown by suse-demo inputs and the wizard"},
        "default": {"description": "Used when the environment file leaves the input out"},
        "optional": {"type": "boolean", "description": "May be left out with no default; references to it resolve to null"},
        "items": {"$ref": "#/$defs/input", "description": "For a list: each item's definition"},
        "values": {
            "description": "For an enum: the allowed values. For a map: each value's definition",
            "anyOf": [{"type": "array", "minItems": 1}, {"$ref": "#/$defs/input"}],
        },
        "properties": {
            "type": "object",
            "additionalProperties": {"$ref": "#/$defs/input"},
            "description": "For an object: its fields; dotted names nest",
        },
        "min": {"type": "number", "description": "Smallest value, or for a list the fewest items"},
        "max": {"type": "number", "description": "Largest value, or for a list the most items"},
        "images": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string"},
            "description": "For an image: the catalog keys it accepts. The wizard offers only these, and validate rejects others",
        },
        "only_with": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Components the input is for: the wizard asks for it only when one of them is in the environment",
        },
        "suggestions": {
            "type": "string",
            "description": "A YAML file in the component's folder listing well-known values, which the wizard offers as a pick list",
        },
        "suggestion_extras": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "label": {
                        "type": "string",
                        "description": "Shown beside each entry that has the key, {value} replaced; blank hides it",
                    },
                    "total": {"type": "string", "description": "Shown under the list, {value} replaced by the sum over the ticked entries"},
                },
            },
            "description": "For a list with suggestions: how the wizard shows a key its entries carry beyond the input's own",
        },
        "suggest_from": {
            "type": "array",
            "items": {"type": "string", "pattern": "^[a-z][a-z0-9_-]*\\.[a-z_][a-z0-9_.]*$"},
            "description": "<component>.<input> whose names the wizard offers: a map's keys, a list's items, or a string",
        },
    },
    # "if" holds for an instance without the key, so each names it as required.
    "allOf": [
        {
            "if": {"required": ["type"], "properties": {"type": {"const": "enum"}}},
            "then": {"required": ["values"], "properties": {"values": {"type": "array"}}},
        },
        {"if": {"required": ["type"], "properties": {"type": {"const": "map"}}}, "then": {"properties": {"values": {"type": "object"}}}},
    ],
}

_ACTION = {
    "type": "object",
    "description": "Exactly one of terraform, ansible, script or http",
    "minProperties": 1,
    "maxProperties": 1,
    "additionalProperties": False,
    "properties": {
        "terraform": {
            "type": "object",
            "description": "Apply an OpenTofu module; its outputs become the stage's outputs",
            "additionalProperties": False,
            "required": ["module"],
            "properties": {
                "module": {"type": "string", "description": "Folder of the module, relative to the component"},
                "vars": {"type": "object", "description": f"Module variables; values may be {REFERENCE}"},
            },
        },
        "ansible": {
            "type": "object",
            "description": "Run a playbook. It has no outputs; facts it records go in files it writes",
            "additionalProperties": False,
            "required": ["playbook"],
            "properties": {
                "playbook": {"type": "string", "description": "Playbook path, relative to the component"},
                "inventory": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": "Inventory YAML, usually a terraform stage's inventory_yaml output; a list is merged",
                },
                "extra_vars": {"type": "object", "description": f"Passed with -e; null values are dropped. Values may be {REFERENCE}"},
                "limit": {"type": "string", "description": "Passed as --limit"},
                "files": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Files written (mode 0600) to the component's work folder, keyed by name, for content such as private keys; the playbook reads {{ demo_work_dir }}/<name>",
                },
            },
        },
        "script": {
            "type": "object",
            "description": "Run an executable in the component folder; a JSON object it writes to $SUSE_DEMO_OUTPUTS becomes the stage's outputs",
            "additionalProperties": False,
            "required": ["run"],
            "properties": {
                "run": {"type": "string", "description": "Executable path, relative to the component"},
                "args": {"type": "array", "description": f"Arguments; each may be {REFERENCE}"},
            },
        },
        "http": {
            "type": "object",
            "description": "Request a URL and check the status; with retry:, a readiness wait",
            "additionalProperties": False,
            "required": ["url"],
            "properties": {
                "url": {"type": "string"},
                "expect_status": {
                    "type": ["integer", "array"],
                    "items": {"type": "integer"},
                    "description": "Status, or statuses, that count as success (default 200)",
                },
                "insecure_tls": {"type": "boolean", "description": "Accept any certificate, for a self-signed endpoint"},
            },
        },
    },
}

_RETRY = {
    "type": "object",
    "description": "Run the action again until it succeeds or the timeout passes",
    "additionalProperties": False,
    "required": ["timeout"],
    "properties": {
        "timeout": {"type": "string", "pattern": DURATION_PATTERN, "description": "a duration such as 30s, 2m, 4h or 1h30m"},
        "interval": {"type": "string", "pattern": DURATION_PATTERN, "description": "a duration such as 30s, 2m, 4h or 1h30m (default 30s)"},
    },
}

_STAGE_REFS = {"type": "array", "items": {"type": "string"}}

COMPONENT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "suse-demo component",
    "description": "A component.yaml: what one component of a demo environment asks for and how it is deployed. See docs/writing-a-component.md.",
    "type": "object",
    "additionalProperties": False,
    "required": ["name", "version", "stages"],
    "$defs": {"input": _INPUT},
    "properties": {
        "name": {
            "type": "string",
            "pattern": NAME_PATTERN,
            "description": "lowercase letters, digits and hyphens, starting with a letter; the key under components: in an environment file",
        },
        "version": {"type": "string", "description": "This component's version, such as 1.2.0; env.lock records it"},
        "requires_tool": {"type": "string", "description": "Versions of suse-demo this component works with, such as '>=0.2' or '~> 0.3'"},
        "description": {"type": "string", "description": "One line, shown by suse-demo list and the wizard"},
        "providers": {"type": "array", "items": {"type": "string"}, "description": "Clouds it runs on (default [aws])"},
        "depends_on": {
            "type": "array",
            "items": {"type": "string", "pattern": NAME_PATTERN},
            "description": "Components whose outputs this one uses; they are deployed first and torn down after it",
        },
        "quotas": {
            "type": "object",
            "propertyNames": {"enum": QUOTA_KEYS},
            "additionalProperties": {"type": "integer", "minimum": 0},
            "description": "How many of each regional AWS quota it uses; validate checks there is room",
        },
        "permissions": {
            "type": "object",
            "description": "AWS actions it needs, by service: {ec2: [RunInstances, ...]}. validate and up check them",
            "propertyNames": {"pattern": r"^[a-z0-9-]+$"},
            "additionalProperties": {"type": "array", "items": {"type": "string", "pattern": r"^[A-Za-z0-9]+$"}},
        },
        "inputs": {
            "type": "object",
            "description": "What an environment file may set under components.<name>; dotted names nest (server.instance_type)",
            "propertyNames": {"pattern": r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$"},
            "additionalProperties": {"$ref": "#/$defs/input"},
        },
        "secrets": {
            "type": "object",
            "description": "Secrets it needs. The environment file maps each name to a reference (env:, op:// or file:), never the value",
            "propertyNames": {"pattern": r"^[a-z][a-z0-9_]*$"},
            "additionalProperties": {
                "type": ["object", "null"],
                "additionalProperties": False,
                "properties": {"description": {"type": "string"}},
            },
        },
        "stages": {
            "type": "object",
            "description": "What up runs, in an order set by after:. Each stage is skipped when its inputs and code are unchanged",
            "minProperties": 1,
            "propertyNames": {"pattern": STAGE_PATTERN, "description": STAGE_NAME_RULE},
            "additionalProperties": {
                "type": "object",
                "additionalProperties": False,
                "required": ["action"],
                "properties": {
                    "description": {"type": "string"},
                    "after": {
                        **_STAGE_REFS,
                        "description": "Stages that must finish first: a stage of this component, or <component>.<stage> of one in depends_on",
                    },
                    "when": {"type": "string", "description": f"{REFERENCE}; the stage is skipped when it is empty, false or null"},
                    "retry": _RETRY,
                    "action": _ACTION,
                },
            },
        },
        "destroy": {
            "type": "object",
            "description": "Steps down runs while tearing this component down; terraform stages are destroyed in reverse order on their own",
            "propertyNames": {"pattern": STAGE_PATTERN, "description": STAGE_NAME_RULE},
            "additionalProperties": {
                "type": "object",
                "additionalProperties": False,
                "required": ["action"],
                "properties": {
                    "description": {"type": "string"},
                    "before": {
                        **_STAGE_REFS,
                        "description": "Run just before these stages of this component are destroyed (default: before any of them)",
                    },
                    "best_effort": {"type": "boolean", "description": "A failure is reported but does not stop the teardown"},
                    "action": _ACTION,
                },
            },
        },
        "ready": {"type": "string", "description": "The stage after which dependants may start (default: the last stage)"},
        "show": {
            "type": "object",
            "description": "What suse-demo outputs prints, by label: text with references, or {file: name} for a file in the component's work folder",
            "additionalProperties": {
                "anyOf": [
                    {"type": "string"},
                    {"type": "object", "additionalProperties": False, "required": ["file"], "properties": {"file": {"type": "string"}}},
                ]
            },
        },
        "hosts": {
            "type": "object",
            "description": "Machines suse-demo outputs lists, by label: a reference to an inventory_yaml output or a map of hosts",
            "additionalProperties": {"type": "string"},
        },
    },
}


# --- Validation ----------------------------------------------------------------


def _format_checker(catalog_keys: set[str]) -> jsonschema.FormatChecker:
    checker = jsonschema.FormatChecker()

    @checker.checks("demo-image", raises=ValueError)
    def _image(value: object) -> bool:
        if not isinstance(value, str):
            return True
        match = re.match(IMAGE_PATTERN, value)
        if not match:
            raise ValueError(f"{value!r} is not <image>[:<arch>][@<ami id>] (arch: x86_64, amd64, amd, arm64, aarch64 or arm)")
        if match.group(1) not in catalog_keys:
            raise ValueError(f"{match.group(1)!r} is not in the image catalog; known: {', '.join(sorted(catalog_keys))}")
        return True

    return checker


def validate(instance: Any, schema: dict, where: str, catalog_keys: set[str] | None = None) -> list[str]:
    """Every problem with instance against schema, as readable lines."""
    problems = []
    for path, message in problems_at(instance, schema, catalog_keys):
        joined = ".".join(str(p) for p in path)
        problems.append(f"{where}.{joined}: {message}" if joined else f"{where}: {message}")
    return problems


def problems_at(instance: Any, schema: dict, catalog_keys: set[str] | None = None) -> list[tuple[tuple, str]]:
    """Every problem with instance against schema: (the path to the value, the message)."""
    validator_cls = jsonschema.validators.validator_for(schema)
    validator = validator_cls(schema, format_checker=_format_checker(catalog_keys or set()))
    problems = []
    for error in sorted(validator.iter_errors(instance), key=lambda e: list(e.absolute_path)):
        if error.validator == "anyOf" and error.context:
            error = _likeliest(error.context)
        problems.append((tuple(error.absolute_path), _message(error)))
    return problems


def _likeliest(alternatives: list) -> Any:
    """Of the ways an anyOf failed, the one most likely meant: an alternative
    that failed on its type was probably not meant, so prefer the others, and
    the deepest of those (it got furthest)."""
    meant = [e for e in alternatives if not (e.validator == "type" and len(e.relative_schema_path) == 2)] or alternatives
    best = max(meant, key=lambda e: len(e.absolute_path))
    if best.validator == "anyOf" and best.context:
        return _likeliest(best.context)
    return best


def _short(value: Any, limit: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _message(error: Any) -> str:
    kind, schema, instance = error.validator, error.schema, error.instance
    if kind == "additionalProperties" and isinstance(instance, dict):
        allowed = sorted((schema.get("properties") or {}).keys())
        return error.message + (f" (allowed: {', '.join(allowed)})" if allowed else "")
    if kind == "pattern" and schema.get("x-images"):
        return f"{instance!r}: this input takes {', '.join(schema['x-images'])}"
    if kind == "pattern" and schema.get("description"):
        return f"{instance!r} is not valid: {schema['description']}"
    if kind in ("minProperties", "maxProperties") and isinstance(instance, dict) and schema.get("description"):
        return f"{schema['description']}; found {', '.join(instance) or 'none'}"
    if kind == "format" and error.cause is not None:
        return str(error.cause)  # the format checker's own explanation
    if kind == "type":
        expected = schema["type"] if isinstance(schema["type"], str) else " or ".join(schema["type"])
        return f"{_short(instance)} is not of type {expected}"
    return error.message


def apply_defaults(instance: Any, schema: dict) -> Any:
    """A copy of instance with schema defaults filled in, recursively."""
    if "anyOf" in schema:
        if instance is None:
            return None
        return apply_defaults(instance, schema["anyOf"][0])
    instance = copy.deepcopy(instance)
    if schema.get("type") == "object" and isinstance(instance, dict):
        for name, sub in (schema.get("properties") or {}).items():
            if name not in instance and "default" in sub:
                instance[name] = copy.deepcopy(sub["default"])
            if name in instance:
                instance[name] = apply_defaults(instance[name], sub)
        extra = schema.get("additionalProperties")
        if isinstance(extra, dict):
            for name in instance:
                if name not in (schema.get("properties") or {}):
                    instance[name] = apply_defaults(instance[name], extra)
    elif schema.get("type") == "array" and isinstance(instance, list) and isinstance(schema.get("items"), dict):
        instance = [apply_defaults(item, schema["items"]) for item in instance]
    return instance


def check_or_raise(problems: list[str]) -> None:
    if problems:
        raise ValidationError(problems)
