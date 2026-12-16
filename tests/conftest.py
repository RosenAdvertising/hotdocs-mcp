"""Shared test fixtures."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from mcp import Client

from hotdocs_mcp.client import HotDocsClient
from hotdocs_mcp.config import Settings
from hotdocs_mcp.guidance import LIST_PAGINATION, tool_group
from hotdocs_mcp.server import create_server


@pytest.fixture
def settings() -> Settings:
    return Settings(
        tenancy_moniker="example-tenant",
        client_name="api-client",
        principal_name="service-principal",
        principal_password="test-password",
        api_version="2.0",
    )


@pytest.fixture
def gold_adapter(settings):
    """Run the real registry and HTTP client against an isolated recording transport."""
    from test_server import TOOL_CASES

    @asynccontextmanager
    async def factory(contract):
        mutations = []
        requests = []
        status = None
        detail = ""

        def respond(request):
            requests.append(request)
            if request.url == settings.auth_url:
                return httpx.Response(200, text="synthetic-token")
            if request.method != "GET":
                mutations.append(request)
            if status is None:
                raise httpx.ReadTimeout(detail, request=request)
            return httpx.Response(status, text=detail, headers={"X-Request-Id": detail})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            server = create_server(HotDocsClient(settings, http_client=http, max_retries=0))
            metadata = {
                tool.name: {
                    "group": tool_group(tool.name),
                    "pagination": LIST_PAGINATION if tool.name.startswith("list_") else None,
                }
                for tool in await server.list_tools()
            }
            async with Client(server, cache=None) as client:

                async def error_probe(code, marker):
                    nonlocal status, detail
                    if code == "AUTH_FAILED":
                        assert not requests, "Discovery and previews must not contact HotDocs"
                    status = {
                        "AUTH_FAILED": 401,
                        "PERMISSION_DENIED": 403,
                        "NOT_FOUND": 404,
                        "VALIDATION_ERROR": 422,
                        "RATE_LIMITED": 429,
                        "UPSTREAM_ERROR": 503,
                        "TIMEOUT": None,
                        "UNSUPPORTED": 501,
                    }[code]
                    detail = marker
                    result = await client.call_tool("list_work_items", {"status_filter": marker})
                    assert result.is_error
                    return result.content[0].text

                yield SimpleNamespace(
                    server=server,
                    client=client,
                    metadata=metadata,
                    mutations=mutations,
                    tool_samples={
                        case.name: case.arguments for case in TOOL_CASES if case.method != "GET"
                    },
                    prompt_samples={
                        "template_interview_checklist": {
                            "template_package_id": "package-1",
                            "version_id": "template-v1",
                        },
                        "assemble_document_packet": {
                            "work_group_id": "group-1",
                            "work_item_name": 'Example "Oak" packet',
                            "template_name_hint": "Engagement",
                        },
                        "unanswered_questions_audit": {"work_item_id": "item-1"},
                        "work_queue_review": {"work_group_id": "group-1"},
                        "update_answers_and_reassemble": {
                            "work_item_id": "item-1",
                            "template_package_id": "package-1",
                        },
                    },
                    error_probe=error_probe,
                    stdio=contract["package"] + ".server:main",
                    stdio_env={"HOTDOCS_MCP_TRANSPORT": "stdio"},
                )

    return factory
