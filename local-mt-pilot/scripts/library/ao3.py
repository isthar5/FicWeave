"""AO3 and general document metadata: raw tags kept, normalised fields derived.

Understands the AO3 HTML download, AO3 EPUBs (native or calibre-converted), saved work
pages (best effort: no saved-page sample exists locally) and plain TXT. Chapter and
segment boundaries reuse the translation engine's own parser, so segment numbers agree
with the existing translation, audit and bilingual files.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import html
import posixpath
import re
import xml.etree.ElementTree as ElementTree
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

from text_support import PlainTextDocument, read_source, resolve_language, file_format, translatable, KANA
from translate_html_ollama import HtmlTranslator, encode_run, TOKEN

from .db import fingerprint, normalize, sha256_text

AO3 = 'https://archiveofourown.org'
EPUB_LIMITS = (4000, 120 * 1024 * 1024)
XML_LIMIT = 8 * 1024 * 1024
WORK_URL = re.compile(r'archiveofourown\.org/works/(\d+)')
CLASS = re.compile(r'''\bclass\s*=\s*["']([^"']*)["']''', re.I)
LIST_KINDS = ('fandoms', 'characters', 'relationships', 'additional_tags', 'rating', 'warnings', 'categories', 'collections')
TAG_KINDS = {'fandom': 'fandoms', 'fandoms': 'fandoms', 'relationship': 'relationships', 'relationships': 'relationships',
             'character': 'characters', 'characters': 'characters', 'freeform': 'additional_tags',
             'freeforms': 'additional_tags', 'additional': 'additional_tags', 'rating': 'rating', 'ratings': 'rating',
             'warning': 'warnings', 'warnings': 'warnings', 'category': 'categories', 'categories': 'categories'}
DL_LABELS = {'rating': 'rating', 'ratings': 'rating', 'archive warning': 'warnings', 'warnings': 'warnings',
             'category': 'categories', 'categories': 'categories', 'fandom': 'fandoms', 'fandoms': 'fandoms',
             'relationship': 'relationships', 'relationships': 'relationships', 'characters': 'characters',
             'character': 'characters', 'additional tags': 'additional_tags', 'language': 'language',
             'collections': 'collections', 'series': 'series', 'stats': 'stats'}
OPF_TAGS = {'fandom': 'fandoms', 'relationship': 'relationships', 'relationships': 'relationships',
            'character': 'characters', 'characters': 'characters', 'additional tags': 'additional_tags',
            'freeform': 'additional_tags', 'freeforms': 'additional_tags', 'rating': 'rating',
            'archive warning': 'warnings', 'warnings': 'warnings', 'category': 'categories', 'categories': 'categories'}
LANGUAGES = {'english': 'en', 'japanese': 'ja', '日本語': 'ja', '中文': 'zh', 'chinese': 'zh', 'korean': 'ko', '한국어': 'ko',
             'deutsch': 'de', 'german': 'de', 'français': 'fr', 'french': 'fr', 'español': 'es', 'spanish': 'es',
             'russian': 'ru', 'русский': 'ru', 'italiano': 'it', 'italian': 'it', 'português': 'pt', 'portuguese': 'pt'}
CHAPTER_TITLE = re.compile(r'^\s*Chapter\s+(\d+)\s*(?::\s*(.*?))?\s*$', re.I | re.S)
TXT_HEADING = re.compile(r'^(?:#{1,3} |Chapter\s+\d|第[\d一二三四五六七八九十百]+[章节卷])', re.I)
STATS = {'published': r'Published:\s*(\d{4}-\d{2}-\d{2})', 'updated': r'Updated:\s*(\d{4}-\d{2}-\d{2})',
         'words': r'Words:\s*([\d,]+)', 'chapters': r'Chapters:\s*(\d+)\s*/\s*(\d+|\?)',
         'complete': r'Completed:\s*(Yes|No)'}
MANUAL_FIELDS = ('title', 'author', 'fandoms', 'characters', 'relationships', 'additional_tags', 'language',
                 'series', 'work_id', 'url', 'notes')


# -- small HTML helpers ---------------------------------------------------------------------
def plain(fragment):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', fragment or ''))).strip()


def classes_of(tag):
    match = CLASS.search(tag)
    return match[1] if match else ''


def blocks(source, start, tag):
    """Inner HTML of each <tag> whose opening tag matches the regex, nesting aware."""
    opener, closer = re.compile(r'<\s*' + tag + r'\b', re.I), re.compile(r'<\s*/\s*' + tag + r'\s*>', re.I)
    found = []
    for match in re.finditer(start, source, re.I | re.S):
        content = source.find('>', match.end()) + 1
        if content <= 0:
            continue
        depth, position, end = 1, content, None
        while depth:
            following, closing = opener.search(source, position), closer.search(source, position)
            if closing is None:
                break
            if following is not None and following.start() < closing.start():
                depth, position = depth + 1, following.end()
            else:
                depth, end, position = depth - 1, closing.start(), closing.end()
        if depth == 0:
            found.append(source[content:end])
    return found


def region(source, ident):
    """Inner HTML of the element carrying id=ident, or None when it is missing or unclosed."""
    match = re.search(r'\bid\s*=\s*["\']?' + re.escape(ident) + r'["\']?(?=[\s>/])', source)
    start = source.rfind('<', 0, match.start()) if match else -1
    name = re.match(r'<([A-Za-z][\w:-]*)', source[start:]) if start >= 0 else None
    if name is None:
        return None
    return next(iter(blocks(source[start:], r'^<' + name[1] + r'\b', name[1])), None)


class Text(HTMLParser):
    """Visible text of a fragment plus the hrefs inside it, in document order."""

    def __init__(self, value):
        super().__init__(convert_charrefs=True)
        self.parts, self.hrefs, self.link = [], [], None
        self.feed(value or '')
        self.close()

    @property
    def text(self):
        return re.sub(r'\s+', ' ', ''.join(self.parts)).strip()

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.link = dict(attrs).get('href') or ''
        if tag in {'br', 'p', 'dd', 'dt', 'li', 'div'}:
            self.parts.append(' ')

    def handle_endtag(self, tag):
        if tag == 'a' and self.link is not None:
            self.hrefs.append(self.link)
            self.link = None

    def handle_data(self, data):
        self.parts.append(data)


# -- metadata -------------------------------------------------------------------------------
def blank(source_kind):
    return {'source_kind': source_kind, 'work_id': '', 'url': '', 'title': '', 'author': '', 'author_user': '',
            'author_pseud': '', 'author_url': '', 'language': '', 'language_name': '', 'fandoms': [],
            'characters': [], 'relationships': [], 'additional_tags': [], 'rating': [], 'warnings': [],
            'categories': [], 'series': [], 'collections': [], 'summary_html': '', 'summary': '', 'notes_html': '',
            'notes': '', 'words': None, 'chapter_count': None, 'chapter_total': None, 'is_complete': None,
            'published': '', 'updated': '', 'raw': {}, 'manual_fields': []}


def language_code(name):
    key = plain(name).casefold()
    return next((code for needle, code in LANGUAGES.items() if key == needle or key.startswith(needle)), '')


def parse_stats(text):
    """'Published: 2026 Words: 3,157 Chapters: 20/?' -> typed fields. '?' means the total is open."""
    values = {}
    for key, pattern in STATS.items():
        match = re.search(pattern, text)
        if match is None:
            continue
        if key == 'words':
            values[key] = int(match[1].replace(',', ''))
        elif key == 'chapters':
            values['chapter_count'] = int(match[1])
            # '20/?' is an on-going work: the total is open, so it is not complete.
            values['chapter_total'] = None if match[2] == '?' else int(match[2])
            values['is_complete'] = False if match[2] == '?' else values['chapter_count'] == values['chapter_total']
        elif key == 'complete':
            values['is_complete'] = match[1].casefold() == 'yes'
        else:
            values[key] = match[1]
    return values


def parse_series(fragment):
    """'Part 1 of <a>Name</a>' entries; AO3 may list several parts."""
    text, found = Text(fragment), []
    for match in re.finditer(r'Part\s+(\d+)\s+of\s+(.*?)(?=,\s*Part\s+\d+\s+of|$)', text.text):
        url = next((href for href in text.hrefs if '/series/' in href), text.hrefs[0] if text.hrefs else '')
        found.append({'part': int(match[1]), 'name': match[2].strip(), 'url': html.unescape(url),
                      'id': (re.search(r'/series/(\d+)', url) or [None, ''])[1]})
    return found


def work_id_of(source):
    """The work's own id: the one its chapter, comment and kudos links keep pointing at."""
    ids = re.findall(r'(?:archiveofourown\.org)?/works/(\d+)(?!/download)', source)
    return Counter(ids).most_common(1)[0][0] if ids else ''


