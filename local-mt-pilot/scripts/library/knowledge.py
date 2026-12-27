"""Structured knowledge: characters, names with evidence, and on-demand Wiki lookups.

Every record keeps its source, time, language, content hash, status and version. A Wiki
page is untrusted data: only names and a short description are read out of it, nothing in
it is executed or obeyed, and the result stays a suggestion (status machine) until the
user verifies it. Original-canon knowledge lives here; a story's own AU never does.
"""
from __future__ import annotations

import re
import time
from urllib.parse import quote, urlsplit, urlunsplit

from . import ao3, wiki
from .db import dumps, fts_tokens, loads, now, sha256_text

LABELS = {'zh-CN': re.compile(r'^(?:simplified\s+chinese|chinese(?:\s+name)?|中文(?:名称|名)?|简体中文|简体|汉语)(?:\s*名)?(?:\s*[:：])?$', re.I),
          'zh-Hant': re.compile(r'^(?:traditional\s+chinese|繁體中文|繁体|繁體)(?:\s*名)?(?:\s*[:：])?$', re.I),
          'ja': re.compile(r'^(?:japanese(?:\s+name)?|日本語(?:名)?|日文)(?:\s*[:：])?$', re.I),
          'en': re.compile(r'^(?:english(?:\s+name)?|英文)(?:\s*[:：])?$', re.I)}
LANG_LINKS = {'zh': 'zh-CN', 'zh-hans': 'zh-CN', 'zh-cn': 'zh-CN', 'zh-hant': 'zh-Hant', 'zh-tw': 'zh-Hant', 'ja': 'ja', 'en': 'en'}
TRUST = {'verified': 3, 'human': 2, 'machine': 1, 'rejected': 0}
SOURCE_ORDER = {'wiki_zh': 0, 'wiki_ja': 1, 'wiki_en': 2}


# -- characters ---------------------------------------------------------------------------------
def ensure_character(lib, fandom_id, name, lang='', status='machine', is_original=None, origin='ao3'):
    """Get or create the character record for a name; every spelling becomes an alias."""
    from .fandoms import norm, slug
    name = ao3.plain(name)[:120]
    key = norm(name)
    row = lib.one('SELECT c.* FROM character_aliases a JOIN characters c ON c.character_id=a.character_id '
                  'WHERE a.normalized=? AND c.fandom_id=?', (key, fandom_id))
    if row is None:
        base = f'{fandom_id}_{slug(name)}'
        ident, copy = base, 1
        while lib.one('SELECT 1 AS x FROM characters WHERE character_id=?', (ident,)):
            copy += 1
            ident = f'{base}_{copy}'
        lib.insert('characters', character_id=ident, fandom_id=fandom_id, canonical_name=name,
                   names={lang: name} if lang else {}, is_original=int(bool(is_original)), status=status,
                   search_text=fts_tokens(name))
        row = lib.one('SELECT * FROM characters WHERE character_id=?', (ident,))
    if not lib.one('SELECT 1 AS x FROM character_aliases WHERE character_id=? AND normalized=?', (row['character_id'], key)):
        lib.insert('character_aliases', character_id=row['character_id'], alias=name, lang=lang, normalized=key, origin=origin)
    return row


def character(lib, ident):
    row = lib.one('SELECT * FROM characters WHERE character_id=?', (ident,))
    if row is None:
        return None
    row['names'] = loads(row['names'], {})
    row['speech_patterns'] = loads(row['speech_patterns'], [])
    row['is_original'] = bool(row['is_original'])
    row['aliases'] = [item['alias'] for item in lib.all('SELECT alias FROM character_aliases WHERE character_id=? ORDER BY alias_id', (ident,))]
    row['relationships'] = [dict(item, members=loads(item['members'], [])) for item in lib.all(
        'SELECT * FROM relationships WHERE members LIKE ? ORDER BY relationship_id', ('%' + ident + '%',))]
    row['knowledge_sources'] = lib.all('SELECT DISTINCT source_label, source_url, page_title, fetched_at, status FROM knowledge_entries '
                                       'WHERE character_id=? AND status != "rejected" ORDER BY fetched_at DESC', (ident,))
    row['entries'] = entries(lib, character_id=ident)
    return row


