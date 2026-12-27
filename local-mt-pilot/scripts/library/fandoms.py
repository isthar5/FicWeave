"""Fandom registry and staged identification of a work's fandom(s).

Steps 1-6 are string and evidence rules over the local registry and need no network or
paid API: exact AO3 tag, alias, normalised string, known characters, fuzzy similarity,
then manual confirmation. Step 7 (AI disambiguation) only runs when the user switched it
on, and its result still waits for confirmation. Low confidence is never archived as fact.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from collections import Counter

from . import ao3
from .db import fts_tokens, loads

EXACT, ALIAS, NORMALIZED, CHARACTERS, FUZZY = 'ao3_exact', 'alias', 'normalized', 'characters', 'fuzzy'
FUZZY_FLOOR, FUZZY_MARGIN, SURE = 0.82, 0.06, 0.9
ORIGINAL = re.compile(r'original (?:female |male |non-?binary )?characters?|^ocs?$|原创', re.I)
PRESETS = []
LANGUAGE_NAMES = {'en': '英语', 'ja': '日语', 'zh': '中文'}


def norm(value):
    """Case, punctuation and medium-insensitive form: 'Example (Video Game)' -> 'example'."""
    text = unicodedata.normalize('NFKC', value or '').casefold().strip()
    text = re.sub(r'\s*[\(（][^()（）]*[\)）]\s*$', '', text).strip()
    return re.sub(r'[\W_]+', '', text)


def slug(value):
    """Readable id from the Latin part of a name; '' when the name has none."""
    return re.sub(r'[^a-z0-9]+', '_', unicodedata.normalize('NFKC', value or '').casefold()).strip('_')[:40]


def pick_id(names):
    """First name that yields a readable id, else a stable hash of the first one."""
    for name in names:
        if slug(name):
            return slug(name)
    return 'f_' + format(sum(map(ord, names[0])) * 2654435761 % (1 << 40), 'x')[:10]


# -- registry --------------------------------------------------------------------------------
def get(lib, fandom_id):
    row = lib.one('SELECT * FROM fandoms WHERE fandom_id=?', (fandom_id,))
    if row:
        row['languages'] = loads(row['languages'], [])
        row['aliases'] = lib.all('SELECT alias_id, alias, lang, kind, normalized, origin FROM fandom_aliases WHERE fandom_id=? ORDER BY alias_id',
                                 (fandom_id,))
    return row


def list_fandoms(lib, enabled_only=False):
    rows = lib.all('SELECT * FROM fandoms ' + ('WHERE enabled=1 ' if enabled_only else '') + 'ORDER BY canonical_name')
    counts = {row['fandom_id']: row['n'] for row in lib.all(
        'SELECT fandom_id, COUNT(*) AS n FROM terminology WHERE status != "rejected" GROUP BY fandom_id')}
    for row in rows:
        row['languages'] = loads(row['languages'], [])
        row['terms'] = counts.get(row['fandom_id'], 0)
    return rows


def _refresh_search(lib, fandom_id):
    row = get(lib, fandom_id)
    names = [row['canonical_name'], row['notes'], *[alias['alias'] for alias in row['aliases']]]
    lib.update('fandoms', 'fandom_id', fandom_id, search_text=fts_tokens(' '.join(name for name in names if name)))


def upsert(lib, canonical_name, aliases=(), fandom_id=None, languages=('en', 'zh-CN'), enabled=True, notes='', origin='user'):
    """Create or update a fandom; returns its id. Aliases are added, never removed silently."""
    canonical_name = canonical_name.strip()[:200]
    if not canonical_name:
        raise ValueError('请填写原作名称。')
    fandom_id = fandom_id or pick_id([canonical_name, *aliases])
    if not re.fullmatch(r'[a-z0-9_]{1,40}', fandom_id):
        raise ValueError('作品 ID 只能包含小写字母、数字和下划线。')
    if lib.one('SELECT 1 AS x FROM fandoms WHERE fandom_id=?', (fandom_id,)):
        lib.update('fandoms', 'fandom_id', fandom_id, canonical_name=canonical_name, enabled=int(bool(enabled)),
                   notes=notes[:2000], languages=list(languages))
    else:
        lib.insert('fandoms', fandom_id=fandom_id, canonical_name=canonical_name, enabled=int(bool(enabled)),
                   notes=notes[:2000], languages=list(languages))
    for alias in dict.fromkeys([canonical_name, *aliases]):
        add_alias(lib, fandom_id, alias, origin=origin)
    _refresh_search(lib, fandom_id)
    return fandom_id


def add_alias(lib, fandom_id, alias, kind='name', lang='', origin='user'):
    alias = (alias or '').strip()[:200]
    key = norm(alias)
    if not alias or not key:
        raise ValueError('别名无效。')
    if not lib.one('SELECT 1 AS x FROM fandoms WHERE fandom_id=?', (fandom_id,)):
        raise ValueError('作品不存在。')
    clash = lib.one('SELECT fandom_id FROM fandom_aliases WHERE normalized=? AND fandom_id != ?', (key, fandom_id))
    if clash:
        raise ValueError(f'别名“{alias}”已属于作品 {clash["fandom_id"]}，一个别名只能指向一个作品。')
    existing = lib.one('SELECT alias_id, kind FROM fandom_aliases WHERE normalized=? AND fandom_id=?', (key, fandom_id))
    if existing:
        # The same spelling already leads here; a confirmed AO3 tag is the stronger evidence.
        if kind == 'ao3_tag' and existing['kind'] != 'ao3_tag':
            lib.update('fandom_aliases', 'alias_id', existing['alias_id'], kind='ao3_tag', origin=origin)
        return None
    return lib.insert('fandom_aliases', fandom_id=fandom_id, alias=alias, lang=lang, kind=kind, normalized=key, origin=origin)


def remove_alias(lib, fandom_id, alias_id):
    removed = lib.execute('DELETE FROM fandom_aliases WHERE alias_id=? AND fandom_id=?', (alias_id, fandom_id)).rowcount
    _refresh_search(lib, fandom_id)
    return removed


def set_enabled(lib, fandom_id, enabled):
    return lib.update('fandoms', 'fandom_id', fandom_id, enabled=int(bool(enabled)))


def learn_tag(lib, fandom_id, tag):
    """Remember an AO3 tag the user confirmed for this fandom, so later works match exactly."""
    return add_alias(lib, fandom_id, tag, kind='ao3_tag', origin='ao3')


def seed(lib):
    """Built-in presets, added only when missing. User edits are left alone."""
    from . import wiki
    added = []
    for preset in PRESETS:
        if lib.one('SELECT 1 AS x FROM fandoms WHERE fandom_id=?', (preset['fandom_id'],)):
            continue
        with lib.transaction():
            upsert(lib, preset['canonical_name'], preset['aliases'], preset['fandom_id'], preset['languages'], origin='preset')
            for source in preset.get('sources', []):
                wiki.add_source(lib, preset['fandom_id'], source['kind'], source['label'], source['url'], source['language'])
        added.append(preset['fandom_id'])
    return added


# -- identification -----------------------------------------------------------------------------
def _known(lib, include_disabled=False):
    """Enabled fandoms by id, aliases by literal and by normalised form, and every display name."""
    filter_ = '' if include_disabled else ' WHERE enabled=1'
    fandoms = {row['fandom_id']: row['canonical_name'] for row in lib.all('SELECT fandom_id, canonical_name FROM fandoms' + filter_)}
    index, literal, names = {}, {}, {fandom_id: [canonical] for fandom_id, canonical in fandoms.items()}
    for row in lib.all('SELECT a.fandom_id, a.alias, a.normalized, a.kind FROM fandom_aliases a'
                       + ('' if include_disabled else ' WHERE a.fandom_id IN (SELECT fandom_id FROM fandoms WHERE enabled=1)')):
        if row['fandom_id'] in fandoms:
            index.setdefault(row['normalized'], []).append(row)
            literal.setdefault(row['alias'].casefold().strip(), []).append(row)
            if row['alias'] not in names[row['fandom_id']]:
                names[row['fandom_id']].append(row['alias'])
    return fandoms, index, literal, names


def _character_votes(lib, metadata):
    """One vote per known character name or relationship member, counted per fandom."""
    names = [ao3.split_tag(tag)[0] for tag in metadata.get('characters', [])]
    names += [member for tag in metadata.get('relationships', []) for member in ao3.parse_relationship(tag)['members']]
    votes, seen = Counter(), set()
    for name in names:
        key = norm(name)
        if not key or key in seen or ORIGINAL.search(name):
            continue
        seen.add(key)
        for row in lib.all('SELECT DISTINCT c.fandom_id FROM character_aliases a JOIN characters c ON c.character_id=a.character_id '
                           'WHERE a.normalized=?', (key,)):
            votes[row['fandom_id']] += 1
    return votes


def _leader(votes):
    """The fandom that clearly owns the known characters, or None when the evidence is split."""
    ranked = votes.most_common()
    if not ranked or ranked[0][1] < 2 or (len(ranked) > 1 and ranked[0][1] < 2 * ranked[1][1]):
        return None
    return ranked[0][0]


def _match_tag(lib, tag, fandoms, index, literal, names_by_fandom, votes):
    """The first stage that produces a candidate decides; every candidate it saw is reported."""
    names = ao3.fandom_names(tag)
    candidates = {}

    def entry(fandom_id, score, method, evidence):
        item = candidates.setdefault(fandom_id, {'fandom_id': fandom_id, 'canonical_name': fandoms.get(fandom_id, fandom_id),
                                                 'score': 0.0, 'method': '', 'evidence': []})
        if score > item['score']:
            item.update(score=score, method=method, evidence=[evidence])

    # 1-2: a registered AO3 tag, or an alias written exactly as registered (case aside).
    full = tag.casefold().strip()
    spellings = dict.fromkeys([full, *(name.casefold().strip() for name in names)])
    for spelling in spellings:
        for row in literal.get(spelling, []):
            if spelling == full and row['kind'] == 'ao3_tag':
                entry(row['fandom_id'], 1.0, EXACT, f'{EXACT}:{row["alias"]}')
            else:
                entry(row['fandom_id'], 0.95, ALIAS, f'{ALIAS}:{row["alias"]}')
    # 3: the same name once case, punctuation and medium are ignored.
    for key in dict.fromkeys([norm(tag), *(norm(name) for name in names)]):
        for row in index.get(key, []):
            entry(row['fandom_id'], 0.9, NORMALIZED, f'{NORMALIZED}:{row["alias"]}')
        for fandom_id, canonical in fandoms.items():
            if norm(canonical) == key:
                entry(fandom_id, 0.9, NORMALIZED, f'{NORMALIZED}:{canonical}')
    stage = 'string'
    # 4: the work's known characters point at one fandom.
    if not candidates and _leader(votes) in fandoms:
        entry(_leader(votes), 0.7, CHARACTERS, f'{CHARACTERS}:{votes[_leader(votes)]}')
        stage = CHARACTERS
    # 5: fuzzy similarity against every known name; close rivals make it ambiguous.
    if not candidates:
        pool = set(fandoms) | set(lib.search('fandoms', ' '.join(names), limit=8))
        queries = [norm(name) for name in names]
        ratios = []
        for fandom_id in pool:
            best = max((difflib.SequenceMatcher(None, query, norm(candidate)).ratio()
                        for query in queries for candidate in names_by_fandom.get(fandom_id, []) if norm(candidate)), default=0.0)
            if best >= FUZZY_FLOOR:
                ratios.append((best, fandom_id))
        ratios.sort(reverse=True)
        stage = FUZZY
        for ratio, fandom_id in ratios:
            score = 0.5 + 0.3 * (ratio - FUZZY_FLOOR) / (1 - FUZZY_FLOOR)
            item = {'fandom_id': fandom_id, 'canonical_name': fandoms.get(fandom_id, fandom_id), 'score': round(score, 3),
                    'method': FUZZY, 'evidence': [f'{FUZZY}:{ratio:.2f}']}
            if len(ratios) > 1 and ratios[0][0] - ratio <= FUZZY_MARGIN:
                item['ambiguous'] = True
            candidates[fandom_id] = item
    ranked = sorted(candidates.values(), key=lambda item: (-item['score'], item['fandom_id']))
    best = next((item for item in ranked if not item.get('ambiguous')), None)
    return {'tag': tag, 'names': names, 'match': best, 'stage': stage if best else '', 'candidates': ranked}


def identify(lib, metadata, options=None):
    """Staged matching over the AO3 fandom tags of one work. Nothing is written."""
    options = options or {}
    fandoms, index, literal, names_by_fandom = _known(lib, options.get('include_disabled', False))
    votes = _character_votes(lib, metadata)
    tags = metadata.get('fandoms') or []
    results = [_match_tag(lib, tag, fandoms, index, literal, names_by_fandom, votes) for tag in tags]
    if options.get('ai'):
        # 7: user-enabled AI disambiguation. It ranks, the user still confirms.
        for result in results:
            if result['match'] is None and result['candidates'] and options.get('ai_hook'):
                choice = options['ai_hook'](result['tag'], [item['canonical_name'] for item in result['candidates']])
                picked = next((item for item in result['candidates'] if item['canonical_name'] == choice), None)
                if picked:
                    picked.update(score=min(picked['score'], 0.6), method='ai', evidence=[f'ai:{choice}'])
                    result['match'] = picked
    matched = [result['match'] for result in results if result['match']]
    if not tags or not matched:
        status = 'unidentified'
    elif len(matched) == len(results) and all(item['score'] >= SURE for item in matched):
        status = 'identified'
    else:
        status = 'needs_confirmation'
    return {'status': status,
            'fandoms': [{'fandom_id': item['fandom_id'], 'canonical_name': item['canonical_name'], 'confidence': item['score'],
                         'method': item['method'], 'role': 'primary' if position == 0 else 'crossover', 'evidence': item['evidence']}
                        for position, item in enumerate(matched)],
            'tags': results, 'unknown_tags': [result['tag'] for result in results if result['match'] is None],
            'ai_offered': bool(options.get('ai'))}


# -- what the identification screen shows ---------------------------------------------------------
def summary(lib, metadata, language='en', identification=None):
    """The '文章识别结果' panel: what is known and what is missing, before anything is archived."""
    identification = identification if identification is not None else identify(lib, metadata)
    fandom_ids = [entry['fandom_id'] for entry in identification['fandoms']]
    marks = ','.join('?' * len(fandom_ids))
    characters, missing = [], []
    if fandom_ids:
        terms = {}
        for term in lib.all(f"SELECT source, target, status FROM terminology WHERE scope='fandom' AND fandom_id IN ({marks}) "
                            'AND status != "rejected"', fandom_ids):
            terms.setdefault(norm(term['source']), []).append(term)
        for tag in metadata.get('characters', []):
            name, _ = ao3.split_tag(tag)
            found = sorted(terms.get(norm(name), []), key=lambda term: (term['status'] != 'verified', term['status'] != 'human'))
            if found:
                characters.append(found[0]['target'])
            else:
                characters.append(name + ('（原创）' if ORIGINAL.search(name) else ''))
                if not ORIGINAL.search(name):
                    missing.append(f'人物译名：{name}')
        counts = lib.all('SELECT f.fandom_id, '
                         '(SELECT COUNT(*) FROM characters c WHERE c.fandom_id=f.fandom_id) AS characters, '
                         '(SELECT COUNT(*) FROM knowledge_entries k WHERE k.fandom_id=f.fandom_id AND k.status IN ("verified","human")) AS knowledge, '
                         '(SELECT COUNT(*) FROM translation_memory t WHERE t.fandom_id=f.fandom_id AND t.status IN ("verified","human")) AS memory, '
                         '(SELECT COUNT(*) FROM wiki_sources w WHERE w.fandom_id=f.fandom_id AND w.enabled=1) AS sources '
                         f'FROM fandoms f WHERE f.fandom_id IN ({marks})', fandom_ids)
    else:
        counts = []
        missing += ['原作未识别']
        characters += [ao3.split_tag(tag)[0] + ('（原创）' if ORIGINAL.search(ao3.split_tag(tag)[0]) else '') for tag in metadata.get('characters', [])]
    for row in counts:
        if not row['sources']:
            missing.append(f'未登记 Wiki 来源：{row["fandom_id"]}')
    knowledge = sum(row['knowledge'] + row['characters'] for row in counts)
    return {'status': identification['status'],
            'fandom': '、'.join(entry['canonical_name'] for entry in identification['fandoms']) or '未识别',
            'fandom_ids': fandom_ids, 'language': language, 'language_name': LANGUAGE_NAMES.get(language, language),
            'characters': list(dict.fromkeys(characters)), 'relationships': list(metadata.get('relationships', [])),
            'au': ao3.au_tags(metadata.get('additional_tags', [])),
            'knowledge': '已匹配' if knowledge else '缺失', 'memory': '可用' if any(row['memory'] for row in counts) else '无',
            'missing': missing, 'candidates': identification['tags'], 'unknown_tags': identification['unknown_tags'],
            'ai_offered': identification['ai_offered']}
