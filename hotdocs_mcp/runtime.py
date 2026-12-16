"""Lazy client creation and a safe boundary for MCP tool failures."""

from __future__ import annotations

from typing import Any, get_args

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata

from hotdocs_mcp.client import HotDocsAPIError, HotDocsClient, HotDocsError, HotDocsTransportError
from hotdocs_mcp.config import ConfigError, Settings
from hotdocs_mcp.paths import validate_path_arguments
from hotdocs_mcp.urls import validate_url_arguments

CONFIGURATION_HELP = (
    "hotdocs is not configured or its configuration is invalid. "
    "Set HOTDOCS_TENANCY_MONIKER, HOTDOCS_CLIENT_NAME, HOTDOCS_PRINCIPAL_NAME, "
    "HOTDOCS_PRINCIPAL_PASSWORD. "
    "Run hotdocs-mcp-setup for instructions, then restart the MCP server."
)
NETWORK_ERROR_MESSAGE = (
    "HotDocs request failed because the connection timed out or was unavailable. "
    "Check the connection and whether any write completed before retrying."
)


class LazyClient:
    """Create a client only on tool use, never during initialize or tools/list."""

    def __init__(self) -> None:
        self._client: HotDocsClient | None = None

    def __getattr__(self, name: str) -> Any:
        if self._client is None:
            self._client = HotDocsClient(Settings.from_env())
        return getattr(self._client, name)

    async def __aenter__(self) -> LazyClient:
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._client is not None:
            close = getattr(self._client, "aclose", None)
            if close is not None:
                await close()
            self._client = None


def safe_error(exc: Exception) -> ToolError:
    """Classify failures using only status codes, types and local validation messages."""
    if isinstance(exc, ConfigError):
        return ToolError(f"AUTH_FAILED: {CONFIGURATION_HELP}")
    if isinstance(exc, HotDocsAPIError):
        status = exc.status_code
        if status == 401:
            message = "AUTH_FAILED: Authentication failed. Check hotdocs-mcp-setup."
        elif status == 403:
            message = "PERMISSION_DENIED: Access denied. Check account permissions and API scopes."
        elif status == 404:
            message = "NOT_FOUND: Resource not found. Check the record ID and account access."
        elif status in (408, 504):
            message = "TIMEOUT: Request timed out. Check the write outcome before retrying."
        elif status == 429:
            message = "RATE_LIMITED: Rate limit reached. Wait and check any write before retrying."
        elif status in (405, 501):
            message = "UNSUPPORTED: Operation unavailable. Check API support for this operation."
        elif 500 <= status <= 599:
            message = (
                "UPSTREAM_ERROR: Service unavailable. "
                "Check whether any write completed before retrying."
            )
        else:
            message = "VALIDATION_ERROR: Request rejected. Check inputs and API configuration."
        return ToolError(message)
    if isinstance(exc, (httpx.RequestError, HotDocsTransportError)):
        cause = exc.__cause__ if isinstance(exc, HotDocsTransportError) else exc
        code = "TIMEOUT" if isinstance(cause, httpx.TimeoutException) else "UPSTREAM_ERROR"
        return ToolError(f"{code}: {NETWORK_ERROR_MESSAGE}")
    if type(exc) is HotDocsError:
        return ToolError(f"VALIDATION_ERROR: {exc}")
    if isinstance(exc, ValueError):
        return ToolError(
            "VALIDATION_ERROR: Invalid tool input. Check the tool schema and supplied values."
        )
    return ToolError(
        "UPSTREAM_ERROR: The operation could not be completed. Check configuration, "
        "service availability and whether any write completed before retrying."
    )


class TextPreservingMetadata(FuncMetadata):
    """Keep JSON-looking text intact, including nullable strings, during SDK coercion."""

    def pre_parse_json(self, data: dict[str, Any]) -> dict[str, Any]:
        text_keys = set()
        for name, field in self.arg_model.model_fields.items():
            if field.annotation is str or str in get_args(field.annotation):
                text_keys.add(name)
                if field.alias:
                    text_keys.add(field.alias)
        text = {key: value for key, value in data.items() if key in text_keys}
        other = {key: value for key, value in data.items() if key not in text_keys}
        return super().pre_parse_json(other) | text


class SafeMCPServer(MCPServer):
    """Translate failures before the SDK logs or returns their private details."""

    def add_tool(self, *args: Any, **kwargs: Any) -> None:
        super().add_tool(*args, **kwargs)
        # Per-server metadata only; signatures and serialized tool schemas stay intact.
        for tool in self._tool_manager.list_tools():
            if not isinstance(tool.fn_metadata, TextPreservingMetadata):
                tool.fn_metadata = TextPreservingMetadata(**tool.fn_metadata.model_dump())

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None, context: Any = None
    ) -> Any:
        arguments = {} if arguments is None else arguments
        # The SDK parses JSON-looking strings before Pydantic sees them. Require
        # real JSON booleans here so neither approval nor attestation can be coerced.
        for key in ("confirm", "answer_xml_is_xsd_validated"):
            if key in arguments and type(arguments[key]) is not bool:
                raise ToolError(f"VALIDATION_ERROR: {key} must be a boolean. Supply true or false.")
        try:
            validate_path_arguments(name, arguments)
            validate_url_arguments(arguments)
        except ToolError as exc:
            raise ToolError(f"VALIDATION_ERROR: {exc}") from None
        if self._tool_manager.get_tool(name) is None:
            raise ToolError("UNSUPPORTED: Unknown tool. Check the list of registered tools.")
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as exc:
            # The SDK wraps validation errors and tool failures. Classify the original.
            raise safe_error(exc.__cause__ or exc) from None
        except Exception as exc:
            raise safe_error(exc) from None