def author_from(source):
    match = re.search(r'<a\b[^>]*\brel="author"[^>]*>(.*?)</a>', source, re.S | re.I)
    if match is None:
        return {}
    url = re.search(r'''href\s*=\s*["']([^"']*)["']''', match[0][:match[0].index('>') + 1])
    text = Text(match[1]).text
    pseud = re.match(r'^(.*?)\s*\((.*)\)$', text)
    login = re.search(r'/users/([^/]+)(?:/pseuds/([^/?#]+))?', url[1] if url else '')
    return {'author': text, 'author_pseud': (pseud[1] if pseud else text).strip(),
            'author_user': pseud[2].strip() if pseud else '',
            'author_url': html.unescape(url[1]) if url else '',
            'author_login': unquote(login[1]) if login else '',
            'author_login_pseud': unquote(login[2]) if login and login[2] else ''}


def download_metadata(source):
    """The AO3 download layout: preface with <dl class="tags">, byline, summary and notes."""
    meta = blank('ao3_html')
    meta.update(author_from(source))
    if work_id_of(source):
        meta.update(work_id=work_id_of(source), url=f'{AO3}/works/{work_id_of(source)}')
    for group in blocks(source, r'<dl\b[^>]*\bclass="[^"]*\btags\b[^"]*"', 'dl'):
        caption, label = '', None
        for item in re.finditer(r'<dt\b[^>]*>(.*?)</dt>|<dd\b[^>]*>(.*?)</dd>', group, re.S):
            if item[1] is not None:
                caption, label = plain(item[1]), DL_LABELS.get(plain(item[1]).rstrip(':：').strip().casefold())
                continue
            if label is None:
                continue
            text = Text(item[2])
            meta['raw'][caption.rstrip(':：')] = text.text
            if label == 'language':
                meta['language'], meta['language_name'] = language_code(text.text), text.text
            elif label == 'stats':
                meta.update(parse_stats(text.text))
            elif label == 'series':
                meta['series'] = parse_series(item[2])
            else:
                links = [Text(anchor).text for anchor in blocks(item[2], r'<a\b', 'a')]
                meta[label].extend(links or [text.text])
            label = None
    heading = re.search(r'<h1\b[^>]*>(.*?)</h1>', source, re.S)
    notice = re.search(r'<p\b[^>]*\bclass="[^"]*\bmessage\b[^"]*"[^>]*>\s*<b\b[^>]*>(.*?)</b>', source, re.S)
    meta['title'] = plain(heading[1] if heading else notice[1] if notice else '')
    for name in ('summary', 'notes'):
        marker = re.search(r'<p>\s*' + name.capitalize() + r'\s*</p>', source, re.I)
        quoted = blocks(source[marker.end():marker.end() + 200000], r'<blockquote\b', 'blockquote') if marker else []
        meta[name + '_html'], meta[name] = (quoted[0] if quoted else ''), (plain(quoted[0]) if quoted else '')
    return meta


