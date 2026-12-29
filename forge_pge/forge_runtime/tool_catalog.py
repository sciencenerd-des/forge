"""Built-in executor tool contracts shared by prompt, grammar and dispatch.

A contract describes a known operation; it never grants permission to execute it.
Workspace, shell, network and evidence policy stay with the existing handlers.
Only the stable, documented coding tools are included in the constrained model
menu. Older unconstrained responses can still use the explicitly listed legacy
operations; they are validated too, but are not promoted into the new menu.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ToolSpec:
    name: str
    signature: str
    description: str
    capability: str
    parameters: dict[str, Any]
    required: tuple[str, ...] = ()
    advertised: bool = True

    def schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": deepcopy(self.parameters),
                "required": list(self.required), "additionalProperties": False}

    def manifest(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description,
                "signature": self.signature, "capability": self.capability,
                "advertised": self.advertised, "parameters": self.schema()}


def _text(*, nonempty: bool = False) -> dict:
    return {"type": "string", **({"minLength": 1} if nonempty else {})}


def _integer(minimum: int = 1, maximum: int = 600) -> dict:
    return {"type": "integer", "minimum": minimum, "maximum": maximum}


_PATH = _text(nonempty=True)
_STRING = _text()
_BOOL = {"type": "boolean"}
_TIMEOUT = _integer()
_COMMAND = {"anyOf": [_text(nonempty=True),
                       {"type": "array", "minItems": 1, "items": _text(nonempty=True)}]}
_EDIT = {"type": "object", "properties": {
    "old_string": _text(nonempty=True), "new_string": _STRING, "replace_all": _BOOL,
}, "required": ["old_string", "new_string"], "additionalProperties": False}


_SPECS = (
    ToolSpec("read_file", 'read_file(path)', "Read the current file before editing it.",
             "workspace-read", {"path": _PATH}, ("path",)),
    ToolSpec("edit_file", 'edit_file(path, old_string, new_string, replace_all=false)',
             "Replace one exact unique snippet; prefer this to rewriting a file. Request "
             "replace_all=true only for deliberate replacements of all matches.", "workspace-write",
             {"path": _PATH, **_EDIT["properties"]}, ("path", "old_string", "new_string")),
    ToolSpec("multi_edit", 'multi_edit(path, edits=[{old_string, new_string}])',
             "Apply ordered exact edits to one file, all or none if an edit is invalid.", "workspace-write",
             {"path": _PATH, "edits": {"type": "array", "minItems": 1, "maxItems": 50, "items": _EDIT}},
             ("path", "edits")),
    ToolSpec("write_file", 'write_file(path, content)', "Create a new file; use edit_file to modify existing code.",
             "workspace-write", {"path": _PATH, "content": _STRING}, ("path", "content")),
    ToolSpec("run_command", 'run_command(command, timeout_seconds=120)',
             "Run a bounded command in the selected workspace; use argv arrays for literal arguments and a string for shell pipelines.",
             "workspace-execution", {"command": _COMMAND, "timeout_seconds": _TIMEOUT}, ("command",)),
    ToolSpec("bash", 'bash(command, timeout_seconds=120)',
             "Run a bounded shell line in the selected workspace, for pipelines or redirects.",
             "workspace-execution", {"command": _text(nonempty=True), "timeout_seconds": _TIMEOUT}, ("command",), False),
    ToolSpec("list_files", 'list_files(path=".", limit=200)', "List a bounded set of workspace entries.",
             "workspace-read", {"path": _PATH, "limit": _integer(1, 2000)}),
    ToolSpec("search_text", 'search_text(query, path=".")', "Search workspace text using a regular expression.",
             "workspace-read", {"query": {"type": "string", "minLength": 1, "maxLength": 500}, "path": _PATH},
             ("query",)),
    ToolSpec("git_diff", 'git_diff(ref="HEAD", path="")', "Inspect changes; do not commit or push.",
             "workspace-read", {"ref": _text(nonempty=True), "path": _STRING}),
    # Scratch notebooks require separate isolation review. Keep existing
    # unconstrained compatibility but do not advertise them in the core menu.
    ToolSpec("notebook_cell", 'notebook_cell(source, path, cell_type, execute)',
             "Create a scratch notebook cell; never counts as completion evidence.", "workspace-execution",
             {"source": _text(nonempty=True), "path": _PATH, "cell_type": {"type": "string", "enum": ["code", "markdown"]},
              "execute": _BOOL, "timeout_seconds": _TIMEOUT}, ("source",), False),
    # These were accepted by the unconstrained executor before this catalog.
    # Retain validation compatibility without expanding the structured grammar.
    ToolSpec("install_deps", 'install_deps(packages, manager="pip")', "Install project dependencies; may access network.",
             "workspace-network-execution", {"packages": _COMMAND, "manager": {"type": "string", "enum": ["pip", "python", "pip3", "npm", "node", "brew", "cargo"]}},
             ("packages",), False),
    ToolSpec("grep", 'grep(pattern, path=".")', "Legacy spelling for search_text.", "workspace-read",
             {"pattern": _text(nonempty=True), "path": _PATH}, ("pattern",), False),
    ToolSpec("glob", 'glob(pattern="**/*")', "Legacy workspace pattern match.", "workspace-read",
             {"pattern": _text(nonempty=True)}, (), False),
    ToolSpec("fetch_doc", 'fetch_doc(url)', "Legacy documentation retrieval; may access network.",
             "network", {"url": _text(nonempty=True)}, ("url",), False),
    ToolSpec("browser_fetch", 'browser_fetch(url)', "Legacy allowlisted HTTP fetch.",
             "network", {"url": _text(nonempty=True)}, ("url",), False),
    ToolSpec("recall_memory", 'recall_memory(query, memory_type, limit)', "Legacy durable-memory lookup; requires a memory context.",
             "memory-read", {"query": _text(nonempty=True), "memory_type": {"type": ["string", "null"]},
                             "limit": _integer(1, 10)}, ("query",), False),
)
_TOOL_SPECS = {spec.name: spec for spec in _SPECS}
_VALIDATOR_SCHEMAS = {spec.name: spec.schema() for spec in _SPECS}


def tool_manifest() -> list[dict[str, Any]]:
    return [spec.manifest() for spec in _SPECS]


def model_tool_names() -> list[str]:
    return [spec.name for spec in _SPECS if spec.advertised]


def tool_prompt() -> str:
    return "\n".join(f"- {spec.signature}: {spec.description}"
                     for spec in _SPECS if spec.advertised)


def _valid(value: Any, schema: dict, path: str) -> None:
    """Validate the deliberately small JSON-schema vocabulary used above."""
    if "anyOf" in schema:
        for option in schema["anyOf"]:
            try:
                _valid(value, option, path)
                return
            except ValueError:
                continue
        raise ValueError(f"{path} has an invalid type or value")
    types = schema.get("type")
    if isinstance(types, str):
        types = [types]
    matches = {"string": isinstance(value, str), "integer": type(value) is int,
               "boolean": type(value) is bool, "array": isinstance(value, list),
               "object": isinstance(value, dict), "null": value is None}
    if not any(matches.get(kind, False) for kind in types or []):
        raise ValueError(f"{path} must be {' or '.join(types or [])}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path} has an unsupported value")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 2**63):
            raise ValueError(f"{path} has an invalid length")
    elif type(value) is int:
        if not schema.get("minimum", -(2**63)) <= value <= schema.get("maximum", 2**63):
            raise ValueError(f"{path} is outside the permitted range")
    elif isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 2**63):
            raise ValueError(f"{path} has an invalid item count")
        for i, item in enumerate(value):
            _valid(item, schema["items"], f"{path}[{i}]")
    elif isinstance(value, dict):
        fields = schema.get("properties", {})
        if any(key not in value for key in schema.get("required", [])):
            raise ValueError(f"{path} is missing required fields")
        if schema.get("additionalProperties") is False and any(key not in fields for key in value):
            raise ValueError(f"{path} contains unsupported fields")
        for key in fields.keys() & value.keys():
            _valid(value[key], fields[key], f"{path}.{key}")


def validate_tool_call(name: Any, arguments: Any) -> dict[str, Any]:
    """Validate before any alignment check, sandbox setup, or tool side effect."""
    schema = _VALIDATOR_SCHEMAS.get(name) if isinstance(name, str) else None
    if schema is None:
        raise ValueError("unknown tool name")
    if not isinstance(arguments, dict):
        raise ValueError("tool arguments must be an object")
    normalized = dict(arguments)
    if name == "run_command" and "argv" in normalized:
        if "command" in normalized and normalized["command"] != normalized["argv"]:
            raise ValueError("command and argv disagree")
        normalized["command"] = normalized.pop("argv")
    _valid(normalized, schema, "arguments")
    return normalized
