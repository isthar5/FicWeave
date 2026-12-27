"""Terminology, translation memory, preferences, retrieval and run records.

Three different things are kept apart on purpose: terminology says what names are called,
translation memory holds sentence pairs, preferences say how the reader wants things
expressed. A translation cache or an unreviewed machine translation enters memory only as
status machine, and only counts as experience once it is explicitly promoted.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path

from html_quality import term_matches, validate_terms
from text_support import resolve_language

from . import knowledge
from .db import dumps, fingerprint, fts_tokens, loads, normalize, now, sha256_text
from .fandoms import norm

TRUST = knowledge.TRUST
ACTIVE = ('verified', 'human', 'machine')
ORIGINS = ('human', 'api', 'machine', 'assistant', 'import')
MIN_MEMORY_CHARS = 8  # below this a line is a fragment ("Yes.", "***"), not worth a memory entry
CORRECTIONS = ('save', 'confirm', 'revoke', 'term', 'remove', 'api', 'regenerate', 'import')
SCOPES = ('translation', 'reading')


# -- layered terminology --------------------------------------------------------------------------
def scope_of(scope, fandom_id, work_id):
    if scope == 'fandom':
        if not fandom_id:
            raise ValueError('原作级术语需要指定原作。')
        return 'fandom:' + fandom_id
    if scope == 'article':
        if not work_id:
            raise ValueError('文章级术语需要指定文章。')
        return 'work:' + str(work_id)
    if scope != 'global':
        raise ValueError('术语层级无效。')
    return 'global'


def add_term(lib, source, target, scope=None, fandom_id=None, work_id=None, aliases=(), wrong_targets=(), case_sensitive=False,
             kind='', note='', status='human', origin='user', source_lang='en', target_lang='zh-CN', source_url=''):
    """Create or replace one term in its layer (article when a work is given, else fandom, else global).
    The same spelling in the same layer is replaced, never duplicated."""
    if status not in TRUST:
        raise ValueError('术语状态无效。')
    scope = scope or ('article' if work_id else 'fandom' if fandom_id else 'global')
    clean = lambda value: value.strip() if isinstance(value, str) else value  # noqa: E731
    term = validate_terms([{'source': clean(source), 'target': clean(target), 'aliases': [clean(item) for item in aliases],
                            'wrong_targets': [clean(item) for item in wrong_targets]}])[0]
    key = scope_of(scope, fandom_id, work_id)
    values = dict(source=term['source'], source_norm=norm(term['source']), target=term['target'], aliases=term['aliases'],
                  wrong_targets=term.get('wrong_targets', []), case_sensitive=int(bool(case_sensitive)), kind=kind[:40],
                  note=note[:1000], status=status, origin=origin[:200], source_url=source_url[:1000], source_lang=source_lang,
                  target_lang=target_lang, search_text=fts_tokens(' '.join([term['source'], *term['aliases'], term['target']])))
    existing = lib.one('SELECT term_id FROM terminology WHERE scope_key=? AND target_lang=? AND source_lang=? AND source_norm=?',
                       (key, target_lang, source_lang, values['source_norm']))
    if existing:
        lib.update('terminology', 'term_id', existing['term_id'], **values)
        return existing['term_id']
    return lib.insert('terminology', scope=scope, scope_key=key, fandom_id=fandom_id if scope == 'fandom' else None,
                      work_id=work_id if scope == 'article' else None, **values)


def remove_term(lib, term_id):
    return lib.execute('DELETE FROM terminology WHERE term_id=?', (term_id,)).rowcount


def set_term_status(lib, term_id, status):
    if status not in TRUST:
        raise ValueError('术语状态无效。')
    return lib.update('terminology', 'term_id', term_id, status=status)


def terms(lib, scope=None, fandom_id=None, work_id=None, source_lang=None, target_lang=None, status_in=ACTIVE, search=None):
    where, params = [], []
    for clause, value in (('scope=?', scope), ('fandom_id=?', fandom_id), ('work_id=?', work_id),
                          ('source_lang=?', source_lang), ('target_lang=?', target_lang)):
        if value:
            where.append(clause)
            params.append(value)
    if status_in:
        where.append('status IN (%s)' % ','.join('?' * len(status_in)))
        params += list(status_in)
    if search:
        hits = lib.search('terminology', search, limit=2000)
        where.append('term_id IN (%s)' % (','.join('?' * len(hits)) or "''"))
        params += hits
    rows = lib.all('SELECT * FROM terminology ' + ('WHERE ' + ' AND '.join(where) if where else '') + ' ORDER BY scope, source_norm', params)
    for row in rows:
        row.update(aliases=loads(row['aliases'], []), wrong_targets=loads(row['wrong_targets'], []), case_sensitive=bool(row['case_sensitive']))
    return rows


def glossary(lib, fandom_ids=(), work_id=None, source_lang='en', target_lang='zh-CN', status_in=ACTIVE):
    """Terms in the translation engine's own JSON shape. Article overrides fandom overrides global;
    within a layer a more trusted term wins, and lower layers contribute their aliases."""
    LAYER = {'article': 2, 'fandom': 1, 'global': 0}
    ranked = {}  # source_norm -> [rank, winning row, spellings inherited from weaker rows]
    for row in terms(lib, source_lang=source_lang, target_lang=target_lang, status_in=status_in):
        if row['scope'] == 'fandom' and row['fandom_id'] not in fandom_ids:
            continue
        if row['scope'] == 'article' and row['work_id'] != work_id:
            continue
        rank = (LAYER[row['scope']], TRUST[row['status']])
        current = ranked.get(row['source_norm'])
        if current is None:
            ranked[row['source_norm']] = [rank, row, []]
        elif rank > current[0]:
            ranked[row['source_norm']] = [rank, row, [*current[2], current[1]['source'], *current[1]['aliases']]]
        else:
            current[2].extend([row['source'], *row['aliases']])
    claimed = set(ranked)
    return [{'source': row['source'], 'target': row['target'], 'scope': row['scope'], 'status': row['status'],
             'aliases': list(dict.fromkeys([*row['aliases'], *(name for name in extra if norm(name) not in claimed
                                                               and name.casefold() != row['source'].casefold())])),
             'wrong_targets': row['wrong_targets'], 'case_sensitive': row['case_sensitive']} for _, row, extra in ranked.values()]


def publish(lib, fandom_ids=(), work_id=None, source_lang='en', target_lang='zh-CN'):
    """Write the layered glossary where the engine's --glossary option can read it."""
    data = glossary(lib, fandom_ids, work_id, source_lang, target_lang)
    if not data:
        return None
    folder = lib.root / 'knowledge' / 'glossary'
    folder.mkdir(parents=True, exist_ok=True)
    name = '-'.join(sorted(fandom_ids)) or 'global'
    name += f'-work{work_id}' if work_id else ''
    path = folder / f'{name}-{source_lang}-{target_lang}.json'
    payload = {'work': '、'.join(row['canonical_name'] for row in lib.all(
        'SELECT canonical_name FROM fandoms WHERE fandom_id IN (%s)' % (','.join('?' * len(fandom_ids)) or "''"), fandom_ids)),
        'target_lang': target_lang, 'published_at': now(), 'terms': data}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding='utf-8')
    return path