def characters(lib, fandom_id=None, query=''):
    """Profiles, optionally filtered by fandom or narrowed by a free-text search."""
    where, params = [], []
    if fandom_id:
        where.append('fandom_id=?')
        params.append(fandom_id)
    if query:
        hits = lib.search('characters', query, limit=200)
        where.append('character_id IN (%s)' % (','.join('?' * len(hits)) or "''"))
        params += hits
    return [character(lib, row['character_id']) for row in lib.all(
        'SELECT character_id FROM characters ' + ('WHERE ' + ' AND '.join(where) if where else '') + ' ORDER BY canonical_name', params)]


def find(lib, name, fandom_id=None):
    """Characters known under this spelling. The same name may exist in several fandoms."""
    from .fandoms import norm
    sql = 'SELECT c.* FROM character_aliases a JOIN characters c ON c.character_id=a.character_id WHERE a.normalized=?'
    rows = lib.all(sql + (' AND c.fandom_id=?' if fandom_id else ''), (norm(name), fandom_id) if fandom_id else (norm(name),))
    return [dict(row, names=loads(row['names'], {}), speech_patterns=loads(row['speech_patterns'], [])) for row in rows]


def set_character(lib, ident, canonical_name=None, names=None, status=None, speech_patterns=None, is_original=None, note=None, verified=False):
    """User edits. Naming a character by hand is a human decision and is recorded as one."""
    row = lib.one('SELECT * FROM characters WHERE character_id=?', (ident,))
    if row is None:
        raise ValueError('人物不存在。')
    values, current = {}, loads(row['names'], {})
    if canonical_name is not None:
        canonical_name = ao3.plain(canonical_name)[:120]
        if not canonical_name:
            raise ValueError('人物名称不能为空。')
        values['canonical_name'], current['zh-CN'] = canonical_name, canonical_name
    if names is not None:
        current.update({lang: ao3.plain(value)[:120] for lang, value in names.items() if ao3.plain(value)})
    values['names'] = current
    if speech_patterns is not None:
        values['speech_patterns'] = [ao3.plain(item)[:200] for item in speech_patterns if ao3.plain(item)][:30]
    if is_original is not None:
        values['is_original'] = int(bool(is_original))
    if note is not None:
        values['note'] = note[:2000]
    if status is not None:
        values['status'] = status
    elif verified:
        values['status'] = 'human'
    values['search_text'] = fts_tokens(' '.join([values.get('canonical_name', row['canonical_name']), *current.values()]))
    lib.update('characters', 'character_id', ident, **values)
    if verified and values.get('canonical_name'):
        record(lib, row['fandom_id'], 'character_name', values['canonical_name'],
               {'names': {lang: [[value, 'user']] for lang, value in current.items()}}, character_id=ident,
               source_label='用户确认', status=values['status'], lang='zh-CN')
    return character(lib, ident)


def add_alias(lib, ident, alias, lang='', origin='user'):
    """Link another spelling to a character. Within one fandom a spelling belongs to one character."""
    from .fandoms import norm
    alias = ao3.plain(alias)[:120]
    key = norm(alias)
    if not key:
        raise ValueError('别名无效。')
    row = lib.one('SELECT * FROM characters WHERE character_id=?', (ident,))
    if row is None:
        raise ValueError('人物不存在。')
    clash = lib.one('SELECT a.character_id FROM character_aliases a JOIN characters c ON c.character_id=a.character_id '
                    'WHERE a.normalized=? AND c.fandom_id=?', (key, row['fandom_id']))
    if clash and clash['character_id'] != ident:
        raise ValueError(f'别名“{alias}”在本作品里已属于人物 {clash["character_id"]}。')
    if not clash:
        lib.insert('character_aliases', character_id=ident, alias=alias, lang=lang, normalized=key, origin=origin)
        lib.update('characters', 'character_id', ident,
                   search_text=fts_tokens(' '.join([row['canonical_name'], *loads(row['names'], {}).values(), alias])))
    return None if clash else True


def link_relationship(lib, fandom_id, kind, member_ids, raw_tag='', label=''):
    if kind not in {'romantic', 'platonic', 'family', 'rival', 'other'}:
        raise ValueError('关系类型无效。')
    members = dumps(sorted(set(member_ids)))
    row = lib.one('SELECT relationship_id FROM relationships WHERE fandom_id=? AND kind=? AND members=?', (fandom_id, kind, members))
    return row['relationship_id'] if row else lib.insert('relationships', fandom_id=fandom_id, kind=kind, members=sorted(set(member_ids)),
                                                         raw_tag=raw_tag[:200], label=label[:200])


