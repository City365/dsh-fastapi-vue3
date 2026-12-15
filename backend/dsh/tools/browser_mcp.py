"""Scoped browser MCP resources and bounded text for the model."""
import json

from dsh.contracts import HarnessError, TextBlock, ToolDefinition

RESOURCE_METHODS = {
    "list_mcp_resources": ("resources/list", "resources"),
    "list_mcp_resource_templates": ("resources/templates/list", "resourceTemplates"),
    "read_mcp_resource": ("resources/read", "contents"),
}
MAX_INSTRUCTION_BYTES = 32768
MAX_PROJECTION_BYTES = 8192


def attributed(server, instructions):
    if not isinstance(instructions, str) or not instructions.strip():
        return ""
    value = f"### MCP server: {server}\n\n{instructions.strip()}"
    if len(value.encode()) > MAX_INSTRUCTION_BYTES:
        raise HarnessError("MCP server instructions too large", "MCP_INSTRUCTIONS_TOO_LARGE")
    return value


def bounded(text):
    raw = text.encode()
    if len(raw) <= MAX_PROJECTION_BYTES:
        return text
    suffix = f"\n[truncated from {len(raw)} UTF-8 bytes]"
    return raw[:MAX_PROJECTION_BYTES - len(suffix.encode())].decode(errors="ignore") + suffix


def without_blobs(item):
    if isinstance(item, list):
        return [without_blobs(v) for v in item]
    if isinstance(item, dict):
        return {k: f"[binary resource: {len(v)} base64 characters; available to programmatic callers]"
                if k == "blob" and isinstance(v, str) else without_blobs(v) for k, v in item.items()}
    return item


class ResourceTool(ToolDefinition):
    def __init__(self, provider, name):
        self.provider = provider
        self.name = name
        self.method, self.field = RESOURCE_METHODS[name]
        read = self.field == "contents"
        self.description = {
            "resources": "List resources available from an MCP server.",
            "resourceTemplates": "List parameterized resource URI templates from an MCP server.",
            "contents": "Read an MCP resource using a listed URI or expanded template.",
        }[self.field]
        self.parameters = {
            "type": "object", "additionalProperties": False,
            "properties": {
                "server": {"type": "string", "enum": [provider.name]},
                ("uri" if read else "cursor"): {"type": "string"},
            },
            "required": ["server", "uri"] if read else ["server"],
        }

    def is_concurrency_safe(self, args):
        return True

    async def execute(self, args, exec_ctx):
        if not isinstance(args, dict) or args.get("server") != self.provider.name:
            raise HarnessError("MCP resource server unavailable in this session", "INVALID_ARGS")
        params = {k: v for k, v in args.items() if k != "server"}
        read = self.field == "contents"
        if (params.keys() - ({"uri"} if read else {"cursor"}) or (read and not params.get("uri"))
                or any(not isinstance(v, str) for v in params.values())):
            raise HarnessError("Invalid MCP resource arguments", "INVALID_ARGS")
        result = await self.provider.call(self.method, params, exec_ctx)
        value = result.get("resource")
        if not isinstance(value, dict) or not isinstance(value.get(self.field), list):
            raise HarnessError("Malformed resource reply", "MCP_INVALID_RESPONSE")
        return value

    def render(self, args, value):
        body = json.dumps(without_blobs(value), ensure_ascii=False, separators=(",", ":"))
        return [TextBlock(text=bounded(f"MCP server: {self.provider.name}\n{body}"))]
