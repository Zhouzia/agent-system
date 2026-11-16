"""Use the local scheduler from a terminal or a Codex MCP connection."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


DEFAULT_PORT = 8765
DEFAULT_URL = f"http://127.0.0.1:{DEFAULT_PORT}"
DEFAULT_DB = Path(__file__).resolve().parent / ".agent-hub" / "state.sqlite3"
MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


class HubError(Exception):
    pass


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HubClient:
    def __init__(self, url):
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise HubError("调度服务地址须为 HTTP 或 HTTPS 地址，且不能包含凭据、查询参数或片段。")
        self.url = url.rstrip("/")
        self.opener = build_opener(ProxyHandler({}), NoRedirects())

    def request(self, path, payload=None):
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = Request(self.url + path, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=45) as response:
                return json.load(response)
        except HTTPError as error:
            with error:
                try:
                    body = json.loads(error.read(8_192))
                except (ValueError, OSError):
                    body = None
            detail = body.get("error") if isinstance(body, dict) else None
            message = f"调度服务返回 HTTP {error.code}。"
            if isinstance(detail, str):
                message += f" {detail[:1000]}"
            raise HubError(message) from error
        except (TimeoutError, URLError, OSError) as error:
            raise HubError(f"无法访问调度服务 {self.url}。请确认服务正在运行并核对地址。") from error
        except ValueError as error:
            raise HubError("调度服务返回了无效的 JSON。") from error


class LocalClient:
    def __init__(self, path):
        self.path = path
        self.store = None

    def request(self, path, payload=None):
        try:
            if self.store is None:
                if not self.path.is_file():
                    raise HubError("调度数据库尚未创建。请先运行 python agent_hub.py serve。")
                from scheduler import Store

                self.store = Store(self.path)
            if path == "/api/state":
                return self.store.state()
            if path == "/api/discovery/scan":
                from ai_discovery import scan

                return scan(self.store)
            if path == "/api/groups":
                return self.store.submit(payload)
            if path.startswith("/api/groups/"):
                return self.store.group(path.rsplit("/", 1)[1])
            return self.store.request_refresh(path.split("/")[3])
        except KeyError as error:
            raise HubError(str(error.args[0])) from error
        except (ValueError, OSError, sqlite3.Error) as error:
            raise HubError(str(error)) from error


def object_schema(properties, *required):
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return schema


TASK_SCHEMA = object_schema(
    {
        "title": {"type": "string", "minLength": 1},
        "prompt": {"type": "string", "minLength": 1},
        "type": {"type": "string", "minLength": 1, "description": "可选，auto 或 code/review/research/writing/data/design/general。"},
        "agent_id": {"type": "string", "minLength": 1, "description": "可选，固定接收这个任务的 Agent。"},
    },
    "prompt",
)

TOOLS = [
    {
        "name": "quota_status",
        "description": "查看 Agent、可接任务类型和各额度窗口的状态。",
        "inputSchema": object_schema({}),
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "submit_tasks",
        "description": "提交子任务，按任务类型和额度分配给 Agent。可关联上一轮任务组，返回新任务组的 ID。",
        "inputSchema": object_schema(
            {
                "title": {"type": "string", "minLength": 1},
                "tasks": {"type": "array", "items": TASK_SCHEMA, "minItems": 1},
                "parent_group_id": {"type": "string", "minLength": 1},
            },
            "tasks",
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    {
        "name": "group_status",
        "description": "读取任务组及各子任务状态、分配的 Agent 和已有结果，以便汇总或继续调度。",
        "inputSchema": object_schema({"group_id": {"type": "string", "minLength": 1}}, "group_id"),
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "refresh_agent",
        "description": "请求刷新指定 Agent 通过连接器提供的额度。",
        "inputSchema": object_schema({"agent_id": {"type": "string", "minLength": 1}}, "agent_id"),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    },
]

TOOL_NAMES = {tool["name"] for tool in TOOLS}


def quota_status(state):
    fields = {
        "id", "name", "provider", "kind", "enabled", "model", "capabilities", "capability_mode",
        "windows", "cooldown", "quota_checked_at", "quota_updated_at", "quota_error",
        "has_api_key", "balance",
    }
    return {
        "agents": [{key: value for key, value in agent.items() if key in fields} for agent in state["agents"]],
        "types": state["types"],
        "counts": state.get("counts", {}),
    }


def run_tool(client, name, args):
    if name == "quota_status":
        return quota_status(client.request("/api/state"))
    if name == "submit_tasks":
        return client.request("/api/groups", args)
    if name == "group_status":
        group_id = quote(args["group_id"], safe="")
        return client.request(f"/api/groups/{group_id}")
    agent_id = quote(args["agent_id"], safe="")
    return client.request(f"/api/agents/{agent_id}/refresh", {})


def validate_arguments(value, schema):
    if schema["type"] == "object":
        if not isinstance(value, dict):
            raise HubError("参数必须是 JSON 对象。")
        unknown = value.keys() - schema["properties"].keys()
        if unknown:
            raise HubError(f"未知参数 {', '.join(sorted(unknown))}。")
        missing = set(schema.get("required", ())) - value.keys()
        if missing:
            raise HubError(f"缺少参数 {', '.join(sorted(missing))}。")
        for key, item in value.items():
            try:
                validate_arguments(item, schema["properties"][key])
            except HubError as error:
                raise HubError(f"参数 {key} 无效。{error}") from error
    elif schema["type"] == "array":
        if not isinstance(value, list) or len(value) < schema.get("minItems", 0):
            raise HubError("需要至少一个数组元素。")
        for item in value:
            validate_arguments(item, schema["items"])
    elif not isinstance(value, str) or len(value.strip()) < schema.get("minLength", 0):
        raise HubError("需要非空文本。")


def write_json(stream, data, indent=None):
    message = json.dumps(data, ensure_ascii=False, indent=indent)
    stream.write((message + "\n").encode("utf-8"))
    stream.flush()


def mcp_response(client, request):
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return {"id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in request:
        return None

    response = {"id": request["id"]}
    method = request.get("method")
    params = request.get("params", {})
    if not isinstance(params, dict):
        response["error"] = {"code": -32602, "message": "Invalid params"}
    elif method == "initialize":
        version = params.get("protocolVersion")
        response["result"] = {
            "protocolVersion": version if version in MCP_VERSIONS else MCP_VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "agent-quota-hub", "version": "1.0.0"},
            "instructions": "先用 quota_status 查看能力和额度。用 submit_tasks 派发可独立执行的子任务，再用 group_status 获取结果。需要补充工作时，把上一组 ID 放入 parent_group_id。",
        }
    elif method == "ping":
        response["result"] = {}
    elif method == "tools/list":
        response["result"] = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOL_NAMES:
            response["error"] = {"code": -32602, "message": "Unknown tool"}
        else:
            args = params.get("arguments", {})
            schema = next(tool["inputSchema"] for tool in TOOLS if tool["name"] == name)
            try:
                validate_arguments(args, schema)
                result = run_tool(client, name, args)
                response["result"] = {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
            except HubError as error:
                response["result"] = {"isError": True, "content": [{"type": "text", "text": str(error)}]}
    else:
        response["error"] = {"code": -32601, "message": "Method not found"}
    return response


def serve_mcp(client):
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            response = {"id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            response = mcp_response(client, request)
        if response is not None:
            write_json(sys.stdout.buffer, {"jsonrpc": "2.0", **response})


def main():
    parser = argparse.ArgumentParser(description="Agent 额度与任务调度")
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("serve", help="启动本地调度服务和看板")
    server.add_argument("--port", type=int, default=DEFAULT_PORT)
    server.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands.add_parser("mcp", help="通过标准输入输出提供 Codex MCP 工具")
    commands.add_parser("status", help="查看 Agent、任务类型与额度")
    commands.add_parser("discover", help="扫描本机 AI 软件并广播状态查询")
    submit = commands.add_parser("submit", help="从 JSON 文件提交任务组")
    submit.add_argument("--file", required=True, help="UTF-8 JSON 文件，使用 - 从标准输入读取")
    group = commands.add_parser("group", help="读取任务组及子任务结果")
    group.add_argument("group_id")
    refresh = commands.add_parser("refresh", help="刷新指定 Agent 的额度")
    refresh.add_argument("agent_id")
    daimon = commands.add_parser("kimi-probe", help="只读探测已授权的本机 Kimi Work Daimon 控制端口")
    daimon.add_argument("url", help="本机 ws:// 地址，路径为 /control")
    daimon.add_argument("--token-env", default="KIMI_DAIMON_TOKEN", help="保存本次控制令牌的环境变量名")
    usage = commands.add_parser("kimi-usage", help="读取 Kimi Work 本地会话记录的 token 用量")
    usage.add_argument("path", type=Path, nargs="?", help="会话目录或 wire.jsonl 文件，默认读取本机 Work 会话")
    worker = commands.add_parser("kimi-worker", help="监听共享文件夹，通过本机 Kimi Work 执行任务")
    worker.add_argument("--folder", help="共享文件夹绝对路径，默认使用项目内的 .agent-hub/kimi-mailbox")
    for command in ("mcp", "status", "discover", "submit", "group", "refresh"):
        transport = commands.choices[command].add_mutually_exclusive_group()
        transport.add_argument("--db", type=Path, default=DEFAULT_DB, help="本地调度数据库")
        transport.add_argument("--url", help=f"改为访问调度服务地址，例如 {DEFAULT_URL}")

    args = parser.parse_args()
    try:
        if args.command == "kimi-worker":
            from kimi_mailbox_worker import serve_worker
            from shared_mailbox import mailbox_path

            serve_worker(mailbox_path(args.folder))
            return 0
        if args.command == "kimi-usage":
            from kimi_work_usage import read_session_usage

            write_json(sys.stdout.buffer, read_session_usage(args.path), indent=2)
            return 0
        if args.command == "kimi-probe":
            from kimi_daimon import ProbeError, probe

            try:
                result = probe(args.url, token_env=args.token_env)
            except ProbeError as error:
                raise HubError(str(error)) from None
            write_json(sys.stdout.buffer, result, indent=2)
            return 0
        if args.command == "serve":
            from server import serve

            serve(args.port, args.db)
            return 0

        client = HubClient(args.url) if args.url else LocalClient(args.db)
        if args.command == "mcp":
            serve_mcp(client)
            return 0
        if args.command == "status":
            result = run_tool(client, "quota_status", {})
        elif args.command == "discover":
            result = client.request("/api/discovery/scan", {})
        elif args.command == "submit":
            data = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
            payload = json.loads(data.decode("utf-8-sig"))
            validate_arguments(payload, TOOLS[1]["inputSchema"])
            result = run_tool(client, "submit_tasks", payload)
        elif args.command == "group":
            result = run_tool(client, "group_status", {"group_id": args.group_id})
        else:
            result = run_tool(client, "refresh_agent", {"agent_id": args.agent_id})
        write_json(sys.stdout.buffer, result, indent=2)
        return 0
    except (HubError, OSError, ValueError) as error:
        write_json(sys.stderr.buffer, {"error": str(error)})
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