# -- knowledge entries -----------------------------------------------------------------------------
def record(lib, fandom_id, category, key, content, character_id=None, status='machine', lang='zh-CN', source_label='',
           source_url='', source_id=None, page_title='', page_revision='', fetched_at=None, note=''):
    """Store one piece of knowledge. Same content is a no-op; different content is a new version
    and every other active record for the same key is reported as a conflict."""
    text = dumps(content) if isinstance(content, (dict, list)) else str(content)
    sha = sha256_text(text)
    scope = (fandom_id, character_id, category, lang, str(key)[:300])
    same = lib.one('SELECT entry_id, status FROM knowledge_entries WHERE fandom_id IS ? AND character_id IS ? AND category=? AND lang=? AND key=? '
                   'AND content_sha256=?', (*scope, sha))
    if same:
        # The same fact seen again from a stronger source raises the existing record's status.
        if TRUST[status] > TRUST[same['status']]:
            lib.update('knowledge_entries', 'entry_id', same['entry_id'], status=status)
            if character_id and category == 'character_name':
                _apply_names(lib, character_id)
        return {'entry_id': same['entry_id'], 'changed': False, 'conflicts': []}
    prior = lib.all('SELECT * FROM knowledge_entries WHERE fandom_id IS ? AND character_id IS ? AND category=? AND lang=? AND key=? '
                    'AND content_sha256 != ? AND status != "rejected" ORDER BY version, entry_id', (*scope, sha))
    conflicts = [{'entry_id': item['entry_id'], 'content': loads(item['content'], item['content']), 'status': item['status'],
                  'source_label': item['source_label'], 'version': item['version']} for item in prior]
    newest = prior[-1] if prior else None
    supersedes = newest['entry_id'] if newest and (TRUST[status] >= TRUST[newest['status']]) else None
    strings = [value for value in re.findall(r'[^\W_][\w\-· ]{1,80}', text)]
    entry_id = lib.insert('knowledge_entries', fandom_id=fandom_id, character_id=character_id, category=category[:60], lang=lang[:16],
                          key=str(key)[:300], content=text, search_text=fts_tokens(' '.join([str(key), *strings])),
                          source_id=source_id, source_label=source_label[:200], source_url=source_url[:1000], page_title=page_title[:300],
                          page_revision=str(page_revision)[:40], content_sha256=sha, fetched_at=fetched_at or now(), status=status,
                          version=(newest['version'] + 1) if newest else 1, supersedes=supersedes, note=note[:2000])
    return {'entry_id': entry_id, 'changed': True, 'conflicts': conflicts}


def entries(lib, fandom_id=None, character_id=None, category=None, status_in=('verified', 'human', 'machine'), key=None):
    where, params = [], []
    for clause, values in (('fandom_id=?', fandom_id), ('character_id=?', character_id), ('category=?', category), ('key=?', key)):
        if values is not None:
            where.append(clause)
            params.append(values)
    if status_in:
        where.append('status IN (%s)' % ','.join('?' * len(status_in)))
        params += list(status_in)
    rows = lib.all('SELECT * FROM knowledge_entries ' + ('WHERE ' + ' AND '.join(where) if where else '') + ' ORDER BY key, version', params)
    return [dict(row, content=loads(row['content'], row['content'])) for row in rows]


def decide(lib, entry_id, status):
    """Promote or reject a record. This is the only way a suggestion becomes trusted."""
    if status not in TRUST:
        raise ValueError('状态无效。')
    lib.update('knowledge_entries', 'entry_id', entry_id, status=status)
    row = lib.one('SELECT * FROM knowledge_entries WHERE entry_id=?', (entry_id,))
    if row and row['character_id'] and row['category'] == 'character_name':
        _apply_names(lib, row['character_id'])
    return dict(row, content=loads(row['content'], {})) if row else None


def _first_name(value):
    """Records keep names as [[name, origin], …] with their evidence; a bare string is accepted too."""
    while isinstance(value, list):
        value = value[0] if value else ''
    return str(value)


