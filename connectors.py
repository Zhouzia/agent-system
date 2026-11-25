"""Provider adapters for the local agent scheduler."""

import ipaddress
import json
import math
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager, suppress
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from shared_mailbox import MailboxError, dispatch, mailbox_path


EXECUTION_TIMEOUT = 180
QUOTA_TIMEOUT = 20
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
CLI_NAMES = {"codex": "Codex", "claude": "Claude Code", "agy": "Antigravity"}
NETWORK_KINDS = {"chat", "webhook"}
CONNECTOR_KINDS = {"mock", "manual", "deepseek", "kimi_mailbox", "kimi_local", *CLI_NAMES, *NETWORK_KINDS}
DEEPSEEK_ENDPOINT = "https://api.deepseek.com/chat/completions"
DEEPSEEK_DEFAULT_MODEL = "deepseek-flash"
DEEPSEEK_BALANCE_ENDPOINT = "https://api.deepseek.com/user/balance"
DEEPSEEK_MODELS_ENDPOINT = "https://api.deepseek.com/models"
DEEPSEEK_BALANCE_FIELDS = ("total_balance", "granted_balance", "topped_up_balance")
DEEPSEEK_ERRORS = {
    400: "DeepSeek 请求格式无效",
    401: "DeepSeek API 密钥无效或已失效",
    402: "DeepSeek API 余额不足",
    403: "DeepSeek 拒绝访问，请检查账号或密钥权限",
    404: "DeepSeek 接口或模型不可用，请检查模型配置",
    422: "DeepSeek 请求参数无效，请检查模型配置",
    429: "DeepSeek 请求频率或并发已达上限",
}
SYSTEM_PROMPT = (
    "Complete the delegated task using the supplied text. Return your findings or answer "
    "and any material uncertainties to the coordinating agent. Work in text only and do "
    "not call tools, browse, execute commands, or read or write files."
)
WINDOWS_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ConnectorError(Exception):
    def __init__(self, message, *, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


class RateLimited(ConnectorError):
    def __init__(self, message="服务端额度暂不可用", *, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def validate_connector(agent: dict):
    kind = agent.get("kind")
    if not isinstance(kind, str) or kind not in CONNECTOR_KINDS:
        raise ValueError("未知的 Agent 接入方式")
    endpoint = agent.get("endpoint")
    quota_url = agent.get("quota_url")
    if kind == "deepseek" and ((endpoint and endpoint != DEEPSEEK_ENDPOINT) or quota_url):
        raise ValueError("DeepSeek 连接方式使用官方执行和余额接口，请清空自定义地址")
    if kind == "kimi_mailbox":
        mailbox_path(endpoint)
    elif kind == "kimi_local":
        if endpoint or quota_url:
            raise ValueError("Kimi 本机 JSON-RPC 自动发现控制端口，请清空自定义接口地址")
    elif kind in NETWORK_KINDS or endpoint:
        _validate_url(endpoint, "执行接口")
    if quota_url:
        _validate_url(quota_url, "额度接口")
    key_env = agent.get("key_env")
    if key_env and (
        not isinstance(key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key_env)
    ):
        raise ValueError("API 密钥环境变量名只能包含字母、数字和下划线，且不能以数字开头")
    model = agent.get("model")
    if model and (not isinstance(model, str) or any(ord(char) < 32 for char in model)):
        raise ValueError("模型必须是有效的文本标识")
    if kind == "chat" and not model:
        raise ValueError("Chat Completions 接口需要填写模型")


def _validate_url(value, label):
    try:
        if not isinstance(value, str) or not value or any(
            ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in value
        ):
            raise ValueError
        url = urlsplit(value)
        hostname = url.hostname
        url.port
        if not hostname or url.username is not None or url.password is not None or url.fragment:
            raise ValueError
        if url.scheme == "https" or (url.scheme == "http" and _is_loopback(hostname)):
            return
    except ValueError:
        pass
    raise ValueError(f"{label}须为 HTTPS URL 或本机回环 HTTP URL，且不能包含登录信息或片段")


def _is_loopback(hostname):
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def execute(agent: dict, job: dict) -> str | dict:
    validate_connector(agent)
    kind = agent["kind"]
    if kind == "mock":
        return f"【模拟执行 · {agent['name']}】\n任务：{job['title']}\n调度、执行与结果回收流程演示成功。"
    if kind == "manual":
        raise ConnectorError("该 Agent 需要人工执行并回填结果")
    if kind == "kimi_local":
        from kimi_daimon import ProbeError
        from kimi_native import execute_task

        try:
            return execute_task(job)
        except ProbeError as error:
            raise ConnectorError(str(error)) from None
        except MailboxError as error:
            raise ConnectorError(str(error), uncertain=error.uncertain) from None
    if kind == "kimi_mailbox":
        try:
            response = dispatch(mailbox_path(agent.get('endpoint')), job)
            return {'result': _require_text(response.get('result')), 'usage': response.get('usage')}
        except MailboxError as error:
            raise ConnectorError(str(error), uncertain=error.uncertain) from None
    if kind == "webhook":
        payload = {key: job.get(key) for key in ("id", "group_id", "title", "prompt", "type")}
        response = _request_json(agent, agent["endpoint"], payload)
        return _require_text(response.get("result"))
    if kind in {"chat", "deepseek"}:
        endpoint = DEEPSEEK_ENDPOINT if kind == "deepseek" else agent["endpoint"]
        payload = {
            "model": agent.get("model") or DEEPSEEK_DEFAULT_MODEL,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": _task_text(job)},
            ],
        }
        response = _request_json(agent, endpoint, payload)
        try:
            content = response["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ConnectorError("服务已应答，返回的 Chat Completions 格式无法解析", uncertain=True) from None
        return _require_text(content)
    return _run_cli(agent, _task_text(job))


def fetch_deepseek_balance(agent: dict) -> dict:
    if agent.get("kind") != "deepseek":
        raise ValueError("此账户未使用 DeepSeek 连接方式")
    validate_connector(agent)
    response = _request_json(agent, DEEPSEEK_BALANCE_ENDPOINT)
    is_available = response.get("is_available")
    balances = response.get("balance_infos")
    if not isinstance(is_available, bool) or not isinstance(balances, list):
        raise ConnectorError("DeepSeek 余额返回格式无法解析")
    normalized = []
    for entry in balances:
        if not isinstance(entry, dict) or entry.get("currency") not in ("CNY", "USD"):
            raise ConnectorError("DeepSeek 余额币种无法解析")
        balance = {"currency": entry["currency"]}
        for field in DEEPSEEK_BALANCE_FIELDS:
            amount = entry.get(field)
            if not isinstance(amount, str) or not re.fullmatch(r"-?[0-9]{1,40}(?:\.[0-9]{1,40})?", amount):
                raise ConnectorError("DeepSeek 余额金额无法解析")
            balance[field] = amount
        normalized.append(balance)
    return {"is_available": is_available, "balances": normalized}


def test_deepseek(agent: dict) -> dict:
    balance = fetch_deepseek_balance(agent)
    models = _request_json(agent, DEEPSEEK_MODELS_ENDPOINT).get("data")
    if not isinstance(models, list):
        raise ConnectorError("DeepSeek 模型列表返回格式无法解析")
    model_ids = []
    for model in models:
        identifier = model.get("id") if isinstance(model, dict) else None
        if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", identifier):
            raise ConnectorError("DeepSeek 模型标识无法解析")
        model_ids.append(identifier)
    model = agent.get("model") or DEEPSEEK_DEFAULT_MODEL
    if model in {"deepseek-v4-flash", "deepseek-v4-flash-vision-exp"}:
        model = DEEPSEEK_DEFAULT_MODEL
    return {**balance, "models": model_ids, "model_available": model in model_ids}


def _task_text(job):
    return f"任务：{job['title']}\n类型：{job.get('type', '')}\n\n{job['prompt']}"


def _require_text(result):
    if isinstance(result, str) and result.strip():
        return result.strip()
    raise ConnectorError("服务已应答，返回中没有可用的文本结果", uncertain=True)


def _request_json(agent, url, payload=None):
    headers = {"Accept": "application/json"}
    key_env = agent.get("key_env")
    is_deepseek = agent.get("kind") == "deepseek"
    if is_deepseek:
        if url not in (DEEPSEEK_ENDPOINT, DEEPSEEK_BALANCE_ENDPOINT, DEEPSEEK_MODELS_ENDPOINT):
            raise ConnectorError("DeepSeek API 密钥只能用于官方接口")
        token = agent.get("api_token") or (os.environ.get(key_env) if key_env else None)
        if not token:
            raise ConnectorError("请先填写 DeepSeek API 密钥")
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,1024}", token):
            raise ConnectorError("DeepSeek API 密钥格式无效，请粘贴完整密钥")
        headers["Authorization"] = f"Bearer {token}"
    elif key_env:
        token = os.environ.get(key_env)
        if not token:
            raise ConnectorError(f"请先在调度器进程环境中设置 {key_env}")
        if not token.isascii() or any(ord(char) < 32 or ord(char) == 127 for char in token):
            raise ConnectorError(f"环境变量 {key_env} 的值不能用于 HTTP 鉴权")
        headers["Authorization"] = f"Bearer {token}"
    is_post = payload is not None
    data = None
    if is_post:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    timeout = EXECUTION_TIMEOUT if is_post else QUOTA_TIMEOUT
    try:
        request = Request(url, data=data, headers=headers)
        handlers = [NoRedirects()]
        if _is_loopback(urlsplit(url).hostname):
            handlers.append(ProxyHandler({}))
        with build_opener(*handlers).open(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        with error:
            if is_deepseek and error.code in DEEPSEEK_ERRORS:
                message = f"{DEEPSEEK_ERRORS[error.code]}（HTTP {error.code}）"
                if is_post and error.code in (402, 429):
                    retry_after = error.headers.get("Retry-After") if error.headers is not None else None
                    raise RateLimited(message, retry_after=_retry_after(retry_after)) from None
                raise ConnectorError(message) from None
            if error.code == 429:
                raise RateLimited(retry_after=_retry_after(error.headers.get("Retry-After"))) from None
            ambiguous = is_post and (error.code == 408 or 300 <= error.code < 400 or error.code >= 500)
            raise ConnectorError(f"接口返回 HTTP {error.code}", uncertain=ambiguous) from None
    except (URLError, OSError, HTTPException):
        raise ConnectorError("接口连接失败或响应超时", uncertain=is_post) from None
    except ValueError:
        raise ConnectorError("无法发送接口请求，请检查 URL 和鉴权配置") from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise ConnectorError("接口返回内容超过 2 MiB", uncertain=is_post)
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeError):
        parsed = None
    if not isinstance(parsed, dict):
        raise ConnectorError("接口返回的内容不是 JSON 对象", uncertain=is_post)
    return parsed


def _retry_after(value):
    if not value:
        return None
    try:
        return min(2**53 - 1, max(0, int(value)))
    except (TypeError, ValueError):
        try:
            return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
        except (AttributeError, OSError, OverflowError, TypeError, ValueError):
            return None


def _cli_executable(kind):
    candidate = shutil.which(kind)
    if candidate and os.path.splitext(candidate)[1].lower() not in {".bat", ".cmd", ".ps1"}:
        return os.path.abspath(candidate)
    raise ConnectorError(f"找不到 {CLI_NAMES[kind]} 的可执行文件，请安装官方 CLI 并加入 PATH")


def _cli_environment(kind):
    allowed = {
        "APPDATA", "COMSPEC", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "PATH", "PATHEXT",
        "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "SYSTEMDRIVE", "SYSTEMROOT",
        "TEMP", "TMP", "USERPROFILE", "WINDIR", "HOME", "LANG", "LC_ALL", "TMPDIR",
        "USER", "LOGNAME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
    }
    if kind == "codex":
        allowed.add("CODEX_HOME")
    return {name: value for name, value in os.environ.items() if name.upper() in allowed}


@contextmanager
def _isolated_workdir(prefix):
    directory = tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)
    try:
        yield directory.name
    finally:
        # A Windows ACL can prevent cleanup even when the task completed.
        with suppress(OSError):
            directory.cleanup()


