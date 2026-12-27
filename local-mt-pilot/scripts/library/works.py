"""The personal fanwork library: works, versions, chapters, segments, tags and settings.

A work is identified by its AO3 work id when it has one and otherwise by the text of its
body. Importing the same text again adds nothing; a changed body becomes a new version.
The fandom link is only archived as a fact once it was certain or the user confirmed it,
and a story's own AU settings live in work_settings, apart from canon knowledge.
"""
from __future__ import annotations

from . import ao3, fandoms, knowledge, reading
from .db import fts_tokens, loads, now
from .fandoms import norm

TAG_KINDS = ('fandom', 'relationship', 'character', 'additional', 'rating', 'warning', 'category')
SORTS = {'updated': 'w.updated_at DESC', 'created': 'w.created_at DESC', 'title': 'w.title COLLATE NOCASE',
         'last_read': 'w.last_read_at DESC', 'favorite': 'w.is_favorite DESC', 'words': 'w.words DESC'}
TRANSLATION_STATUSES = ('none', 'partial', 'complete', 'reviewed')
READING_STATUSES = ('unread', 'reading', 'finished', 'skipped')


# -- helpers ------------------------------------------------------------------------------------
TAG_KEYS = {'fandom': 'fandoms', 'relationship': 'relationships', 'character': 'characters', 'additional': 'additional_tags',
            'rating': 'rating', 'warning': 'warnings', 'category': 'categories'}


def typed_tags(meta):
    """Typed tags in a fixed order, exactly as the source wrote them."""
    for kind in TAG_KINDS:
        for name in meta.get(TAG_KEYS[kind], []):
            yield kind, ao3.plain(name)


def fields_of(document):
    """The works columns for one parsed document. Empty ids become NULL so UNIQUE behaves."""
    meta = document['metadata']
    stem = document['file_name'].rsplit('.', 1)[0]
    return dict(ao3_work_id=meta.get('work_id') or None, title=(meta.get('title') or stem)[:300], author=meta.get('author', '')[:200],
                author_url=meta.get('author_url', '')[:500], source_url=meta.get('url', '')[:500], language=document['language'],
                summary=meta.get('summary', '')[:8000], notes=meta.get('notes', '')[:8000],
                rating=', '.join(meta.get('rating', []))[:100], warnings=meta.get('warnings', []), categories=meta.get('categories', []),
                series=meta.get('series', []), words=meta.get('words'), chapter_count=meta.get('chapter_count') or len(document['chapters']),
                chapter_total=meta.get('chapter_total'), is_complete=meta.get('is_complete'),
                published_at=meta.get('published', '') or '', updated_ao3=meta.get('updated', '') or '',
                metadata_source=document['metadata_source'], raw_metadata=meta.get('raw', {}))


def find(lib, fields, content_sha256):
    """(work_id, existing version) for this document, or (None, None)."""
    if fields['ao3_work_id']:
        row = lib.one('SELECT work_id FROM works WHERE ao3_work_id=?', (fields['ao3_work_id'],))
    else:
        row = lib.one('SELECT work_id FROM work_versions WHERE content_sha256=? ORDER BY version_id LIMIT 1', (content_sha256,))
    if row is None:
        return None, None
    version = lib.one('SELECT * FROM work_versions WHERE work_id=? AND content_sha256=?', (row['work_id'], content_sha256))
    return row['work_id'], version


def _fandom_for(lib, fandom_ids, qualifier):
    """Which of the work's fandoms a '(Example)' qualifier points at."""
    wanted = {norm(name) for name in ao3.fandom_names(qualifier)} if qualifier else set()
    for fandom_id in fandom_ids if wanted and len(fandom_ids) > 1 else []:
        row = fandoms.get(lib, fandom_id)
        if row and ({norm(row['canonical_name'])} | {norm(alias['alias']) for alias in row['aliases']}) & wanted:
            return fandom_id
    return fandom_ids[0] if fandom_ids else ''


