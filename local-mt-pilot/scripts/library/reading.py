"""Local reading behaviour and reading preferences, kept apart from translation preferences.

Importing or finishing a translation is activity, not a sign of liking something. Only
explicit events (finishing a read, favouriting, skipping) feed the interest statistics.
Recording can be switched off, and records never leave this machine unless exported.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import memory
from .db import loads, now

EVENTS = ('imported', 'translated', 'read_started', 'read_finished', 'favorited', 'unfavorited', 'skipped', 'corrected')
INTEREST = ('read_finished', 'favorited', 'skipped')
ACTIVITY = ('imported', 'translated')


def enabled(lib):
    value = memory.get_preference(lib, 'reading', 'tracking', category='behavior', default={'enabled': True})
    return bool(value.get('enabled', True)) if isinstance(value, dict) else bool(value)


def set_enabled(lib, value):
    """Switch recording on or off. Turning it off never deletes what was recorded."""
    memory.set_preference(lib, 'reading', 'behavior', 'tracking', {'enabled': bool(value)}, note='本地阅读行为记录开关')
    return bool(value)


def record(lib, work_id, event, position='', detail=None):
    """Append one event unless recording is off. Returns the event id or None."""
    if event not in EVENTS:
        raise ValueError('未知的阅读事件。')
    if not enabled(lib):
        return None
    return lib.insert('reading_events', work_id=work_id, event=event, position=str(position)[:200], detail=detail or {})


def events(lib, work_id=None, event=None, limit=500, offset=0):
    """Recorded events, newest first; several event names may be comma-joined."""
    where, params = [], []
    if work_id:
        where.append('e.work_id=?')
        params.append(work_id)
    if event:
        options = [item for item in str(event).split(',') if item in EVENTS]
        where.append('e.event IN (%s)' % (','.join('?' * len(options)) or "''"))
        params += options
    sql = ('SELECT e.*, w.title FROM reading_events e LEFT JOIN works w ON w.work_id=e.work_id '
           + ('WHERE ' + ' AND '.join(where) + ' ' if where else '') + 'ORDER BY e.event_id DESC LIMIT ? OFFSET ?')
    rows = lib.all(sql, (*params, limit, offset))
    for row in rows:
        row['detail'] = loads(row['detail'], {})
    return rows


def clear(lib, work_id=None):
    """Delete recorded events, for one work or for all of them. Works and translations stay."""
    with lib.transaction() as conn:
        statement = 'DELETE FROM reading_events WHERE work_id=?' if work_id else 'DELETE FROM reading_events'
        return conn.execute(statement, (work_id,) if work_id else ()).rowcount


def export(lib, path, work_id=None):
    """Write the events to a UTF-8 JSON file the user chose. Returns the path."""
    path = Path(path)
    rows = events(lib, work_id, limit=1000000)
    payload = {'exported_at': now(), 'scope': 'reading_events', 'count': len(rows),
               'note': '本地阅读行为记录。导入和翻译完成只是活动记录，不代表喜好。', 'events': rows}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    return path


def stats(lib):
    """Activity and interest side by side. Interest uses explicit signals only."""
    if not lib.count('reading_events'):
        return {'enabled': enabled(lib), 'events': 0, 'activity': {}, 'interest': {'fandoms': []}, 'skipped': 0}
    counts = {row['event']: row['n'] for row in lib.all('SELECT event, COUNT(*) AS n FROM reading_events GROUP BY event')}
    marks = ','.join('?' * len(INTEREST))
    # Interest = works the reader deliberately finished, favourited or skipped. Imports and
    # finished translations are reported as activity only; they say nothing about taste.
    interest = {'fandoms': lib.all(
        'SELECT f.fandom_id, f.canonical_name AS name, COUNT(DISTINCT e.work_id) AS works FROM reading_events e '
        'JOIN work_fandoms x ON x.work_id=e.work_id JOIN fandoms f ON f.fandom_id=x.fandom_id '
        f'WHERE e.event IN ({marks}) GROUP BY f.fandom_id ORDER BY works DESC', INTEREST)}
    for tag in lib.all('SELECT t.kind, t.name, COUNT(DISTINCT e.work_id) AS works FROM reading_events e JOIN work_tags t ON t.work_id=e.work_id '
                       f'WHERE e.event IN ({marks}) AND t.kind IN ("character","relationship","additional") '
                       'GROUP BY t.kind, t.name ORDER BY works DESC LIMIT 40', INTEREST):
        group = {'character': 'characters', 'relationship': 'relationships', 'additional': 'additional_tags'}[tag['kind']]
        interest.setdefault(group, []).append({'name': tag['name'], 'works': tag['works']})
    return {'enabled': enabled(lib), 'events': sum(counts.values()),
            'activity': {event: counts.get(event, 0) for event in ACTIVITY},
            'interest': interest, 'skipped': counts.get('skipped', 0),
            'finished': counts.get('read_finished', 0), 'favorited': counts.get('favorited', 0), 'corrected': counts.get('corrected', 0)}
