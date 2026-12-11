"""Structured run diagnostics and platform connectivity ledger for troubleshooting Agent runs."""

from __future__ import annotations

import json
import platform as py_platform
import re
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .paths import get_data_root

_LOG_LOCK = threading.Lock()


def _redact_url(raw: str | None) -> str | None:
    if not raw:
        return None
    text = str(raw)
    text = re.sub(r'(https?://)[^/\s@]+@', r'\1***@', text, flags=re.IGNORECASE)
    text = re.sub(r'(?i)(token|key|secret|password|cookie|session|auth|sig)=([^&\s]+)', r'\1=***', text)
    return text[:500]


def log_path(custom_dir: Path | None = None) -> Path:
    base = Path(custom_dir) if custom_dir else (get_data_root() / 'logs')
    base.mkdir(parents=True, exist_ok=True)
    return base / 'agent-runs.jsonl'


def record_event(
    *,
    stage: str,
    platform: str,
    status: str,
    market: str | None = None,
    action: str | None = None,
    url: str | None = None,
    keyword: str | None = None,
    items_count: int | None = None,
    elapsed_ms: int | None = None,
    error_type: str | None = None,
    reason: str | None = None,
    hint: str | None = None,
    extra: dict[str, Any] | None = None,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """Append one structured diagnostic event to agent-runs.jsonl and return it."""
    entry: dict[str, Any] = {
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'os': f'{py_platform.system()}-{py_platform.release()}',
        'python': sys.version.split()[0],
        'stage': stage,
        'platform': platform,
        'market': market,
        'action': action,
        'status': status,
        'url': _redact_url(url),
        'keyword': keyword,
        'items_count': items_count,
        'elapsed_ms': elapsed_ms,
        'error_type': error_type,
        'reason': reason,
        'hint': hint,
    }
    if extra:
        entry['extra'] = extra
    try:
        with _LOG_LOCK:
            target = log_path(log_dir)
            with target.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except OSError:
        pass
    return entry


@contextmanager
def track_platform_call(
    stage: str,
    platform: str,
    *,
    market: str | None = None,
    action: str | None = None,
    url: str | None = None,
    keyword: str | None = None,
    log_dir: Path | None = None,
):
    """Context manager that times a platform call and logs ok or exception details."""
    start = time.monotonic()
    outcome: dict[str, Any] = {'status': 'ok', 'items_count': None, 'reason': None, 'hint': None, 'extra': None}
    try:
        yield outcome
    except Exception as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        record_event(
            stage=stage,
            platform=platform,
            market=market,
            action=action,
            status='error',
            url=url,
            keyword=keyword,
            items_count=0,
            elapsed_ms=elapsed,
            error_type=type(exc).__name__,
            reason=str(exc)[:300],
            hint=outcome.get('hint'),
            extra=outcome.get('extra'),
            log_dir=log_dir,
        )
        raise
    else:
        elapsed = int((time.monotonic() - start) * 1000)
        record_event(
            stage=stage,
            platform=platform,
            market=market,
            action=action,
            status=outcome.get('status', 'ok'),
            url=url,
            keyword=keyword,
            items_count=outcome.get('items_count'),
            elapsed_ms=elapsed,
            reason=outcome.get('reason'),
            hint=outcome.get('hint'),
            extra=outcome.get('extra'),
            log_dir=log_dir,
        )


def read_recent_events(*, limit: int = 50, since_minutes: int | None = None, log_dir: Path | None = None) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    target = log_path(log_dir)
    line_count = max(limit * 4, 200)
    blocks = []
    newlines = 0
    try:
        with target.open('rb') as log:
            position = log.seek(0, 2)
            while position > 0 and newlines <= line_count:
                size = min(position, 64 * 1024)
                position -= size
                log.seek(position)
                block = log.read(size)
                blocks.append(block)
                newlines += block.count(b'\n')
    except FileNotFoundError:
        return []
    lines = b''.join(reversed(blocks)).splitlines()[-line_count:]
    events: list[dict[str, Any]] = []
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=since_minutes) if since_minutes else None
    for line in lines:
        line = line.decode('utf-8', errors='replace').strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        if cutoff is not None:
            timestamp = item.get('timestamp')
            if not isinstance(timestamp, str):
                continue
            try:
                ts = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
            except ValueError:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts < cutoff:
                continue
        events.append(item)
    return events[-limit:]


def summarize_diagnostics(*, limit: int = 50, since_minutes: int | None = 120, log_dir: Path | None = None) -> dict[str, Any]:
    events = read_recent_events(limit=limit, since_minutes=since_minutes, log_dir=log_dir)
    by_platform: dict[str, dict[str, Any]] = {}
    for ev in events:
        plat = ev.get('platform') or 'unknown'
        mkt = ev.get('market')
        key = f'{plat}:{mkt}' if mkt else plat
        bucket = by_platform.setdefault(key, {
            'platform': plat,
            'market': mkt,
            'attempts': 0,
            'succeeded': 0,
            'gated_or_blocked': 0,
            'errored': 0,
            'total_items': 0,
            'last_status': None,
            'last_reason': None,
            'last_hint': None,
        })
        bucket['attempts'] += 1
        st = ev.get('status')
        bucket['last_status'] = st
        if st in ('ok', 'partial'):
            bucket['succeeded'] += 1
            if st == 'ok':
                bucket['last_reason'] = None
                bucket['last_hint'] = None
            elif ev.get('reason'):
                bucket['last_reason'] = ev.get('reason')
        elif st in ('login_required', 'verification_required', 'verification_timeout', 'platform_access_unavailable', 'rate_limited', 'skipped', 'empty'):
            bucket['gated_or_blocked'] += 1
            bucket['last_reason'] = ev.get('reason') or st
            bucket['last_hint'] = ev.get('hint')
        else:
            bucket['errored'] += 1
            bucket['last_reason'] = ev.get('reason') or st
            bucket['last_hint'] = ev.get('hint')
        if isinstance(ev.get('items_count'), int):
            bucket['total_items'] += ev['items_count']

    return {
        'schema_version': 'diagnostics-summary-v1',
        'log_file': str(log_path(log_dir)),
        'events_analyzed': len(events),
        'platforms': list(by_platform.values()),
        'recent_events': events,
    }


def render_diagnostics_markdown(summary: dict[str, Any]) -> str:
    if not summary.get('platforms'):
        return '*(暂无近期平台采集诊断记录)*'
    lines = [
        '| 平台/站点 | 尝试次数 | 成功次数 | 拦截/待验证 | 报错次数 | 累计抓到条数 | 最近状态 | 异常原因与处理建议 |',
        '| :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- |',
    ]
    for p in summary['platforms']:
        label = f"`{p['platform']}`" + (f" (`{p['market']}`)" if p.get('market') else '')
        note = '；'.join(x for x in (p.get('last_reason'), p.get('last_hint')) if x) or '正常'
        note = ' '.join(note.splitlines()).replace('\\', '\\\\').replace('|', '\\|')
        lines.append(
            f"| {label} | {p['attempts']} | {p['succeeded']} | {p['gated_or_blocked']} "
            f"| {p['errored']} | {p['total_items']} | `{p['last_status']}` | {note} |"
        )
    return '\n'.join(lines)