def _search_text(lib, work_id):
    work = lib.one('SELECT * FROM works WHERE work_id=?', (work_id,))
    names = [work['title'], work['title_zh'], work['author'], work['summary'][:2000]]
    names += [row['name'] for row in lib.all('SELECT name FROM work_tags WHERE work_id=?', (work_id,))]
    names += [row.get('name', '') for row in loads(work['series'], [])]
    names += [row['canonical_name'] for row in lib.all(
        'SELECT f.canonical_name FROM fandoms f JOIN work_fandoms x ON x.fandom_id=f.fandom_id WHERE x.work_id=?', (work_id,))]
    lib.update('works', 'work_id', work_id, search_text=fts_tokens(' '.join(name for name in names if name)))


# -- writing --------------------------------------------------------------------------------------
def _write_version(lib, work_id, document):
    version_id = lib.insert('work_versions', work_id=work_id, version_no=lib.count('work_versions', 'work_id=?', (work_id,)) + 1,
                            content_sha256=document['content_sha256'], file_sha256=document['file_sha256'],
                            file_name=document['file_name'], format=document['format'], encoding=document.get('encoding', ''),
                            source_path=document['source_path'], raw_metadata=document['metadata'].get('raw', {}),
                            segment_count=document['segment_count'], chapter_count=len(document['chapters']), imported_at=now())
    position = 0
    for index, chapter in enumerate(document['chapters'], 1):
        chapter_id = lib.insert('chapters', version_id=version_id, work_id=work_id, position=index,
                                ao3_chapter=chapter['ao3_chapter'], title=chapter['title'][:300],
                                source_sha256=chapter['source_sha256'], segment_count=len(chapter['segments']))
        for segment in chapter['segments']:
            position += 1
            lib.insert('segments', chapter_id=chapter_id, work_id=work_id, position=position, fingerprint=segment['fingerprint'],
                       source=segment['text'], markup=segment['markup'])
    return version_id


def _write_fandoms(lib, work_id, fandom_ids, status, identification):
    """Replace the link rows. An earlier explicit confirmation survives a re-import."""
    previous = lib.all('SELECT fandom_id, confirmed FROM work_fandoms WHERE work_id=?', (work_id,))
    if previous and {row['fandom_id'] for row in previous} == set(fandom_ids) and all(row['confirmed'] for row in previous):
        status = 'confirmed'
    evidence = {entry['fandom_id']: entry for entry in identification['fandoms']}
    with lib.transaction() as conn:
        conn.execute('DELETE FROM work_fandoms WHERE work_id=?', (work_id,))
    for index, fandom_id in enumerate(fandom_ids):
        entry = evidence.get(fandom_id, {})
        lib.insert('work_fandoms', work_id=work_id, fandom_id=fandom_id, role='primary' if index == 0 else 'crossover',
                   confidence=entry.get('confidence', 1.0), method=entry.get('method', 'user'),
                   confirmed=int(status == 'confirmed'))
    return status


def _write_tags(lib, work_id, meta, tag_map, fandom_ids):
    """Store every raw tag and resolve its links to fandoms, characters and relationships."""
    with lib.transaction() as conn:
        conn.execute('DELETE FROM work_tags WHERE work_id=?', (work_id,))
    characters, relationships, position = {}, [], 0
    occurrences = {}
    for kind, name in typed_tags(meta):
        character_id = None
        if kind == 'character':
            base, qualifier = ao3.split_tag(name)
            target = _fandom_for(lib, fandom_ids, qualifier)
            if target:
                character_id = knowledge.ensure_character(lib, target, base, lang='en' if base.isascii() else '', origin='ao3',
                                                          is_original=bool(fandoms.ORIGINAL.search(base)))['character_id']
                characters[base] = (character_id, target)
        elif kind == 'relationship':
            relationships.append(name)
        # Different AO3 tags (including "/" and "&" relationships) can normalize alike.
        key = kind, norm(name)
        occurrences[key] = occurrences.get(key, 0) + 1
        token = key[1] if occurrences[key] == 1 else f'{key[1]}#{occurrences[key]}'
        lib.insert('work_tags', work_id=work_id, kind=kind, name=name, normalized=token,
                   fandom_id=tag_map.get(name) if kind == 'fandom' else None, character_id=character_id, position=position)
        position += 1
    # Relationships are linked once every member has a record; unknown names are left out.
    for name in relationships:
        parsed = ao3.parse_relationship(name)
        members = [characters[member] for member in parsed['members'] if member in characters]
        if len(members) >= 2:
            knowledge.link_relationship(lib, members[0][1], parsed['kind'], [item[0] for item in members], name)