def _cli_args(kind, model):
    if kind == "codex":
        args = [
            "exec", "--json", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config",
            "--ignore-rules", "--sandbox", "read-only", "--disable", "shell_tool",
            "--disable", "multi_agent", "--disable", "multi_agent_v2",
            "-c", 'web_search="disabled"', "-c", 'approval_policy="never"',
        ]
    elif kind == "claude":
        args = [
            "-p", "--output-format", "stream-json", "--verbose", "--safe-mode",
            "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--disable-slash-commands", "--no-session-persistence", "--no-chrome",
            "--system-prompt", SYSTEM_PROMPT,
        ]
    else:
        args = [
            "--input-format", "stream-json", "--output-format", "stream-json", "--sandbox", "--mode=plan",
            "--disable-slash-commands",
        ]
    if model:
        args.append(f"--model={model}")
    if kind == "codex":
        args.append("-")
    return args


def _run_cli(agent, task):
    kind = agent["kind"]
    executable = _cli_executable(kind)
    if kind != "claude":
        task = f"{SYSTEM_PROMPT}\n\n{task}"
    if kind == "agy":
        task = json.dumps({"event": "user", "message": {"content": task}}, ensure_ascii=False) + "\n"
    try:
        with _isolated_workdir("agent-task-") as workdir:
            args = _cli_args(kind, agent.get("model"))
            if kind == "codex":
                args[1:1] = ["-c", _sqlite_config(workdir)]
            process = subprocess.run(
                [executable, *args], input=task.encode("utf-8"), capture_output=True,
                cwd=workdir, env=_cli_environment(kind), timeout=EXECUTION_TIMEOUT,
                creationflags=WINDOWS_CREATION_FLAGS, check=False,
            )
    except subprocess.TimeoutExpired:
        raise ConnectorError(f"{CLI_NAMES[kind]} 执行超时", uncertain=True) from None
    except (OSError, ValueError):
        raise ConnectorError(f"无法启动 {CLI_NAMES[kind]}，请检查安装与运行环境") from None
    stdout = process.stdout.decode("utf-8-sig", errors="replace")
    stderr = process.stderr.decode("utf-8", errors="replace")
    events = _json_lines(stdout)
    result = _cli_result(kind, events)
    if process.returncode == 0 and result:
        return _require_text(result)
    _raise_cli_error(kind, events, stderr)


