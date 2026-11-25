from contextlib import closing, contextmanager
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
import uuid

import orchestration
from connectors import (
    DEEPSEEK_DEFAULT_MODEL, DEEPSEEK_ENDPOINT, ConnectorError, RateLimited,
    execute, fetch_deepseek_balance, fetch_quota, test_deepseek, validate_connector,
)
from credentials import CredentialError, normalize_api_key, protect_api_key, read_api_key
from shared_mailbox import mailbox_path, worker_online
from kimi_native import NativeRuntime, connection_state


TASK_TYPES = ('code', 'review', 'research', 'writing', 'data', 'design', 'general')
KINDS = ('mock', 'codex', 'claude', 'agy', 'deepseek', 'chat', 'webhook', 'manual', 'kimi_mailbox', 'kimi_local')
TYPE_HINTS = {
    'review': ('review', 'audit', '审查', '审计', '代码评审'),
    'code': ('code', 'implement', 'bug', '代码', '编程', '实现', '修复'),
    'research': ('research', 'source', '调研', '检索', '资料', '文献'),
    'writing': ('write', 'copy', 'draft', '文案', '写作', '润色', '撰写'),
    'data': ('data', 'sql', 'csv', '统计', '数据', '表格'),
    'design': ('design', 'ui ', '视觉', '设计', '界面'),
}
SUGGESTED_TYPES = {
    'codex': ['code', 'review', 'data'],
    'claude': ['writing', 'review', 'code', 'research'],
    'agy': ['code', 'review', 'research'],
    'deepseek': ['code', 'review', 'writing', 'data', 'general'],
    'kimi_mailbox': ['research', 'writing', 'data', 'design', 'general'],
    'kimi_local': ['research', 'writing', 'data', 'design', 'general'],
}
LOCAL_ACCOUNTS = {'codex', 'claude', 'agy'}
QUOTA_REFRESH = 300
QUOTA_MAX_AGE = 900
RESERVATIONS = ('running', 'manual')


SCHEMA = '''
CREATE TABLE IF NOT EXISTS agents (
  id TEXT PRIMARY KEY,
  config TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  cooldown REAL NOT NULL DEFAULT 0,
  quota_checked_at REAL,
  quota_updated_at REAL,
  quota_error TEXT
);
CREATE TABLE IF NOT EXISTS api_credentials (
  agent_id TEXT PRIMARY KEY REFERENCES agents(id),
  encrypted BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS deepseek_balances (
  agent_id TEXT PRIMARY KEY REFERENCES agents(id),
  balance TEXT NOT NULL,
  observed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS windows (
  agent_id TEXT NOT NULL REFERENCES agents(id),
  id TEXT NOT NULL,
  source TEXT NOT NULL,
  label TEXT NOT NULL,
  capacity REAL NOT NULL,
  remaining REAL NOT NULL,
  unit TEXT NOT NULL,
  reset_at REAL,
  period_seconds INTEGER,
  observed_at REAL NOT NULL,
  PRIMARY KEY (agent_id, source, id)
);
CREATE TABLE IF NOT EXISTS groups (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  parent_group_id TEXT REFERENCES groups(id),
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(id),
  title TEXT NOT NULL,
  prompt TEXT NOT NULL,
  type TEXT NOT NULL,
  requested_agent_id TEXT REFERENCES agents(id),
  agent_id TEXT REFERENCES agents(id),
  status TEXT NOT NULL,
  result TEXT,
  error TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(status, created_at);
CREATE INDEX IF NOT EXISTS jobs_group ON jobs(group_id);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_active_agent ON jobs(agent_id)
  WHERE status IN ('running', 'manual');
CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES jobs(id),
  agent_id TEXT NOT NULL REFERENCES agents(id),
  status TEXT NOT NULL,
  charge TEXT NOT NULL,
  error TEXT,
  started_at REAL NOT NULL,
  finished_at REAL
);
CREATE INDEX IF NOT EXISTS attempts_job ON attempts(job_id);
'''

USAGE_SCHEMA = '''CREATE TABLE IF NOT EXISTS job_usage (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id),
    payload TEXT NOT NULL
)'''


def auto_type(title, prompt):
    content = (title + ' ' + prompt[:3000]).lower()
    return next((kind for kind, hints in TYPE_HINTS.items() if any(hint in content for hint in hints)), 'general')