def _write_settings(lib, work_id, meta):
    """AU and other non-canon tags belong to this story only; user-written settings are kept."""
    lib.execute("DELETE FROM work_settings WHERE work_id=? AND kind='au' AND origin='ao3_tag' AND status='machine'",(work_id,))
    for tag in ao3.au_tags(meta.get('additional_tags', [])):
        if not lib.one('SELECT 1 AS x FROM work_settings WHERE work_id=? AND kind="au" AND key=?', (work_id, tag)):
            lib.insert('work_settings', work_id=work_id, kind='au', key=tag, value='', origin='ao3_tag', status='machine')


def archive(lib, document, confirm=False, selection=None, identification=None):
    """Archive a parsed document. Low-confidence fandom matches wait for the user.

    confirm=True accepts the suggested fandoms; selection={'fandom_ids': [...], 'tag_map': {tag: id}}
    replaces them, and a confirmed AO3 tag is remembered so later works match exactly.
    """
    meta = document['metadata']
    if not document['segment_count']:
        raise ValueError(document['warnings'][0] if document['warnings'] else '没有可归档的正文。')
    identification = identification if identification is not None else fandoms.identify(lib, meta)
    summary = fandoms.summary(lib, meta, document['language'], identification)
    suggested = {result['tag']: result['match']['fandom_id'] for result in identification['tags'] if result['match']}
    if selection:
        fandom_ids = list(dict.fromkeys(selection.get('fandom_ids', [])))
        for fandom_id in fandom_ids:
            if not fandoms.get(lib, fandom_id):
                raise ValueError('作品不存在：' + fandom_id)
        tag_map = {tag: fandom_id for tag, fandom_id in selection.get('tag_map', {}).items() if fandoms.get(lib, fandom_id)}
        for tag, fandom_id in tag_map.items():
            try:
                fandoms.learn_tag(lib, fandom_id, tag)
            except ValueError:
                pass  # the spelling is claimed by another fandom; this work still uses the choice
        status = 'confirmed'
    elif identification['status'] == 'identified' or confirm:
        fandom_ids, tag_map = [entry['fandom_id'] for entry in identification['fandoms']], suggested
        status = 'identified' if identification['status'] == 'identified' else 'confirmed'
    else:
        return {'archived': False, 'pending': True, 'work_id': None, 'identification': identification, 'summary': summary}
    fields = fields_of(document)
    work_id, version = find(lib, fields, document['content_sha256'])
    created, fresh = work_id is None, version is None
    with lib.transaction():
        if created:
            work_id = lib.insert('works', **fields, fandom_status=status, translation_status='none')
        version_id = _write_version(lib, work_id, document) if fresh else version['version_id']
        lib.update('works', 'work_id', work_id, **fields, current_version_id=version_id)
        status = _write_fandoms(lib, work_id, fandom_ids, status, identification)
        _write_tags(lib, work_id, meta, tag_map, fandom_ids)
        _write_settings(lib, work_id, meta)
        lib.update('works', 'work_id', work_id, fandom_status=status)
    _search_text(lib, work_id)
    reading.record(lib, work_id, 'imported', detail={'version_id': version_id, 'new_version': fresh})
    summary = fandoms.summary(lib, meta, document['language'], identification)
    return {'archived': True, 'pending': False, 'work_id': work_id, 'version_id': version_id, 'created': created,
            'new_version': fresh, 'fandom_status': status, 'fandom_ids': fandom_ids, 'segment_count': document['segment_count'],
            'identification': identification, 'summary': summary}