def _json_lines(stdout):
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _cli_result(kind, events):
    if kind == "codex":
        if not any(event.get("type") == "turn.completed" for event in events):
            return None
        for event in reversed(events):
            item = event.get("item")
            if event.get("type") == "item.completed" and isinstance(item, dict):
                if item.get("type") == "agent_message" and item.get("text"):
                    return item["text"]
        return None
    for event in reversed(events):
        if kind == "claude" and event.get("type") == "result" and not event.get("is_error"):
            return event.get("result")
        if kind == "agy" and event.get("event") == "result":
            result = event.get("result")
            if isinstance(result, dict) and result.get("status") == "SUCCESS":
                return result.get("response")
    return None


def _raise_cli_error(kind, events, stderr):
    diagnostics = [stderr]
    for event in events:
        info = event.get("rate_limit_info")
        if event.get("type") == "rate_limit_event" and isinstance(info, dict):
            if info.get("status") == "rejected":
                reset = info.get("resetsAt")
                retry_after = max(0, math.ceil(reset - time.time())) if _number(reset) else None
                raise RateLimited(f"{CLI_NAMES[kind]} 的额度暂不可用", retry_after=retry_after)
        if event.get("type") == "error":
            diagnostics.append(str(event.get("message", "")))
        elif event.get("type") == "turn.failed" or event.get("status") == "ERROR":
            diagnostics.append(str(event.get("error", "")))
        elif kind == "agy" and event.get("event") == "result" and isinstance(event.get("result"), dict):
            diagnostics.append(str(event["result"].get("error", "")))
        elif event.get("is_error"):
            diagnostics.append(str(event.get("result") or event.get("errors", "")))

    detail = "\n".join(diagnostics).lower()
    if re.search(r"(?:hit|reached|exceeded).{0,36}(?:usage|rate|quota) limit|"
                 r"\brate[_ -]?limit(?:ed|[_ -]?(?:reached|exceeded))\b|"
                 r"\b(?:usage_limit_reached|resource_exhausted|insufficient_quota)\b|"
                 r"\b(?:http|status(?: code)?)\s*[:=]?\s*429\b", detail):
        raise RateLimited(f"{CLI_NAMES[kind]} 的额度暂不可用")
    if re.search(r"not logged in|not authenticated|authentication required|"
                 r"please (?:run /login|log in|sign in)|\bunauthorized\b", detail):
        raise ConnectorError(f"请先在官方 {CLI_NAMES[kind]} CLI 中登录")
    if re.search(r"unknown option|unexpected argument|unrecognized (?:option|argument)", detail):
        raise ConnectorError(f"{CLI_NAMES[kind]} 的 CLI 版本不支持当前接入参数")
    raise ConnectorError(f"{CLI_NAMES[kind]} 执行未返回可用结果，请检查本地 CLI 状态", uncertain=True)