def suggested_types(kind, model):
    if kind in SUGGESTED_TYPES:
        return SUGGESTED_TYPES[kind]
    model = model.lower()
    if 'coder' in model or 'codex' in model or 'codestral' in model:
        return ['code', 'review']
    if 'vision' in model or 'design' in model:
        return ['design', 'general']
    return ['general']


def new_id():
    return uuid.uuid4().hex


def field(data, name, limit, default='', required=False):
    value = data.get(name, default)
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f'{name} 必须是长度不超过 {limit} 的文本' + ('，且不能为空' if required else ''))
    return value.strip()


def number(value, label, minimum, maximum):
    if type(value) not in (int, float) or not minimum <= value <= maximum or not math.isfinite(value):
        raise ValueError(f'{label} 必须在 {minimum} 到 {maximum} 之间')
    return value


def clean_window(item, now, source):
    if not isinstance(item, dict):
        raise ValueError('额度窗口必须为对象')
    unit = field(item, 'unit', 16, 'jobs')
    if unit not in ('jobs', 'percent'):
        raise ValueError('额度单位必须为 jobs 或 percent')
    capacity = number(item.get('capacity'), '总额度', 0.001, 100 if unit == 'percent' else 1e9)
    remaining = number(item.get('remaining'), '剩余额度', 0, capacity)
    if unit == 'percent' and capacity != 100:
        raise ValueError('百分比窗口的总额度应为 100')
    if unit == 'jobs' and (int(capacity) != capacity or int(remaining) != remaining):
        raise ValueError('任务次数窗口的总额度和剩余额度必须是整数')
    reset_at = item.get('reset_at')
    if reset_at is not None:
        reset_at = number(reset_at, '重置时间', 1, 253402300799)
    period = item.get('period_seconds')
    if period is not None:
        period = int(number(period, '周期秒数', 60, 316224000))
        if reset_at is None and source == 'manual':
            reset_at = now + period
    return {
        'id': field(item, 'id', 180, new_id(), required=True),
        'source': source,
        'label': field(item, 'label', 100, required=True),
        'capacity': capacity,
        'remaining': remaining,
        'unit': unit,
        'reset_at': reset_at,
        'period_seconds': period,
        'observed_at': now,
    }


