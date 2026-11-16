"""Kimi Work execution for jobs received through the local shared folder."""

import json
from pathlib import Path
import time

from kimi_daimon import ProbeError, _address, _request
from kimi_work_usage import daimon_share, discover_session_paths, read_session_usage
from shared_mailbox import MailboxError, read_json, watch


def desktop_request():
    import psutil

    endpoint = read_json(daimon_share() / 'daimon' / 'agents' / 'main' / 'runner.state.json')['control']['endpoint']
    address = _address(endpoint['url'])
    owner = psutil.Process(endpoint['pid'])
    if (endpoint['auth']['mode'] != 'loopback-dev-token' or owner.name().lower() != 'kimi.exe' or
            not any(conn.status == psutil.CONN_LISTEN and conn.laddr.port == address.port and
                    conn.laddr.ip == address.hostname for conn in owner.connections(kind='tcp'))):
        raise ProbeError('未找到 Kimi Work 的回环控制端口')

    def request(method, params=None):
        return _request(address, endpoint['auth']['token'], method, params or {}, 8)
    return request


def final_text(messages):
    replies = []
    for message in messages:
        if message.get('role') != 'assistant':
            continue
        parts = message.get('parts', message.get('content', []))
        text = '\n'.join(part['text'] for part in parts if isinstance(part, dict) and
                         part.get('type') == 'text' and isinstance(part.get('text'), str))
        if text.strip():
            replies.append(text.strip())
    return '\n\n'.join(replies)


def completed_wire(wire):
    ended = None
    messages = []
    with wire.open(encoding='utf-8') as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get('type') == 'turn.ended':
                ended = event
            elif event.get('type') == 'agent.message.appended':
                messages.append(event.get('message', {}).get('message', {}))
    return ended, final_text(messages)


def run_task(folder, task):
    request = desktop_request()
    session = f"agent-hub-{task['delivery_id']}"
    work = folder / 'workspace'
    work.mkdir(exist_ok=True)
    before = set(discover_session_paths())
    created = request('conversations.create', {'sessionKey': session, 'origin': 'client',
                     'activate': False, 'workspacePath': str(work)})
    key = created['conversation']['conversationKey']
    params = {'conversationKey': key}
    try:
        accepted = request('conversations.send', params | {
            'text': f"{task['prompt']}\n\n任务编号 {session}。请直接回答任务，只返回正文，无需工具、文件或联网检索。",
            'permissionMode': 'manual', 'agentSwarm': False,
        })
        if not accepted.get('accepted'):
            raise MailboxError('Kimi Work 未受理任务', uncertain=True)
        deadline = time.monotonic() + 245
        wire = None
        while time.monotonic() < deadline:
            if wire is None:
                for candidate in set(discover_session_paths()) - before:
                    with candidate.open(encoding='utf-8') as stream:
                        if any('"turn.prompt"' in line and session in line for line in stream):
                            wire = candidate
                            break
            if wire is not None:
                ended, logged_reply = completed_wire(wire)
                if ended and ended.get('reason') in {'failed', 'interrupted', 'cancelled'}:
                    raise MailboxError('Kimi Work 本轮执行失败，请核对桌面会话', uncertain=True)
                if ended:
                    reply = logged_reply or final_text(request('conversations.getMessages', params | {'limit': 30})['messages'])
                    if reply:
                        return {'result': reply, 'usage': read_session_usage(wire), 'turn_id': accepted.get('turnId')}
            time.sleep(2)
    except ProbeError as error:
        raise MailboxError(str(error), uncertain=True) from None
    raise MailboxError('Kimi Work 已接收，回复尚未回收', uncertain=True)


def serve_worker(folder):
    import psutil

    def ready():
        try:
            desktop_request()('runtime.status')
            return True
        except (OSError, ValueError, KeyError, TypeError, ProbeError, psutil.Error):
            return False

    watch(folder, lambda task: run_task(folder, task), stop=lambda: False, ready=ready)
