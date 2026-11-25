"""Discover local AI applications and collect read-only status reports."""

from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import re
import shutil
import time
from uuid import uuid4

from shared_mailbox import write_json


PROTOCOL = 'local-ai-status/1'
WAIT_SECONDS = 2
MAX_RESPONSE = 16 * 1024
APP_ID = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}')
# Process names, command names and installed product names use exact matches.
PRODUCTS = {
    'codex': ('Codex', ('codex',), ('codex',), ('codex', 'openai codex')),
    'kimi': ('Kimi Work', ('kimi',), ('kimi',), ('kimi', 'kimi work')),
    'claude-code': ('Claude Code', ('claude-code',), ('claude',), ('claude code',)),
    'claude': ('Claude Desktop', ('claude',), (), ('claude', 'claude desktop')),
    'chatgpt': ('ChatGPT', ('chatgpt',), (), ('chatgpt',)),
    'opencode': ('OpenCode', ('opencode',), ('opencode',), ('opencode',)),
    'agy': ('Antigravity', ('antigravity', 'agy'), ('agy',), ('antigravity', 'google antigravity')),
    'ollama': ('Ollama', ('ollama', 'ollama app'), ('ollama',), ('ollama',)),
    'lm-studio': ('LM Studio', ('lm studio', 'lm-studio'), ('lms',), ('lm studio',)),
    'cursor': ('Cursor', ('cursor',), ('cursor',), ('cursor', 'cursor (user)', 'cursor (system)')),
    'windsurf': ('Windsurf', ('windsurf',), ('windsurf',), ('windsurf', 'windsurf (user)')),
    'cherry-studio': ('Cherry Studio', ('cherry studio',), (), ('cherry studio',)),
    'jan': ('Jan', ('jan',), ('jan',), ('jan',)),
    'gpt4all': ('GPT4All', ('gpt4all',), ('gpt4all',), ('gpt4all',)),
}
ACCOUNT_PRODUCTS = {'codex': 'codex', 'kimi_mailbox': 'kimi', 'kimi_local': 'kimi', 'claude': 'claude-code', 'agy': 'agy'}