# -- translation memory ------------------------------------------------------------------------------
def remember(lib, source_text, target_text, origin, status='machine', fandom_id=None, work_id=None, segment_id=None, model='',
             source_lang='en', target_lang='zh-CN'):
    """Keep one sentence pair. Short, empty or unchanged lines are not worth remembering."""
    source_text, target_text = (source_text or '').strip(), (target_text or '').strip()
    if origin not in ORIGINS or status not in TRUST:
        raise ValueError('翻译记忆的来源或状态无效。')
    if not source_text or not target_text or len(normalize(source_text)) < MIN_MEMORY_CHARS:
        return None
    if normalize(source_text) == normalize(target_text):
        return None
    key, sha = fingerprint(source_text), sha256_text(target_text)
    row = lib.one('SELECT tm_id, status FROM translation_memory WHERE fingerprint=? AND target_lang=? AND source_lang=? AND target_sha256=? '
                  'AND origin=?', (key, target_lang, source_lang, sha, origin))
    if row:
        if TRUST[status] > TRUST[row['status']]:
            lib.update('translation_memory', 'tm_id', row['tm_id'], status=status)
        return row['tm_id']
    return lib.insert('translation_memory', fingerprint=key, source_lang=source_lang, target_lang=target_lang,
                      source_text=source_text, target_text=target_text, target_sha256=sha, origin=origin, status=status,
                      fandom_id=fandom_id, work_id=work_id, model=model[:120])