# -- reading ----------------------------------------------------------------------------------------
def get(lib, work_id, version_id=None, offset=0, limit=300):
    """One work with its links, versions, settings and a page of the current version's segments."""
    work = lib.one('SELECT * FROM works WHERE work_id=?', (work_id,))
    if work is None:
        return None
    for key in ('warnings', 'categories', 'series'):
        work[key] = loads(work[key], [])
    work['raw_metadata'] = loads(work['raw_metadata'], {})
    work['is_favorite'] = bool(work['is_favorite'])
    work['fandoms'] = lib.all('SELECT x.fandom_id, x.role, x.confidence, x.method, x.confirmed, f.canonical_name FROM work_fandoms x '
                              'JOIN fandoms f ON f.fandom_id=x.fandom_id WHERE x.work_id=? ORDER BY x.role DESC', (work_id,))
    work['tags'] = lib.all('SELECT t.kind, t.name, t.fandom_id, t.character_id, c.canonical_name AS character_name FROM work_tags t '
                           'LEFT JOIN characters c ON c.character_id=t.character_id WHERE t.work_id=? ORDER BY t.position', (work_id,))
    work['versions'] = lib.all('SELECT * FROM work_versions WHERE work_id=? ORDER BY version_no', (work_id,))
    work['settings'] = lib.all('SELECT * FROM work_settings WHERE work_id=? ORDER BY kind, key', (work_id,))
    version_id = version_id or work['current_version_id']
    work['chapters'] = lib.all('SELECT chapter_id, position, ao3_chapter, title, segment_count FROM chapters WHERE version_id=? '
                               'ORDER BY position', (version_id,)) if version_id else []
    work['segments'] = lib.all('SELECT segment_id, chapter_id, position, fingerprint, source, markup, translation, translation_origin, '
                               'reviewed FROM segments WHERE chapter_id IN (SELECT chapter_id FROM chapters WHERE version_id=?) '
                               'ORDER BY position LIMIT ? OFFSET ?', (version_id, limit, offset)) if version_id else []
    for segment in work['segments']:
        segment['markup'] = loads(segment['markup'], {})
    work['progress'] = progress(lib, work_id, version_id)
    work['events'] = reading.events(lib, work_id=work_id, limit=20)
    return work


def progress(lib, work_id, version_id=None):
    version_id = version_id or (lib.one('SELECT current_version_id FROM works WHERE work_id=?', (work_id,)) or {}).get('current_version_id')
    row = lib.one('SELECT COUNT(*) AS total, SUM(translation IS NOT NULL) AS translated, SUM(reviewed) AS reviewed FROM segments '
                  'WHERE chapter_id IN (SELECT chapter_id FROM chapters WHERE version_id=?)', (version_id,)) if version_id else None
    total, translated = (row['total'], row['translated'] or 0) if row else (0, 0)
    if not total or not translated:
        return 'none'
    reviewed = (row['reviewed'] or 0) == total
    return 'reviewed' if reviewed else 'complete' if translated == total else 'partial'


def refresh_translation_status(lib, work_id):
    """Recompute the work's translation status; finishing a translation is an activity event."""
    work = lib.one('SELECT translation_status, current_version_id FROM works WHERE work_id=?', (work_id,))
    if work is None:
        return None
    status = progress(lib, work_id)
    if status != work['translation_status']:
        lib.update('works', 'work_id', work_id, translation_status=status)
        if status in {'complete', 'reviewed'} and work['translation_status'] not in {'complete', 'reviewed'}:
            reading.record(lib, work_id, 'translated')
    return status


