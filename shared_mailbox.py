"""Local JSON task and result exchange between the scheduler and a worker."""

import json
import os
from pathlib import Path
import time
from uuid import uuid4


DEFAULT_MAILBOX = Path(__file__).resolve().parent / '.agent-hub' / 'kimi-mailbox'
HEARTBEAT_MAX_AGE = 12


class MailboxError(Exception):
    def __init__(self, message, *, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


def mailbox_path(value):
    path = Path(value) if value else DEFAULT_MAILBOX
    if not path.is_absolute():
        raise ValueError('共享文件夹须使用绝对路径')
    return path


def write_json(path, data):
    temp = path.with_name(f'.{path.name}.{uuid4().hex}.tmp')
    try:
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def read_json(path):
    with path.open(encoding='utf-8') as stream:
        return json.load(stream)


def worker_online(folder):
    try:
        return time.time() - (folder / 'heartbeat.json').stat().st_mtime < HEARTBEAT_MAX_AGE
    except OSError:
        return False


def dispatch(folder, job, timeout=280):
    if not worker_online(folder):
        raise MailboxError('共享文件夹执行端离线')
    # A new delivery ID isolates a manual retry from a late previous result.
    delivery = uuid4().hex
    pending = folder / 'inbox' / f'{delivery}.json'
    result_file = folder / 'results' / pending.name
    write_json(pending, {key: job[key] for key in ('id', 'title', 'prompt', 'type')} | {'delivery_id': delivery})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result_file.is_file():
            response = read_json(result_file)
            if response.get('job_id') != job['id'] or response.get('delivery_id') != delivery:
                raise MailboxError('共享文件夹返回了不匹配的任务 ID', uncertain=True)
            if response.get('status') != 'succeeded':
                raise MailboxError(response.get('error') or '共享任务执行失败',
                                   uncertain=response.get('status') == 'uncertain')
            return response
        time.sleep(0.5)
    try:
        pending.unlink()
    except FileNotFoundError:
        raise MailboxError('执行端已领取任务，结果尚未返回', uncertain=True) from None
    raise MailboxError('任务等待领取超时')


def watch(folder, run, *, stop, ready=lambda: True, poll=0.5):
    for name in ('inbox', 'running', 'results'):
        (folder / name).mkdir(parents=True, exist_ok=True)
    heartbeat = folder / 'heartbeat.json'
    check_at = 0
    online = False
    while not stop():
        if time.monotonic() >= check_at:
            online = ready()
            check_at = time.monotonic() + 3
        if not online:
            heartbeat.unlink(missing_ok=True)
            time.sleep(poll)
            continue
        write_json(heartbeat, {'updated_at': time.time()})
        for pending in sorted((folder / 'inbox').glob('*.json')):
            active = folder / 'running' / pending.name
            try:
                pending.rename(active)
            except FileNotFoundError:
                continue
            result_file = folder / 'results' / active.name
            task = read_json(active)
            result = {'job_id': task['id'], 'delivery_id': task['delivery_id']}
            try:
                result.update(run(task) | {'status': 'succeeded'})
            except MailboxError as error:
                result.update(status='uncertain' if error.uncertain else 'failed', error=str(error))
            except Exception:
                result.update(status='uncertain', error='共享文件夹执行端异常，请核对原会话')
            if not result_file.exists():
                write_json(result_file, result)
            active.unlink()
        time.sleep(poll)
    heartbeat.unlink(missing_ok=True)