def needs_refresh(agent):
    return agent['kind'] in ('codex', 'deepseek') or bool(agent['quota_url'])


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)
            db.execute(USAGE_SCHEMA)
            db.executescript(orchestration.SCHEMA)

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def agent(row):
        if row is None:
            raise KeyError('找不到该 Agent')
        return dict(row) | json.loads(row['config'])

    @staticmethod
    def reset_manual_windows(db, now):
        db.execute('''UPDATE windows
            SET remaining = capacity, reset_at = reset_at +
                (CAST((? - reset_at) / period_seconds AS INTEGER) + 1) * period_seconds,
                observed_at = ?
            WHERE source='manual' AND period_seconds IS NOT NULL AND reset_at <= ?''', (now, now, now))

    @staticmethod
    def window_state(row, now, quota_updated_at):
        window = dict(row)
        expired = window['reset_at'] is not None and window['reset_at'] <= now
        stale = expired or (window['source'] == 'provider' and (
            quota_updated_at is None or now - window['observed_at'] > QUOTA_MAX_AGE))
        return window | {'stale': stale, 'available': 0 if stale else window['remaining']}

    @staticmethod
    def deepseek_state(db, agent, now):
        if agent['kind'] != 'deepseek':
            return {}
        key = db.execute('SELECT 1 FROM api_credentials WHERE agent_id=?', (agent['id'],)).fetchone()
        row = db.execute('SELECT balance,observed_at FROM deepseek_balances WHERE agent_id=?', (agent['id'],)).fetchone()
        balance = None
        if row:
            stale = agent['quota_updated_at'] is None or now - row['observed_at'] > QUOTA_MAX_AGE
            balance = json.loads(row['balance']) | {'observed_at': row['observed_at'], 'stale': stale}
        return {'has_api_key': bool(key or agent['key_env']), 'balance': balance}

    def with_api_token(self, agent):
        if agent['kind'] != 'deepseek':
            return agent
        with self.connect() as db:
            row = db.execute('SELECT encrypted FROM api_credentials WHERE agent_id=?', (agent['id'],)).fetchone()
        return agent | {'api_token': read_api_key(row['encrypted'])} if row else agent

    @staticmethod
    def insert_windows(db, agent_id, windows):
        db.executemany('''INSERT INTO windows
          (agent_id,id,source,label,capacity,remaining,unit,reset_at,period_seconds,observed_at)
          VALUES (:agent_id,:id,:source,:label,:capacity,:remaining,:unit,:reset_at,:period_seconds,:observed_at)''',
                       [window | {'agent_id': agent_id} for window in windows])

    def save_agent(self, data):
        now = time.time()
        agent_id = field(data, 'id', 64)
        kind = field(data, 'kind', 20, required=True)
        if kind not in KINDS:
            raise ValueError('不支持的连接方式')
        mode = field(data, 'capability_mode', 10, 'auto')
        if mode not in ('manual', 'auto'):
            raise ValueError('任务类型设置必须为 manual 或 auto')
        capabilities = data.get('capabilities', [])
        if not isinstance(capabilities, list) or any(item not in TASK_TYPES for item in capabilities):
            raise ValueError('任务类型列表无效')
        enabled = data.get('enabled', True)
        if not isinstance(enabled, bool):
            raise ValueError('enabled 必须为布尔值')
        model = field(data, 'model', 150) or (DEEPSEEK_DEFAULT_MODEL if kind == 'deepseek' else '')
        endpoint = field(data, 'endpoint', 2000) or (DEEPSEEK_ENDPOINT if kind == 'deepseek' else '')
        api_key = data.get('api_key', '')
        clear_key = data.get('clear_api_key', False)
        if not isinstance(clear_key, bool) or not isinstance(api_key, str):
            raise ValueError('API Key 设置无效')
        if api_key and clear_key:
            raise ValueError('请选择保存新密钥或清除旧密钥')
        if kind != 'deepseek' and (api_key or clear_key):
            raise ValueError('请选择 DeepSeek API 接入方式再直接输入密钥')
        agent = {
            'name': field(data, 'name', 100, required=True), 'provider': field(data, 'provider', 100, required=True),
            'kind': kind, 'model': model, 'endpoint': endpoint,
            'key_env': field(data, 'key_env', 120), 'quota_url': field(data, 'quota_url', 2000),
            'enabled': enabled, 'capability_mode': mode,
            'capabilities': list(dict.fromkeys(capabilities)) if mode == 'manual' else suggested_types(kind, model),
        }
        if not agent['capabilities']:
            raise ValueError('请至少选择一种任务类型')
        validate_connector(agent)
        encrypted = protect_api_key(api_key) if api_key else None
        windows = data.get('windows')
        if windows is not None:
            if not isinstance(windows, list) or len(windows) > 20:
                raise ValueError('手动额度窗口最多 20 个')
            windows = [clean_window(item, now, 'manual') for item in windows]
            if len({window['id'] for window in windows}) != len(windows):
                raise ValueError('额度窗口 ID 重复')
        with self.connect(write=True) as db:
            if enabled and kind in LOCAL_ACCOUNTS:
                others = (json.loads(row['config']) for row in db.execute('SELECT config FROM agents WHERE id<>?', (agent_id,)))
                if any(other['enabled'] and other['kind'] == kind for other in others):
                    raise ValueError('每种本机 CLI 只能启用一个 Agent，共用当前登录账户')
            config = json.dumps(agent, ensure_ascii=False)
            if agent_id:
                existing = self.agent(db.execute('SELECT * FROM agents WHERE id=?', (agent_id,)).fetchone())
                connector_fields = ('kind', 'endpoint', 'model', 'key_env', 'quota_url')
                changed = (any(existing[name] != agent[name] for name in connector_fields) or
                           encrypted is not None or clear_key)
                active = db.execute("SELECT 1 FROM jobs WHERE agent_id=? AND status IN ('running','manual')", (agent_id,)).fetchone()
                if active and (changed or windows is not None):
                    current = {row['id']: row for row in db.execute(
                        "SELECT * FROM windows WHERE agent_id=? AND source='manual'", (agent_id,))}
                    quota_fields = ('label', 'capacity', 'remaining', 'unit', 'reset_at', 'period_seconds')
                    quota_changed = windows is not None and (len(current) != len(windows) or any(
                        row['id'] not in current or any(row[name] != current[row['id']][name] for name in quota_fields)
                        for row in windows))
                    if changed or quota_changed:
                        raise ValueError('请先完成当前任务，再修改连接方式或额度')
                    windows = None
                db.execute('UPDATE agents SET config=?, revision=revision+1 WHERE id=?', (config, agent_id))
                if changed:
                    db.execute("DELETE FROM windows WHERE agent_id=? AND source='provider'", (agent_id,))
                    db.execute('DELETE FROM deepseek_balances WHERE agent_id=?', (agent_id,))
                    db.execute('''UPDATE agents SET quota_checked_at=NULL, quota_updated_at=NULL,
                                  quota_error=NULL, cooldown=0 WHERE id=?''', (agent_id,))
            else:
                agent_id = new_id()
                db.execute('INSERT INTO agents (id,config) VALUES (?,?)', (agent_id, config))
            if encrypted is not None:
                db.execute('INSERT OR REPLACE INTO api_credentials (agent_id,encrypted) VALUES (?,?)', (agent_id, encrypted))
            elif clear_key or kind != 'deepseek':
                db.execute('DELETE FROM api_credentials WHERE agent_id=?', (agent_id,))
            if windows is not None:
                db.execute("DELETE FROM windows WHERE agent_id=? AND source='manual'", (agent_id,))
                self.insert_windows(db, agent_id, windows)
            stored = self.agent(db.execute('SELECT * FROM agents WHERE id=?', (agent_id,)).fetchone())
            return {'id': agent_id} | agent | self.deepseek_state(db, stored, now)

    def submit(self, data):
        with self.connect(write=True) as db:
            group_id = self.insert_group(db, data)
        return self.group(group_id)

    @staticmethod
    def insert_group(db, data):
        now = time.time()
        tasks = data.get('tasks')
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 30:
            raise ValueError('每个任务组需要 1 到 30 项任务')
        title = field(data, 'title', 200) or '任务组'
        parent = field(data, 'parent_group_id', 64) or None
        group_id = new_id()
        if parent and not db.execute('SELECT 1 FROM groups WHERE id=?', (parent,)).fetchone():
            raise KeyError('找不到上游任务组')
        db.execute('INSERT INTO groups VALUES (?,?,?,?)', (group_id, title, parent, now))
        for index, task in enumerate(tasks):
            if not isinstance(task, dict):
                raise ValueError('任务必须为对象')
            prompt = field(task, 'prompt', 100000, required=True)
            task_title = field(task, 'title', 200) or f'任务 {index + 1}'
            task_type = field(task, 'type', 20, 'auto')
            if task_type == 'auto':
                task_type = auto_type(task_title, prompt)
            if task_type not in TASK_TYPES:
                raise ValueError('未知的任务类型')
            requested = field(task, 'agent_id', 64) or None
            if requested and not db.execute('SELECT 1 FROM agents WHERE id=?', (requested,)).fetchone():
                raise KeyError('找不到指定的 Agent')
            db.execute('''INSERT INTO jobs (id,group_id,title,prompt,type,requested_agent_id,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,'queued',?,?)''', (new_id(), group_id, task_title, prompt, task_type, requested, now, now))
        return group_id

    @staticmethod
    def job_payload(row, agent_names):
        return dict(row) | {'agent_name': agent_names.get(row['agent_id'])}

    def group(self, group_id):
        with self.connect() as db:
            group = db.execute('SELECT * FROM groups WHERE id=?', (group_id,)).fetchone()
            if group is None:
                raise KeyError('找不到该任务组')
            names = {row['id']: json.loads(row['config'])['name'] for row in db.execute('SELECT id,config FROM agents')}
            jobs = [self.job_payload(row, names) for row in db.execute('SELECT * FROM jobs WHERE group_id=? ORDER BY rowid', (group_id,))]
            for job in jobs:
                usage = db.execute('SELECT payload FROM job_usage WHERE job_id=?', (job['id'],)).fetchone()
                if usage:
                    job['usage'] = json.loads(usage['payload'])
                job['attempts'] = [dict(row) | {'agent_name': names.get(row['agent_id'])} for row in db.execute('''
                    SELECT agent_id,status,error,started_at,finished_at FROM attempts WHERE job_id=? ORDER BY id''', (job['id'],))]
            statuses = {job['status'] for job in jobs}
            status = 'active' if statuses & {'queued', 'running', 'manual'} else 'finished'
            return dict(group) | {'status': status, 'jobs': jobs}

    def state(self):
        now = time.time()
        with self.connect(write=True) as db:
            self.reset_manual_windows(db, now)
            agents = []
            for row in db.execute('SELECT * FROM agents ORDER BY rowid'):
                agent = self.agent(row)
                agent.update(self.deepseek_state(db, agent, now))
                if agent['kind'] == 'kimi_local':
                    agent['connection'] = connection_state()
                    runtime = getattr(self, 'kimi_runtime', None)
                    if not agent['connection']['online'] and runtime and runtime.error:
                        agent['connection']['error'] = runtime.error
                windows = [self.window_state(window, now, agent['quota_updated_at']) for window in db.execute('''
                    SELECT * FROM windows WHERE agent_id=? ORDER BY source DESC, rowid''', (agent['id'],))]
                agent.pop('config')
                agents.append(agent | {'windows': windows})
            names = {agent['id']: agent['name'] for agent in agents}
            jobs = [self.job_payload(row, names) for row in db.execute('''
                SELECT id,group_id,title,type,status,agent_id,requested_agent_id,error,created_at,updated_at,
                    substr(prompt,1,400) AS prompt, substr(result,1,400) AS result
                FROM jobs ORDER BY created_at DESC,rowid DESC LIMIT 200''')]
            counts = {row['status']: row['count'] for row in db.execute('SELECT status,COUNT(*) AS count FROM jobs GROUP BY status')}
            runs = orchestration.list_runs(db)
        return {'agents': agents, 'jobs': jobs, 'types': list(TASK_TYPES), 'counts': counts, 'orchestrations': runs}

    def claim(self):
        with self.connect(write=True) as db:
            orchestration.advance(self, db)
            now = time.time()
            self.reset_manual_windows(db, now)
            busy = {row['agent_id'] for row in db.execute("SELECT agent_id FROM jobs WHERE status IN ('running','manual')")}
            agents = [self.agent(row) for row in db.execute('SELECT * FROM agents ORDER BY rowid')]
            for agent in agents:
                agent.update(self.deepseek_state(db, agent, now))
            agent_windows = {agent['id']: [self.window_state(row, now, agent['quota_updated_at']) for row in db.execute(
                'SELECT * FROM windows WHERE agent_id=?', (agent['id'],))] for agent in agents}
            jobs = db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created_at,rowid").fetchall()
            policies = orchestration.policies(db)
            for job in jobs:
                agent, reason = self.route(job, agents, agent_windows, busy, now, policies.get(job['group_id']))
                if agent is None:
                    if job['error'] != reason:
                        db.execute('UPDATE jobs SET error=?,updated_at=? WHERE id=?', (reason, now, job['id']))
                    continue
                status = 'manual' if agent['kind'] == 'manual' else 'running'
                charge = []
                for window in agent_windows[agent['id']]:
                    if window['source'] == 'manual':
                        db.execute("UPDATE windows SET remaining=remaining-1 WHERE agent_id=? AND source='manual' AND id=?",
                                   (agent['id'], window['id']))
                        charge.append({'id': window['id'], 'observed_at': window['observed_at']})
                db.execute('UPDATE jobs SET agent_id=?,status=?,error=NULL,updated_at=? WHERE id=?',
                           (agent['id'], status, now, job['id']))
                db.execute('INSERT INTO attempts (job_id,agent_id,status,charge,started_at) VALUES (?,?,?,?,?)',
                           (job['id'], agent['id'], status, json.dumps(charge), now))
                return agent, dict(job) | {'agent_id': agent['id'], 'status': status}
        return None

    @staticmethod
    def route(job, agents, agent_windows, busy, now, policy=None):
        requested = job['requested_agent_id']
        candidates = []
        reasons = set()
        for agent in agents:
            if not agent['enabled'] or (requested and requested != agent['id']):
                continue
            if policy and agent['id'] not in policy['executors']:
                continue
            capabilities = agent['capabilities']
            exact = job['type'] in capabilities
            if not policy and not requested and not exact and 'general' not in capabilities:
                continue
            windows = agent_windows[agent['id']]
            if agent['kind'] == 'kimi_mailbox' and not worker_online(mailbox_path(agent.get('endpoint'))):
                reasons.add('offline')
                continue
            if agent['kind'] == 'kimi_local' and not connection_state()['online']:
                reasons.add('native_offline')
                continue
            if agent['kind'] == 'deepseek':
                balance = agent.get('balance')
                if (not agent.get('has_api_key') or not balance or balance['stale'] or
                        not balance['is_available'] or balance.get('model_available') is False):
                    reasons.add('quota')
                    continue
            elif not windows and agent['kind'] != 'mock':
                reasons.add('quota')
                continue
            if any(window['stale'] or window['available'] <= 0 or
                   (window['source'] == 'manual' and window['available'] < 1) for window in windows):
                reasons.add('quota')
                continue
            if agent['cooldown'] > now:
                reasons.add('cooldown')
                continue
            if agent['id'] in busy:
                reasons.add('busy')
                continue
            headroom = min((window['available'] / window['capacity'] for window in windows), default=1)
            # The mock connector should never win against a real eligible account.
            score = (agent['kind'] != 'mock', exact, agent['kind'] != 'manual', headroom)
            if policy:
                priority = -policy['executors'].index(agent['id'])
                fit = 2 if exact else int('general' in capabilities)
                score = (fit, priority) if policy['strategy'] == 'fit' else (priority,)
            candidates.append((score, agent))
        if candidates:
            return max(candidates, key=lambda entry: entry[0])[1], None
        if reasons == {'native_offline'}:
            return None, connection_state()['error']
        if reasons == {'offline'}:
            return None, '等待 Kimi Work 共享文件夹执行端上线'
        if reasons:
            return None, '匹配的 Agent 忙碌、限流或没有可用额度'
        return None, '暂无启用且匹配任务类型的 Agent'

    @staticmethod
    def close_attempt(db, job, status, now, error=None, refund=False):
        attempt = db.execute('''SELECT * FROM attempts WHERE job_id=? AND finished_at IS NULL
                                ORDER BY id DESC LIMIT 1''', (job['id'],)).fetchone()
        if attempt is None:
            return
        if refund:
            for window in json.loads(attempt['charge']):
                db.execute("""UPDATE windows SET remaining=MIN(capacity,remaining+1)
                  WHERE agent_id=? AND source='manual' AND id=? AND observed_at=?""",
                           (attempt['agent_id'], window['id'], window['observed_at']))
        db.execute('UPDATE attempts SET status=?,error=?,finished_at=? WHERE id=?', (status, error, now, attempt['id']))

    def recover(self):
        now = time.time()
        message = '服务曾在执行期间退出，需确认厂商是否已完成任务'
        with self.connect(write=True) as db:
            for job in db.execute("SELECT * FROM jobs WHERE status='running'").fetchall():
                self.close_attempt(db, job, 'uncertain', now, message)
                self.invalidate_snapshot(db, job['agent_id'])
                db.execute("UPDATE jobs SET status='uncertain',error=?,updated_at=? WHERE id=?", (message, now, job['id']))

    def settle(self, job, status, result=None, error=None, rate_limit=None, usage=None):
        now = time.time()
        with self.connect(write=True) as db:
            if rate_limit is not None:
                db.execute('UPDATE agents SET cooldown=MAX(cooldown,?) WHERE id=?', (now + rate_limit, job['agent_id']))
            if status in ('succeeded', 'uncertain', 'failed') or rate_limit is not None:
                self.invalidate_snapshot(db, job['agent_id'])
            attempt_status = 'rate_limited' if rate_limit is not None else status
            self.close_attempt(db, job, attempt_status, now, error, refund=status in ('failed', 'queued'))
            db.execute('UPDATE jobs SET status=?,result=?,error=?,updated_at=? WHERE id=?', (status, result, error, now, job['id']))
            if usage is not None:
                db.execute('INSERT OR REPLACE INTO job_usage VALUES (?,?)', (job['id'], json.dumps(usage)))

    def job_action(self, job_id, action, data):
        now = time.time()
        with self.connect(write=True) as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            if job is None:
                raise KeyError('找不到该任务')
            status = job['status']
            result = None
            if action == 'finish' and status in ('manual', 'uncertain'):
                result = field(data, 'result', 1000000, required=True)
                self.close_attempt(db, job, 'succeeded', now)
                status = 'succeeded'
            elif action == 'retry' and status in ('failed', 'uncertain', 'cancelled'):
                if orchestration.stage_closed(db, job['group_id']):
                    raise ValueError('该编排阶段已结束，请开启新的编排任务')
                status = 'queued'
            elif action == 'cancel' and status in ('queued', 'manual'):
                if status == 'manual':
                    self.close_attempt(db, job, 'cancelled', now, refund=True)
                status = 'cancelled'
            else:
                raise ValueError('该操作不适用于任务的当前状态')
            db.execute('''UPDATE jobs SET status=?,result=?,error=NULL,updated_at=?,
                agent_id=CASE WHEN ?='queued' THEN NULL ELSE agent_id END WHERE id=?''', (status, result, now, status, job_id))
        return self.group(job['group_id'])

    def get_agent(self, agent_id):
        with self.connect() as db:
            return self.agent(db.execute('SELECT * FROM agents WHERE id=?', (agent_id,)).fetchone())

    def request_refresh(self, agent_id):
        with self.connect(write=True) as db:
            agent = self.agent(db.execute('SELECT * FROM agents WHERE id=?', (agent_id,)).fetchone())
            if not needs_refresh(agent) or not agent['enabled']:
                return {'id': agent_id, 'ok': False, 'error': '此 Agent 未启用自动额度同步', 'queued': False}
            if agent['kind'] == 'deepseek' and not self.deepseek_state(db, agent, time.time())['has_api_key']:
                return {'id': agent_id, 'ok': False, 'error': '请先填写 DeepSeek API Key', 'queued': False}
            db.execute('UPDATE agents SET quota_checked_at=NULL WHERE id=?', (agent_id,))
        return {'id': agent_id, 'ok': True, 'error': None, 'queued': True}

    @staticmethod
    def invalidate_snapshot(db, agent_id):
        db.execute('''UPDATE agents SET quota_updated_at=NULL, quota_checked_at=NULL, revision=revision+1
          WHERE id=? AND (EXISTS (SELECT 1 FROM windows WHERE agent_id=? AND source='provider')
                         OR EXISTS (SELECT 1 FROM deepseek_balances WHERE agent_id=?))''',
                   (agent_id, agent_id, agent_id))

    def refresh_targets(self):
        now = time.time()
        with self.connect() as db:
            rows = db.execute('''SELECT *, EXISTS (SELECT 1 FROM api_credentials WHERE agent_id=agents.id) AS saved_key
                FROM agents WHERE quota_checked_at IS NULL OR quota_checked_at < ?
                OR EXISTS (SELECT 1 FROM windows WHERE agent_id=agents.id AND source='provider'
                           AND reset_at > quota_checked_at AND reset_at <= ?)''', (now - QUOTA_REFRESH, now)).fetchall()
        return [agent for row in rows if (agent := self.agent(row))['enabled'] and needs_refresh(agent)
                and (agent['kind'] != 'deepseek' or agent['saved_key'] or agent['key_env'])]

    def record_refresh(self, agent, windows=None, error=None, balance=None):
        now = time.time()
        if windows is not None:
            if not isinstance(windows, list) or not 1 <= len(windows) <= 100:
                raise ValueError('厂商没有返回可用的额度窗口')
            windows = [clean_window(item, now, 'provider') for item in windows]
            if len({window['id'] for window in windows}) != len(windows):
                raise ValueError('厂商返回了重复的额度窗口 ID')
        with self.connect(write=True) as db:
            current = db.execute('SELECT revision FROM agents WHERE id=?', (agent['id'],)).fetchone()
            if current['revision'] != agent['revision']:
                return False
            db.execute('UPDATE agents SET quota_checked_at=?,quota_error=? WHERE id=?', (now, error, agent['id']))
            if agent['kind'] == 'deepseek' and error:
                db.execute('UPDATE agents SET quota_updated_at=NULL WHERE id=?', (agent['id'],))
            if balance is not None:
                db.execute('INSERT OR REPLACE INTO deepseek_balances VALUES (?,?,?)',
                           (agent['id'], json.dumps(balance, ensure_ascii=False), now))
                db.execute('UPDATE agents SET quota_updated_at=? WHERE id=?', (now, agent['id']))
            if windows is not None:
                db.execute("DELETE FROM windows WHERE agent_id=? AND source='provider'", (agent['id'],))
                self.insert_windows(db, agent['id'], windows)
                db.execute('UPDATE agents SET quota_updated_at=? WHERE id=?', (now, agent['id']))
        return True


