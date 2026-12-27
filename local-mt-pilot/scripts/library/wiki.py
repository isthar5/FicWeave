"""Wiki source management and a small, polite MediaWiki client. Standard library only.

Nothing is crawled: callers look up one entity at a time, responses are cached under
wiki-cache/ until they expire, requests are spaced and backed off, and offline mode never
opens a socket. Access restrictions end the request; they are never worked around.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from .db import digest, now, sha256_text

KINDS = ('official', 'wiki_zh', 'wiki_en', 'wiki_ja', 'local_markdown', 'local_json', 'manual')
WIKI_KINDS = ('wiki_zh', 'wiki_en', 'wiki_ja')
AGENT = 'Hy-MT-local-workbench/0.6 (personal glossary research; MediaWiki API)'
FAILED_RETRY_DAYS = 1
MAX_BODY = 8 * 1024 * 1024


class WikiError(ValueError):
    """A lookup could not be completed. The message is safe to show to the user."""


def normalize_api_url(value):
    """Accept an API URL or a site root and return the MediaWiki api.php endpoint."""
    value = (value or '').strip()
    parts = urlsplit(value)
    if parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username or parts.password:
        raise WikiError('请填写公开 Wiki 的 HTTP(S) 地址，不含账号或密钥。')
    path = parts.path
    if not path.rstrip('/').endswith('api.php'):
        path = '/w/api.php' if '/w/' in path or parts.hostname.endswith(('wikipedia.org', 'wikidata.org', 'mediawiki.org')) else '/api.php'
    return urlunsplit((parts.scheme, parts.netloc, path, '', ''))


def validate(kind, url):
    if kind not in KINDS:
        raise WikiError('未知的来源类型。')
    if kind in WIKI_KINDS:
        return normalize_api_url(url)
    if kind == 'official':
        parts = urlsplit(url or '')
        if parts.scheme not in {'http', 'https'} or not parts.hostname:
            raise WikiError('官方资料地址必须是 HTTP(S) 链接。')
        return url.strip()
    if kind in {'local_markdown', 'local_json'}:
        if url and not Path(url).is_file():
            raise WikiError('本地资料文件不存在：' + url)
        return url
    return (url or '').strip()


def add_source(lib, fandom_id, kind, label, url='', language='', enabled=True, note='', min_interval_ms=1500, cache_ttl_days=30):
    if not lib.one('SELECT 1 AS x FROM fandoms WHERE fandom_id=?', (fandom_id,)):
        raise WikiError('作品不存在。')
    if not (label or '').strip():
        raise WikiError('请填写来源名称。')
    url = validate(kind, url)
    existing = lib.one('SELECT source_id FROM wiki_sources WHERE fandom_id=? AND kind=? AND url=?', (fandom_id, kind, url))
    if existing:
        return existing['source_id']
    return lib.insert('wiki_sources', fandom_id=fandom_id, kind=kind, label=label.strip()[:200], url=url, language=language[:16],
                      enabled=int(bool(enabled)), note=note[:2000], min_interval_ms=max(0, int(min_interval_ms)),
                      cache_ttl_days=max(0, int(cache_ttl_days)))


def update_source(lib, source_id, **values):
    allowed = {'label', 'url', 'language', 'enabled', 'note', 'min_interval_ms', 'cache_ttl_days', 'kind'}
    unknown = set(values) - allowed
    if unknown:
        raise WikiError('来源字段无效：' + ', '.join(sorted(unknown)))
    row = lib.one('SELECT * FROM wiki_sources WHERE source_id=?', (source_id,))
    if row is None:
        raise WikiError('来源不存在。')
    if 'url' in values or 'kind' in values:
        values['url'] = validate(values.get('kind', row['kind']), values.get('url', row['url']))
    return lib.update('wiki_sources', 'source_id', source_id, **values)


def remove_source(lib, source_id):
    with lib.transaction() as conn:
        return conn.execute('DELETE FROM wiki_sources WHERE source_id=?', (source_id,)).rowcount


def sources(lib, fandom_id=None, enabled_only=False):
    """Every source, or one fandom's, with the number of cached pages behind each."""
    where, params = [], []
    if fandom_id:
        where.append('s.fandom_id=?')
        params.append(fandom_id)
    if enabled_only:
        where.append('s.enabled=1')
    return lib.all('SELECT s.*, (SELECT COUNT(*) FROM wiki_pages p WHERE p.source_id=s.source_id AND p.status="fetched") AS cached '
                   'FROM wiki_sources s ' + ('WHERE ' + ' AND '.join(where) if where else '') + ' ORDER BY s.fandom_id, s.kind', params)