def _apply_names(lib, ident):
    """Recompute a profile's names from its best records. A confirmed name is never replaced
    by a weaker one, and a confirmed record raises the profile's status with it."""
    profile = lib.one('SELECT * FROM characters WHERE character_id=?', (ident,))
    best = {}
    for item in entries(lib, character_id=ident, category='character_name'):
        for lang, value in (item['content'].get('names') or {}).items():
            value = _first_name(value)
            if value and (lang not in best or TRUST[item['status']] > TRUST[best[lang][1]]):
                best[lang] = (value, item['status'])
    names = {**loads(profile['names'], {}), **{lang: value for lang, (value, _) in best.items()}}
    values = dict(names=names, search_text=fts_tokens(' '.join([profile['canonical_name'], *names.values()])))
    trusted = [status for _, status in best.values() if status in {'verified', 'human'}]
    rank = max((TRUST[status] for status in trusted), default=0)
    if rank > TRUST[profile['status']]:
        values['status'] = 'verified' if 'verified' in trusted else 'human'
        if 'zh-CN' in names:
            values['canonical_name'] = names['zh-CN']
    elif profile['status'] == 'machine' and 'zh-CN' in names:
        values['canonical_name'] = names['zh-CN']
    lib.update('characters', 'character_id', ident, **values)


# -- reading a Wiki page -----------------------------------------------------------------------------
def _clean(value):
    value = re.sub(r'<sup\b[^>]*\bclass="[^"]*\breference\b[^"]*"[^>]*>.*?</sup>', '', value or '', flags=re.S)
    value = ao3.split_tag(ao3.plain(value))[0]
    return value[:80].strip()


def extract_names(parsed):
    """Names by language from langlinks and from infobox rows, each with where it came from."""
    found = []
    for link in parsed.get('langlinks') or []:
        lang = LANG_LINKS.get(str(link.get('lang', '')).casefold())
        value = _clean(link.get('title') or link.get('*') or '')
        if lang and value:
            found.append((lang, value, 'langlink'))
    markup = parsed.get('text') if isinstance(parsed.get('text'), str) else (parsed.get('text') or {}).get('*', '')
    rows = []
    for row in ao3.blocks(markup, r'<tr\b', 'tr'):
        heads, cells = ao3.blocks(row, r'<th\b', 'th'), ao3.blocks(row, r'<td\b', 'td')
        if heads and cells:
            rows.append((ao3.plain(heads[0]), cells[0]))
    for box in ao3.blocks(markup, r'<div\b[^>]*\bclass="[^"]*\bpi-data\b[^"]*"', 'div'):
        label = re.search(r'<(\w+)\b[^>]*\bclass="[^"]*\bpi-data-label\b[^"]*"[^>]*>(.*?)</\1>', box, re.S)
        value = re.search(r'<(\w+)\b[^>]*\bclass="[^"]*\bpi-data-value\b[^"]*"[^>]*>(.*?)</\1>', box, re.S)
        if label and value:
            rows.append((ao3.plain(label[2]), value[2]))
    for label, value in rows:
        for lang, pattern in LABELS.items():
            if pattern.match(label.strip()) and re.search(r'[\u3040-\u30ff\u3400-\u9fff A-Za-z]', ao3.plain(value)):
                cleaned = _clean(value)
                if cleaned:
                    found.append((lang, cleaned, 'infobox'))
                break
    names = {}
    for lang, value, origin in found:
        names.setdefault(lang, [])
        if [value, origin] not in names[lang]:
            names[lang].append([value, origin])
    return names


def extract_summary(markup):
    for paragraph in ao3.blocks(markup or '', r'<p\b', 'p'):
        text = re.sub(r'<sup\b[^>]*\bclass="[^"]*\breference\b[^"]*"[^>]*>.*?</sup>', '', paragraph, flags=re.S)
        text = ao3.plain(text)
        if len(text) >= 40:
            return text[:300]
    return ''


def page_url(api_url, title):
    parts = urlsplit(api_url)
    return urlunsplit((parts.scheme, parts.netloc, '/wiki/' + quote(str(title).replace(' ', '_'), safe='()'), '', ''))


def canonical_lang(code):
    """'zh', 'zh-Hans', 'zh-cn' all mean simplified Chinese, so records land in one scope."""
    code = (code or '').strip().lower()
    if code.startswith('zh') and ('hant' in code or 'tw' in code or 'hk' in code):
        return 'zh-Hant'
    return {'zh': 'zh-CN', 'zh-cn': 'zh-CN', 'zh-hans': 'zh-CN', 'zh-hant': 'zh-Hant'}.get(code, code or 'zh-CN')


