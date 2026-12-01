"""Structured diffs for typed sources: OpenAPI specs and package metadata.

``openapi_diff`` compares two parsed specs operation by operation and tags
changes that can break existing clients. ``package_diff`` compares two package
metadata snapshots. Both return ``{"changes": [...], "breaking": bool}`` with
an empty ``changes`` list when nothing relevant moved.
"""

from __future__ import annotations

import re
from typing import Any

HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_MAX_SCHEMA_DEPTH = 12
_MISSING = object()


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


# --------------------------------------------------------------------------- $ref resolution


def _pointer_get(spec: dict[str, Any], ref: str) -> Any:
    """Follow a local JSON pointer such as ``#/components/schemas/User``; ``_MISSING`` otherwise."""
    if not ref.startswith("#/"):
        return _MISSING
    node: Any = spec
    for raw in ref[2:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return _MISSING
    return node


def _deref(node: Any, spec: dict[str, Any], stack: tuple[str, ...]) -> tuple[Any, tuple[str, ...]]:
    """Resolve chained local ``$ref``s. A ref already on ``stack`` (a cycle) is left unresolved."""
    while isinstance(node, dict) and isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if ref in stack:
            return {"$ref": ref, "x-docpull-cycle": True}, stack
        target = _pointer_get(spec, ref)
        if target is _MISSING:
            return {"$ref": ref}, stack
        stack = (*stack, ref)
        node = target
    return node, stack


# --------------------------------------------------------------------------- schema walk


def _schema_type(schema: Any) -> str | None:
    if not isinstance(schema, dict):
        return None
    value = schema.get("type")
    if isinstance(value, list):
        return "|".join(sorted(str(item) for item in value))
    if value is not None:
        return str(value)
    if "$ref" in schema:
        return "ref:" + str(schema["$ref"])
    if "properties" in schema:
        return "object"
    if "items" in schema:
        return "array"
    return None


def _merged(
    schema: Any, spec: dict[str, Any], stack: tuple[str, ...]
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Dereference and fold ``allOf`` members into one object view (properties, required, enum)."""
    node, stack = _deref(schema, spec, stack)
    if not isinstance(node, dict):
        return {}, stack
    if not isinstance(node.get("allOf"), list):
        return node, stack
    merged: dict[str, Any] = {k: v for k, v in node.items() if k != "allOf"}
    properties = dict(_as_dict(merged.get("properties")))
    required = list(_as_list(merged.get("required")))
    for member in node["allOf"]:
        part, _ = _merged(member, spec, stack)
        if isinstance(part.get("properties"), dict):
            properties.update(part["properties"])
        if isinstance(part.get("required"), list):
            required.extend(part["required"])
        if "type" in part and "type" not in merged:
            merged["type"] = part["type"]
    if properties:
        merged["properties"] = properties
    if required:
        merged["required"] = sorted(set(map(str, required)))
    return merged, stack


def _compare_schema(
    old: Any,
    new: Any,
    *,
    old_spec: dict[str, Any],
    new_spec: dict[str, Any],
    direction: str,
    where: str,
    base: dict[str, Any],
    out: list[dict[str, Any]],
    old_stack: tuple[str, ...] = (),
    new_stack: tuple[str, ...] = (),
    depth: int = 0,
) -> None:
    """Compare two schemas; ``direction`` is ``request`` or ``response``."""
    if depth > _MAX_SCHEMA_DEPTH:
        return
    old_node, old_stack = _merged(old, old_spec, old_stack)
    new_node, new_stack = _merged(new, new_spec, new_stack)
    if old_node.get("x-docpull-cycle") or new_node.get("x-docpull-cycle"):
        return
    old_type, new_type = _schema_type(old_node), _schema_type(new_node)
    if old_type and new_type and old_type != new_type:
        out.append(
            {
                **base,
                "type": f"{direction}_type_changed",
                "location": where,
                "from": old_type,
                "to": new_type,
                "breaking": True,
            }
        )
        return
    _compare_enum(old_node, new_node, base=base, where=where, direction=direction, out=out)
    old_props = _as_dict(old_node.get("properties"))
    new_props = _as_dict(new_node.get("properties"))
    old_required = set(map(str, _as_list(old_node.get("required"))))
    new_required = set(map(str, _as_list(new_node.get("required"))))
    for name in sorted(set(old_props) - set(new_props)):
        out.append(
            {
                **base,
                "type": f"{direction}_property_removed",
                "location": f"{where}.{name}",
                "breaking": True,
            }
        )
    for name in sorted(set(new_props) - set(old_props)):
        required = name in new_required
        out.append(
            {
                **base,
                "type": f"{direction}_property_added",
                "location": f"{where}.{name}",
                "required": required,
                "breaking": direction == "request" and required,
            }
        )
    for name in sorted(set(old_props) & set(new_props)):
        if name in new_required and name not in old_required:
            out.append(
                {
                    **base,
                    "type": f"{direction}_property_became_required",
                    "location": f"{where}.{name}",
                    "breaking": direction == "request",
                }
            )
        _compare_schema(
            old_props[name],
            new_props[name],
            old_spec=old_spec,
            new_spec=new_spec,
            direction=direction,
            where=f"{where}.{name}",
            base=base,
            out=out,
            old_stack=old_stack,
            new_stack=new_stack,
            depth=depth + 1,
        )
    if "items" in old_node and "items" in new_node:
        _compare_schema(
            old_node["items"],
            new_node["items"],
            old_spec=old_spec,
            new_spec=new_spec,
            direction=direction,
            where=f"{where}[]",
            base=base,
            out=out,
            old_stack=old_stack,
            new_stack=new_stack,
            depth=depth + 1,
        )


def _compare_enum(
    old: dict[str, Any],
    new: dict[str, Any],
    *,
    base: dict[str, Any],
    where: str,
    direction: str,
    out: list[dict[str, Any]],
) -> None:
    old_enum, new_enum = old.get("enum"), new.get("enum")
    if not isinstance(old_enum, list) or not isinstance(new_enum, list):
        return
    old_values = {repr(value): value for value in old_enum}
    new_values = {repr(value): value for value in new_enum}
    removed = [old_values[key] for key in sorted(set(old_values) - set(new_values))]
    added = [new_values[key] for key in sorted(set(new_values) - set(old_values))]
    if removed:
        out.append(
            {
                **base,
                "type": f"{direction}_enum_value_removed",
                "location": where,
                "values": removed,
                "breaking": True,
            }
        )
    if added:
        out.append(
            {
                **base,
                "type": f"{direction}_enum_value_added",
                "location": where,
                "values": added,
                "breaking": False,
            }
        )


# --------------------------------------------------------------------------- operations


def _operations(spec: dict[str, Any]) -> dict[tuple[str, str], tuple[dict[str, Any], list[Any]]]:
    operations: dict[tuple[str, str], tuple[dict[str, Any], list[Any]]] = {}
    paths = spec.get("paths")
    if not isinstance(paths, dict):
        return operations
    for path, item in paths.items():
        item, _ = _deref(item, spec, ())
        if not isinstance(item, dict):
            continue
        shared = _as_list(item.get("parameters"))
        for method, operation in item.items():
            if str(method).lower() in HTTP_METHODS and isinstance(operation, dict):
                operations[(str(method).upper(), str(path))] = (operation, shared)
    return operations


def _parameters(
    operation: dict[str, Any], shared: list[Any], spec: dict[str, Any]
) -> dict[tuple[str, str], dict[str, Any]]:
    params: dict[tuple[str, str], dict[str, Any]] = {}
    own = _as_list(operation.get("parameters"))
    for raw in [*shared, *own]:
        param, _ = _deref(raw, spec, ())
        if isinstance(param, dict) and param.get("name"):
            params[(str(param.get("in") or ""), str(param["name"]))] = param
    return params


def _param_schema(param: dict[str, Any]) -> Any:
    # OpenAPI 3 nests the schema; Swagger 2 keeps type/enum on the parameter itself.
    return (
        param.get("schema")
        if "schema" in param
        else {k: v for k, v in param.items() if k in {"type", "enum", "items"}}
    )


def _media_schemas(container: Any, spec: dict[str, Any]) -> dict[str, Any]:
    node, _ = _deref(container, spec, ())
    if not isinstance(node, dict):
        return {}
    content = node.get("content")
    if isinstance(content, dict):
        return {
            str(media): body.get("schema")
            for media, body in content.items()
            if isinstance(body, dict) and "schema" in body
        }
    if "schema" in node:  # Swagger 2 response
        return {"*": node["schema"]}
    return {}


def _compare_operation(
    method: str,
    path: str,
    old: tuple[dict[str, Any], list[Any]],
    new: tuple[dict[str, Any], list[Any]],
    old_spec: dict[str, Any],
    new_spec: dict[str, Any],
    out: list[dict[str, Any]],
) -> None:
    base = {"method": method, "path": path}
    old_params = _parameters(old[0], old[1], old_spec)
    new_params = _parameters(new[0], new[1], new_spec)
    for key in sorted(set(old_params) - set(new_params)):
        out.append({**base, "type": "parameter_removed", "in": key[0], "name": key[1], "breaking": True})
    for key in sorted(set(new_params) - set(old_params)):
        required = bool(new_params[key].get("required"))
        out.append(
            {
                **base,
                "type": "parameter_added",
                "in": key[0],
                "name": key[1],
                "required": required,
                "breaking": required,
            }
        )
    for key in sorted(set(old_params) & set(new_params)):
        old_param, new_param = old_params[key], new_params[key]
        old_required, new_required = bool(old_param.get("required")), bool(new_param.get("required"))
        if old_required != new_required:
            out.append(
                {
                    **base,
                    "type": "parameter_required_changed",
                    "in": key[0],
                    "name": key[1],
                    "from": old_required,
                    "to": new_required,
                    "breaking": new_required,
                }
            )
        where = f"parameter.{key[0]}.{key[1]}"
        if key[0] == "body":  # Swagger 2 request body
            _compare_schema(
                old_param.get("schema"),
                new_param.get("schema"),
                old_spec=old_spec,
                new_spec=new_spec,
                direction="request",
                where="body",
                base=base,
                out=out,
            )
            continue
        _compare_schema(
            _param_schema(old_param),
            _param_schema(new_param),
            old_spec=old_spec,
            new_spec=new_spec,
            direction="request",
            where=where,
            base=base,
            out=out,
        )

    old_body, _ = _deref(old[0].get("requestBody"), old_spec, ())
    new_body, _ = _deref(new[0].get("requestBody"), new_spec, ())
    old_media = _media_schemas(old_body, old_spec)
    new_media = _media_schemas(new_body, new_spec)
    if (
        isinstance(new_body, dict)
        and new_body.get("required")
        and not (isinstance(old_body, dict) and old_body.get("required"))
    ):
        out.append({**base, "type": "request_body_became_required", "breaking": True})
    for media in sorted(set(old_media) - set(new_media)):
        out.append({**base, "type": "request_media_type_removed", "media_type": media, "breaking": True})
    for media in sorted(set(old_media) & set(new_media)):
        _compare_schema(
            old_media[media],
            new_media[media],
            old_spec=old_spec,
            new_spec=new_spec,
            direction="request",
            where="body" if media == "*" else f"body[{media}]",
            base=base,
            out=out,
        )

    old_responses = _as_dict(old[0].get("responses"))
    new_responses = _as_dict(new[0].get("responses"))
    for code in sorted(set(map(str, old_responses)) - set(map(str, new_responses))):
        out.append({**base, "type": "response_code_removed", "status": code, "breaking": True})
    for code in sorted(set(map(str, new_responses)) - set(map(str, old_responses))):
        out.append({**base, "type": "response_code_added", "status": code, "breaking": False})
    old_by_code = {str(k): v for k, v in old_responses.items()}
    new_by_code = {str(k): v for k, v in new_responses.items()}
    for code in sorted(set(old_by_code) & set(new_by_code)):
        old_media = _media_schemas(old_by_code[code], old_spec)
        new_media = _media_schemas(new_by_code[code], new_spec)
        for media in sorted(set(old_media) & set(new_media)):
            _compare_schema(
                old_media[media],
                new_media[media],
                old_spec=old_spec,
                new_spec=new_spec,
                direction="response",
                where=f"response[{code}]" if media == "*" else f"response[{code}][{media}]",
                base={**base, "status": code},
                out=out,
            )


def openapi_diff(old_spec: dict[str, Any], new_spec: dict[str, Any]) -> dict[str, Any]:
    """Operation-level OpenAPI diff with ``breaking`` tags.

    Removals, new required parameters or request properties, a request body
    that became required, removed enum values, removed response codes and type
    changes are breaking. Local ``$ref``s are resolved; a cyclic ref stops the
    walk at the repeat instead of recursing.
    """
    old_ops = _operations(old_spec if isinstance(old_spec, dict) else {})
    new_ops = _operations(new_spec if isinstance(new_spec, dict) else {})
    changes: list[dict[str, Any]] = []
    for method, path in sorted(set(old_ops) - set(new_ops), key=lambda k: (k[1], k[0])):
        changes.append({"type": "endpoint_removed", "method": method, "path": path, "breaking": True})
    for method, path in sorted(set(new_ops) - set(old_ops), key=lambda k: (k[1], k[0])):
        changes.append({"type": "endpoint_added", "method": method, "path": path, "breaking": False})
    for method, path in sorted(set(old_ops) & set(new_ops), key=lambda k: (k[1], k[0])):
        _compare_operation(
            method, path, old_ops[(method, path)], new_ops[(method, path)], old_spec, new_spec, changes
        )
    return {
        "changes": changes,
        "breaking": any(change.get("breaking") for change in changes),
        "breaking_count": sum(1 for change in changes if change.get("breaking")),
    }


# --------------------------------------------------------------------------- packages


def _major(version: Any) -> int | None:
    match = re.match(r"\s*[vV]?(\d+)", str(version or ""))
    return int(match.group(1)) if match else None


def package_diff(old_meta: dict[str, Any], new_meta: dict[str, Any]) -> dict[str, Any]:
    """Diff two package snapshots: version, dependencies, deprecation and license.

    A major version bump is tagged breaking; dependency, deprecation and license
    changes are reported without the tag.
    """
    old_meta = old_meta if isinstance(old_meta, dict) else {}
    new_meta = new_meta if isinstance(new_meta, dict) else {}
    changes: list[dict[str, Any]] = []
    old_version = (
        old_meta.get("version") or old_meta.get("resolved_version") or old_meta.get("latest_version")
    )
    new_version = (
        new_meta.get("version") or new_meta.get("resolved_version") or new_meta.get("latest_version")
    )
    if old_version != new_version:
        old_major, new_major = _major(old_version), _major(new_version)
        changes.append(
            {
                "type": "version_changed",
                "from": old_version,
                "to": new_version,
                "breaking": old_major is not None and new_major is not None and new_major > old_major,
            }
        )
    # A side without dependency or license facts is unknown, not empty: only
    # compare when both snapshots carry the field.
    both_deps = isinstance(old_meta.get("dependencies"), dict) and isinstance(
        new_meta.get("dependencies"), dict
    )
    old_deps = _as_dict(old_meta.get("dependencies")) if both_deps else {}
    new_deps = _as_dict(new_meta.get("dependencies")) if both_deps else {}
    for name in sorted(set(new_deps) - set(old_deps)):
        changes.append({"type": "dependency_added", "name": name, "to": new_deps[name], "breaking": False})
    for name in sorted(set(old_deps) - set(new_deps)):
        changes.append(
            {"type": "dependency_removed", "name": name, "from": old_deps[name], "breaking": False}
        )
    for name in sorted(set(old_deps) & set(new_deps)):
        if old_deps[name] != new_deps[name]:
            changes.append(
                {
                    "type": "dependency_range_changed",
                    "name": name,
                    "from": old_deps[name],
                    "to": new_deps[name],
                    "breaking": False,
                }
            )
    old_deprecated, new_deprecated = bool(old_meta.get("deprecated")), bool(new_meta.get("deprecated"))
    if old_deprecated != new_deprecated:
        changes.append(
            {
                "type": "deprecation_changed",
                "from": old_deprecated,
                "to": new_deprecated,
                "message": new_meta.get("deprecated")
                if isinstance(new_meta.get("deprecated"), str)
                else None,
                "breaking": False,
            }
        )
    if old_meta.get("license") and new_meta.get("license") and old_meta["license"] != new_meta["license"]:
        changes.append(
            {
                "type": "license_changed",
                "from": old_meta.get("license"),
                "to": new_meta.get("license"),
                "breaking": False,
            }
        )
    return {
        "changes": changes,
        "breaking": any(change.get("breaking") for change in changes),
        "breaking_count": sum(1 for change in changes if change.get("breaking")),
    }


def spec_from_openapi_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Rebuild a minimal spec (paths + component schemas) from openapi pack records.

    Used when a run no longer has ``openapi.spec.json``. Records keep each
    operation's parameters, request body and responses and each component
    schema, so ``#/components/schemas/...`` refs still resolve; refs into other
    component sections stay unresolved and compare as opaque refs.
    """
    paths: dict[str, dict[str, Any]] = {}
    schemas: dict[str, Any] = {}
    for record in records:
        metadata = _as_dict(record.get("metadata"))
        source_type = str(record.get("source_type") or "")
        if source_type == "openapi_operation" and metadata.get("method") and metadata.get("path"):
            operation: dict[str, Any] = {}
            if isinstance(metadata.get("parameters"), list):
                operation["parameters"] = metadata["parameters"]
            if metadata.get("request_body") is not None:
                operation["requestBody"] = metadata["request_body"]
            if isinstance(metadata.get("responses"), dict):
                operation["responses"] = metadata["responses"]
            paths.setdefault(str(metadata["path"]), {})[str(metadata["method"]).lower()] = operation
        elif source_type == "openapi_schema" and metadata.get("schema_name"):
            schemas[str(metadata["schema_name"])] = metadata.get("schema")
    return {"openapi": "3.0.0", "paths": paths, "components": {"schemas": schemas}}


__all__ = ["openapi_diff", "package_diff", "spec_from_openapi_records"]