def page_metadata(source):
    """A saved AO3 work page. Tag anchors are grouped by the class of their container."""
    meta = blank('ao3_page')
    meta.update(author_from(source))
    if work_id_of(source):
        meta.update(work_id=work_id_of(source), url=f'{AO3}/works/{work_id_of(source)}')
    title = re.search(r'<h2\b[^>]*\bclass="[^"]*\btitle\b[^"]*"[^>]*>(.*?)</h2>', source, re.S | re.I)
    meta['title'] = plain(title[1] if title else '')
    container = ''
    for token in re.finditer(r'<(li|dd|dt|ul)\b[^>]*>|<a\b[^>]*>(.*?)</a>', source, re.S | re.I):
        classes = classes_of(token[0])
        if token[1] is not None:
            container = classes
            continue
        if not re.search(r'\btag\b', classes):
            continue
        target = next((TAG_KINDS[word] for word in (container + ' ' + classes).casefold().split() if word in TAG_KINDS), None)
        value = plain(token[2])
        if target and value and value not in meta[target]:
            meta[target].append(value)
    for name in ('summary', 'notes'):
        module = re.search(r'<div\b[^>]*\bclass="[^"]*\b' + name + r'\b[^"]*\bmodule\b[^"]*"', source, re.I)
        inner = blocks(source[module.start():], r'^<div\b', 'div') if module else []
        # The module repeats its own caption ("Summary:") as a heading; drop that heading.
        html_part = re.sub(r'^\s*<h\d\b.*?</h\d>', '', inner[0], flags=re.S) if inner else ''
        meta[name + '_html'], meta[name] = html_part, plain(html_part)
    for group in blocks(source, r'<dl\b[^>]*\bclass="[^"]*\bstats\b[^"]*"', 'dl'):
        terms = [plain(x).rstrip(':：').strip() for x in re.findall(r'<dt\b[^>]*>(.*?)</dt>', group, re.S)]
        values = [Text(x).text for x in re.findall(r'<dd\b[^>]*>(.*?)</dd>', group, re.S)]
        pairs = dict(zip(terms, values))
        meta.update(parse_stats(' '.join(f'{key}: {value}' for key, value in pairs.items())))
        meta['language'], meta['language_name'] = language_code(pairs.get('Language', '')), pairs.get('Language', '')
    part = re.search(r'Part\s+(?:<strong>)?\s*(\d+)\s*(?:</strong>)?\s*of\s*<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>',
                     source, re.S | re.I)
    if part:
        meta['series'] = [{'part': int(part[1]), 'url': html.unescape(part[2]), 'name': plain(part[3]),
                           'id': (re.search(r'/series/(\d+)', part[2]) or [None, ''])[1]}]
    return meta