def default_hint(lib, fandom_id):
    """The fandom's English name narrows searches on general wikis; empty on a fandom's own wiki."""
    from .fandoms import get
    aliases = [alias['alias'] for alias in (get(lib, fandom_id) or {}).get('aliases', [])]
    return next((alias for alias in aliases if alias.isascii() and ' ' in alias and len(alias) > 3), '')


# -- on-demand collection -----------------------------------------------------------------------------
def lookup(lib, fandom_id, name, refresh=False, offline=False, transport=None, hint=None, source_ids=None, sleep=None, clock=None):
    """Find the names of one character on the fandom's registered wikis. Nothing else is fetched."""
    name = ao3.plain(name)[:120]
    if not name:
        raise ValueError('请填写人物名称。')
    profile = ensure_character(lib, fandom_id, name, lang='en' if name.isascii() else '', origin='lookup')
    result = {'character_id': profile['character_id'], 'name': name, 'candidates': [], 'conflicts': [], 'sources': [],
              'errors': [], 'offline': offline, 'requests': 0, 'refreshed': refresh}
    # The same hint every time keeps search responses reusable from the cache.
    hint = default_hint(lib, fandom_id) if hint is None else hint
    sources = [row for row in wiki.sources(lib, fandom_id, enabled_only=True) if row['kind'] in wiki.WIKI_KINDS]
    sources.sort(key=lambda row: SOURCE_ORDER.get(row['kind'], 9))
    if source_ids is not None:
        sources = [row for row in sources if row['source_id'] in source_ids]
    if not sources:
        result['errors'].append('该作品没有启用的 Wiki 来源；可登记来源或手动填写译名。')
        return result
    for source in sources:
        client = wiki.MediaWiki(lib, source, offline=offline, transport=transport, sleep=sleep or time.sleep, clock=clock or time.time)
        try:
            hits = client.search(name, hint).get('query', {}).get('search', [])
            if not hits:
                result['sources'].append({'source_id': source['source_id'], 'label': source['label'], 'status': 'not_found'})
                wiki.mark(lib, source['source_id'])
                continue
            title = hits[0]['title']
            parsed = wiki.fetch_page(lib, source, title, refresh=refresh, client=client)['parse']
            markup = parsed.get('text') if isinstance(parsed.get('text'), str) else (parsed.get('text') or {}).get('*', '')
            names = extract_names(parsed)
            url = page_url(client.url, parsed.get('title', title))
            outcome = record(lib, fandom_id, 'character_name', name, {'names': names, 'summary': extract_summary(markup)},
                             character_id=profile['character_id'], status='machine', lang=canonical_lang(source['language']),
                             source_id=source['source_id'], source_label=source['label'], source_url=url,
                             page_title=parsed.get('title', title), page_revision=parsed.get('revid', ''))
            result['sources'].append({'source_id': source['source_id'], 'label': source['label'], 'status': 'found' if names else 'no_names',
                                      'page_title': parsed.get('title', title), 'url': url, 'changed': outcome['changed']})
            for lang, values in names.items():
                for value, origin in values:
                    result['candidates'].append({'lang': lang, 'name': value, 'origin': origin, 'source': source['label'], 'url': url})
            result['conflicts'] += [dict(item, source=source['label']) for item in outcome['conflicts']]
            wiki.mark(lib, source['source_id'])
        except wiki.WikiError as exc:
            result['errors'].append(f'{source["label"]}：{exc}')
            wiki.mark(lib, source['source_id'], str(exc))
        result['requests'] += client.requests
    if result['candidates']:
        _apply_names(lib, profile['character_id'])
    result['character'] = character(lib, profile['character_id'])
    return result


def collect(lib, fandom_id, names, progress=None, stop_after_failures=3, **kwargs):
    """Look up several names in order. Finished pages stay cached, so an interrupted run resumes."""
    results, failures = [], 0
    for name in names:
        result = lookup(lib, fandom_id, name, **kwargs)
        results.append(result)
        failures = failures + 1 if result['errors'] and not result['candidates'] else 0
        if progress:
            progress(name, result)
        if failures >= stop_after_failures:
            results.append({'name': '', 'errors': ['连续多次未能取得资料，已暂停；稍后可从缓存处继续。'], 'candidates': [], 'stopped': True})
            break
    return results
