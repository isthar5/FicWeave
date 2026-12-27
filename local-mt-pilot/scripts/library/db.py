"""library.sqlite3: versioned schema, migrations, backups, restore and integrity checks.

Only the standard library is used. Every migration is one transaction; an existing
database is backed up before it is migrated, and foreign database files are refused.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .paths import ensure_layout

SCHEMA_VERSION = 1
# table -> (integer rowid used by FTS5, key the rest of the code refers to)
FTS_TABLES = {'fandoms': ('fid', 'fandom_id'), 'characters': ('cid', 'character_id'),
              'knowledge_entries': ('entry_id', 'entry_id'), 'works': ('work_id', 'work_id'),
              'terminology': ('term_id', 'term_id')}
CJK = '\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff'
CJK_RUN = re.compile('[' + CJK + ']+|[^\\s' + CJK + ']+')
CJK_CHAR = re.compile('[' + CJK + ']')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def digest(value):
    """Stable hash of JSON-serialisable data (same recipe as the existing scripts)."""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()


def sha256_text(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def normalize(text):
    """Whitespace-collapsed NFKC text with formatting tokens removed; basis of fingerprints."""
    text = unicodedata.normalize('NFKC', re.sub(r'⟦\d+⟧', '', text or ''))
    return re.sub(r'\s+', ' ', text).strip()


def fingerprint(text):
    return sha256_text(normalize(text))


def fts_tokens(text):
    """Space-separate CJK so unicode61 indexes single characters; keep other words intact.

    "示例 Dr. Example" -> "示 例 Dr. Example". Queries go through the same transform, so a
    Chinese name matches as an exact run of characters.
    """
    return ' '.join(' '.join(run) if CJK_CHAR.match(run) else run
                    for run in CJK_RUN.findall(unicodedata.normalize('NFKC', text or '')))


def fts_query(text):
    """Turn free text into a safe FTS5 phrase query, or '' when nothing searchable remains."""
    tokens = re.findall(r'[^\W_]+', fts_tokens(text))
    return ' '.join('"' + token + '"' for token in tokens[:24])


def loads(value, default):
    if value is None or value == '':
        return default
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


STATUS = "status TEXT NOT NULL DEFAULT 'machine' CHECK (status IN ('verified','human','machine','rejected'))"
TIMES = 'created_at TEXT NOT NULL, updated_at TEXT NOT NULL'


def fts_triggers(table, key):
    """Self-contained FTS5 index over <table>.search_text, kept in sync by triggers.

    The index keeps its own copy of the text so that check() can compare it row by row
    with the content table; external-content indexes hide exactly that kind of drift.
    """
    return f'''
CREATE VIRTUAL TABLE {table}_fts USING fts5(search_text, tokenize='unicode61');
CREATE TRIGGER {table}_fts_insert AFTER INSERT ON {table} BEGIN
  INSERT INTO {table}_fts(rowid, search_text) VALUES (new.{key}, new.search_text); END;
CREATE TRIGGER {table}_fts_delete AFTER DELETE ON {table} BEGIN
  DELETE FROM {table}_fts WHERE rowid = old.{key}; END;
CREATE TRIGGER {table}_fts_update AFTER UPDATE OF search_text ON {table} BEGIN
  DELETE FROM {table}_fts WHERE rowid = old.{key};
  INSERT INTO {table}_fts(rowid, search_text) VALUES (new.{key}, new.search_text); END;'''


MIGRATIONS = {1: f'''
CREATE TABLE schema_migrations (
  version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);

-- 作品注册中心
CREATE TABLE fandoms (
  fid INTEGER PRIMARY KEY, fandom_id TEXT NOT NULL UNIQUE, canonical_name TEXT NOT NULL,
  languages TEXT NOT NULL DEFAULT '[]', enabled INTEGER NOT NULL DEFAULT 1, notes TEXT NOT NULL DEFAULT '',
  search_text TEXT NOT NULL DEFAULT '', {TIMES});

CREATE TABLE fandom_aliases (
  alias_id INTEGER PRIMARY KEY, fandom_id TEXT NOT NULL REFERENCES fandoms(fandom_id) ON DELETE CASCADE,
  alias TEXT NOT NULL, lang TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'name',
  normalized TEXT NOT NULL, origin TEXT NOT NULL DEFAULT 'user',
  UNIQUE(fandom_id, normalized));
CREATE INDEX fandom_aliases_norm ON fandom_aliases(normalized);

CREATE TABLE wiki_sources (
  source_id INTEGER PRIMARY KEY, fandom_id TEXT NOT NULL REFERENCES fandoms(fandom_id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('official','wiki_zh','wiki_en','wiki_ja','local_markdown','local_json','manual')),
  label TEXT NOT NULL, url TEXT NOT NULL DEFAULT '', language TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1, min_interval_ms INTEGER NOT NULL DEFAULT 1500,
  cache_ttl_days INTEGER NOT NULL DEFAULT 30, note TEXT NOT NULL DEFAULT '',
  last_synced_at TEXT, last_error TEXT, {TIMES});
CREATE UNIQUE INDEX wiki_sources_unique ON wiki_sources(fandom_id, kind, url);

CREATE TABLE characters (
  cid INTEGER PRIMARY KEY, character_id TEXT NOT NULL UNIQUE,
  fandom_id TEXT NOT NULL REFERENCES fandoms(fandom_id) ON DELETE CASCADE,
  canonical_name TEXT NOT NULL, names TEXT NOT NULL DEFAULT '{{}}', is_original INTEGER NOT NULL DEFAULT 0,
  speech_patterns TEXT NOT NULL DEFAULT '[]', {STATUS}, note TEXT NOT NULL DEFAULT '',
  search_text TEXT NOT NULL DEFAULT '', {TIMES});

CREATE TABLE character_aliases (
  alias_id INTEGER PRIMARY KEY, character_id TEXT NOT NULL REFERENCES characters(character_id) ON DELETE CASCADE,
  alias TEXT NOT NULL, lang TEXT NOT NULL DEFAULT '', normalized TEXT NOT NULL,
  origin TEXT NOT NULL DEFAULT 'user', UNIQUE(character_id, normalized));
CREATE INDEX character_aliases_norm ON character_aliases(normalized);

CREATE TABLE relationships (
  relationship_id INTEGER PRIMARY KEY, fandom_id TEXT NOT NULL REFERENCES fandoms(fandom_id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('romantic','platonic','family','rival','other')),
  members TEXT NOT NULL, raw_tag TEXT NOT NULL DEFAULT '', label TEXT NOT NULL DEFAULT '',
  UNIQUE(fandom_id, kind, members));

-- 结构化知识：原作设定。文章独有设定放 work_settings，两者不混用
CREATE TABLE knowledge_entries (
  entry_id INTEGER PRIMARY KEY, fandom_id TEXT REFERENCES fandoms(fandom_id) ON DELETE CASCADE,
  character_id TEXT REFERENCES characters(character_id) ON DELETE SET NULL,
  category TEXT NOT NULL, lang TEXT NOT NULL DEFAULT 'zh-CN', key TEXT NOT NULL, content TEXT NOT NULL,
  search_text TEXT NOT NULL DEFAULT '', source_id INTEGER REFERENCES wiki_sources(source_id) ON DELETE SET NULL,
  source_label TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL DEFAULT '',
  page_title TEXT NOT NULL DEFAULT '', page_revision TEXT NOT NULL DEFAULT '',
  content_sha256 TEXT NOT NULL, fetched_at TEXT NOT NULL, {STATUS},
  version INTEGER NOT NULL DEFAULT 1, supersedes INTEGER REFERENCES knowledge_entries(entry_id) ON DELETE SET NULL,
  note TEXT NOT NULL DEFAULT '', {TIMES});
CREATE UNIQUE INDEX knowledge_unique ON knowledge_entries(
  COALESCE(fandom_id,''), COALESCE(character_id,''), category, lang, key, content_sha256);
CREATE INDEX knowledge_fandom ON knowledge_entries(fandom_id, category, status);

-- 个人同人文图书馆
CREATE TABLE works (
  work_id INTEGER PRIMARY KEY, ao3_work_id TEXT UNIQUE, title TEXT NOT NULL, title_zh TEXT NOT NULL DEFAULT '',
  author TEXT NOT NULL DEFAULT '', author_url TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL DEFAULT '',
  language TEXT NOT NULL DEFAULT 'en', summary TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
  rating TEXT NOT NULL DEFAULT '', warnings TEXT NOT NULL DEFAULT '[]', categories TEXT NOT NULL DEFAULT '[]',
  series TEXT NOT NULL DEFAULT '[]', words INTEGER, chapter_count INTEGER NOT NULL DEFAULT 0,
  chapter_total INTEGER, is_complete INTEGER, published_at TEXT NOT NULL DEFAULT '',
  updated_ao3 TEXT NOT NULL DEFAULT '',
  current_version_id INTEGER REFERENCES work_versions(version_id) ON DELETE SET NULL,
  fandom_status TEXT NOT NULL DEFAULT 'unidentified'
    CHECK (fandom_status IN ('identified','confirmed','needs_confirmation','unidentified')),
  translation_status TEXT NOT NULL DEFAULT 'none'
    CHECK (translation_status IN ('none','partial','complete','reviewed')),
  reading_status TEXT NOT NULL DEFAULT 'unread' CHECK (reading_status IN ('unread','reading','finished','skipped')),
  is_favorite INTEGER NOT NULL DEFAULT 0, last_read_at TEXT, last_read_position TEXT NOT NULL DEFAULT '',
  metadata_source TEXT NOT NULL DEFAULT 'none', raw_metadata TEXT NOT NULL DEFAULT '{{}}',
  search_text TEXT NOT NULL DEFAULT '', {TIMES});

CREATE TABLE work_versions (
  version_id INTEGER PRIMARY KEY, work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
  version_no INTEGER NOT NULL, content_sha256 TEXT NOT NULL, file_sha256 TEXT NOT NULL,
  file_name TEXT NOT NULL, format TEXT NOT NULL, encoding TEXT NOT NULL DEFAULT '',
  source_path TEXT NOT NULL, raw_metadata TEXT NOT NULL DEFAULT '{{}}',
  segment_count INTEGER NOT NULL DEFAULT 0, chapter_count INTEGER NOT NULL DEFAULT 0,
  imported_at TEXT NOT NULL, UNIQUE(work_id, content_sha256), UNIQUE(work_id, version_no));
CREATE INDEX work_versions_content ON work_versions(content_sha256);

CREATE TABLE work_fandoms (
  work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
  fandom_id TEXT NOT NULL REFERENCES fandoms(fandom_id) ON DELETE CASCADE,
  role TEXT NOT NULL DEFAULT 'primary' CHECK (role IN ('primary','crossover')),
  confidence REAL NOT NULL, method TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(work_id, fandom_id));

CREATE TABLE work_tags (
  tag_id INTEGER PRIMARY KEY, work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('fandom','relationship','character','additional','rating','warning','category')),
  name TEXT NOT NULL, normalized TEXT NOT NULL,
  fandom_id TEXT REFERENCES fandoms(fandom_id) ON DELETE SET NULL,
  character_id TEXT REFERENCES characters(character_id) ON DELETE SET NULL,
  position INTEGER NOT NULL, UNIQUE(work_id, kind, normalized));
CREATE INDEX work_tags_norm ON work_tags(kind, normalized);

-- 文章独有世界观与 AU；原作设定只在 knowledge_entries
CREATE TABLE work_settings (
  setting_id INTEGER PRIMARY KEY, work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('au','original_setting')), key TEXT NOT NULL, value TEXT NOT NULL,
  origin TEXT NOT NULL DEFAULT 'ao3_tag', {STATUS}, note TEXT NOT NULL DEFAULT '', {TIMES},
  UNIQUE(work_id, kind, key));

CREATE TABLE chapters (
  chapter_id INTEGER PRIMARY KEY, version_id INTEGER NOT NULL REFERENCES work_versions(version_id) ON DELETE CASCADE,
  work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE, position INTEGER NOT NULL,
  ao3_chapter INTEGER, title TEXT NOT NULL DEFAULT '', source_sha256 TEXT NOT NULL DEFAULT '',
  segment_count INTEGER NOT NULL DEFAULT 0, UNIQUE(version_id, position));

CREATE TABLE segments (
  segment_id INTEGER PRIMARY KEY,
  chapter_id INTEGER NOT NULL REFERENCES chapters(chapter_id) ON DELETE CASCADE,
  work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE, position INTEGER NOT NULL,
  fingerprint TEXT NOT NULL, source TEXT NOT NULL, markup TEXT NOT NULL DEFAULT '{{}}', translation TEXT,
  translation_origin TEXT CHECK (translation_origin IN ('machine','api','assistant','human')),
  reviewed INTEGER NOT NULL DEFAULT 0, UNIQUE(chapter_id, position));
CREATE INDEX segments_fingerprint ON segments(fingerprint);
CREATE INDEX segments_work ON segments(work_id);

-- 分层术语：global / fandom / article 三层，文章层覆盖原作层
CREATE TABLE terminology (
  term_id INTEGER PRIMARY KEY, scope TEXT NOT NULL CHECK (scope IN ('global','fandom','article')),
  scope_key TEXT NOT NULL, fandom_id TEXT REFERENCES fandoms(fandom_id) ON DELETE CASCADE,
  work_id INTEGER REFERENCES works(work_id) ON DELETE CASCADE,
  source_lang TEXT NOT NULL DEFAULT 'en', target_lang TEXT NOT NULL DEFAULT 'zh-CN',
  source TEXT NOT NULL, source_norm TEXT NOT NULL, target TEXT NOT NULL,
  aliases TEXT NOT NULL DEFAULT '[]', wrong_targets TEXT NOT NULL DEFAULT '[]',
  kind TEXT NOT NULL DEFAULT '', case_sensitive INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '',
  {STATUS}, origin TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL DEFAULT '',
  search_text TEXT NOT NULL DEFAULT '', {TIMES});
CREATE UNIQUE INDEX terminology_unique ON terminology(scope_key, target_lang, source_lang, source_norm);
CREATE INDEX terminology_fandom ON terminology(fandom_id, status);

-- 翻译记忆：历史译文句对。缓存不自动进入这里；未经确认前 status 是 machine
CREATE TABLE translation_memory (
  tm_id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL,
  source_lang TEXT NOT NULL DEFAULT 'en', target_lang TEXT NOT NULL DEFAULT 'zh-CN',
  source_text TEXT NOT NULL, target_text TEXT NOT NULL, target_sha256 TEXT NOT NULL,
  origin TEXT NOT NULL CHECK (origin IN ('human','api','machine','assistant','import')), {STATUS},
  fandom_id TEXT REFERENCES fandoms(fandom_id) ON DELETE SET NULL,
  work_id INTEGER REFERENCES works(work_id) ON DELETE SET NULL, model TEXT NOT NULL DEFAULT '',
  use_count INTEGER NOT NULL DEFAULT 0, last_used_at TEXT, {TIMES});
CREATE INDEX tm_fingerprint ON translation_memory(fingerprint, target_lang);
CREATE UNIQUE INDEX tm_unique ON translation_memory(fingerprint, target_lang, source_lang, target_sha256, origin);

CREATE TABLE correction_history (
  correction_id INTEGER PRIMARY KEY, work_id INTEGER REFERENCES works(work_id) ON DELETE CASCADE,
  segment_id INTEGER REFERENCES segments(segment_id) ON DELETE SET NULL, fingerprint TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL, before_text TEXT, after_text TEXT,
  reason TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE INDEX corrections_work ON correction_history(work_id);

-- 翻译偏好与阅读偏好分属两个 scope，互不推导
CREATE TABLE user_preferences (
  pref_id INTEGER PRIMARY KEY, scope TEXT NOT NULL CHECK (scope IN ('translation','reading')),
  category TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, scope_key TEXT NOT NULL DEFAULT 'global',
  fandom_id TEXT REFERENCES fandoms(fandom_id) ON DELETE CASCADE,
  work_id INTEGER REFERENCES works(work_id) ON DELETE CASCADE,
  {STATUS}, origin TEXT NOT NULL DEFAULT 'user', note TEXT NOT NULL DEFAULT '', {TIMES});
CREATE UNIQUE INDEX preferences_unique ON user_preferences(scope, scope_key, category, key);

CREATE TABLE reading_events (
  event_id INTEGER PRIMARY KEY, work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
  event TEXT NOT NULL CHECK (event IN ('imported','translated','read_started','read_finished','favorited',
                                       'unfavorited','skipped','corrected')),
  position TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '{{}}', created_at TEXT NOT NULL);
CREATE INDEX reading_events_work ON reading_events(work_id, event);

CREATE TABLE context_snapshots (
  snapshot_id INTEGER PRIMARY KEY, chapter_id INTEGER NOT NULL REFERENCES chapters(chapter_id) ON DELETE CASCADE,
  work_id INTEGER NOT NULL REFERENCES works(work_id) ON DELETE CASCADE, source_sha256 TEXT NOT NULL,
  entities TEXT NOT NULL DEFAULT '{{}}', au_notes TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
  producer TEXT NOT NULL DEFAULT 'rules', version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
  UNIQUE(chapter_id, source_sha256));

CREATE TABLE translation_runs (
  run_id TEXT PRIMARY KEY, work_id INTEGER REFERENCES works(work_id) ON DELETE SET NULL,
  version_id INTEGER REFERENCES work_versions(version_id) ON DELETE SET NULL,
  kind TEXT NOT NULL CHECK (kind IN ('local','api','assistant','audit')), action TEXT NOT NULL DEFAULT 'translate',
  model TEXT NOT NULL DEFAULT '', host TEXT NOT NULL DEFAULT '', source_lang TEXT NOT NULL DEFAULT '',
  target_lang TEXT NOT NULL DEFAULT 'zh-CN', status TEXT NOT NULL DEFAULT '',
  segments_total INTEGER, segments_done INTEGER, model_calls INTEGER NOT NULL DEFAULT 0,
  prompt_tokens INTEGER, generated_tokens INTEGER, calls_unknown_usage INTEGER NOT NULL DEFAULT 0,
  api_prompt_tokens INTEGER, api_completion_tokens INTEGER, params TEXT NOT NULL DEFAULT '{{}}',
  usage_log TEXT NOT NULL DEFAULT '', quality_report TEXT NOT NULL DEFAULT '', output_path TEXT NOT NULL DEFAULT '',
  started_at TEXT NOT NULL, finished_at TEXT);

CREATE TABLE retrieval_logs (
  log_id INTEGER PRIMARY KEY, run_id TEXT NOT NULL DEFAULT '',
  work_id INTEGER REFERENCES works(work_id) ON DELETE SET NULL,
  segment_id INTEGER REFERENCES segments(segment_id) ON DELETE SET NULL, fingerprint TEXT NOT NULL DEFAULT '',
  query TEXT NOT NULL, kinds TEXT NOT NULL DEFAULT '[]', results TEXT NOT NULL DEFAULT '[]',
  result_count INTEGER NOT NULL DEFAULT 0, offline INTEGER NOT NULL DEFAULT 1,
  duration_ms INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);

-- 按需采集的页面索引；页面原文保存在 wiki-cache/，有效期内不重复下载
CREATE TABLE wiki_pages (
  page_key TEXT PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES wiki_sources(source_id) ON DELETE CASCADE,
  page_title TEXT NOT NULL, lang TEXT NOT NULL DEFAULT '', file_path TEXT NOT NULL,
  content_sha256 TEXT NOT NULL, fetched_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'fetched' CHECK (status IN ('fetched','stale','failed')), error TEXT NOT NULL DEFAULT '');
CREATE INDEX wiki_pages_title ON wiki_pages(page_title);

{fts_triggers('fandoms', 'fid')}
{fts_triggers('characters', 'cid')}
{fts_triggers('knowledge_entries', 'entry_id')}
{fts_triggers('works', 'work_id')}
{fts_triggers('terminology', 'term_id')}
'''}


def connect(path, create=True):
    path = Path(path)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.is_file():
        raise FileNotFoundError('找不到数据库：' + str(path))
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=30000')
    if not any(option.startswith('ENABLE_FTS5') for option, in conn.execute('PRAGMA compile_options')):
        conn.close()
        raise RuntimeError('当前 Python 的 SQLite 不支持 FTS5，无法建立知识库。')
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    return conn


def connect_readonly(path):
    """Open any SQLite file without writing to it; legacy databases are only ever read this way."""
    conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


class Library:
    def __init__(self, root=None, create=True):
        from .paths import data_root
        self.root = data_root(root) if create or root is None else Path(root)
        self.path = self.root / 'library.sqlite3'
        if create:
            ensure_layout(self.root)
        self.lock = threading.RLock()
        self.depth = 0
        self.columns = {}
        self.conn = connect(self.path, create)
        try:
            self.migrated = self.migrate()
        except Exception:
            self.conn.close()
            raise

    # -- transactions -------------------------------------------------------------------
    @contextmanager
    def transaction(self):
        """BEGIN IMMEDIATE … COMMIT. Nested uses join the outer transaction."""
        with self.lock:
            outermost = self.depth == 0
            if outermost:
                self.conn.execute('BEGIN IMMEDIATE')
            self.depth += 1
            try:
                yield self.conn
            except BaseException:
                self.depth -= 1
                if outermost:
                    self.conn.execute('ROLLBACK')
                raise
            self.depth -= 1
            if outermost:
                self.conn.execute('COMMIT')

    def execute(self, sql, params=()):
        with self.lock:
            return self.conn.execute(sql, params)

    def one(self, sql, params=()):
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def all(self, sql, params=()):
        with self.lock:
            return [dict(row) for row in self.conn.execute(sql, params)]

    def _column_names(self, table):
        if table not in self.columns:
            self.columns[table] = [row[1] for row in self.conn.execute(f'PRAGMA table_info({table})')]
        return self.columns[table]

    def insert(self, table, **values):
        """Insert a row, filling the timestamps the table actually has. Returns lastrowid."""
        columns = self._column_names(table)
        values = {key: dumps(value) if isinstance(value, (dict, list)) else value for key, value in values.items()}
        unknown = set(values) - set(columns)
        if unknown:
            raise ValueError(f'{table} 没有字段：{", ".join(sorted(unknown))}')
        if 'created_at' in columns:
            values.setdefault('created_at', now())
        if 'updated_at' in columns:
            values.setdefault('updated_at', values.get('created_at', now()))
        with self.transaction() as conn:
            cursor = conn.execute(f'INSERT INTO {table} ({", ".join(values)}) VALUES ({", ".join("?" * len(values))})',
                                  tuple(values.values()))
            return cursor.lastrowid

    def update(self, table, primary, primary_value, **values):
        """Update one row by primary key; bumps updated_at when the table has it."""
        columns = self._column_names(table)
        values = {name: dumps(item) if isinstance(item, (dict, list)) else item for name, item in values.items()}
        unknown = set(values) - set(columns)
        if unknown:
            raise ValueError(f'{table} 没有字段：{", ".join(sorted(unknown))}')
        if 'updated_at' in columns:
            values['updated_at'] = now()
        with self.transaction() as conn:
            return conn.execute(f'UPDATE {table} SET {", ".join(name + " = ?" for name in values)} WHERE {primary} = ?',
                                (*values.values(), primary_value)).rowcount

    def count(self, table, where='1=1', params=()):
        return self.one(f'SELECT COUNT(*) AS n FROM {table} WHERE {where}', params)['n']

    def search(self, table, text, limit=50):
        """Keys of <table> rows matching every token of the free-text query, best first."""
        query = fts_query(text)
        if not query or table not in FTS_TABLES:
            return []
        rowid, key = FTS_TABLES[table]
        rows = self.all(f'SELECT t.{key} AS id FROM {table}_fts f JOIN {table} t ON t.{rowid} = f.rowid '
                        f'WHERE {table}_fts MATCH ? ORDER BY rank LIMIT ?', (query, limit))
        return [row['id'] for row in rows]

    def reindex(self, table):
        """Rebuild one FTS index from its table (after a restore or when check() reports drift)."""
        rowid, key = FTS_TABLES[table]
        with self.transaction() as conn:
            conn.execute(f'DELETE FROM {table}_fts')
            conn.execute(f'INSERT INTO {table}_fts(rowid, search_text) SELECT {rowid}, search_text FROM {table}')

    # -- migrations ---------------------------------------------------------------------
    def migrate(self):
        """Apply pending migrations in order. Returns the list of applied versions."""
        applied = []
        with self.lock:
            version = self.conn.execute('PRAGMA user_version').fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(f'数据库版本 {version} 高于当前程序支持的 {SCHEMA_VERSION}，请升级程序。')
            if version == SCHEMA_VERSION:
                for table, (rowid, _) in FTS_TABLES.items():
                    if rowid not in self._column_names(table):
                        raise RuntimeError(f'旧版索引缺少 {table}.{rowid}，请备份后迁移数据库。')
                return applied
            tables = {name for name, in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if version == 0 and tables:
                raise RuntimeError('目标位置已有其他程序的数据库，不会在其上建表：' + str(self.path))
            if version:
                self.backup('pre-migrate')
            for target in range(version + 1, SCHEMA_VERSION + 1):
                script = (f'BEGIN IMMEDIATE;\n{MIGRATIONS[target]}\n'
                          f"INSERT INTO schema_migrations VALUES ({target}, 'p06', '{now()}');\n"
                          f'PRAGMA user_version = {target};\nCOMMIT;')
                try:
                    self.conn.executescript(script)
                except sqlite3.Error:
                    if self.conn.in_transaction:
                        self.conn.execute('ROLLBACK')
                    raise
                applied.append(target)
            self.columns.clear()
            self.prune_backups()
        return applied

    # -- backup / restore ---------------------------------------------------------------
    def backups(self):
        return sorted((self.root / 'backups').glob('library-*.sqlite3'))

    def backup(self, label='manual'):
        """Consistent copy through SQLite's online backup API; the original stays untouched."""
        label = re.sub(r'[^A-Za-z0-9_-]+', '-', label).strip('-') or 'manual'
        stem = f"library-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{label}"
        target, copy = self.root / 'backups' / f'{stem}.sqlite3', 1
        while target.exists():
            copy += 1
            target = self.root / 'backups' / f'{stem}-{copy}.sqlite3'
        with self.lock:
            destination = sqlite3.connect(target)
            try:
                self.conn.backup(destination)
            finally:
                destination.close()
        return target

    def prune_backups(self, keep=3):
        """Keep the newest automatic pre-migration copies only; manual backups are never removed."""
        automatic = [path for path in self.backups() if path.stem.endswith('-pre-migrate')]
        removed = automatic[:max(0, len(automatic) - keep)] if keep else []
        for path in removed:
            path.unlink()
        return removed

    def restore(self, path):
        """Replace the live database with a verified backup. A safety copy is taken first."""
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError('找不到备份文件：' + str(path))
        source = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
        try:
            if source.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('备份文件完整性检查未通过，未恢复。')
            version = source.execute('PRAGMA user_version').fetchone()[0]
            tables = {name for name, in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'schema_migrations' not in tables or version < 1 or version > SCHEMA_VERSION:
                raise ValueError('备份不是本程序支持的知识库版本，未恢复。')
            safety = self.backup('pre-restore')
            with self.lock:
                source.backup(self.conn)
                self.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally:
            source.close()
        self.columns.clear()
        self.migrated = self.migrate()
        return safety

    # -- integrity -----------------------------------------------------------------------
    def check(self):
        """Schema version, page integrity, foreign keys and every FTS index."""
        with self.lock:
            report = {'ok': False, 'schema_version': self.conn.execute('PRAGMA user_version').fetchone()[0],
                      'supported_version': SCHEMA_VERSION,
                      'integrity': self.conn.execute('PRAGMA integrity_check').fetchone()[0],
                      'foreign_key_errors': [list(row) for row in self.conn.execute('PRAGMA foreign_key_check')],
                      'fts': {}, 'counts': {}}
            for table, (rowid, key) in FTS_TABLES.items():
                try:
                    self.conn.execute(f"INSERT INTO {table}_fts({table}_fts) VALUES ('integrity-check')")
                    # Every content row is indexed exactly once with the text it currently holds.
                    drift = self.one(f'SELECT COUNT(*) AS n FROM {table}_fts f LEFT JOIN {table} t ON t.{rowid} = f.rowid '
                                     f'WHERE t.{rowid} IS NULL OR f.search_text != t.search_text')['n']
                    missing = self.one(f'SELECT COUNT(*) AS n FROM {table} t LEFT JOIN {table}_fts f ON f.rowid = t.{rowid} '
                                       f'WHERE f.rowid IS NULL')['n']
                    report['fts'][table] = drift == 0 and missing == 0
                except sqlite3.DatabaseError:
                    report['fts'][table] = False
            names = [name for name, in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE '%_fts%' AND name != 'sqlite_sequence'")]
            report['counts'] = {name: self.count(name) for name in sorted(names)}
            report['ok'] = (report['schema_version'] == SCHEMA_VERSION and report['integrity'] == 'ok'
                            and not report['foreign_key_errors'] and all(report['fts'].values()))
        return report

    def close(self):
        with self.lock:
            self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