# -- tag normalisation ----------------------------------------------------------------------
def split_tag(tag):
    """'Name (Qualifier)' -> (name, qualifier); the qualifier is often the fandom or a medium."""
    tag = plain(tag)
    match = re.match(r'^(.*?)\s*\(([^()]*)\)\s*$', tag)
    return (match[1].strip(), match[2].strip()) if match and match[1].strip() else (tag, '')


def fandom_names(tag):
    """AO3 writes bilingual fandoms as '中文 | English (Medium)'; return every name."""
    base, _ = split_tag(tag)
    return [name.strip() for name in base.split('|') if name.strip()] or [base]


def parse_relationship(tag):
    raw = plain(tag)
    base, qualifier = split_tag(raw)
    match = re.search(r'\s*([/&])\s*', base)
    if match is None:
        return {'raw': raw, 'kind': 'other', 'members': [base.strip()] if base.strip() else [], 'qualifier': qualifier}
    members = [member.strip() for member in re.split(r'\s*[/&]\s*', base) if member.strip()]
    return {'raw': raw, 'kind': 'romantic' if match[1] == '/' else 'platonic', 'members': members, 'qualifier': qualifier}


def au_tags(tags):
    return [tag for tag in tags if re.search(r'\bAUs?\b|Alternate Universe|Canon Divergence', tag, re.I)]


# -- chapters and segments --------------------------------------------------------------------
DIV = (re.compile(r'<div\b', re.I), re.compile(r'</div\s*>', re.I))


def root_cuts(inner):
    """Positions where the <div> nesting is back at the region's own level (0 included).

    Cutting anywhere else would open a chunk in the middle of an element and leave a
    stray closing tag, which silently switches the parser off for the rest of the chunk.
    """
    cuts, depth, position = [0], 0, 0
    while True:
        opening, closing = DIV[0].search(inner, position), DIV[1].search(inner, position)
        if closing is None:
            return cuts
        if opening is not None and opening.start() < closing.start():
            depth, position = depth + 1, opening.end()
        else:
            depth, position = depth - 1, closing.end()
            if depth <= 0:
                depth, _ = 0, cuts.append(position)


def cut_chunks(inner, found):
    """chunks starting at the root-level cut at or before each (position, chapter, title)."""
    cuts = root_cuts(inner)
    chunks, starts = [], []
    for position, number, title in found:
        start = max(cut for cut in cuts if cut <= position)
        if starts and start <= starts[-1]:
            continue
        starts.append(start)
        chunks.append({'ao3_chapter': number, 'title': title, 'html': ''})
    bounds = starts[1:] + [len(inner)]
    for chunk, start, end in zip(chunks, starts, bounds):
        chunk['html'] = inner[start:end]
    return chunks