def mark(lib, source_id, error=''):
    """Record the outcome of a sync on its source; the last error stays visible until it clears."""
    return lib.update('wiki_sources', 'source_id', source_id, last_synced_at=now(), last_error=(error or '')[:500] or None)


class MediaWiki:
    """Cached, rate-limited access to one MediaWiki API. `transport` replaces the network in tests."""

    def __init__(self, lib, source, offline=False, transport=None, sleep=time.sleep, clock=time.time):
        self.lib, self.source = lib, source
        self.url = normalize_api_url(source['url'])
        self.cache = lib.root / 'wiki-cache'
        self.cache.mkdir(parents=True, exist_ok=True)
        self.offline = offline
        self.transport, self.sleep, self.clock = transport, sleep, clock
        self.min_interval = max(0, source.get('min_interval_ms', 1500)) / 1000
        self.ttl_days = source.get('cache_ttl_days', 30)
        self.last_request, self.requests, self.hits = 0.0, 0, 0

    def _request(self, target):
        if self.transport is not None:
            return self.transport(target)
        try:
            with urlopen(Request(target, headers={'User-Agent': AGENT}), timeout=25) as response:
                return response.status, response.read(MAX_BODY + 1)
        except HTTPError as exc:
            return exc.code, exc.read(2000)
        except (URLError, TimeoutError, OSError) as exc:
            raise WikiError('无法连接 Wiki：' + type(exc).__name__) from None

    def _read(self, key):
        path = self.cache / f'api-{key}.json'
        if not path.is_file():
            return None
        try:
            stored = json.loads(path.read_text('utf-8'))
        except (ValueError, OSError):
            return None
        if self.ttl_days and stored.get('expires', 0) < self.clock():
            return None
        return stored.get('payload')

    def _store(self, key, payload):
        path = self.cache / f'api-{key}.json'
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps({'fetched': self.clock(), 'expires': self.clock() + self.ttl_days * 86400, 'payload': payload},
                                   ensure_ascii=False), encoding='utf-8')
        temp.replace(path)

    def get(self, refresh=False, **params):
        """One API call: cache first, then one paced request with bounded backoff."""
        params.update(format='json', formatversion=2, maxlag=5)
        key = digest([self.url, params])
        if not refresh:
            cached = self._read(key)
            if cached is not None:
                self.hits += 1
                return cached
        if self.offline:
            raise WikiError('离线模式：没有可用的缓存。')
        wait = self.min_interval - (time.monotonic() - self.last_request)
        if wait > 0:
            self.sleep(wait)
        target = self.url + '?' + urlencode(params)
        for attempt in range(3):
            status, body = self._request(target)
            self.last_request, self.requests = time.monotonic(), self.requests + 1
            if status in {429, 503}:
                if attempt < 2:
                    self.sleep(2 ** attempt)
                    continue
                raise WikiError(f'Wiki 暂时繁忙或限制了访问频率（HTTP {status}），已停止请求。')
            if status != 200:
                raise WikiError(f'Wiki 返回 HTTP {status}，可能限制了自动访问或需要其他来源。已停止请求。')
            if len(body) > MAX_BODY:
                raise WikiError('Wiki 响应过大，未处理。')
            try:
                data = json.loads(body)
            except ValueError:
                raise WikiError('Wiki 返回的内容无法读取。') from None
            if not isinstance(data, dict):
                raise WikiError('Wiki 返回的内容无法读取。')
            if isinstance(data.get('error'), dict):
                code = str(data['error'].get('code', ''))
                if code in {'maxlag', 'ratelimited'}:
                    if attempt < 2:
                        self.sleep(2 ** attempt)
                        continue
                    raise WikiError(f'Wiki 暂时繁忙或限制了访问频率（{code}），已停止请求。')
                raise WikiError('Wiki API 未接受查询：' + code[:60])
            self._store(key, data)
            return data
        raise WikiError('Wiki 暂时繁忙或限制了访问频率，已停止请求。')

    def search(self, term, hint='', limit=3):
        return self.get(action='query', list='search', srsearch=(f'{term} "{hint}"' if hint else term), srlimit=limit)

    def page(self, title, refresh=False):
        return self.get(refresh=refresh, action='parse', page=title, prop='text|langlinks|revid|displaytitle', redirects=1)