def recall(lib, source_text, target_lang='zh-CN', source_lang=None, status_in=('verified', 'human')):
    """The best trusted pair for exactly this sentence, or None. Each use is counted."""
    if source_lang is None:
        source_lang = {'English': 'en', 'Japanese': 'ja'}.get(resolve_language(source_text, 'auto'), 'en')
    rows = lib.all('SELECT * FROM translation_memory WHERE fingerprint=? AND target_lang=? AND source_lang=? AND status IN (%s) '
                   'ORDER BY updated_at DESC' % ','.join('?' * len(status_in)), (fingerprint(source_text), target_lang, source_lang, *status_in))
    if not rows:
        return None
    best = max(rows, key=lambda row: TRUST[row['status']])
    stamp = now()
    lib.update('translation_memory', 'tm_id', best['tm_id'], use_count=best['use_count'] + 1, last_used_at=stamp)
    best.update(use_count=best['use_count'] + 1, last_used_at=stamp)
    return best


def promote(lib, tm_id, status):
    """Make a remembered pair trusted (or reject it). Only promoted pairs are reused."""
    if status not in TRUST:
        raise ValueError('状态无效。')
    lib.update('translation_memory', 'tm_id', tm_id, status=status)
    return lib.one('SELECT * FROM translation_memory WHERE tm_id=?', (tm_id,))


def memory_entries(lib, work_id=None, fandom_id=None, status_in=None, origin=None, limit=200, offset=0, search=None):
    where, params = [], []
    for clause, value in (('work_id=?', work_id), ('fandom_id=?', fandom_id), ('origin=?', origin)):
        if value:
            where.append(clause)
            params.append(value)
    if status_in:
        where.append('status IN (%s)' % ','.join('?' * len(status_in)))
        params += list(status_in)
    if search:
        hits = [row['tm_id'] for row in lib.all(
            "SELECT tm_id FROM translation_memory WHERE source_text LIKE ? OR target_text LIKE ? ORDER BY tm_id LIMIT 2000",
            ('%' + search + '%', '%' + search + '%'))]
        where.append('tm_id IN (%s)' % (','.join('?' * len(hits)) or "''"))
        params += hits
    return lib.all('SELECT * FROM translation_memory ' + ('WHERE ' + ' AND '.join(where) if where else '') +
                   ' ORDER BY tm_id DESC LIMIT ? OFFSET ?', (*params, limit, offset))


def memory_stats(lib):
    return {'total': lib.count('translation_memory'),
            'by_status': {row['status']: row['n'] for row in lib.all('SELECT status, COUNT(*) AS n FROM translation_memory GROUP BY status')},
            'by_origin': {row['origin']: row['n'] for row in lib.all('SELECT origin, COUNT(*) AS n FROM translation_memory GROUP BY origin')},
            'reused': lib.one('SELECT COALESCE(SUM(use_count), 0) AS n FROM translation_memory')['n']}


# -- correction history ---------------------------------------------------------------------------------
def correct(lib, work_id, action, before_text=None, after_text=None, segment_id=None, reason='', origin='', source_text=None,
            fandom_id=None):
    """Record one edit. A confirmed edit of an existing translation becomes trusted memory."""
    if action not in CORRECTIONS:
        raise ValueError('未知的修改类型。')
    changed = bool(after_text) and (before_text is None or normalize(before_text) != normalize(after_text))
    correction_id = lib.insert('correction_history', work_id=work_id, segment_id=segment_id,
                               fingerprint=fingerprint(source_text if source_text is not None else before_text or ''),
                               action=action, before_text=before_text, after_text=after_text, reason=reason[:1000], origin=origin[:200])
    if action == 'confirm' and changed and source_text:
        remember(lib, source_text, after_text, 'human', status='human', fandom_id=fandom_id, work_id=work_id, segment_id=segment_id)
    from . import reading
    reading.record(lib, work_id, 'corrected', detail={'correction_id': correction_id, 'action': action})
    return correction_id