def chapter_chunks(inner):
    """Split the chapters region at 'Chapter N[: title]' headings; one chunk for single-chapter works."""
    found = []
    for heading in re.finditer(r'<(h[1-3])\b[^>]*>(.*?)</\1>', inner, re.S | re.I):
        title = CHAPTER_TITLE.match(plain(heading[2]))
        if title:
            found.append((heading.start(), int(title[1]), (title[2] or '').strip()))
    if not found:
        return [{'ao3_chapter': None, 'title': '', 'html': inner}]
    return cut_chunks(inner, found)


def segments_of(fragment, fmt='html', language='Japanese', ao3=True):
    """Segments exactly as the translation engine numbers them: plain text plus its inline markup."""
    if fmt == 'txt':
        return [{'text': ''.join(value for _, value in run), 'markup': {}} for run in PlainTextDocument(fragment, language).runs()]
    document = HtmlTranslator('<div id="chapters">' + fragment + '</div>' if ao3 else fragment, 'chapters' if ao3 else None, language)
    result = []
    for run in document.runs():
        text, tokens = encode_run(run)
        result.append({'text': TOKEN.sub('', text).strip(), 'markup': tokens})
    return result


def html_chapters(source, language):
    inner = region(source, 'chapters')
    if inner is None:
        return [{'ao3_chapter': None, 'title': '', 'segments': segments_of(source, 'html', language, ao3=False)}]
    chunks = chapter_chunks(inner)
    if len(chunks) == 1 and re.search(r'class="[^"]*\bchapter\b[^"]*\bpreface\b', inner):
        # Saved page: every chapter opens with <h3 class="title">.
        titles = list(re.finditer(r'<h3\b[^>]*\bclass="[^"]*\btitle\b[^"]*"[^>]*>(.*?)</h3>', inner, re.S | re.I))
        spans = []
        for match in titles:
            text = plain(match[1])
            numbered = CHAPTER_TITLE.match(text)
            spans.append((match.start(), int(numbered[1]) if numbered else len(spans) + 1,
                          (numbered[2] or '').strip() if numbered else text))
        if spans:
            return [{'ao3_chapter': number, 'title': title, 'segments': segments_of(chunk['html'], 'html', language)}
                    for chunk, (_, number, title) in zip(cut_chunks(inner, spans), spans)]
    return [{'ao3_chapter': chunk['ao3_chapter'], 'title': chunk['title'],
             'segments': segments_of(chunk['html'], 'html', language)} for chunk in chunks]


def txt_chapters(source, language):
    """Headings on their own short line open a chapter; every translatable non-empty line is a segment.

    The engine only counts lines with Latin or kana. A file that is already Chinese keeps all
    its lines, so a finished translation can still be catalogued as text.
    """
    chapters, current = [], None
    for part in re.split(r'\r\n|\r|\n', source):
        if not part.strip():
            continue
        heading = bool(len(part.strip()) < 160 and TXT_HEADING.match(part.strip()))
        if current is None or heading:
            current = {'ao3_chapter': len(chapters) + 1 if heading else None, 'title': part.strip().lstrip('# ') if heading else '',
                       'segments': []}
            chapters.append(current)
        if language == 'Chinese' or translatable(part, language):
            current['segments'].append({'text': part, 'markup': {}})
    return [chapter for chapter in chapters if chapter['segments']]


def detect_language(text, declared=''):
    """en / ja / zh. Chinese is recognised so that a translation is never filed as a source text."""
    if declared:
        return declared
    kana = len(re.findall(KANA, text))
    latin = len(re.findall('[A-Za-z]', text))
    cjk = len(re.findall('[\u3400-\u9fff]', text))
    if not kana and cjk > 20 and cjk > latin * 4:
        return 'zh'
    return {'English': 'en', 'Japanese': 'ja'}[resolve_language(text, 'auto')]