def fetch_page(lib, source, title, refresh=False, offline=False, client=None, transport=None, sleep=time.sleep, clock=time.time):
    """A parsed page, served from wiki_pages/wiki-cache while it is fresh. Never re-downloads a valid cache."""
    client = client or MediaWiki(lib, source, offline=offline, transport=transport, sleep=sleep, clock=clock)
    key = digest([source['source_id'], client.url, title])
    row = lib.one('SELECT * FROM wiki_pages WHERE page_key=?', (key,))
    fresh = (row and row['status'] == 'fetched' and row['expires_at'] > now() and Path(row['file_path']).is_file()) if row else None
    if fresh and not refresh:
        client.hits += 1
        return json.loads(Path(row['file_path']).read_text('utf-8'))
    try:
        data = client.page(title, refresh=refresh)
    except WikiError as exc:
        if row is None:
            lib.insert('wiki_pages', page_key=key, source_id=source['source_id'], page_title=title, lang=source.get('language', ''),
                       file_path='', content_sha256='', fetched_at=now(), expires_at=_in(FAILED_RETRY_DAYS), status='failed', error=str(exc))
        else:
            lib.update('wiki_pages', 'page_key', key, status='failed', error=str(exc), fetched_at=now(), expires_at=_in(FAILED_RETRY_DAYS))
        raise
    parsed = data.get('parse') or {}
    text = parsed.get('text') if isinstance(parsed.get('text'), str) else (parsed.get('text') or {}).get('*', '')
    path = client.cache / f'page-{key[:32]}.json'
    path.write_text(json.dumps({'parse': parsed}, ensure_ascii=False), encoding='utf-8')
    expires = _in(client.ttl_days)
    values = dict(source_id=source['source_id'], page_title=parsed.get('title', title), lang=source.get('language', ''),
                  file_path=str(path), content_sha256=sha256_text(text or ''), fetched_at=now(), expires_at=expires,
                  status='fetched', error='')
    if row is None:
        lib.insert('wiki_pages', page_key=key, **values)
    else:
        lib.update('wiki_pages', 'page_key', key, **values)
    return {'parse': parsed}


def cached_pages(lib, fandom_id=None, stale_only=False):
    where, params = [], []
    if fandom_id:
        where.append('p.source_id IN (SELECT source_id FROM wiki_sources WHERE fandom_id=?)')
        params.append(fandom_id)
    if stale_only:
        where.append('(p.status != "fetched" OR p.expires_at <= ?)')
        params.append(now())
    return lib.all('SELECT p.* FROM wiki_pages p ' + ('WHERE ' + ' AND '.join(where) if where else '') + ' ORDER BY p.fetched_at DESC', params)


def _in(days):
    return (datetime.now(timezone.utc) + timedelta(days=max(0, days))).isoformat(timespec='seconds')


def forget(lib, page_key):
    row = lib.one('SELECT file_path FROM wiki_pages WHERE page_key=?', (page_key,))
    if row and row['file_path'] and Path(row['file_path']).is_file():
        Path(row['file_path']).unlink()
    return lib.execute('DELETE FROM wiki_pages WHERE page_key=?', (page_key,)).rowcount
