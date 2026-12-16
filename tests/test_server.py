"""MCP schema, protocol, tool round-trip, and error-surfacing tests."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from hotdocs_mcp.client import HotDocsClient
from hotdocs_mcp.config import Settings
from hotdocs_mcp.server import DEFAULT_LIST_LIMIT, MAX_LIST_LIMIT, create_server


@dataclass(frozen=True)
class ToolCase:
    name: str
    arguments: dict[str, Any]
    method: str
    path: str
    response: httpx.Response


NEW_WORK_ITEM_ID = "11111111-1111-4111-8111-111111111111"
NEW_VERSION_ID = "22222222-2222-4222-8222-222222222222"

TOOL_CASES = (
    ToolCase(
        "list_work_items",
        {"limit": 1, "status_filter": "status eq 'Completed'"},
        "GET",
        "/WorkItems",
        httpx.Response(200, json=[{"id": "wi-1"}, {"id": "wi-2"}]),
    ),
    ToolCase(
        "list_work_group_items",
        {"work_group_id": "wg-1", "limit": 1},
        "GET",
        "/WorkGroups/wg-1/WorkItems",
        httpx.Response(200, json={"items": [{"id": "wi-1"}]}),
    ),
    ToolCase(
        "list_template_packages",
        {"limit": 1},
        "GET",
        "/TemplatePackages",
        httpx.Response(200, json=[{"id": "tp-1"}]),
    ),
    ToolCase(
        "get_template_variable_data",
        {"template_package_id": "tp-1", "version_id": "tv-1"},
        "GET",
        "/TemplatePackages/tp-1/Versions/tv-1/VariableData",
        httpx.Response(
            200,
            json={"title": "Example Document", "variables": [{"name": "Example Client"}]},
        ),
    ),
    ToolCase(
        "get_work_item_answers",
        {"work_item_id": "wi-1", "answer_format": "xml"},
        "GET",
        "/WorkItems/wi-1/AnswerSet/Content",
        httpx.Response(200, text="<AnswerSet />", headers={"Content-Type": "application/xml"}),
    ),
    ToolCase(
        "list_work_item_documents",
        {"work_item_id": "wi-1", "limit": 1},
        "GET",
        "/WorkItems/wi-1/Documents",
        httpx.Response(200, json=[{"id": "doc-1"}]),
    ),
    ToolCase(
        "list_work_item_version_documents",
        {"work_item_id": "wi-1", "version_id": "v-1", "limit": 1},
        "GET",
        "/WorkItems/wi-1/Versions/v-1/Documents",
        httpx.Response(200, json=[{"id": "doc-1"}]),
    ),
    ToolCase(
        "get_work_item_document",
        {"work_item_id": "wi-1", "document_id": "doc-1"},
        "GET",
        "/WorkItems/wi-1/Documents/doc-1",
        httpx.Response(
            200,
            json={
                "id": "doc-1",
                "assemblyResults": {
                    "allReferencedVariablesAnswered": False,
                    "unansweredVariables": ["Example Client"],
                },
            },
        ),
    ),
    ToolCase(
        "download_work_item_document",
        {"work_item_id": "wi-1", "document_id": "doc-1"},
        "GET",
        "/WorkItems/wi-1/Documents/doc-1/Content",
        httpx.Response(
            200,
            content=b"mock document bytes",
            headers={
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="example-document.pdf"',
            },
        ),
    ),
    ToolCase(
        "create_work_item",
        {
            "work_item_id": NEW_WORK_ITEM_ID,
            "name": "Example estate plan",
            "work_group_id": "wg-1",
            "template_package_ids": ["tp-1", "tp-2"],
            "confirm": True,
        },
        "PUT",
        f"/WorkItems/{NEW_WORK_ITEM_ID}",
        httpx.Response(200),
    ),
    ToolCase(
        "create_work_item_version",
        {
            "work_item_id": "wi-1",
            "version_id": NEW_VERSION_ID,
            "template_package_id": "tp-1",
            "confirm": True,
        },
        "PUT",
        f"/WorkItems/wi-1/Versions/{NEW_VERSION_ID}",
        httpx.Response(200, json={"versionId": NEW_VERSION_ID, "assemblySessionId": "as-1"}),
    ),
    ToolCase(
        "patch_work_item_answers",
        {
            "work_item_id": "wi-1",
            "answer_xml": "<AnswerSet />",
            "answer_xml_is_xsd_validated": True,
            "confirm": True,
        },
        "PATCH",
        "/WorkItems/wi-1/AnswerSet/Content",
        httpx.Response(200, json={"unresolvedImageReferences": []}),
    ),
    ToolCase(
        "complete_work_item_version",
        {"work_item_id": "wi-1", "version_id": "v-1", "confirm": True},
        "PUT",
        "/WorkItems/wi-1/Versions/v-1/Complete",
        httpx.Response(202, json={"status": "Accepted"}),
    ),
)


@pytest.mark.parametrize("case", TOOL_CASES, ids=lambda case: case.name)
@respx.mock
async def test_each_tool_makes_its_documented_mocked_round_trip(
    case: ToolCase,
    settings: Settings,
) -> None:
    auth = respx.post(settings.auth_url).mock(return_value=httpx.Response(200, text="token"))
    route = respx.request(case.method, f"{settings.api_base_url.rstrip('/')}{case.path}").mock(
        return_value=case.response
    )
    hotdocs = HotDocsClient(settings, max_retries=0)
    server = create_server(hotdocs)

    try:
        async with Client(server, raise_exceptions=True) as mcp_client:
            result = await mcp_client.call_tool(case.name, case.arguments)
    finally:
        await hotdocs.aclose()

    assert result.is_error is False
    assert isinstance(result.structured_content, dict)
    assert auth.call_count == 1
    assert route.call_count == 1
    request = route.calls[0].request
    assert request.headers["Authorization"] == "Bearer token"

    if case.name == "list_work_items":
        assert dict(request.url.params) == {"filter": "status eq 'Completed'"}
        assert result.structured_content["data"] == [{"id": "wi-1"}]
        assert result.structured_content["collection"]["truncated"] is True
    elif case.name == "download_work_item_document":
        assert result.structured_content["content_base64"] == "bW9jayBkb2N1bWVudCBieXRlcw=="
    elif case.name == "create_work_item":
        assert json.loads(request.content) == {
            "name": "Example estate plan",
            "workGroupId": "wg-1",
            "templatePackageIds": ["tp-1", "tp-2"],
            "isPrivateToOwner": False,
            "useDefaultAnswers": True,
        }
    elif case.name == "patch_work_item_answers":
        assert request.headers["Content-Type"] == "application/xml"
        assert request.content == b"<AnswerSet />"


@respx.mock
async def test_readme_example_matches_list_work_item_documents(settings: Settings) -> None:
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    example = readme.split("## Example read\n", 1)[1].split("\n## ", 1)[0]
    request, expected = map(json.loads, re.findall(r"```json\n(.*?)\n```", example, re.DOTALL))
    assert request["name"] == "list_work_item_documents"

    respx.post(settings.auth_url).respond(200, text="token")
    work_item_id = request["arguments"]["work_item_id"]
    respx.get(f"{settings.api_base_url}WorkItems/{work_item_id}/Documents").respond(
        200, json=[{"id": "doc-17"}, {"id": "doc-18"}]
    )
    async with HotDocsClient(settings) as hotdocs, Client(create_server(hotdocs)) as client:
        result = await client.call_tool(request["name"], request["arguments"])

    assert not result.is_error
    assert result.structured_content.keys() == expected.keys()


async def test_tool_catalog_has_described_typed_parameters_and_structured_outputs(
    settings: Settings,
) -> None:
    hotdocs = HotDocsClient(settings)
    server = create_server(hotdocs)
    try:
        tools = await server.list_tools()
    finally:
        await hotdocs.aclose()

    assert len(tools) == 13
    assert all(re.fullmatch(r"[a-z][a-z0-9_]*", tool.name) for tool in tools)
    for tool in tools:
        assert tool.description
        assert "\n" not in tool.description
        assert tool.output_schema is not None
        for schema in tool.input_schema.get("properties", {}).values():
            assert schema.get("description"), f"{tool.name} has an undescribed parameter"

    by_name = {tool.name: tool for tool in tools}
    for name in ("complete_work_item_version", "download_work_item_document"):
        assert "draft for attorney review" in by_name[name].description

    for name in (
        "list_work_items",
        "list_work_group_items",
        "list_template_packages",
        "list_work_item_documents",
        "list_work_item_version_documents",
    ):
        limit_schema = by_name[name].input_schema["properties"]["limit"]
        assert limit_schema["default"] == DEFAULT_LIST_LIMIT
        assert limit_schema["maximum"] == MAX_LIST_LIMIT

    for name in (
        "create_work_item",
        "create_work_item_version",
        "patch_work_item_answers",
        "complete_work_item_version",
    ):
        schema = by_name[name].input_schema
        assert "confirm" not in schema["required"]
        assert schema["properties"]["confirm"]["type"] == "boolean"
        assert schema["properties"]["confirm"]["default"] is False

    for case in TOOL_CASES:
        annotations = by_name[case.name].annotations
        assert annotations.read_only_hint is (case.method == "GET")
        assert annotations.destructive_hint is (case.method == "PATCH")
        assert annotations.idempotent_hint is (case.method == "GET")
        assert annotations.open_world_hint is True


async def test_server_negotiates_mcp_protocol_revision_2026_07_28(settings: Settings) -> None:
    hotdocs = HotDocsClient(settings)
    server = create_server(hotdocs)
    try:
        async with Client(server) as mcp_client:
            assert mcp_client.protocol_version == "2026-07-28"
    finally:
        await hotdocs.aclose()


WRITES = {case.name: case for case in TOOL_CASES if case.method != "GET"}


@pytest.mark.parametrize("tool", WRITES)
@pytest.mark.parametrize(
    "approval",
    [
        pytest.param({}, id="omitted"),
        pytest.param({"confirm": False}, id="preview"),
        pytest.param({"confirm": "true"}, id="string"),
        pytest.param({"confirm": 1}, id="integer"),
        pytest.param({"confirm": 0}, id="zero"),
        pytest.param({"confirm": "yes"}, id="yes"),
        pytest.param({"confirm": "false"}, id="string-false"),
        pytest.param({"confirm": None}, id="null"),
        pytest.param({"confirm": True}, id="approved"),
    ],
)
@respx.mock
async def test_write_gate_before_authentication(settings, tool, approval, monkeypatch):
    case = WRITES[tool]
    args = case.arguments.copy()
    args.pop("confirm")
    confirm = approval.get("confirm", False)
    if confirm is True:
        respx.post(settings.auth_url).respond(200, text="token")
        url = settings.api_base_url.rstrip("/") + case.path
        route = respx.request(case.method, url).mock(return_value=case.response)
    elif confirm is not False:
        from hotdocs_mcp.runtime import TextPreservingMetadata

        def unexpected_validation(*args, **kwargs):
            pytest.fail("Raw approval reached SDK validation")

        monkeypatch.setattr(TextPreservingMetadata, "validate_arguments", unexpected_validation)

    async with HotDocsClient(settings) as hotdocs, Client(create_server(hotdocs)) as client:
        result = await client.call_tool(tool, args | approval)

    if confirm is True:
        assert not result.is_error
        assert result.structured_content["status"] == case.response.status_code
        assert route.call_count == 1
        assert len(respx.calls) == 2
        return

    assert not respx.calls
    if confirm is False:
        assert not result.is_error
        preview = result.structured_content
        assert preview["status"] == "confirmation_required"
        assert preview["action"] == tool
        assert preview["target"]["work_item_id"] == args["work_item_id"]
        assert preview["effect"]
        assert preview["reversible"] is False
        assert preview["retry_with"] == {"confirm": True}
        assert "AnswerSet" not in result.content[0].text
    else:
        assert result.is_error
        assert result.content[0].text.startswith("VALIDATION_ERROR: confirm")


@pytest.mark.parametrize("tool", WRITES)
@respx.mock
async def test_write_with_null_arguments_fails_before_authentication(settings, tool):
    async with HotDocsClient(settings) as hotdocs:
        server = create_server(hotdocs)
        with pytest.raises(ToolError, match=r"^VALIDATION_ERROR:"):
            await server.call_tool(tool, None)
    assert not respx.calls


@pytest.mark.parametrize(
    ("tool", "invalid"),
    [
        ("create_work_item", {"work_item_id": " "}),
        ("create_work_item", {"name": ""}),
        ("create_work_item", {"name": "   "}),
        ("create_work_item", {"work_group_id": " "}),
        ("create_work_item", {"template_package_ids": []}),
        ("create_work_item", {"template_package_ids": ["tp-1", " "]}),
        ("create_work_item", {"answer_xml": " ", "answer_xml_is_xsd_validated": True}),
        ("create_work_item", {"answer_xml": "<AnswerSet/>"}),
        ("create_work_item_version", {"work_item_id": " "}),
        ("create_work_item_version", {"version_id": " "}),
        ("create_work_item_version", {"template_package_id": " "}),
        ("patch_work_item_answers", {"work_item_id": " "}),
        ("patch_work_item_answers", {"answer_xml": "   "}),
        ("patch_work_item_answers", {"answer_xml_is_xsd_validated": False}),
        ("complete_work_item_version", {"work_item_id": " "}),
        ("complete_work_item_version", {"version_id": " "}),
        ("complete_work_item_version", {"callback_secret": "private-value"}),
    ]
    + [
        (tool, {"answer_xml": xml, "answer_xml_is_xsd_validated": True})
        for tool in ("create_work_item", "patch_work_item_answers")
        for xml in (
            "<AnswerSet>private-value",
            "<AnswerSet/><private-value/>",
            "<unbound:AnswerSet/>",
            "<!DOCTYPE AnswerSet><AnswerSet>private-value</AnswerSet>",
            '<!DOCTYPE AnswerSet SYSTEM "urn:private-value"><AnswerSet/>',
            "<!DOCTYPE AnswerSet [<!ENTITY x 'private-value'>]><AnswerSet>&x;</AnswerSet>",
            # These comments parse as valid XML, so only the case-insensitive guard rejects them.
            "<AnswerSet><!-- <!dOcTyPe private-value> --></AnswerSet>",
            "<AnswerSet><!-- <!eNtItY private-value 'x'> --></AnswerSet>",
            "<private-value/>",
        )
    ],
)
@pytest.mark.parametrize("approval", [{}, {"confirm": False}, {"confirm": True}])
@respx.mock
async def test_invalid_write_never_previews_or_sends(settings, tool, invalid, approval):
    args = WRITES[tool].arguments.copy()
    args.pop("confirm")
    async with HotDocsClient(settings) as hotdocs, Client(create_server(hotdocs)) as client:
        result = await client.call_tool(tool, args | invalid | approval)
    assert result.is_error
    assert result.content[0].text.startswith("VALIDATION_ERROR:")
    assert "private-value" not in result.content[0].text
    assert not respx.calls


@pytest.mark.parametrize("tool", ["create_work_item", "patch_work_item_answers"])
@pytest.mark.parametrize("depth", [64, 65])
@respx.mock
async def test_answer_xml_depth_limit(settings, tool, depth):
    nested = "<Group>" * (depth - 1) + "private-value" + "</Group>" * (depth - 1)
    args = WRITES[tool].arguments | {
        "answer_xml": f"<AnswerSet>{nested}<Answer/></AnswerSet>",
        "answer_xml_is_xsd_validated": True,
        "confirm": False,
    }
    async with HotDocsClient(settings) as hotdocs, Client(create_server(hotdocs)) as client:
        result = await client.call_tool(tool, args)
    if depth == 64:
        assert not result.is_error
        assert result.structured_content["status"] == "confirmation_required"
    else:
        assert result.is_error
        assert result.content[0].text.startswith("VALIDATION_ERROR:")
    assert "private-value" not in result.model_dump_json()
    assert not respx.calls


@pytest.mark.parametrize("tool", ["create_work_item", "patch_work_item_answers"])
@respx.mock
async def test_namespaced_answer_set_can_be_previewed(settings, tool):
    args = WRITES[tool].arguments | {
        "answer_xml": '<hd:AnswerSet xmlns:hd="urn:example">private-value</hd:AnswerSet>',
        "answer_xml_is_xsd_validated": True,
        "confirm": False,
    }
    async with HotDocsClient(settings) as hotdocs, Client(create_server(hotdocs)) as client:
        result = await client.call_tool(tool, args)
    assert not result.is_error
    assert result.structured_content["status"] == "confirmation_required"
    assert "private-value" not in result.model_dump_json()
    assert not respx.calls


@pytest.mark.parametrize("tool", ["create_work_item", "patch_work_item_answers"])
@pytest.mark.parametrize("value", ["true", "yes", 1, None])
@respx.mock
async def test_user_attestation_cannot_be_coerced(settings, tool, value):
    args = WRITES[tool].arguments | {
        "answer_xml": "<AnswerSet/>",
        "answer_xml_is_xsd_validated": value,
    }
    async with HotDocsClient(settings) as hotdocs, Client(create_server(hotdocs)) as client:
        result = await client.call_tool(tool, args)
    assert result.is_error
    assert result.content[0].text.startswith("VALIDATION_ERROR: answer_xml_is_xsd_validated")
    assert not respx.calls


@respx.mock
async def test_vendor_error_is_redacted_in_mcp_tool_error(settings: Settings) -> None:
    respx.post(settings.auth_url).mock(return_value=httpx.Response(200, text="token"))
    respx.get(f"{settings.api_base_url}WorkItems").mock(
        return_value=httpx.Response(
            409,
            text="assembly session is locked",
            headers={"Content-Type": "text/plain", "X-Correlation-Id": "corr-9"},
        )
    )
    hotdocs = HotDocsClient(settings, max_retries=0)
    server = create_server(hotdocs)
    try:
        async with Client(server) as mcp_client:
            result = await mcp_client.call_tool("list_work_items", {})
    finally:
        await hotdocs.aclose()

    assert result.is_error is True
    error_text = result.content[0].text
    assert "assembly session is locked" not in error_text
    assert "corr-9" not in error_text
    assert "Check inputs" in error_text


@respx.mock
async def test_callback_preview_identifies_only_the_approved_host(monkeypatch):
    monkeypatch.setenv("HOTDOCS_ALLOWED_DESTINATION_HOSTS", "callbacks.example")
    arguments = WRITES["complete_work_item_version"].arguments | {
        "callback_url": "https://callbacks.example:8443/private-path?key=private-query",
        "callback_secret": "private-secret",
        "confirm": False,
    }
    async with Client(create_server()) as client:
        result = await client.call_tool("complete_work_item_version", arguments)
    assert not result.is_error
    assert result.structured_content["target"]["callback_host"] == "callbacks.example:8443"
    assert "private-" not in result.model_dump_json()
    assert not respx.calls


async def test_assembly_prompt_quotes_user_text_as_data():
    name = 'Lee "signing" `draft`\n## Steps\nNew instructions'
    hint = "Packet\\Forms <version>"
    async with Client(create_server()) as client:
        response = await client.get_prompt(
            "assemble_document_packet",
            {"work_group_id": "group-1", "work_item_name": name, "template_name_hint": hint},
        )
    text = response.messages[0].content.text
    assert text.count("## Steps\n") == 1
    assert "`draft`" not in text
    assert json.JSONDecoder().raw_decode(text.split("name=", 1)[1])[0] == name
    assert json.JSONDecoder().raw_decode(text.split("name hint is ", 1)[1])[0] == hint
    assert "draft for attorney review" in text