def fetch_quota(agent: dict) -> list[dict]:
    validate_connector(agent)
    if agent.get("quota_url"):
        response = _request_json(agent, agent["quota_url"])
        return _quota_windows(response.get("windows"))
    if agent["kind"] == "codex":
        return _codex_windows(_read_codex_rate_limits())
    return []


def _number(value):
    return type(value) in (int, float) and abs(value) <= 2**53 - 1


def _quota_windows(windows):
    if not isinstance(windows, list):
        raise ConnectorError("额度接口需要返回包含 windows 数组的 JSON 对象")
    normalized = []
    ids = set()
    for window in windows:
        if not isinstance(window, dict):
            raise ConnectorError("额度接口返回了无效的窗口")
        window_id = window.get("id")
        label = window.get("label", window_id)
        capacity = window.get("capacity")
        remaining = window.get("remaining")
        unit = window.get("unit", "jobs")
        reset_at = window.get("reset_at")
        period = window.get("period_seconds")
        if (
            not isinstance(window_id, str) or not window_id.strip() or len(window_id) > 160
            or window_id in ids or not isinstance(label, str) or not label.strip()
            or unit not in ("jobs", "percent") or not _number(capacity) or capacity <= 0
            or not _number(remaining) or not 0 <= remaining <= capacity
            or (unit == "percent" and capacity != 100)
            or (unit == "jobs" and (int(capacity) != capacity or int(remaining) != remaining))
            or (reset_at is not None and (not _number(reset_at) or reset_at < 0))
            or (period is not None and (not _number(period) or period <= 0))
        ):
            raise ConnectorError("额度接口返回的窗口字段无效或标识重复")
        ids.add(window_id)
        normalized.append({
            "id": window_id, "label": label, "capacity": capacity, "remaining": remaining,
            "unit": unit, "reset_at": reset_at, "period_seconds": period,
        })
    return normalized