def corrections(lib, work_id=None, action=None, limit=200, offset=0):
    where, params = [], []
    if work_id:
        where.append('c.work_id=?')
        params.append(work_id)
    if action:
        where.append('c.action=?')
        params.append(action)
    return lib.all('SELECT c.* FROM correction_history c ' + ('WHERE ' + ' AND '.join(where) if where else '') +
                   ' ORDER BY correction_id DESC LIMIT ? OFFSET ?', (*params, limit, offset))


# -- preferences -------------------------------------------------------------------------------------------
def preference_scope(fandom_id=None, work_id=None):
    return 'work:' + str(work_id) if work_id else 'fandom:' + fandom_id if fandom_id else 'global'


def set_preference(lib, scope, category, key, value, fandom_id=None, work_id=None, status='human', origin='user', note=''):
    """State how the reader wants something handled. The same key in the same scope is replaced."""
    if scope not in SCOPES or status not in TRUST:
        raise ValueError('偏好范围或状态无效。')
    category, key = (category or '').strip()[:60], (key or '').strip()[:200]
    if not category or not key:
        raise ValueError('请填写偏好类别和名称。')
    scope_key = preference_scope(fandom_id, work_id)
    # Values are always stored as JSON so that a string, a number and a list read back unchanged.
    values = dict(category=category, key=key, value=dumps(value), status=status, origin=origin[:200], note=note[:1000],
                  fandom_id=fandom_id if scope_key.startswith('fandom:') else None, work_id=work_id if scope_key.startswith('work:') else None)
    existing = lib.one('SELECT pref_id FROM user_preferences WHERE scope=? AND scope_key=? AND category=? AND key=?', (scope, scope_key, category, key))
    if existing:
        lib.update('user_preferences', 'pref_id', existing['pref_id'], **values)
        return existing['pref_id']
    return lib.insert('user_preferences', scope=scope, scope_key=scope_key, **values)


def get_preference(lib, scope, key, category='', fandom_id=None, work_id=None, default=None):
    """The most specific active value: article beats fandom beats global. Rejected values are ignored."""
    seen = set()
    for scope_key in (preference_scope(fandom_id, work_id), preference_scope(fandom_id), 'global'):
        if scope_key in seen:
            continue
        seen.add(scope_key)
        row = lib.one('SELECT value FROM user_preferences WHERE scope=? AND scope_key=? AND key=? ' + ('AND category=? ' if category else '') +
                      'AND status != "rejected" ORDER BY CASE status WHEN "verified" THEN 0 WHEN "human" THEN 1 ELSE 2 END LIMIT 1',
                      (scope, scope_key, key, category) if category else (scope, scope_key, key))
        if row:
            return loads(row['value'], default)
    return default


def preferences(lib, scope=None, category=None, fandom_id=None, work_id=None, applicable_only=False):
    """Active preferences visible from this position, the most specific first and only once per key.
    With nothing to narrow by, applicable_only keeps the global ones: a fandom's rules do not
    apply to a paragraph whose fandom is unknown."""
    where, params = [], []
    for clause, value in (('scope=?', scope), ('category=?', category)):
        if value:
            where.append(clause)
            params.append(value)
    if work_id or fandom_id:
        allowed = list(dict.fromkeys([preference_scope(fandom_id, work_id), preference_scope(fandom_id), 'global']))
        where.append('scope_key IN (%s)' % ','.join('?' * len(allowed)))
        params += allowed
    elif applicable_only:
        where.append("scope_key='global'")
    rows = lib.all('SELECT * FROM user_preferences WHERE ' + (' AND '.join(where + ["status != 'rejected'"]) if where else "status != 'rejected'") +
                   " ORDER BY CASE scope_key WHEN 'global' THEN 0 ELSE 1 END DESC, status", params)
    seen, result = set(), []
    for row in rows:
        row['value'] = loads(row['value'], row['value'])
        if (row['scope'], row['category'], row['key']) not in seen:
            seen.add((row['scope'], row['category'], row['key']))
            result.append(row)
    return result


def remove_preference(lib, pref_id):
    return lib.execute('DELETE FROM user_preferences WHERE pref_id=?', (pref_id,)).rowcount


