"""Local JSON-RPC transport and read-only probe for Kimi Work Daimon."""

import json
import os
import re
import socket
import time
from urllib.parse import urlsplit


METHOD = 'runtime.status'
MAX_MESSAGE = 1024 * 1024


class ProbeError(Exception):
    """A diagnostic error suitable for showing without server or credential details."""


def _address(url):
    try:
        address = urlsplit(url)
        if (
            address.scheme == 'ws'
            and address.hostname in ('127.0.0.1', '::1')
            and address.port
            and address.path == '/control'
            and not (address.username or address.password or address.query or address.fragment)
            and address.netloc in (f'127.0.0.1:{address.port}', f'[::1]:{address.port}')
        ):
            return address
    except ValueError:
        pass
    raise ProbeError('请填写 Daimon 本机控制地址，例如 ws://127.0.0.1:端口/control')


def probe(url, *, token_env='KIMI_DAIMON_TOKEN', timeout=5):
    """Send runtime.status once and return a small result without daemon data or credentials."""
    address = _address(url)
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', token_env):
        raise ProbeError('控制令牌环境变量名称无效')
    token = os.environ.get(token_env, '').strip()
    if not token or not re.fullmatch(r'[\x21-\x7e]{1,4096}', token):
        raise ProbeError(f'请在当前进程环境设置 {token_env}')
    _request(address, token, METHOD, {}, timeout)
    return {'ok': True, 'transport': 'websocket', 'method': METHOD}


def _request(address, token, method, params, timeout):
    if not isinstance(token, str) or not re.fullmatch(r'[\x21-\x7e]{1,4096}', token):
        raise ProbeError('Daimon 控制令牌格式无效')
    if not 0 < timeout <= 30:
        raise ProbeError('探测超时须在 0 到 30 秒之间')
    try:
        import websocket
    except ImportError:
        raise ProbeError('Daimon 探测需要可选的 websocket-client Python 包') from None

    deadline = time.monotonic() + timeout
    try:
        # A connected literal-loopback socket keeps the credential off configured proxies.
        with socket.create_connection((address.hostname, address.port), timeout=timeout) as connection:
            control = websocket.create_connection(
                address.geturl(), socket=connection, timeout=timeout, suppress_origin=True,
                header={'Authorization': 'Bearer ' + token}, redirect_limit=0,
            )
            try:
                control.send(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}))
                while (remaining := deadline - time.monotonic()) > 0:
                    control.settimeout(remaining)
                    message = control.recv()
                    if not message:
                        break
                    if len(message) > MAX_MESSAGE:
                        raise ProbeError('Daimon 返回的数据超过探测大小限制')
                    response = json.loads(message)
                    if not isinstance(response, dict) or response.get('id') != 1:
                        continue
                    error = response.get('error')
                    if isinstance(error, dict):
                        code = error.get('code')
                        suffix = f'（{code}）' if type(code) is int else ''
                        reason = error.get('data')
                        reason = reason.get('reasonCode') if isinstance(reason, dict) else None
                        if isinstance(reason, str) and re.fullmatch(r'[A-Z_0-9]{1,80}', reason):
                            suffix += f' {reason}'
                        raise ProbeError(f'Daimon 拒绝了 {method} 请求{suffix}')
                    if response.get('jsonrpc') != '2.0' or not isinstance(response.get('result'), dict):
                        raise ProbeError('Daimon 返回了未知的控制协议格式')
                    return response['result']
            finally:
                control.shutdown()
    except websocket.WebSocketBadStatusException as error:
        if error.status_code in (401, 403):
            raise ProbeError('Daimon 控制端口拒绝了当前令牌') from None
        raise ProbeError('Daimon 控制端口未接受 WebSocket 连接') from None
    except (websocket.WebSocketException, OSError, ValueError):
        raise ProbeError('无法完成 Daimon 控制端口探测，请检查地址和服务状态') from None
    raise ProbeError('Daimon 未在探测期限内返回状态')
