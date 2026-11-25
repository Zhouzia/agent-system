"""Connect to the installed Kimi runtime over authenticated loopback JSON-RPC."""

import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from uuid import uuid4

from kimi_daimon import ProbeError, _address, _request
from kimi_work_usage import daimon_share
from shared_mailbox import read_json


def bundle_root():
    root = Path(os.environ.get('KIMI_DAIMON_BUNDLE') or daimon_share().parent / 'daimon-bundle')
    if not (root / 'app' / 'daimon' / 'dist' / 'src' / 'runner' / 'cli.js').is_file():
        raise ProbeError('未找到 Kimi 自带运行时，请先完成 Kimi Work 安装或设置 KIMI_DAIMON_BUNDLE')
    return root.resolve()


def runtime_executable():
    try:
        import psutil
    except ImportError:
        raise ProbeError('Kimi 本机连接需要 psutil 和 websocket-client，请安装后重启调度服务') from None
    configured = os.environ.get('KIMI_DESKTOP_EXECUTABLE')
    if configured:
        path = Path(configured)
        if not path.is_file() or path.name.lower() != 'kimi.exe':
            raise ProbeError('KIMI_DESKTOP_EXECUTABLE 须指向已安装的 Kimi.exe')
        return path.resolve()
    for process in psutil.process_iter(['name', 'exe'], ad_value=None):
        if (process.info['name'] or '').lower() == 'kimi.exe' and process.info['exe']:
            return Path(process.info['exe']).resolve()
    found = shutil.which('Kimi.exe')
    if found:
        return Path(found).resolve()
    if os.name == 'nt':
        import winreg

        key = r'Software\Microsoft\Windows\CurrentVersion\Uninstall'
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, key) as root:
                    for index in range(winreg.QueryInfoKey(root)[0]):
                        try:
                            with winreg.OpenKey(root, winreg.EnumKey(root, index)) as entry:
                                if winreg.QueryValueEx(entry, 'DisplayName')[0].casefold().strip() != 'kimi':
                                    continue
                                icon = winreg.QueryValueEx(entry, 'DisplayIcon')[0]
                                path = Path(icon.rsplit(',', 1)[0].strip(' "'))
                                if path.is_file() and path.name.lower() == 'kimi.exe':
                                    return path.resolve()
                        except OSError:
                            continue
            except OSError:
                continue
    raise ProbeError('未找到 Kimi.exe，请设置 KIMI_DESKTOP_EXECUTABLE 为安装路径')


def request_client():
    try:
        import psutil
        import websocket
    except ImportError:
        raise ProbeError('Kimi 本机连接需要 psutil 和 websocket-client，请安装后重启调度服务') from None
    try:
        state = read_json(daimon_share() / 'daimon' / 'agents' / 'main' / 'runner.state.json')
        control = state.get('control') if isinstance(state, dict) else None
        endpoint = control.get('endpoint') if isinstance(control, dict) else None
        if not isinstance(endpoint, dict):
            raise ProbeError('Kimi 本机 JSON-RPC 服务尚未启动')
        address = _address(endpoint['url'])
        owner = psutil.Process(endpoint['pid'])
        connections = owner.net_connections if hasattr(owner, 'net_connections') else owner.connections
        # The official desktop executable also supplies the headless Node runtime.
        if (endpoint['auth']['mode'] != 'loopback-dev-token' or owner.name().lower() != 'kimi.exe'
                or not any(conn.status == psutil.CONN_LISTEN and conn.laddr.port == address.port
                           and conn.laddr.ip == address.hostname for conn in connections(kind='tcp'))):
            raise ProbeError('Kimi 控制端口与本机运行进程不匹配')
        token = endpoint['auth']['token']
    except (OSError, ValueError, TypeError, KeyError, psutil.Error):
        raise ProbeError('Kimi 本机控制状态不可用，正在等待运行时就绪') from None

    def request(method, params=None):
        return _request(address, token, method, params or {}, 8)
    return request


def connection_state():
    try:
        request_client()
        return {'online': True, 'transport': 'WebSocket JSON-RPC', 'error': None}
    except ProbeError as error:
        return {'online': False, 'transport': 'WebSocket JSON-RPC', 'error': str(error)}


class NativeRuntime:
    def __init__(self):
        self.process = None
        self.next_start = 0
        self.error = None
        self.lock = threading.Lock()

    def ensure_started(self):
        with self.lock:
            return self._ensure_started()

    def _ensure_started(self):
        try:
            import psutil
            import websocket
        except ImportError:
            self.error = 'Kimi 本机连接需要 psutil 和 websocket-client，请安装后重启调度服务'
            return False
        try:
            request_client()('runtime.status')
            self.error = None
            return True
        except ProbeError as error:
            self.error = str(error)
        if self.process is not None and self.process.poll() is None:
            return False
        if time.monotonic() < self.next_start:
            return False
        self.next_start = time.monotonic() + 30
        try:
            root = bundle_root()
            executable = runtime_executable()
            env = os.environ.copy()
            env.update({
                'ELECTRON_RUN_AS_NODE': '1',
                'KIMI_SHARE_DIR': str(daimon_share()),
                'DAIMON_CONFIG_PATH': str(daimon_share() / 'daimon' / 'config.json'),
                'DAIMON_ADAPTER_PACKAGE_ROOT': str(root / 'app' / 'daimon'),
                'DAIMON_RUNTIME_BINARY_PATH': str(root / 'bin' / 'kimi-daimon.cmd'),
                'DAIMON_BUNDLE_NODE_BIN': str(executable),
                'KIMI_DESKTOP_RUNTIME_NODE': str(executable),
                'DAIMON_UV_PATH': str(root / 'runtime' / 'uv' / 'uv.exe'),
                'DAIMON_PYTHON_BASE_PATH': str(root / 'runtime' / 'python' / 'cpython-3.12' / 'python.exe'),
            })
            # Startup output can contain ephemeral control credentials.
            self.process = subprocess.Popen([
                str(executable), str(root / 'app' / 'daimon' / 'dist' / 'src' / 'runner' / 'cli.js'),
                'start', '--control',
            ], env=env, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            self.error = '正在启动 Kimi 本机 JSON-RPC 服务'
        except (OSError, ProbeError) as error:
            self.error = str(error) if isinstance(error, ProbeError) else '无法启动 Kimi 自带运行时'
        return False


def execute_task(job):
    from kimi_mailbox_worker import run_task

    workspace = Path(__file__).resolve().parent / '.agent-hub' / 'kimi-native'
    workspace.mkdir(parents=True, exist_ok=True)
    return run_task(workspace, job | {'delivery_id': uuid4().hex}, network_results=True)