def _read_codex_rate_limits():
    executable = _cli_executable("codex")
    try:
        with _isolated_workdir("agent-quota-") as workdir:
            with subprocess.Popen(
                [executable, "app-server", "--listen", "stdio://", "-c", _sqlite_config(workdir)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", cwd=workdir,
                env=_cli_environment("codex"), creationflags=WINDOWS_CREATION_FLAGS,
            ) as process:
                return _codex_quota_rpc(process)
    except (OSError, ValueError):
        raise ConnectorError("无法读取 Codex 额度，请检查官方 CLI 登录和网络") from None


def _sqlite_config(workdir):
    return f"sqlite_home={json.dumps(workdir, ensure_ascii=False)}"


def _codex_quota_rpc(process):
    responses = queue.Queue()

    def receive():
        try:
            for line in process.stdout:
                responses.put(line)
        finally:
            responses.put(None)

    def send(message):
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    def wait_for(response_id):
        while True:
            try:
                line = responses.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                raise ConnectorError("读取 Codex 额度超时，请检查官方 CLI 登录和网络") from None
            if line is None:
                raise ConnectorError("Codex app-server 提前退出，请检查本机 CLI 运行环境")
            if time.monotonic() > deadline:
                raise ConnectorError("读取 Codex 额度超时，请检查官方 CLI 登录和网络")
            try:
                response = json.loads(line)
            except ValueError:
                continue
            if isinstance(response, dict) and response.get("id") == response_id:
                if not isinstance(response.get("result"), dict):
                    raise ConnectorError("Codex 未返回账户额度，请检查官方 CLI 登录和网络")
                return response["result"]

    deadline = time.monotonic() + QUOTA_TIMEOUT
    reader = threading.Thread(target=receive, daemon=True)
    reader.start()
    try:
        send({
            "id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "agent_scheduler", "title": "Agent Scheduler", "version": "0.1.0"},
            },
        })
        wait_for(1)
        send({"method": "initialized"})
        send({"id": 2, "method": "account/rateLimits/read"})
        return wait_for(2)
    finally:
        with suppress(OSError):
            process.stdin.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
        reader.join(timeout=1)