class Scheduler:
    def __init__(self, store):
        self.store = store
        self.stopped = threading.Event()
        self.refresh_lock = threading.Lock()
        self.refreshing = set()
        self.kimi_runtime = NativeRuntime()
        self.store.kimi_runtime = self.kimi_runtime

    def start(self):
        self.store.recover()
        for index in range(3):
            threading.Thread(target=self.worker, name=f'agent-worker-{index + 1}', daemon=True).start()
        threading.Thread(target=self.refresh_loop, name='quota-refresh', daemon=True).start()
        threading.Thread(target=self.kimi_runtime_loop, name='kimi-native-runtime', daemon=True).start()

    def kimi_runtime_loop(self):
        while not self.stopped.is_set():
            try:
                with self.store.connect() as db:
                    agents = [self.store.agent(row) for row in db.execute('SELECT * FROM agents')]
                if any(agent['enabled'] and agent['kind'] == 'kimi_local' for agent in agents):
                    self.kimi_runtime.ensure_started()
            except (OSError, ValueError, sqlite3.Error) as error:
                print(f'Kimi 运行时检查失败：{type(error).__name__}', flush=True)
            self.stopped.wait(5)

    def worker(self):
        while not self.stopped.is_set():
            try:
                task = self.store.claim()
                if task:
                    self.run(*task)
                    continue
            except sqlite3.Error as exc:
                print(f'队列数据库错误：{type(exc).__name__}', flush=True)
            self.stopped.wait(1)

    def run(self, agent, job):
        if job['status'] == 'manual':
            return
        try:
            result = execute(self.store.with_api_token(agent), job)
        except RateLimited as exc:
            delay = exc.retry_after if exc.retry_after is not None else 300
            self.store.settle(job, 'queued', error=str(exc), rate_limit=max(5, min(delay, 3155760000)))
        except ConnectorError as exc:
            self.store.settle(job, 'uncertain' if exc.uncertain else 'failed', error=str(exc))
        except CredentialError as exc:
            self.store.settle(job, 'failed', error=str(exc))
        except Exception as exc:
            self.store.settle(job, 'uncertain', error=f'连接器异常：{type(exc).__name__}')
        else:
            if isinstance(result, dict):
                self.store.settle(job, 'succeeded', result=result['result'], usage=result.get('usage'))
            else:
                self.store.settle(job, 'succeeded', result=result)
        if needs_refresh(agent) and not self.stopped.is_set():
            self.refresh(agent['id'])

    def test_deepseek(self, data):
        agent_id = field(data, 'id', 64)
        agent = self.store.get_agent(agent_id) if agent_id else {}
        draft = {
            'kind': 'deepseek', 'endpoint': DEEPSEEK_ENDPOINT, 'quota_url': '',
            'model': field(data, 'model', 150) or agent.get('model') or DEEPSEEK_DEFAULT_MODEL,
        }
        try:
            if data.get('api_key'):
                draft['api_token'] = normalize_api_key(data['api_key'])
            elif agent.get('kind') == 'deepseek':
                draft = self.store.with_api_token(draft | {'id': agent_id, 'key_env': agent['key_env']})
            return {'ok': True} | test_deepseek(draft)
        except (ConnectorError, CredentialError) as exc:
            return {'ok': False, 'error': str(exc)}

    def refresh(self, agent_id, check_model=False):
        agent = self.store.get_agent(agent_id)
        if agent['kind'] == 'kimi_local':
            ready = self.kimi_runtime.ensure_started()
            return {'id': agent_id, 'ok': ready, 'connection': connection_state(), 'error': self.kimi_runtime.error}
        if not needs_refresh(agent):
            return {'id': agent_id, 'ok': False, 'error': '此连接方式使用手动额度，请在 Agent 设置中更新'}
        with self.refresh_lock:
            if agent_id in self.refreshing:
                return {'id': agent_id, 'ok': False, 'error': '额度正在同步'}
            self.refreshing.add(agent_id)
        try:
            try:
                if agent['kind'] == 'deepseek':
                    with self.store.connect() as db:
                        previous = self.store.deepseek_state(db, agent, time.time())['balance']
                    authenticated = self.store.with_api_token(agent)
                    if check_model or not previous or not previous.get('model_available'):
                        balance = test_deepseek(authenticated)
                        balance.pop('models', None)
                    else:
                        balance = fetch_deepseek_balance(authenticated) | {'model_available': previous['model_available']}
                    model_error = None if balance['model_available'] else '当前模型不可用，请编辑 Agent 并测试连接'
                    applied = self.store.record_refresh(agent, balance=balance, error=model_error)
                else:
                    windows = fetch_quota(agent)
                    applied = self.store.record_refresh(agent, windows=windows)
                return {'id': agent_id, 'ok': applied, 'error': None if applied else 'Agent 设置已变更，请重新同步'}
            except (ConnectorError, ValueError) as exc:
                self.store.record_refresh(agent, error=str(exc))
                return {'id': agent_id, 'ok': False, 'error': str(exc)}
            except Exception as exc:
                error = f'额度连接器异常：{type(exc).__name__}'
                self.store.record_refresh(agent, error=error)
                return {'id': agent_id, 'ok': False, 'error': error}
        finally:
            with self.refresh_lock:
                self.refreshing.remove(agent_id)

    def refresh_loop(self):
        while not self.stopped.is_set():
            try:
                for agent in self.store.refresh_targets():
                    if self.stopped.is_set():
                        return
                    self.refresh(agent['id'])
            except sqlite3.Error as exc:
                print(f'额度数据库错误：{type(exc).__name__}', flush=True)
            self.stopped.wait(15)
