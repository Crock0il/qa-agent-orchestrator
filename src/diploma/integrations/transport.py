"""One private Docker Compose stdio process per MCP service and CLI invocation."""

import json
import os
from contextlib import ExitStack, asynccontextmanager
from datetime import timedelta
from pathlib import Path

from anyio.from_thread import start_blocking_portal
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError

READ_TOOLS = {
    "atlassian": {
        "confluence_get_page", "jira_get_project_issue_types", "jira_get_create_fields",
        "jira_get_issue", "jira_search",
    },
    "qase": {"qase_list", "qase_get"},
}
TOOLS = {
    "atlassian": READ_TOOLS["atlassian"] | {"jira_create_issue"},
    "qase": READ_TOOLS["qase"] | {"qase_case_create"},
}


def _error_reason(text: str) -> str:
    # Provider messages can contain page text, usernames, URLs or keys.
    text = text.lower()
    if any(v in text for v in ("401", "403", "forbidden", "unauthorized")):
        return "доступ запрещён, проверьте токен и права"
    if "404" in text or "not found" in text:
        return "запрошенный объект не найден"
    return "инструмент вернул ошибку, проверьте параметры и доступность сервиса"


def _decode(result):
    body = [c.text for c in result.content if c.type == "text"]
    if result.isError:
        raise RuntimeError(_error_reason(" ".join(body)))
    data = result.structuredContent
    if data is None or (isinstance(data, dict) and set(data) == {"result"}):
        # FastMCP may wrap a string result. Qase list responses instead carry
        # both a human-readable summary and a structured page of records.
        if data is not None:
            data = data["result"]
        elif len(body) == 1:
            data = body[0]
    if isinstance(data, str):
        data = json.loads(data)
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(_error_reason(str(data["error"])))
    if not isinstance(data, (dict, list)):
        raise ValueError("Неверная структура ответа MCP")
    return data


@asynccontextmanager
async def _connect(root: Path, service: str, env: dict):
    params = StdioServerParameters(
        command="docker",
        args=["compose", "--env-file", os.devnull, "-f", str(root / "compose.yaml"),
              "run", "--rm", "--no-deps", "-T", "--pull", "never", service],
        env=env, cwd=str(root),
    )
    # Avoid leaking raw provider diagnostics into terminal output and run logs.
    with open(os.devnull, "w") as errlog:
        async with stdio_client(params, errlog=errlog) as streams:
            async with ClientSession(*streams, read_timeout_seconds=timedelta(seconds=45)) as session:
                await session.initialize()
                tools = {}
                cursor = None
                while True:
                    page = await session.list_tools(cursor=cursor)
                    tools.update({tool.name: tool.inputSchema for tool in page.tools})
                    cursor = page.nextCursor
                    if not cursor:
                        break
                yield session, tools


class Transport:
    def __init__(self, root: Path, environments: dict):
        self.root = root
        self.environments = environments
        self.stack = ExitStack()
        self.portal = None
        self.connections = {}

    def schema(self, service: str, tool: str) -> dict:
        if tool not in TOOLS[service]:
            raise RuntimeError("Инструмент MCP не разрешён")
        if service not in self.connections:
            try:
                if self.portal is None:
                    self.portal = self.stack.enter_context(start_blocking_portal())
                manager = _connect(self.root, service, self.environments[service])
                self.connections[service] = self.stack.enter_context(
                    self.portal.wrap_async_context_manager(manager)
                )
            except Exception:
                raise RuntimeError(
                    f"MCP {service} недоступен. Проверьте Docker, сборку образов и docs/MCP.md."
                ) from None
        schema = self.connections[service][1].get(tool)
        if not isinstance(schema, dict):
            raise RuntimeError(f"MCP {service} не предоставляет {tool}")
        return schema

    def call(self, tool: str, **arguments):
        service = "qase" if tool.startswith("qase_") else "atlassian"
        schema = self.schema(service, tool)
        if set(schema.get("required", [])) - arguments.keys():
            raise RuntimeError(f"Изменилась схема обязательных полей {tool}")
        session = self.connections[service][0]
        try:
            try:
                result = self.portal.call(session.call_tool, tool, arguments)
            except McpError as exc:
                # The SDK reports request timeouts as code 408. Only retry known reads.
                if exc.error.code != 408 or tool not in READ_TOOLS[service]:
                    raise
                result = self.portal.call(session.call_tool, tool, arguments)
            return _decode(result)
        except McpError as error:
            reason = "истекло время ожидания" if error.error.code == 408 else "ошибка протокола MCP"
            raise RuntimeError(f"{tool} — {reason}") from None
        except RuntimeError as error:
            if str(error).startswith(("доступ запрещён", "запрошенный объект", "инструмент вернул")):
                raise RuntimeError(f"{tool} — {error}") from None
            raise RuntimeError(f"{tool} — ошибка соединения MCP") from None
        except Exception:
            raise RuntimeError(f"{tool} — не получен корректный ответ MCP") from None

    def close(self):
        try:
            self.stack.close()
        except Exception:
            raise RuntimeError("Не удалось завершить сеанс MCP") from None