def attach_translation(lib, work_id, version_id, pairs, origin):
    """pairs: one translation per segment of that version, in order; '' or None where there is none."""
    if origin not in {'machine', 'api', 'assistant', 'human'}:
        raise ValueError('译文来源无效。')
    segments = lib.all('SELECT segment_id FROM segments WHERE chapter_id IN (SELECT chapter_id FROM chapters WHERE version_id=?) '
                       'ORDER BY position', (version_id,))
    if len(pairs) != len(segments):
        raise ValueError(f'译文段数（{len(pairs)}）与原文段数（{len(segments)}）不一致，未挂接。')
    with lib.transaction() as conn:
        for segment, text in zip(segments, pairs):
            conn.execute('UPDATE segments SET translation=?, translation_origin=?, reviewed=0 WHERE segment_id=?',
                         ((text or '').strip() or None, origin if (text or '').strip() else None, segment['segment_id']))
    return refresh_translation_status(lib, work_id)


def set_reading(lib, work_id, status, position=None):
    """reading / finished / skipped / unread. Each forward step is recorded as an event."""
    if status not in READING_STATUSES:
        raise ValueError('阅读状态无效。')
    if not lib.one('SELECT 1 AS x FROM works WHERE work_id=?', (work_id,)):
        raise ValueError('文章不存在。')
    values = {'reading_status': status}
    if position is not None:
        values['last_read_position'] = str(position)[:200]
    if status != 'unread':
        values['last_read_at'] = now()
    lib.update('works', 'work_id', work_id, **values)
    if status != 'unread':
        reading.record(lib, work_id, {'reading': 'read_started', 'finished': 'read_finished', 'skipped': 'skipped'}[status], position or '')
    return status


def set_favorite(lib, work_id, value):
    """An explicit favourite. Nothing else in the library sets this flag."""
    value = bool(value)
    lib.update('works', 'work_id', work_id, is_favorite=int(value))
    reading.record(lib, work_id, 'favorited' if value else 'unfavorited')
    return value


def set_title(lib, work_id, title_zh):
    lib.update('works', 'work_id', work_id, title_zh=(title_zh or '').strip()[:300])
    _search_text(lib, work_id)


def set_setting(lib, work_id, kind, key, value, origin='user', status='human', note=''):
    if kind not in {'au', 'original_setting'}:
        raise ValueError('设定类型无效。')
    if not lib.one('SELECT 1 AS x FROM works WHERE work_id=?', (work_id,)):
        raise ValueError('文章不存在。')
    key = (key or '').strip()[:300]
    if not key:
        raise ValueError('请填写设定名称。')
    row = lib.one('SELECT setting_id FROM work_settings WHERE work_id=? AND kind=? AND key=?', (work_id, kind, key))
    if row:
        lib.update('work_settings', 'setting_id', row['setting_id'], value=value, origin=origin, status=status, note=note)
        return row['setting_id']
    return lib.insert('work_settings', work_id=work_id, kind=kind, key=key, value=value, origin=origin, status=status, note=note)


def remove_setting(lib, work_id, setting_id):
    return lib.execute('DELETE FROM work_settings WHERE setting_id=? AND work_id=?', (setting_id, work_id)).rowcount


def remove(lib, work_id):
    """Delete a work with its versions, segments and events. Original files are never touched."""
    with lib.transaction():
        return lib.execute('DELETE FROM works WHERE work_id=?', (work_id,)).rowcount