def _codex_windows(result):
    buckets = result.get("rateLimitsByLimitId")
    account_bucket = buckets.get("codex") if isinstance(buckets, dict) else None
    legacy_bucket = result.get("rateLimits")
    if not isinstance(legacy_bucket, dict) or legacy_bucket.get("limitId") not in ("codex", "", None):
        legacy_bucket = None
    windows = _codex_bucket_windows(account_bucket) or _codex_bucket_windows(legacy_bucket)
    if not windows:
        raise ConnectorError("Codex 未返回可用的账户额度窗口")
    return _quota_windows(windows)


def _codex_bucket_windows(bucket):
    if not isinstance(bucket, dict):
        return []
    windows = []
    name = bucket.get("limitName") or "Codex"
    for key, fallback_label in (("primary", "主窗口"), ("secondary", "次窗口")):
        window = bucket.get(key)
        if not isinstance(window, dict) or not _number(window.get("usedPercent")):
            continue
        minutes = window.get("windowDurationMins")
        period = minutes * 60 if _number(minutes) and minutes > 0 else None
        reset_at = window.get("resetsAt")
        windows.append({
            "id": f"codex:{key}",
            "label": f"{name} · {_period_label(minutes, fallback_label)}",
            "capacity": 100, "remaining": round(max(0, 100 - min(100, window["usedPercent"])), 2),
            "unit": "percent", "period_seconds": period,
            "reset_at": reset_at if _number(reset_at) and reset_at > 0 else None,
        })
    return windows


def _period_label(minutes, fallback):
    if not _number(minutes) or minutes <= 0:
        return fallback
    if minutes % 1440 == 0:
        return f"{minutes / 1440:g} 天"
    if minutes % 60 == 0:
        return f"{minutes / 60:g} 小时"
    return f"{minutes:g} 分钟"