# -- EPUB ---------------------------------------------------------------------------------------
def read_epub(path):
    try:
        return _read_epub(path)
    except (zipfile.BadZipFile, ElementTree.ParseError, KeyError, StopIteration, RuntimeError) as exc:
        raise ValueError('无法读取 EPUB 的容器或书籍目录。') from exc


def _read_epub(path):
    """(opf metadata, [(document path, decoded text)]) without extracting anything to disk."""
    with zipfile.ZipFile(path) as book:
        infos = book.infolist()
        names = [info.filename for info in infos]
        if (len(names) > EPUB_LIMITS[0] or sum(info.file_size for info in infos) > EPUB_LIMITS[1]
                or len(names) != len(set(names))
                or any(name.startswith(('/', '\\')) or '..' in name.replace('\\', '/').split('/') for name in names)):
            raise ValueError('EPUB 过大或含有不安全、重复的文件路径。')
        if 'META-INF/encryption.xml' in names:
            raise ValueError('暂不支持加密或带 DRM 的 EPUB。')

        def xml(name):
            if book.getinfo(name).file_size > XML_LIMIT:
                raise ValueError('EPUB 内的 XML 文件过大。')
            return ElementTree.fromstring(book.read(name))

        local = lambda element: re.sub(r'\{.*\}', '', element.tag)  # noqa: E731
        rootfile = next((element for element in xml('META-INF/container.xml').iter() if local(element) == 'rootfile'), None)
        if rootfile is None or not rootfile.get('full-path'):
            raise ValueError('EPUB 容器没有指向书籍目录。')
        opf_path = rootfile.get('full-path')
        opf = xml(opf_path)
        meta = {'subjects': [], 'tags': {}, 'epub_opf': {}}
        manifest = {}
        spine = []
        for section in opf:
            name = local(section)
            if name == 'metadata':
                for element in section:
                    field, text = local(element), (element.text or '').strip()
                    if field == 'meta' and element.get('name') and element.get('content') is not None:
                        meta['tags'][element.get('name').strip().casefold()] = element.get('content')
                    elif field in ('title', 'creator', 'language', 'description', 'publisher', 'date'):
                        meta['epub_opf'][field] = text
                    elif field == 'subject':
                        meta['subjects'].append(text)
            elif name == 'manifest':
                manifest = {element.get('id'): element.get('href') for element in section}
            elif name == 'spine':
                spine = [element.get('idref') for element in section]
        folder = posixpath.dirname(opf_path)
        documents = []
        for idref in spine:
            href = (manifest.get(idref) or '').split('#')[0]
            if not re.search(r'\.(x?html?|htm)$', href, re.I):
                continue
            name = posixpath.normpath(posixpath.join(folder, unquote(href)))
            if name in names and book.getinfo(name).file_size <= XML_LIMIT:
                documents.append((name, book.read(name).decode('utf-8-sig', errors='replace')))
        return meta, documents


def unescape_once(text):
    """calibre-encoded OPF text keeps one level of HTML entities; remove it."""
    return html.unescape(text) if re.search(r'&(?:[a-zA-Z]+|#\d+|#x[0-9a-fA-F]+);', text) else text


def epub_metadata(opf, preface):
    """AO3 preface first (typed tags), then OPF <meta> tags, then bare dc:* fields."""
    meta = download_metadata(preface) if preface else blank('ao3_epub')
    meta['source_kind'] = 'ao3_epub' if meta['work_id'] or meta['fandoms'] else 'epub'
    basics = opf['epub_opf']
    if not meta['title']:
        meta['title'] = unescape_once(basics.get('title', ''))
    if not meta['author']:
        meta['author'] = meta['author_pseud'] = unescape_once(basics.get('creator', ''))
    if not meta['language']:
        meta['language'] = (basics.get('language', '') or '').split('-')[0].lower()
    if not meta['summary_html'] and basics.get('description'):
        meta['summary_html'] = unescape_once(basics['description'])
        meta['summary'] = plain(meta['summary_html'])
    for name, target in OPF_TAGS.items():
        value = opf['tags'].get(name)
        if value and not meta[target]:
            meta[target] = [part.strip() for part in re.split(r',\s*(?![^()]*\))', plain(unescape_once(value))) if part.strip()]
    series = opf['tags'].get('series') or opf['tags'].get('calibre:series')
    if series and not meta['series']:
        index = str(opf['tags'].get('series index') or opf['tags'].get('calibre:series_index') or '1')
        meta['series'] = [{'part': int(index) if index.isdigit() else 1, 'name': plain(unescape_once(series)), 'url': '', 'id': ''}]
    if not meta['published'] and re.match(r'\d{4}-\d{2}-\d{2}', basics.get('date', '')):
        meta['published'] = basics['date'][:10]
    meta['raw']['dc:subject'] = opf['subjects']
    return meta