# -- listing ------------------------------------------------------------------------------------------
def list_works(lib, fandom=None, character=None, relationship=None, author=None, series=None, tag=None, au=None, language=None,
               translation_status=None, reading_status=None, favorite=None, read_since=None, search=None, sort='updated',
               limit=50, offset=0):
    """Filter the library. Text filters match the normalised tag; several statuses may be comma-joined."""
    where, params = ['1=1'], []
    if fandom:
        where.append('w.work_id IN (SELECT work_id FROM work_fandoms WHERE fandom_id=?)')
        params.append(fandom)
    if character:
        found = knowledge.find(lib, character)
        ids = [row['character_id'] for row in found] or [character]
        where.append('w.work_id IN (SELECT work_id FROM work_tags WHERE kind="character" AND character_id IN (%s))' % ','.join('?' * len(ids)))
        params += ids
    for column, value in (('relationship', relationship), ('additional', tag)):
        if value:
            where.append('EXISTS (SELECT 1 FROM work_tags t WHERE t.work_id=w.work_id AND t.kind=? AND t.normalized LIKE ?)')
            params += [column, '%' + norm(value) + '%']
    if author:
        where.append('(w.author LIKE ? OR w.author_url LIKE ?)')
        params += ['%' + author + '%', '%' + author + '%']
    if series:
        where.append('w.series LIKE ?')
        params.append('%' + series + '%')
    if au is not None:
        if au is True or au == '':
            where.append('EXISTS (SELECT 1 FROM work_settings s WHERE s.work_id=w.work_id AND s.kind="au")')
        else:
            where.append('EXISTS (SELECT 1 FROM work_settings s WHERE s.work_id=w.work_id AND s.kind="au" AND s.key LIKE ?)')
            params.append('%' + au + '%')
    if language:
        where.append('w.language=?')
        params.append(language)
    for column, value in (('translation_status', translation_status), ('reading_status', reading_status)):
        if value:
            options = [item for item in str(value).split(',') if item]
            where.append(f'w.{column} IN (%s)' % ','.join('?' * len(options)))
            params += options
    if favorite is not None:
        where.append('w.is_favorite=?')
        params.append(int(bool(favorite)))
    if read_since:
        where.append('w.last_read_at >= ?')
        params.append(read_since)
    if search:
        hits = lib.search('works', search, limit=2000)
        where.append('w.work_id IN (%s)' % (','.join('?' * len(hits)) or "''"))
        params += hits
    clause = ' AND '.join(where)
    total = lib.one('SELECT COUNT(*) AS n FROM works w WHERE ' + clause, params)['n']
    rows = lib.all('SELECT w.* FROM works w WHERE ' + clause + ' ORDER BY ' + SORTS.get(sort, SORTS['updated']) + ' LIMIT ? OFFSET ?',
                   (*params, limit, offset))
    for row in rows:
        row['is_favorite'] = bool(row['is_favorite'])
        row['fandoms'] = [item['canonical_name'] for item in lib.all(
            'SELECT f.canonical_name FROM work_fandoms x JOIN fandoms f ON f.fandom_id=x.fandom_id WHERE x.work_id=? ORDER BY x.role DESC', (row['work_id'],))]
        tags = lib.all('SELECT kind, name FROM work_tags WHERE work_id=? ORDER BY position', (row['work_id'],))
        row['characters'] = [item['name'] for item in tags if item['kind'] == 'character']
        row['relationships'] = [item['name'] for item in tags if item['kind'] == 'relationship']
        row['au'] = [item['key'] for item in lib.all('SELECT key FROM work_settings WHERE work_id=? AND kind="au"', (row['work_id'],))]
    return {'total': total, 'works': rows, 'limit': limit, 'offset': offset}


def stats(lib):
    """Counts behind the library screen. Activity and interest are reported separately."""
    by = lambda column: {row[column]: row['n'] for row in lib.all(f'SELECT {column}, COUNT(*) AS n FROM works GROUP BY {column}')}  # noqa: E731
    return {'works': lib.count('works'), 'favorites': lib.count('works', 'is_favorite=1'),
            'translation_status': by('translation_status'), 'reading_status': by('reading_status'), 'language': by('language'),
            'fandoms': lib.all('SELECT f.fandom_id, f.canonical_name, COUNT(*) AS n FROM work_fandoms x JOIN fandoms f '
                               'ON f.fandom_id=x.fandom_id GROUP BY f.fandom_id ORDER BY n DESC'),
            'versions': lib.count('work_versions'), 'segments': lib.count('segments'),
            'translated_segments': lib.count('segments', 'translation IS NOT NULL'),
            'reading': reading.stats(lib)}