def installed_names():
    if os.name != 'nt':
        return set()
    import winreg

    names = set()
    key = r'Software\Microsoft\Windows\CurrentVersion\Uninstall'
    for hive, view in ((winreg.HKEY_CURRENT_USER, 0), (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
                       (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY)):
        try:
            with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as root:
                for index in range(winreg.QueryInfoKey(root)[0]):
                    try:
                        with winreg.OpenKey(root, winreg.EnumKey(root, index)) as entry:
                            name, _ = winreg.QueryValueEx(entry, 'DisplayName')
                        if isinstance(name, str):
                            names.add(name.casefold().strip())
                    except OSError:
                        continue
        except OSError:
            continue
    return names


def process_names():
    try:
        import psutil
    except ImportError:
        return None
    names = set()
    for process in psutil.process_iter(['name', 'exe'], ad_value=None):
        name = Path(process.info['name'] or '').stem.casefold()
        if name == 'claude':
            executable = process.info['exe']
            if executable and Path(executable).parent == Path.home() / '.local' / 'bin':
                name = 'claude-code'
            elif not executable or not any(part.casefold() in ('claude', 'anthropic') for part in Path(executable).parts[:-1]):
                continue
        if name:
            names.add(name)
    return names


def local_inventory():
    processes = process_names()
    installed = installed_names()
    apps = {}
    for app_id, (name, executables, commands, product_names) in PRODUCTS.items():
        evidence = []
        if set(executables) & (processes or set()):
            evidence.append('运行进程')
        if set(product_names) & installed:
            evidence.append('安装记录')
        if any(shutil.which(command) or shutil.which(f'{command}.ps1') for command in commands):
            evidence.append('命令行工具')
        if app_id == 'claude-code' and (Path.home() / '.local' / 'bin' / 'claude.exe').is_file():
            evidence.append('用户目录程序')
        if evidence:
            apps[app_id] = {'id': app_id, 'name': name, 'evidence': evidence}
    return apps, processes is not None


def short_text(value):
    if isinstance(value, str):
        return ''.join(char for char in value[:120] if char.isprintable()).strip()
    return ''


def quantity(value):
    if type(value) in (int, float) and 0 <= value <= 1e18 and math.isfinite(value):
        return value
    return None


def parse_report(raw, scan_id, app_id):
    if not isinstance(raw, dict) or raw.get('protocol') != PROTOCOL or raw.get('scan_id') != scan_id:
        return None
    if raw.get('app_id') != app_id or not short_text(raw.get('name')):
        return None
    report = {'id': app_id, 'name': short_text(raw['name']), 'evidence': ['共享目录应答']}
    for field in ('version', 'model'):
        if value := short_text(raw.get(field)):
            report[field] = {'value': value, 'source': '本机应用自报'}
    usage = raw.get('usage')
    if isinstance(usage, dict):
        value = quantity(usage.get('value'))
        unit = short_text(usage.get('unit'))
        scope = short_text(usage.get('scope'))
        if value is not None and unit and scope:
            report['usage'] = {'value': value, 'unit': unit, 'scope': scope, 'source': '本机应用自报'}
    windows = raw.get('quota')
    if isinstance(windows, list):
        for window in windows[:12]:
            if not isinstance(window, dict):
                continue
            remaining = quantity(window.get('remaining'))
            capacity = quantity(window.get('capacity'))
            unit = short_text(window.get('unit'))
            label = short_text(window.get('label'))
            reset_at = quantity(window.get('reset_at'))
            if reset_at is not None and reset_at > 253402300799:
                reset_at = None
            if remaining is not None and capacity is not None and 0 <= remaining <= capacity and capacity > 0 and unit and label:
                report.setdefault('quota', []).append({
                    'remaining': remaining, 'capacity': capacity, 'unit': unit, 'label': label,
                    'source': '本机应用自报', 'reset_at': reset_at,
                    'stale': reset_at is not None and reset_at <= time.time(),
                })
    return report


def broadcast(root, scan_id):
    requests = root / 'requests'
    responses = root / 'responses' / scan_id
    requests.mkdir(parents=True, exist_ok=True)
    responses.mkdir(parents=True, exist_ok=False)
    request = requests / f'{scan_id}.json'
    deadline = time.time() + WAIT_SECONDS
    try:
        write_json(request, {
            'protocol': PROTOCOL, 'scan_id': scan_id, 'expires_at': deadline,
            'fields': ['name', 'version', 'model', 'usage', 'quota'],
        })
        time.sleep(max(0, deadline - time.time()))
        reports = []
        for path in sorted(responses.glob('*.json'))[:100]:
            if not APP_ID.fullmatch(path.stem) or path.is_symlink() or not path.is_file():
                continue
            try:
                with path.open('rb') as stream:
                    payload = stream.read(MAX_RESPONSE + 1)
                if len(payload) <= MAX_RESPONSE:
                    report = parse_report(json.loads(payload), scan_id, path.stem)
                    if report:
                        reports.append(report)
            except (OSError, ValueError, RecursionError):
                continue
        return reports
    finally:
        request.unlink(missing_ok=True)
        # Remove only files with the response naming convention in this scan's inbox.
        for path in responses.glob('*.json'):
            if APP_ID.fullmatch(path.stem) and (path.is_symlink() or path.is_file()):
                path.unlink(missing_ok=True)
        try:
            responses.rmdir()
        except OSError:
            pass


def kimi_status(running):
    from kimi_daimon import ProbeError
    from kimi_mailbox_worker import desktop_request
    from kimi_work_usage import read_session_usage

    info = {}
    try:
        usage = read_session_usage()
        if usage['total_tokens'] is not None:
            info['evidence'] = ['本地会话记录']
            info['usage'] = {'value': usage['total_tokens'], 'unit': 'tokens',
                             'scope': '本机已记录会话累计', 'source': 'Kimi Work 本地日志'}
    except (OSError, ValueError):
        pass
    if running:
        import psutil

        try:
            result = desktop_request()('models.current')
            model = result.get('model') or result.get('modelId') or result.get('model_id') or result.get('id')
            if isinstance(model, dict):
                model = model.get('id') or model.get('name')
            if value := short_text(model):
                info['model'] = {'value': value, 'source': 'Kimi Work 本地接口'}
        except (OSError, KeyError, TypeError, ValueError, ProbeError, psutil.Error):
            pass
    return info


def account_data(agents):
    accounts = {}
    for agent in agents:
        product = ACCOUNT_PRODUCTS.get(agent['kind'])
        if product is None and agent['kind'] != 'deepseek':
            continue
        entry = {'name': agent['name'], 'quota': [
            {key: window[key] for key in ('label', 'remaining', 'capacity', 'unit', 'reset_at', 'stale')}
            | {'source': '调度台同步 · 厂商接口' if window['source'] == 'provider' else '调度台手动额度'}
            for window in agent['windows']
        ]}
        if agent['model']:
            entry['model'] = agent['model']
        if balance := agent.get('balance'):
            entry['balance'] = {key: balance[key] for key in ('balances', 'stale', 'observed_at', 'is_available')}
        if product is None:
            entry |= {'id': f"account-{agent['id']}", 'kind': 'deepseek'}
        accounts.setdefault(product, []).append(entry)
    return accounts


def scan(store):
    scan_id = uuid4().hex
    root = Path(store.path).resolve().parent / 'ai-discovery'
    accounts = account_data(store.state()['agents'])
    with ThreadPoolExecutor(max_workers=1) as executor:
        replies = executor.submit(broadcast, root, scan_id)
        apps, processes_available = local_inventory()
        if 'kimi' in apps or 'kimi' in accounts:
            kimi = apps.setdefault('kimi', {'id': 'kimi', 'name': 'Kimi Work', 'evidence': []})
            status = kimi_status('运行进程' in kimi['evidence'])
            kimi['evidence'].extend(status.pop('evidence', []))
            kimi.update(status)
        reports = replies.result()
    for report in reports:
        app = apps.setdefault(report['id'], {'id': report['id'], 'name': report['name'], 'evidence': []})
        app['evidence'].extend(report['evidence'])
        for key in ('version', 'model', 'usage', 'quota'):
            if key in report:
                app.setdefault(key, report[key])
    for product, entries in accounts.items():
        if product is not None:
            app = apps.setdefault(product, {'id': product, 'name': PRODUCTS[product][0], 'evidence': []})
            app['accounts'] = entries
    return {
        'scan_id': scan_id, 'scanned_at': time.time(), 'broadcast_folder': str(root),
        'reply_count': len(reports), 'processes_available': processes_available,
        'apps': sorted(apps.values(), key=lambda item: item['name'].casefold()),
        'remote_accounts': accounts.get(None, []),
    }
