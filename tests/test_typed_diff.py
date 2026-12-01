"""Tests for typed OpenAPI / package diffs and their place in `docpull diff`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from docpull.context_packs.typed import RemoteText
from docpull.project import add_source, diff_project, init_project, sync_project
from docpull.typed_diff import openapi_diff, package_diff, spec_from_openapi_records


def _spec(paths: dict[str, Any], schemas: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"openapi": "3.0.0", "paths": paths, "components": {"schemas": schemas or {}}}


def _op(
    *,
    params: list[dict[str, Any]] | None = None,
    body: dict[str, Any] | None = None,
    responses: dict[str, Any] | None = None,
) -> dict[str, Any]:
    operation: dict[str, Any] = {"responses": responses or {"200": {"description": "ok"}}}
    if params is not None:
        operation["parameters"] = params
    if body is not None:
        operation["requestBody"] = {"content": {"application/json": {"schema": body}}}
    return operation


def _types(result: dict[str, Any]) -> dict[str, bool]:
    return {change["type"]: change["breaking"] for change in result["changes"]}


def test_endpoint_added_and_removed() -> None:
    old = _spec({"/a": {"get": _op()}, "/b": {"delete": _op()}})
    new = _spec({"/a": {"get": _op(), "post": _op()}})
    result = openapi_diff(old, new)
    assert _types(result) == {"endpoint_removed": True, "endpoint_added": False}
    assert result["breaking"] is True
    removed = next(c for c in result["changes"] if c["type"] == "endpoint_removed")
    assert (removed["method"], removed["path"]) == ("DELETE", "/b")


def test_parameter_matrix() -> None:
    old = _spec(
        {
            "/items": {
                "get": _op(
                    params=[
                        {"name": "limit", "in": "query", "schema": {"type": "integer"}},
                        {"name": "gone", "in": "query", "schema": {"type": "string"}},
                        {"name": "mode", "in": "query", "schema": {"type": "string", "enum": ["a", "b"]}},
                    ]
                )
            }
        }
    )
    new = _spec(
        {
            "/items": {
                "get": _op(
                    params=[
                        {"name": "limit", "in": "query", "required": True, "schema": {"type": "string"}},
                        {"name": "page", "in": "query", "schema": {"type": "integer"}},
                        {"name": "key", "in": "header", "required": True, "schema": {"type": "string"}},
                        {"name": "mode", "in": "query", "schema": {"type": "string", "enum": ["a", "c"]}},
                    ]
                )
            }
        }
    )
    changes = openapi_diff(old, new)["changes"]
    by_name = {(c["type"], c.get("name") or c.get("location")): c["breaking"] for c in changes}
    assert by_name[("parameter_removed", "gone")] is True
    assert by_name[("parameter_added", "page")] is False
    assert by_name[("parameter_added", "key")] is True
    assert by_name[("parameter_required_changed", "limit")] is True
    assert by_name[("request_type_changed", "parameter.query.limit")] is True
    assert by_name[("request_enum_value_removed", "parameter.query.mode")] is True
    assert by_name[("request_enum_value_added", "parameter.query.mode")] is False


def test_request_and_response_schema_changes_through_refs() -> None:
    old_schemas = {
        "User": {
            "type": "object",
            "required": ["id"],
            "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "nick": {"type": "string"}},
        }
    }
    new_schemas = {
        "User": {
            "type": "object",
            "required": ["id", "name", "email"],
            "properties": {
                "id": {"type": "integer"},
                "name": {"type": "string"},
                "email": {"type": "string"},
            },
        }
    }
    ref = {"$ref": "#/components/schemas/User"}
    response = {"200": {"content": {"application/json": {"schema": ref}}}, "404": {"description": "nope"}}
    old = _spec({"/users": {"post": _op(body=ref, responses=response)}}, old_schemas)
    new = _spec({"/users": {"post": _op(body=ref, responses={"200": response["200"]})}}, new_schemas)

    changes = openapi_diff(old, new)["changes"]
    found = {(c["type"], c.get("location") or c.get("status")): c["breaking"] for c in changes}
    assert found[("request_property_removed", "body[application/json].nick")] is True
    assert found[("request_property_added", "body[application/json].email")] is True  # required
    assert found[("request_property_became_required", "body[application/json].name")] is True
    assert found[("request_type_changed", "body[application/json].id")] is True
    assert found[("response_property_removed", "response[200][application/json].nick")] is True
    assert found[("response_property_added", "response[200][application/json].email")] is False
    assert found[("response_property_became_required", "response[200][application/json].name")] is False
    assert found[("response_code_removed", "404")] is True


def test_ref_cycles_terminate() -> None:
    node = {
        "type": "object",
        "properties": {
            "children": {"type": "array", "items": {"$ref": "#/components/schemas/Node"}},
            "parent": {"$ref": "#/components/schemas/Node"},
        },
    }
    loop = {"A": {"$ref": "#/components/schemas/B"}, "B": {"$ref": "#/components/schemas/A"}}
    old = _spec(
        {"/n": {"get": _op(body={"$ref": "#/components/schemas/Node"})}, "/l": {"get": _op(body=loop["A"])}},
        {"Node": node, **loop},
    )
    new_node = json.loads(json.dumps(node))
    new_node["properties"]["label"] = {"type": "string"}
    new = _spec(
        {"/n": {"get": _op(body={"$ref": "#/components/schemas/Node"})}, "/l": {"get": _op(body=loop["A"])}},
        {"Node": new_node, **loop},
    )
    result = openapi_diff(old, new)
    assert [c["type"] for c in result["changes"]] == ["request_property_added"]
    assert result["breaking"] is False


def test_identical_specs_have_no_changes() -> None:
    spec = _spec({"/a": {"get": _op(params=[{"name": "q", "in": "query"}])}})
    assert openapi_diff(spec, json.loads(json.dumps(spec))) == {
        "changes": [],
        "breaking": False,
        "breaking_count": 0,
    }


def test_spec_from_records_resolves_schema_refs() -> None:
    records = [
        {
            "source_type": "openapi_operation",
            "metadata": {"method": "GET", "path": "/u", "parameters": [], "responses": {"200": {}}},
        },
        {"source_type": "openapi_schema", "metadata": {"schema_name": "User", "schema": {"type": "object"}}},
    ]
    spec = spec_from_openapi_records(records)
    assert spec["paths"]["/u"]["get"]["responses"] == {"200": {}}
    assert spec["components"]["schemas"]["User"] == {"type": "object"}


def test_package_diff() -> None:
    old = {"version": "1.4.0", "dependencies": {"a": "^1", "b": "^2", "c": "~3"}, "license": "MIT"}
    new = {
        "version": "2.0.0",
        "dependencies": {"a": "^1", "b": "^3", "d": "^1"},
        "license": "Apache-2.0",
        "deprecated": "use other",
    }
    result = package_diff(old, new)
    types = {(c["type"], c.get("name")): c for c in result["changes"]}
    assert types[("version_changed", None)]["breaking"] is True
    assert ("dependency_added", "d") in types
    assert ("dependency_removed", "c") in types
    assert types[("dependency_range_changed", "b")]["to"] == "^3"
    assert types[("deprecation_changed", None)]["message"] == "use other"
    assert ("license_changed", None) in types
    assert result["breaking"] is True
    minor = package_diff({"version": "1.0.0"}, {"version": "1.1.0", "license": "MIT"})
    assert [c["type"] for c in minor["changes"]] == ["version_changed"]  # unknown license is not a change
    assert minor["breaking"] is False
    assert package_diff(old, dict(old))["changes"] == []


# --------------------------------------------------------------------------- diff_project


def _write_spec(path: Path, required: bool) -> None:
    spec = _spec(
        {
            "/pets": {
                "get": _op(
                    params=[
                        {"name": "limit", "in": "query", "required": required, "schema": {"type": "integer"}}
                    ]
                )
            }
        },
        {"Pet": {"type": "object", "properties": {"id": {"type": "string"}}}},
    )
    path.write_text(json.dumps(spec), encoding="utf-8")


def test_diff_project_attaches_typed_changes_only_when_changed(tmp_path: Path) -> None:
    spec_path = tmp_path / "openapi.json"
    _write_spec(spec_path, required=False)
    init_project(name="demo", root=tmp_path)
    add_source(str(spec_path), name="api", source_type="openapi", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    sync_project(root=tmp_path, run_id="run_2")

    unchanged = diff_project(from_run_id="run_1", to_run_id="run_2", semantic="off", root=tmp_path)
    assert "typed_changes" not in unchanged

    _write_spec(spec_path, required=True)
    sync_project(root=tmp_path, run_id="run_3")
    payload = diff_project(from_run_id="run_2", to_run_id="run_3", semantic="off", root=tmp_path)
    (typed,) = payload["typed_changes"]
    assert typed["source_name"] == "api"
    assert typed["kind"] == "openapi"
    assert typed["compared_from"] == "spec"
    assert typed["breaking"] is True
    assert [c["type"] for c in typed["changes"]] == ["parameter_required_changed"]
    markdown = (tmp_path / ".docpull/runs/run_3/PROJECT_DIFF.md").read_text(encoding="utf-8")
    assert "## Typed Source Changes" in markdown
    assert "BREAKING parameter_required_changed: GET /pets query limit" in markdown


def test_diff_project_package_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = {"latest": "1.2.3"}

    def fake_read(url: str, **_: Any) -> RemoteText:
        latest = state["latest"]
        payload = {
            "name": "widgets",
            "dist-tags": {"latest": latest},
            "versions": {latest: {"license": "MIT", "dependencies": {"left-pad": "^1.3.0"}}},
        }
        return RemoteText(text=json.dumps(payload), url=url, content_type="application/json", status_code=200)

    monkeypatch.setattr("docpull.context_packs.package.read_https_text", fake_read)
    init_project(name="demo", root=tmp_path)
    add_source("npm:widgets", name="widgets", source_type="package", root=tmp_path)
    sync_project(root=tmp_path, run_id="run_1")
    state["latest"] = "2.0.0"
    sync_project(root=tmp_path, run_id="run_2")

    payload = diff_project(from_run_id="run_1", to_run_id="run_2", semantic="off", root=tmp_path)
    (typed,) = payload["typed_changes"]
    assert typed["kind"] == "package"
    version = next(c for c in typed["changes"] if c["type"] == "version_changed")
    assert (version["from"], version["to"], version["breaking"]) == ("1.2.3", "2.0.0", True)
