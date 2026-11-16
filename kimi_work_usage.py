"""Read Kimi Work token counts from local conversation wire records."""

import json
import os
from pathlib import Path


TOKEN_FIELDS = ('inputOther', 'inputCacheRead', 'inputCacheCreation', 'output')


def _conversation_files(directory):
    files = sorted(directory.glob('agents/*/wire.jsonl'))
    legacy = directory / 'wire.jsonl'
    return files or ([legacy] if legacy.is_file() else [])


def daimon_share():
    appdata = os.environ.get('APPDATA')
    if not appdata:
        raise ValueError('找不到 Kimi Work 数据目录，请传入 wire.jsonl 或会话目录')
    desktop = Path(appdata) / 'kimi-desktop'
    share = desktop / 'daimon-share'
    pointer = desktop / 'daimon-storage.json'
    if pointer.is_file():
        metadata = json.loads(pointer.read_text(encoding='utf-8-sig'))
        candidate = metadata.get('shareDir') if isinstance(metadata, dict) else None
        if isinstance(candidate, str) and Path(candidate).is_absolute():
            share = Path(candidate)
    return share


def discover_session_paths():
    sessions = daimon_share() / 'daimon' / 'runtime' / 'kimi-code' / 'home' / 'sessions'
    if not sessions.is_dir():
        raise ValueError('未发现 Kimi Work 本地会话，请传入 wire.jsonl 或会话目录')
    return [file for directory in sorted(sessions.glob('*/conv-*')) if directory.is_dir()
            for file in _conversation_files(directory)]


def read_session_usage(path=None):
    if path is None:
        paths = discover_session_paths()
    else:
        path = Path(path)
        if path.is_dir():
            paths = _conversation_files(path)
        elif path.is_file() and path.name == 'wire.jsonl':
            paths = [path]
        else:
            raise ValueError('请传入会话目录或 wire.jsonl 文件')
    files = {file.resolve() for file in paths}
    totals = dict.fromkeys(TOKEN_FIELDS, 0)
    count = skipped = 0
    for file in files:
        with file.open(encoding='utf-8-sig', errors='replace') as stream:
            for line in stream:
                if 'usage.record' not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    skipped += 1
                    continue
                if not isinstance(record, dict) or record.get('type') != 'usage.record':
                    continue
                usage = record.get('usage')
                if record.get('usageScope') != 'turn' or not isinstance(usage, dict):
                    skipped += 1
                    continue
                counts = {name: usage.get(name, 0) for name in TOKEN_FIELDS}
                if not {'inputOther', 'output'} <= usage.keys() or any(
                    type(value) is not int or value < 0 for value in counts.values()
                ):
                    skipped += 1
                    continue
                count += 1
                for name in TOKEN_FIELDS:
                    totals[name] += counts[name]
    return {'files': len(files), 'usage_records': count, 'skipped_records': skipped,
            'tokens': totals if count else None, 'total_tokens': sum(totals.values()) if count else None}