# -- dynamic retrieval ---------------------------------------------------------------------------------------
def _mention(text, alias):
    """Whole-word match for Latin spellings, plain substring for CJK and kana."""
    if re.search(r'[\u3040-\u30ff\u3400-\u9fff]', alias):
        return alias in text
    return re.search(r'(?<![A-Za-z0-9_])' + re.escape(alias) + r'(?![A-Za-z0-9_])', text, re.I) is not None


def people_in(lib, text, fandom_ids):
    found = {}
    for fandom_id in fandom_ids:
        for row in lib.all('SELECT a.alias, c.character_id, c.canonical_name, c.names FROM character_aliases a JOIN characters c '
                           'ON c.character_id=a.character_id WHERE c.fandom_id=? ORDER BY a.alias_id', (fandom_id,)):
            if row['character_id'] not in found and row['alias'] and _mention(text, row['alias']):
                found[row['character_id']] = {'character_id': row['character_id'], 'canonical_name': row['canonical_name'],
                                              'names': loads(row['names'], {}), 'matched': row['alias']}
    return list(found.values())


def render(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return '；'.join(render(item) for item in value)
    if isinstance(value, dict):
        return '；'.join(f'{key}：{render(item)}' for key, item in value.items())
    return str(value)


def render_notes(terms, memory, preferences, settings, people):
    """Plain lines the translation prompt can carry as context."""
    lines = []
    if terms:
        lines.append('人名与专名译法：' + '；'.join(f"{term['source']}→{term['target']}" for term in terms))
    if people:
        lines.append('出场人物：' + '、'.join(person['canonical_name'] for person in people))
    if preferences:
        lines.append('表达偏好：' + '；'.join(f"{item['category']}｜{render(item['value'])}" for item in preferences))
    if settings:
        lines.append('本文独有设定（AU，不属于原作）：' + '；'.join(
            item['key'] + ('：' + item['value'] if item['value'] else '') for item in settings))
    if memory:
        lines.append('本句已有确认译文可参考：' + memory['target_text'])
    return '\n'.join(lines)


def retrieve(lib, text, fandom_ids=(), work_id=None, segment_id=None, run_id='', log=True):
    """Gather what one paragraph needs, offline: names, trusted pairs, preferences and AU notes."""
    started = time.perf_counter()
    fandom_ids = list(fandom_ids)
    data = glossary(lib, fandom_ids, work_id)
    matched = {}
    for start, end, term in term_matches(text, data):
        matched.setdefault(norm(term['source']), {'source': term['source'], 'matched': text[start:end], 'target': term['target'],
                                                  'status': term['status'], 'scope': term['scope']})
    terms = list(matched.values())
    people = people_in(lib, text, fandom_ids)
    memory = recall(lib, text)
    prefs = preferences(lib, 'translation', fandom_id=fandom_ids[0] if fandom_ids else None, work_id=work_id, applicable_only=True)
    settings = lib.all('SELECT key, value FROM work_settings WHERE work_id=? AND status != "rejected" ORDER BY kind, key', (work_id,)) if work_id else []
    result = {'terms': terms, 'characters': people, 'memory': memory, 'preferences': prefs, 'settings': [item['key'] for item in settings],
              'notes': render_notes(terms, memory, prefs, settings, people), 'offline': True}
    result['counts'] = {kind: len(result[kind]) for kind in ('terms', 'characters', 'preferences', 'settings')}
    result['counts']['memory'] = int(memory is not None)
    if log:
        lib.insert('retrieval_logs', run_id=run_id, work_id=work_id, segment_id=segment_id, fingerprint=fingerprint(text),
                   query=text[:120], kinds=[kind for kind, count in result['counts'].items() if count],
                   results={'terms': [term['source'] for term in terms], 'characters': [person['character_id'] for person in people],
                            'memory': memory['tm_id'] if memory else None, 'preferences': [item['pref_id'] for item in prefs]},
                   result_count=sum(result['counts'].values()), offline=1, duration_ms=int((time.perf_counter() - started) * 1000))
    return result


def snapshot(lib, chapter_id, force=False):
    """Chapter state derived from the source text by rules: who appears, which names matter, the AU notes."""
    chapter = lib.one('SELECT c.*, (SELECT GROUP_CONCAT(fandom_id) FROM work_fandoms WHERE work_id=c.work_id) AS fandoms FROM chapters c '
                      'WHERE chapter_id=?', (chapter_id,))
    if chapter is None:
        raise ValueError('章节不存在。')
    existing = lib.one('SELECT * FROM context_snapshots WHERE chapter_id=? AND source_sha256=?', (chapter_id, chapter['source_sha256']))
    if existing and not force:
        existing['entities'] = loads(existing['entities'], {})
        return existing
    text = ' '.join(row['source'] for row in lib.all('SELECT source FROM segments WHERE chapter_id=? ORDER BY position', (chapter_id,)))
    fandom_ids = [item for item in (chapter['fandoms'] or '').split(',') if item]
    context = retrieve(lib, text, fandom_ids, chapter['work_id'], log=False)
    settings = lib.all('SELECT key FROM work_settings WHERE work_id=? AND kind="au" AND status != "rejected"', (chapter['work_id'],))
    entities = {'characters': context['characters'], 'terms': context['terms']}
    if existing:
        lib.update('context_snapshots','snapshot_id',existing['snapshot_id'],entities=entities,
                   au_notes='；'.join(item['key'] for item in settings),version=existing['version']+1)
        return snapshot(lib,chapter_id)
    snapshot_id = lib.insert(
        'context_snapshots', chapter_id=chapter_id, work_id=chapter['work_id'], source_sha256=chapter['source_sha256'],
        entities=entities, au_notes='；'.join(item['key'] for item in settings), summary='', producer='rules')
    created = lib.one('SELECT * FROM context_snapshots WHERE snapshot_id=?', (snapshot_id,))
    created['entities'] = entities
    return created


# -- translation runs ------------------------------------------------------------------------------------------
def record_run(lib, run_id=None, **fields):
    run_id = run_id or uuid.uuid4().hex
    if lib.one('SELECT 1 AS x FROM translation_runs WHERE run_id=?', (run_id,)):
        lib.update('translation_runs', 'run_id', run_id, **fields)
    else:
        fields.setdefault('started_at', now())
        lib.insert('translation_runs', run_id=run_id, **fields)
    return run_id


def finish_run(lib, run_id, **fields):
    fields.setdefault('finished_at', now())
    return lib.update('translation_runs', 'run_id', run_id, **fields)


def runs(lib, work_id=None, kind=None, limit=100, offset=0):
    where, params = [], []
    for clause, value in (('work_id=?', work_id), ('kind=?', kind)):
        if value:
            where.append(clause)
            params.append(value)
    return lib.all('SELECT * FROM translation_runs ' + ('WHERE ' + ' AND '.join(where) if where else '') +
                   ' ORDER BY started_at DESC LIMIT ? OFFSET ?', (*params, limit, offset))


def fields_from_usage(summary, quality=None):
    """Map one of the engine's usage summaries (and its quality report) onto a run record."""
    usage, quality = summary or {}, quality or {}
    return dict(run_id=usage.get('run_id') or uuid.uuid4().hex,
                kind='local' if usage.get('model') else 'assistant' if quality.get('mode') == 'manual' else 'audit',
                action='translate' if quality.get('mode') != 'preview' else 'preview',
                model=usage.get('model') or '', host=usage.get('host') or '',
                source_lang=quality.get('source_language') or '', target_lang='zh-CN',
                status=usage.get('status') or ('completed' if quality.get('complete') else 'partial'),
                segments_total=quality.get('total_segments'), segments_done=quality.get('translated_segments'),
                model_calls=usage.get('model_calls') or 0,
                prompt_tokens=usage.get('known_prompt_tokens') if usage.get('prompt_tokens') is not None else None,
                generated_tokens=usage.get('known_generated_tokens') if usage.get('generated_tokens') is not None else None,
                calls_unknown_usage=usage.get('calls_with_unknown_usage') or 0,
                params={key: quality[key] for key in ('batch_size', 'literary', 'contextual', 'glossary_terms', 'glossary_sources',
                                                       'cache_hits', 'requests', 'memory_hits', 'final_text', 'date') if key in quality},
                usage_log=usage.get('usage_log') or '', quality_report=json.dumps(quality, ensure_ascii=False)[:20000] if quality else '',
                output_path=quality.get('output') or '', started_at=now())
