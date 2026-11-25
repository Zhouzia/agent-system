"""Kimi Work execution for jobs received through the local shared folder."""

import json
from pathlib import Path
import time

from kimi_daimon import ProbeError
from kimi_native import request_client
from kimi_work_usage import discover_session_paths, read_session_usage
from shared_mailbox import MailboxError, watch


def desktop_request():
    return request_client()


def final_text(messages):
    replies = []
    for message in messages:
        if message.get('role') != 'assistant':
            continue
        parts = message.get('parts', message.get('content', []))
        if isinstance(parts, str):
            if parts.strip():
                replies.append(parts.strip())
            continue
        text = '\n'.join(part['text'] for part in parts if isinstance(part, dict) and
                         part.get('type', part.get('kind')) == 'text' and isinstance(part.get('text'), str))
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


def run_task(folder, task, *, network_results=False):
    request = desktop_request()
    session = f"agent-hub-{task['delivery_id']}"
    work = folder / 'workspace'
    work.mkdir(exist_ok=True)
    try:
        before = set(discover_session_paths())
    except ValueError:
        before = set()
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
            reply = ''
            if network_results:
                busy = request('conversations.getBusy', params)['busy']
                if not busy:
                    messages = request('conversations.getMessages', params | {'limit': 100})['messages']
                    assistant = [message for message in messages if message.get('role') == 'assistant']
                    if any(message.get('status') in {'errored', 'cancelled'} for message in assistant):
                        raise MailboxError('Kimi 本轮执行失败，请查看对应会话', uncertain=True)
                    if assistant and all(message.get('status') == 'complete' for message in assistant):
                        reply = final_text(assistant)
            if wire is None and (reply or not network_results):
                try:
                    candidates = set(discover_session_paths()) - before
                except ValueError:
                    candidates = set()
                for candidate in candidates:
                    try:
                        with candidate.open(encoding='utf-8') as stream:
                            if any('"turn.prompt"' in line and session in line for line in stream):
                                wire = candidate
                                break
                    except OSError:
                        continue
            if not network_results and wire is not None:
                ended, logged_reply = completed_wire(wire)
                if ended and ended.get('reason') in {'failed', 'interrupted', 'cancelled'}:
                    raise MailboxError('Kimi Work 本轮执行失败，请核对桌面会话', uncertain=True)
                if ended:
                    reply = logged_reply or final_text(request('conversations.getMessages', params | {'limit': 30})['messages'])
            if reply:
                usage = {
                    'files': 0, 'usage_records': 0, 'skipped_records': 0, 'tokens': None, 'total_tokens': None,
                }
                if wire:
                    try:
                        usage = read_session_usage(wire)
                    except (OSError, ValueError):
                        usage['error'] = '本轮 token 日志暂不可读'
                source = 'Kimi Work 本地 usage.record' if usage['usage_records'] else '本轮 token 用量暂不可用'
                usage.update(source=source, conversation_key=key,
                             turn_id=accepted.get('turnId'),
                             result_transport='WebSocket JSON-RPC' if network_results else 'local_log')
                return {'result': reply, 'usage': usage, 'turn_id': accepted.get('turnId')}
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
