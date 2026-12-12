from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_ROOT = ROOT / "scripts"
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from objc3c_editor_tooling.model import build_debug_payload  # noqa: E402
from objc3c_editor_tooling import workspace_index as editor_index  # noqa: E402
from objc3c_editor_tooling.source_index import build_source_index  # noqa: E402
from objc3c_editor_tooling.workspace_index import build_workspace_index  # noqa: E402
from objc3c_shared.json_io import validate_json_schema  # noqa: E402


FIXTURE_ROOT = ROOT / "tests" / "tooling" / "fixtures" / "developer_tooling"


def load_json(path: Path) -> dict[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def test_workspace_index_rows_publish_checked_in_evidence_and_fail_closed_boundaries() -> None:
    contract = load_json(FIXTURE_ROOT / "workspace_semantic_navigation_contract.json")
    workspace_index = build_workspace_index(
        str(contract["source"]),
        "Hello",
        "tmp/artifacts/module.manifest.json",
        [{"name": "main", "kind": "function", "line": 1, "column": 1}],
    )

    package_ids = {package["package_id"] for package in workspace_index["packages"]}
    edges = {
        f"{edge['from_package_id']}->{edge['to_package_id']}"
        for edge in workspace_index["cross_package_edges"]
    }

    assert workspace_index["available"] is True
    assert workspace_index["fail_closed"] is False
    assert set(contract["expected_package_ids"]).issubset(package_ids)
    assert set(contract["expected_cross_package_edges"]).issubset(edges)
    assert all(
        workspace_index["guardrails"]["checks"][check] is True
        for check in contract["required_guardrail_checks"]
    )
    assert set(contract["source_truth_inputs"]).issubset(
        set(workspace_index["evidence_roots"])
    )
    assert workspace_index["unsupported_surfaces"] == contract["unsupported_surfaces"]
    assert any(edge["edge_kind"] == "private-package-import" and edge["locked_identity"] == "right-v1"
               for edge in workspace_index["cross_package_edges"])
    assert any(
        edge["from_package_id"] == "workspace:package-graph:fixture.Top"
        and edge["source_authority"] == "tests/clang_foundation/source_graph/top/package.json"
        for edge in workspace_index["cross_package_edges"]
    )


def test_workspace_index_publishes_navigable_shipped_catalog_and_schema() -> None:
    source_path = "tests/clang_foundation/native_package/consumer-source.m"
    source_index = build_source_index(
        source_path=source_path,
        module_name="Managed",
        source_text=(ROOT / source_path).read_text(),
        manifest_path=None,
        symbols=[],
        diagnostics=[],
        artifact_paths={},
    )
    workspace = build_workspace_index(source_path, "Managed", None, [], source_index)
    schema = load_json(ROOT / "schemas/objc3c-developer-tooling-editor-surface-v1.schema.json")
    validate_json_schema(
        workspace,
        {"$ref": "#/$defs/workspaceIndex", "$defs": schema["$defs"]},
        label="emitted workspace index",
    )

    packages = {package["package_id"]: package for package in workspace["packages"]}
    showcase_definitions = {
        symbol["package_id"]: symbol["definition"]["target_uri"]
        for symbol in workspace["package_symbols"]
        if symbol["kind"] == "showcase-example"
    }
    assert showcase_definitions == {
        "showcase:collections-text": "showcase/collections-text/collections-text.objc3",
        "showcase:log-summary": "showcase/log-summary/app/main.m",
        "showcase:managed-modules": source_path,
        "showcase:native-application": "tests/clang_foundation/installed_sdk/main.objc3",
        "showcase:package-graph": "tests/clang_foundation/source_graph/app/main.m",
        "showcase:parcel-quotes": "showcase/parcel-quotes/producer/smoke/main.mm",
    }
    managed = packages["showcase:managed-modules"]
    assert managed["installed"] == "share/objc3c/examples/managed/build.py"
    assert managed["qualification"] == "installed_source_modules"
    assert managed["workspace_manifest"] == ""


def test_invalid_native_workspace_locks_do_not_publish_provider_edges(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    shutil.copytree(ROOT / "tests/clang_foundation/source_graph", workspace)
    manifest = workspace / "workspace.json"
    document = load_json(manifest)
    document["application"]["dependencies"][0]["package"] = "other-release"
    manifest.write_text(json.dumps(document))
    portfolio = tmp_path / "portfolio.json"
    portfolio.write_text(json.dumps({"examples": [{
        "id": "broken-package", "source": "workspace/app/main.m",
        "workspace_manifest": "workspace/workspace.json",
    }]}))
    monkeypatch.setattr(editor_index, "ROOT", tmp_path)
    monkeypatch.setattr(editor_index, "SHOWCASE_PORTFOLIO", portfolio)

    packages, edges, guardrails = editor_index.showcase_workspace_entries()
    assert [package["package_id"] for package in packages] == ["showcase:broken-package"]
    assert edges == []
    assert guardrails["ok"] is False
    assert "package identity lock" in guardrails["errors"][0]["diagnostic"]


def test_workspace_index_includes_validated_unselected_provider_metadata(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    shutil.copytree(ROOT / "tests/clang_foundation/source_graph", workspace)
    manifest = workspace / "workspace.json"
    document = load_json(manifest)
    document["application"]["dependencies"] = []
    manifest.write_text(json.dumps(document))
    portfolio = tmp_path / "portfolio.json"
    portfolio.write_text(json.dumps({"examples": [{
        "id": "package", "source": "workspace/app/main.m",
        "workspace_manifest": "workspace/workspace.json",
    }]}))
    monkeypatch.setattr(editor_index, "ROOT", tmp_path)
    monkeypatch.setattr(editor_index, "SHOWCASE_PORTFOLIO", portfolio)

    packages, edges, guardrails = editor_index.showcase_workspace_entries()
    providers = [package for package in packages if package["package_kind"] == "workspace-provider"]
    assert [provider["module_name"] for provider in providers] == [
        "fixture.Leaf", "fixture.Left", "fixture.Right", "fixture.Top"
    ]
    assert all(provider["selected_by_application"] is False for provider in providers)
    assert all(provider["language"] == "objective-c" for provider in providers)
    assert len(edges) == 4
    assert guardrails["ok"] is True


def test_workspace_index_without_manifest_fails_closed_for_workspace_symbols() -> None:
    workspace_index = build_workspace_index(
        "tests/tooling/fixtures/native/hello.objc3",
        "Hello",
        None,
        [],
    )

    assert workspace_index["available"] is False
    assert workspace_index["fail_closed"] is True
    assert workspace_index["retired_route_reason"] == (
        "compile produced no manifest-backed declaration surface"
    )


def test_debug_payload_reserves_stepping_and_full_source_map_rows() -> None:
    debug_payload = build_debug_payload(
        {
            "runtime_inspector": {
                "contract_id": "objc3c.runtime.metadata.object.inspection.harness.v1",
                "dump_commands": {
                    "object_symbols": "llvm-nm module.obj",
                    "object_sections": "llvm-objdump -h module.obj",
                },
            }
        },
        "tmp/artifacts/module.obj",
        [{"name": "main", "kind": "function", "line": 1, "column": 1}],
    )

    reserved = {
        row["capability_id"]: row
        for row in debug_payload["reserved_capability_rows"]
    }

    assert debug_payload["supported"] is True
    assert debug_payload["artifact_inspection_ready"] is True
    assert "compile-manifest-declaration-coordinates" in debug_payload["evidence_roots"]
    assert "runtime-inspector-object-symbol-inventory" in debug_payload["evidence_roots"]
    assert reserved["statementLevelStepping"]["status"] == "reserved"
    assert reserved["statementLevelStepping"]["fail_closed"] is True
    assert reserved["fullSourceMapPublication"]["status"] == "reserved"
    assert reserved["fullSourceMapPublication"]["fail_closed"] is True


def test_debug_payload_publishes_object_model_source_identity_from_manifest() -> None:
    source_path = "tests/native/runtime/object_model/full_realization_combined_reflection_replay_contract.objc3"
    manifest = {
        "source": source_path,
        "interfaces": [{"name": "RuntimeFullWidget", "line": 28, "column": 1}],
        "categories": [
            {
                "class_name": "RuntimeFullWidget",
                "category_name": "ReplayReflection",
                "line": 53,
                "column": 1,
            }
        ],
        "protocols": [{"name": "RuntimeFullTraceable", "line": 6, "column": 1}],
        "runtime_metadata_source_records": {
            "properties": [
                {
                    "owner_name": "RuntimeFullWidget",
                    "property_name": "value",
                    "line": 29,
                    "column": 1,
                }
            ],
            "ivars": [
                {
                    "owner_name": "RuntimeFullWidget",
                    "ivar_name": "value",
                    "line": 29,
                    "column": 1,
                }
            ],
            "methods": [
                {
                    "owner_name": "RuntimeFullWidget",
                    "selector": "setValue:",
                    "line": 40,
                    "column": 1,
                }
            ],
        },
    }

    debug_payload = build_debug_payload(
        {
            "runtime_inspector": {
                "contract_id": "objc3c.runtime.metadata.object.inspection.harness.v1",
                "dump_commands": {"object_symbols": "llvm-nm module.obj"},
            }
        },
        "tmp/artifacts/module.obj",
        [{"name": "RuntimeFullWidget", "kind": "interface", "line": 28, "column": 1}],
        manifest=manifest,
        source_graph={"source_graph_digest": "a" * 64},
        source_path=source_path,
        native_debug_info_evidence={
            "contract_id": "objc3c.object_model.production.native_debug_info_evidence.v1",
            "evidence_id": "object-model.native-debug-info.production-object-section-probe",
            "source_model": "emitted-object-section-inventory-and-ir-debug-metadata-probe",
            "object_artifact_present": True,
            "object_path": "tmp/artifacts/module.obj",
            "object_format": "coff",
            "object_sha256": "a" * 64,
            "object_section_inventory_command": "llvm-readobj --sections tmp/artifacts/module.obj",
            "object_section_names": [
                ".text",
                ".rdata",
                ".debug$S",
                ".debug_abbrev",
                ".debug_info",
                ".debug_str",
                ".debug_line",
            ],
            "native_debug_sections": [
                ".debug$S",
                ".debug_abbrev",
                ".debug_info",
                ".debug_str",
                ".debug_line",
            ],
            "native_line_table_sections": [".debug$S", ".debug_line"],
            "native_debug_section_count": 5,
            "native_line_table_section_count": 2,
            "ir_path": "tmp/artifacts/module.ll",
            "ir_debug_metadata_model": "llvm-di-metadata-present",
            "llvm_debug_metadata_present": True,
            "llvm_debug_location_count": 12,
            "emitted_native_debug_info_supported": True,
            "native_line_table_supported": True,
            "statement_stepping_supported": True,
            "statement_stepping_evidence_id": "object-model.statement-stepping.production-source-line-table",
            "fail_closed": False,
            "fail_closed_reason": "",
            "blocked_by": [],
        },
    )

    source_identity = debug_payload["object_model_source_identity"]
    assert "object-model-production-source-identity" in debug_payload["evidence_roots"]
    assert "object-model-production-source-map-native-line-table" in debug_payload["evidence_roots"]
    assert "object-model-production-statement-stepping" in debug_payload["evidence_roots"]
    assert "native-debug-info-artifact-evidence" in debug_payload["evidence_roots"]
    assert source_identity["contract_id"] == "objc3c.object_model.production.source_identity.v1"
    assert source_identity["native_debug_info_evidence"]["native_debug_section_count"] == 5
    assert source_identity["native_debug_info_evidence"]["native_line_table_section_count"] == 2
    assert source_identity["native_debug_info_fail_closed_reason"] == ""
    assert source_identity["source_map_records_supported"] is True
    assert source_identity["native_line_table_projection_supported"] is True
    assert source_identity["source_map_publication_supported"] is True
    assert source_identity["native_line_table_publication_supported"] is True
    assert debug_payload["source_map_supported"] is True
    assert debug_payload["statement_level_stepping"] is True
    assert source_identity["runtime_debug_trace_statement_stepping"] is True
    assert {
        candidate["status"]
        for candidate in source_identity["stepping_candidates"]
    } == {"runtime-debug-trace-statement-stepping-supported"}
    assert {
        tuple(candidate["blocked_by"])
        for candidate in source_identity["stepping_candidates"]
    } == {()}
    publication = source_identity["source_map_native_line_table_publication"]
    assert publication["contract_id"] == (
        "objc3c.object_model.production.source_map_native_line_table.v1"
    )
    assert publication["publication_model"] == (
        "canonical-frontend-manifest-source-map-native-line-table"
    )
    assert publication["source_map_publication_supported"] is True
    assert publication["native_line_table_publication_supported"] is True
    assert publication["emitted_native_debug_info_supported"] is True
    assert publication["statement_stepping_supported"] is True
    assert publication["statement_stepping_evidence_id"] == (
        "object-model.statement-stepping.production-source-line-table"
    )
    assert publication["native_debug_info_evidence"]["blocked_by"] == []
    assert set(publication["source_map_record_ids"]) == {
        record["source_map_record_id"]
        for record in source_identity["source_map_records"]
    }
    assert set(publication["native_line_table_row_ids"]) == {
        row["row_id"]
        for row in source_identity["native_line_table_rows"]
    }
    assert set(source_identity["required_identity_kinds_present"]) == {
        "class",
        "metaclass",
        "category",
        "protocol",
        "property",
        "ivar",
        "selector",
        "method",
        "reflection",
        "replay",
    }
    records_by_kind = {
        record["runtime_identity_kind"]: record
        for record in source_identity["source_map_records"]
    }
    assert records_by_kind["metaclass"]["display_name"] == "RuntimeFullWidget.metaclass"
    assert records_by_kind["selector"]["source_map_record_kind"] == "message-send"
    assert records_by_kind["reflection"]["display_name"].startswith("reflection:")
    assert records_by_kind["replay"]["display_name"] == (
        "registration-replay:RuntimeFullWidget(ReplayReflection)"
    )
    assert {
        row["expected_native_symbol"]
        for row in source_identity["native_line_table_rows"]
        if row["runtime_identity_kind"] == "method"
    } == {"objc3_method_RuntimeFullWidget_instance_setValue_"}
    assert {
        row["native_debug_info_blocker"]
        for row in source_identity["native_line_table_rows"]
    } == {""}
    assert {
        row["native_debug_info_emitted"]
        for row in source_identity["native_line_table_rows"]
    } == {True}
    assert {
        row["native_line_table_emitted"]
        for row in source_identity["native_line_table_rows"]
    } == {True}


def test_library_workspace_exposes_products_without_synthetic_application(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    shutil.copytree(ROOT / "tests/clang_foundation/source_graph", workspace)
    manifest = workspace / "workspace.json"
    data = load_json(manifest)
    del data["application"]
    data["libraries"] = [{"name": "fixture.Left", "package": "left-v1"}]
    manifest.write_text(json.dumps(data))
    portfolio = tmp_path / "portfolio.json"
    portfolio.write_text(json.dumps({"examples": [{
        "id": "library", "source": "workspace/left/module.m",
        "workspace_manifest": "workspace/workspace.json",
    }]}))
    monkeypatch.setattr(editor_index, "ROOT", tmp_path)
    monkeypatch.setattr(editor_index, "SHOWCASE_PORTFOLIO", portfolio)
    packages, edges, guardrails = editor_index.showcase_workspace_entries()
    assert guardrails["ok"]
    assert [row["module_name"] for row in packages if row.get("selected_by_library")] == [
        "fixture.Leaf", "fixture.Left"
    ]
    assert not any(row.get("selected_by_application") for row in packages)
    products = [edge for edge in edges if edge["from_package_id"] == "showcase:library"]
    assert len(products) == 1
    assert products[0]["edge_kind"] == "library-product"
    assert products[0]["to_package_id"] == "workspace:library:fixture.Left"


def test_workspace_index_records_independent_parcel_products(tmp_path, monkeypatch):
    shutil.copytree(ROOT / 'showcase/parcel-quotes', tmp_path / 'quotes')
    portfolio = tmp_path / 'portfolio.json'
    portfolio.write_text(json.dumps({'examples': [{
        'id': 'parcel', 'source': 'quotes/consumer/main.mm', 'workspace_manifest': 'quotes/workspace.json',
    }]}))
    monkeypatch.setattr(editor_index, 'ROOT', tmp_path)
    monkeypatch.setattr(editor_index, 'SHOWCASE_PORTFOLIO', portfolio)
    packages, edges, checks = editor_index.showcase_workspace_entries()
    assert checks['ok']
    apps = {item['package_id']: item for item in packages if item['package_kind'] == 'workspace-application'}
    assert set(apps) == {'application:parcel:Smoke', 'application:parcel:Quotes', 'application:parcel:Audit'}
    assert apps['application:parcel:Audit']['translation_units'] == [
        {'source_path': 'quotes/audit/main.mm', 'imports': []},
        {'source_path': 'quotes/audit/policy.mm', 'imports': ['Parcel.Quotes']},
    ]
    assert apps['application:parcel:Smoke']['source_path'] == 'quotes/producer/smoke/main.mm'
    assert {edge['from_package_id'] for edge in edges if edge['to_package_id'] == 'workspace:parcel:Parcel.Quotes'} == set(apps) | {'showcase:parcel'}
    provider = next(row for row in packages if row['package_id'] == 'workspace:parcel:Parcel.Quotes')
    assert provider['selected_by_application'] and provider['selected_by_library']