def detect_kind(source):
    if re.search(r'class="[^"]*\bwork meta group\b|id="workskin"', source):
        return 'ao3_page'
    if 'archiveofourown.org' in source and (region(source, 'preface') is not None or region(source, 'chapters') is not None):
        return 'ao3_html'
    return 'html'


def parse_file(path, encoding='utf-8-sig', manual=None):
    """Metadata, chapters and stable segments of one file. The file itself is only read.

    manual: optional metadata for files without any (TXT), e.g. {'fandoms': [...], 'characters': [...]}.
    """
    path = Path(path)
    suffix = path.suffix.casefold()
    if suffix not in {'.html', '.htm', '.xhtml', '.txt', '.epub'}:
        raise ValueError('目前支持 HTML / TXT / EPUB 文件。')
    document = {'file_name': path.name, 'source_path': str(path.resolve()), 'format': 'epub' if suffix == '.epub' else 'txt' if suffix == '.txt' else 'html',
                'warnings': []}
    document['file_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
    if document['format'] == 'epub':
        opf, docs = read_epub(path)
        prefaces = [text for _, text in docs
                    if region(text, 'preface') is not None and re.search(r'Posted originally on the|\bclass="[^"]*\btags\b', text)]
        meta = epub_metadata(opf, '\n'.join(prefaces))
        chapters = []
        for _, text in docs:
            body = text[text.find('<body'):] if '<body' in text else text
            if region(body, 'chapters') is not None:
                chapters.extend(html_chapters(body, 'Japanese'))
            elif region(body, 'afterword') is None and text not in prefaces:
                chapters.append({'ao3_chapter': None, 'title': '', 'segments': segments_of(body, 'html', 'Japanese', ao3=False)})
        chapters = [chapter for chapter in chapters if chapter['segments']]
    else:
        source = read_source(path, encoding)
        kind = detect_kind(source) if document['format'] == 'html' else 'txt'
        meta = {'html': lambda: blank('html'), 'ao3_html': lambda: download_metadata(source),
                'ao3_page': lambda: page_metadata(source), 'txt': lambda: blank('txt')}[kind]()
        chapters = (txt_chapters(source, 'Chinese' if detect_language(source) == 'zh' else resolve_language(source, 'auto'))
                    if kind == 'txt' else html_chapters(source, 'Japanese'))
        document['encoding'] = encoding
    visible = ' '.join(segment['text'] for chapter in chapters for segment in chapter['segments'])
    language = detect_language(visible)
    if meta.get('language'):
        language = meta['language']
    if (manual or {}).get('language'):
        language = manual['language']
    if language == 'zh':
        document['warnings'].append('文件内容是中文：可能是译文而不是原文。')
    if manual:
        for field in MANUAL_FIELDS:
            if manual.get(field):
                meta[field] = list(manual[field]) if isinstance(manual[field], (list, tuple)) else manual[field]
                meta['manual_fields'].append(field)
        if meta['manual_fields']:
            meta['source_kind'] = 'manual'
    for chapter in chapters:
        for segment in chapter['segments']:
            segment['fingerprint'] = fingerprint(segment['text'])
        chapter['source_sha256'] = sha256_text('\n'.join(segment['text'] for segment in chapter['segments']))
    document.update(metadata=meta, metadata_source=meta['source_kind'], chapters=chapters, language=language,
                    segment_count=sum(len(chapter['segments']) for chapter in chapters))
    # Line breaks are meaningful in TXT; in markup formats whitespace-only edits are not a new version.
    document['content_sha256'] = sha256_text('\x1e'.join(
        '\n'.join(segment['text'] if document['format'] == 'txt' else normalize(segment['text']) for segment in chapter['segments'])
        for chapter in chapters))
    if not document['segment_count']:
        document['warnings'].append('没有找到可归档的正文段落。')
    return document
