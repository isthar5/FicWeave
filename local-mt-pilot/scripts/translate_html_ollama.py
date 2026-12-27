"""Local, resumable HTML translation with original markup preservation."""
from __future__ import annotations

import argparse
import hashlib
import html
import http.client
import json
import re
import sys
import urllib.error
import urllib.request
import article_knowledge as knowledge
import local_batch
import context_plan
from html.parser import HTMLParser
from pathlib import Path
from datetime import datetime

from html_quality import load_glossary, relevant_terms, normalize_terms, quality_issues, term_matches
import model_center as models
from model_usage import UsageLedger, CURRENT_LEDGER, record_response, usage_phase
from text_support import PlainTextDocument, translatable, resolve_language, canonical_language, read_source, file_format
from repetition_quality import repetition_signals
from bilingual_export import render as render_bilingual, output_path as bilingual_path

SKIP_TAGS = {'head', 'script', 'style', 'pre', 'code', 'svg', 'math', 'textarea', 'template'}
VOID_TAGS = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}
INLINE_TAGS = {'a', 'b', 'i', 'em', 'strong', 'span', 's', 'u', 'sup', 'sub', 'small', 'mark', 'abbr', 'q', 'br', 'img'}
TOKEN = re.compile(r'⟦\d+⟧')


def request_json(host, route, payload=None, timeout=600):
    profile = models.CURRENT.get()
    if profile:
        try:
            reply = models.request(profile, route, payload, timeout)
        except RuntimeError:
            if payload:
                record_response(host, payload, error='local_error')
            raise
        if payload:
            record_response(host, payload, reply)
        return reply
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(host.rstrip('/') + route, data=data,
                                 headers={'Content-Type': 'application/json'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        if route == '/api/generate':
            record_response(host, payload, error='http_error')
        detail = exc.read().decode('utf-8', errors='replace')[:500]
        raise RuntimeError(f'Ollama HTTP {exc.code}: {detail}') from exc
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        if route == '/api/generate':
            record_response(host, payload, error=type(exc).__name__)
        raise RuntimeError(f'无法连接 Ollama {host}：{exc}。请先启动桌面翻译快捷方式。') from exc
    except KeyboardInterrupt:
        if route == '/api/generate':
            record_response(host, payload, error='interrupted_unknown_usage')
        raise
    except (ValueError, UnicodeError) as exc:
        if route == '/api/generate':
            record_response(host, payload, error='invalid_json')
        raise RuntimeError('Ollama 返回的不是有效 JSON') from exc
    if route == '/api/generate':
        record_response(host, payload, result, 'server_error' if not isinstance(result, dict) or result.get('error') else None)
    if not isinstance(result, dict) or result.get('error'):
        raise RuntimeError(f'Ollama 返回错误：{result}')
    return result


def ollama_translate(text, *, host, model, source_language, target_language, num_predict, timeout,
                     context='', glossary=(), max_extra=500, _retry=False, _phase='translation'):
    markers = TOKEN.findall(text)
    prompt = f'将以下文本从{source_language}翻译为{target_language}，注意只需要输出翻译后的结果，不要额外解释。'
    if markers:
        prompt += '原文中的 ⟦数字⟧ 是格式标记，必须原样保留全部标记及其顺序。'
    prefix,_=context_plan.references(text,glossary,max_extra)
    extra=context_plan.wrap(context)
    if context_plan.estimate(prefix+extra)>max_extra:
        extra=''
    prompt=prefix+prompt+extra
    if _retry:
        prompt += '\n务必完整翻译全部英文句子及普通英文词，不可在中文中夹杂未译的英文单词。当前片段中的专名已按词表预置中文定译，必须完整保留，不可省略或改成代词。'
        prompt += '\n当前文本每处内容只翻译一次，不要复述、重复句子或翻译上下文。'
    prepared_source = normalize_terms(text, text, glossary) if _retry else text
    prompt += '\n\n' + prepared_source
    with usage_phase(_phase,context_plan.estimate(prefix+extra)):
        result = request_json(host, '/api/generate', {
            'model': model, 'prompt': prompt, 'stream': False,
            'options': {'temperature': 0.7, 'top_p': 0.6, 'top_k': 20,
                        'repeat_penalty': 1.05, 'seed': 42, 'num_ctx': 8192, 'num_predict': num_predict},
        }, timeout)
    if result.get('done') is not True or result.get('done_reason') == 'length':
        raise RuntimeError('模型输出未完成或被截断，请降低 --chunk-chars 后重试。')
    translated = result.get('response')
    if not isinstance(translated, str) or not translated.strip():
        raise RuntimeError('模型返回了空译文')
    if TOKEN.findall(translated) != markers:
        if not markers:
            raise RuntimeError('模型为纯文本新增了格式标记；未写入输出。')
        # Do not guess where lost tags belong. Keep them under program control
        # and translate only the text between them, with paragraph context.
        print('模型未保留格式标记，自动按行内文本重译并保留原标签。', flush=True)
        parts = []
        for piece in re.split(r'(⟦\d+⟧)', text):
            if TOKEN.fullmatch(piece) or not translatable(piece, source_language):
                parts.append(piece)
                continue
            leading = piece[:len(piece) - len(piece.lstrip())]
            trailing = piece[len(piece.rstrip()):]
            value = ollama_translate(piece.strip(), host=host, model=model,
                                     source_language=source_language, target_language=target_language,
                                     num_predict=num_predict, timeout=timeout, context='',
                                     glossary=glossary, max_extra=max_extra, _phase=_phase + '/format_fallback')
            parts.append(leading + value + trailing)
        translated = ''.join(parts)
    translated = normalize_terms(text, translated.strip(), glossary)
    issues = quality_issues(text, translated, glossary, target_language, source_language)
    if issues:
        if not _retry:
            print('译文完整性/术语检查未通过，正在重译：' + ', '.join(issues), flush=True)
            return ollama_translate(text, host=host, model=model, source_language=source_language,
                                    target_language=target_language, num_predict=num_predict,
                                    timeout=timeout, context=context, glossary=glossary, _retry=True,
                                    max_extra=max_extra, _phase=_phase + '/quality_retry')
        matches = term_matches(text, glossary)
        if matches and all(issue.startswith('term:') for issue in issues):
            # The model may keep replacing names with pronouns even on retry.
            # Protect explicit entities like markup, restoring their exact targets
            # only after the translation's placeholder sequence has been checked.
            print('模型反复省略专名，改用受保护实体翻译。', flush=True)
            next_id = max([int(t[1:-1]) for t in TOKEN.findall(text)], default=-1) + 1
            protected, entities, cursor = '', {}, 0
            for left, right, term in matches:
                marker = f'⟦{next_id}⟧'
                next_id += 1
                entities[marker] = term['target']
                protected += text[cursor:left] + marker
                cursor = right
            protected += text[cursor:]
            value = ollama_translate(protected, host=host, model=model, source_language=source_language,
                                     target_language=target_language, num_predict=num_predict,
                                     timeout=timeout, context=context, glossary=(), _retry=True,
                                     max_extra=max_extra, _phase=_phase + '/protected_entities')
            for marker, target in entities.items():
                value = value.replace(marker, target)
            if not quality_issues(text, value, glossary, target_language, source_language):
                return value
        if all(issue.startswith('untranslated_words:') for issue in issues):
            value = translated
            for issue in issues:
                for word in issue.partition(':')[2].split(','):
                    if not re.search(r'(?<![A-Za-z])' + re.escape(word) + r'(?![A-Za-z])', text, re.I):
                        break
                    lexical = ollama_translate(word, host=host, model=model, source_language=source_language,
                                               target_language=target_language, num_predict=num_predict,
                                               timeout=timeout, glossary=(), _retry=True,
                                               _phase=_phase + '/lexical_repair')
                    if not re.search(r'[\u3400-\u9fff]', lexical) or len(lexical) > 20:
                        break
                    value = re.sub(r'(?<![A-Za-z])' + re.escape(word) + r'(?![A-Za-z])',
                                   lambda _: lexical, value)
            if not quality_issues(text, value, glossary, target_language, source_language):
                print('已补译中文句子中残留的普通英文词。', flush=True)
                return value
        raise RuntimeError('译文检查未通过：' + ', '.join(issues))
    return translated


def split_chunks(text, limit):
    """Split without cutting a formatting token."""
    while len(text) > limit:
        ends = [m.end()-1 for m in re.finditer(r'[。！？\n]|[.!?][”’\x22\x27)]*\s+', text[:limit]) if m.end() >= limit//2]
        sentence = max(ends, default=-1)
        cut = sentence if sentence >= 0 else text.rfind(' ', limit // 2, limit + 1)
        cut = limit if cut < 0 else cut + 1
        for token in TOKEN.finditer(text):
            if token.start() < cut < token.end():
                cut = token.start() or token.end()
                break
        yield text[:cut]
        text = text[cut:]
    if text:
        yield text


class HtmlTranslator(HTMLParser):
    """Collect paragraph runs while retaining exact original markup slices."""
    format = 'html'

    def __init__(self, source, content_id=None, source_language='English'):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.lines = [0] + [m.end() for m in re.finditer('\n', source)]
        self.parts, self.run, self.stack = [], [], []
        self.excluded = set()
        self.scene_starts = set()
        self.new_scene = True
        self.content_id = content_id
        self.source_language = source_language
        self.feed(source)
        self.close()
        self.flush()

    def original_tag(self):
        line, column = self.getpos()
        start = self.lines[line - 1] + column
        return self.source[start:self.source.index('>', start) + 1]

    def active(self):
        return (not self.excluded and not any(tag in SKIP_TAGS for tag, _ in self.stack)
                and (not self.content_id or any(ident == self.content_id for _, ident in self.stack)))

    def flush(self):
        if self.run:
            if self.new_scene and any(k == 'text' and v.strip() for k,v in self.run):
                self.scene_starts.add(id(self.run))
                self.new_scene = False
            self.parts.append(self.run)
            self.run = []

    def markup(self, raw, inline=False):
        if inline and self.active():
            self.run.append(('tag', raw))
        else:
            self.flush()
            self.parts.append(raw)

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        classes = set((attr.get('class') or '').split())
        skip = self.content_id and (tag in {'nav','footer'} or attr.get('id') in {'add_comment','footer'}
                or classes.intersection({'navigation','pagination','byline','datetime','stats','meta'}))
        self.markup(self.get_starttag_text(), tag in INLINE_TAGS and not skip)
        if tag in {'hr','h1','h2','h3','article','section'} or re.match(r'chapter[-_]\d+', attr.get('id') or ''):
            self.new_scene = True
        if tag not in VOID_TAGS:
            if skip:
                self.excluded.add(len(self.stack))
            self.stack.append((tag, dict(attrs).get('id')))

    def handle_startendtag(self, tag, attrs):
        self.markup(self.get_starttag_text(), tag in INLINE_TAGS)

    def handle_endtag(self, tag):
        self.markup(self.original_tag(), tag in INLINE_TAGS)
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                self.excluded = {level for level in self.excluded if level < index}
                break

    def handle_data(self, data):
        if self.active():
            self.run.append(('text', data))
        else:
            self.parts.append(data)

    def handle_entityref(self, name):
        self.handle_data('&' + name + ';')

    def handle_charref(self, name):
        self.handle_data('&#' + name + ';')

    def handle_decl(self, decl):
        self.markup(self.original_tag())

    def handle_comment(self, data):
        self.markup('<!--' + data + '-->')

    def handle_pi(self, data):
        self.markup('<?' + data + '>')

    def runs(self):
        return [part for part in self.parts if isinstance(part, list)
                and translatable(''.join(html.unescape(v) for k, v in part if k == 'text'), self.source_language)]


def document_from_source(source, format='html', source_language='English', all_text=False):
    if format == 'txt':
        document = PlainTextDocument(source, 'Japanese')
        visible = source
    else:
        scope = 'chapters' if not all_text and re.search(r'<[A-Za-z][^>]*\s(?i:id)\s*=\s*(?:["\x27]chapters["\x27]|chapters(?=[\s>]))', source) else None
        document = HtmlTranslator(source, scope, 'Japanese')
        visible = ' '.join(v for part in document.parts if isinstance(part, list) for k, v in part if k == 'text')
    document.source_language = resolve_language(visible, source_language)
    return document


def encode_run(run, decode_entities=True):
    tokens, text = {}, ''
    for kind, value in run:
        if kind == 'tag':
            key = f'⟦{len(tokens)}⟧'
            tokens[key] = value
            text += key
        else:
            value = html.unescape(value) if decode_entities else value
            if TOKEN.search(value):
                raise RuntimeError('原文含有保留格式标记 ⟦数字⟧，请先改写这些标记。')
            text += value
    return text, tokens


def translate_document(document, translate, chunk_chars=1600, limit=None, retry_translate=None, prepared=None):
    runs = document.runs()
    selected = {id(run) for run in (runs if limit is None else runs[:limit])}
    completed, output = 0, []
    for part in document.parts:
        if isinstance(part, str):
            output.append(part)
        elif id(part) not in selected:
            output.append(''.join(value for _, value in part))
        else:
            text, tokens = encode_run(part, document.format != 'txt')
            translations = []
            ready, note = next(prepared) if prepared is not None else (None, '')
            chunks = [text] if ready is not None else list(split_chunks(text, chunk_chars))
            for chunk in chunks:
                if not translatable(chunk, document.source_language):
                    translations.append(chunk)
                    continue
                leading = chunk[:len(chunk) - len(chunk.lstrip())]
                trailing = chunk[len(chunk.rstrip()):]
                target = ready if ready is not None else (translate(chunk.strip(), note=note) if note else translate(chunk.strip()))
                if TOKEN.findall(target) != TOKEN.findall(chunk):
                    raise RuntimeError('译文格式标记校验失败，未写入输出文件。')
                translations.append(leading + target + trailing)
            target = ''.join(translations)
            if repetition_signals(text, target):
                if retry_translate is not None and len(chunks) > 1:
                    print('分块拼接出现疑似重复，重新处理该段分块。', flush=True)
                    repaired = []
                    for chunk in chunks:
                        if not translatable(chunk, document.source_language):
                            repaired.append(chunk)
                        else:
                            value = retry_translate(chunk.strip())
                            if TOKEN.findall(value) != TOKEN.findall(chunk):
                                raise RuntimeError('分块重试格式标记校验失败。')
                            repaired.append(chunk[:len(chunk)-len(chunk.lstrip())] + value + chunk[len(chunk.rstrip()):])
                    target = ''.join(repaired)
                if repetition_signals(text, target):
                    raise RuntimeError('该段存在疑似重复译句，已停止，保留原文并等待重译或复核。')
            if document.format != 'txt':
                target = html.escape(target, quote=False)
            for key, raw in tokens.items():
                target = target.replace(key, raw)
            output.append(target)
            completed += 1
            print(f'已翻译段落：{completed}/{len(selected)}', flush=True)
    return ''.join(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description='本地 Hy-MT2 HTML / TXT 英日译中（自动续传，不覆盖原文）')
    parser.add_argument('input', type=Path)
    parser.add_argument('-o', '--output', type=Path)
    parser.add_argument('--host', default='http://127.0.0.1:18080')
    parser.add_argument('--model', default='hy-mt2-p0')
    parser.add_argument('--source-language', default='English', help='English / Japanese / auto')
    parser.add_argument('--target-language', default='Chinese')
    parser.add_argument('--encoding', default='utf-8-sig')
    parser.add_argument('--num-predict', type=int, default=4096)
    parser.add_argument('--timeout', type=int, default=600)
    parser.add_argument('--chunk-chars', type=int, default=1600)
    parser.add_argument('--limit', type=int, help='只翻译前 N 段，生成 preview 文件')
    parser.add_argument('--all-text', action='store_true', help='AO3 文件也翻译元数据与作者附言')
    parser.add_argument('--dry-run', action='store_true', help='只检查文件和分段，不调用模型')
    parser.add_argument('--glossary', action='append', type=Path, default=[], help='JSON 术语文件，可重复')
    parser.add_argument('--work', default='')
    parser.add_argument('--batch-size', type=int, choices=[1,2,4], default=1)
    parser.add_argument('--literary', action='store_true')
    parser.add_argument('--contextual', action='store_true')
    parser.add_argument('--use-examples', action='store_true')
    parser.add_argument('--context-budget', type=int, default=500)
    parser.add_argument('--terms-db', type=Path, help='只读加载原工程 library.sqlite3 的词条')
    parser.add_argument('--project-id', help='数据库文章词表覆盖原作词表')
    parser.add_argument('--replace-output', action='store_true', help='成功后备份旧输出并更新译文')
    parser.add_argument('--layout', choices=['alternating','translated'], default='alternating', help='额外导出一段原文一段译文的双语 HTML（默认），或仅纯译文')
    parser.add_argument('--local-profile')
    args = parser.parse_args(argv)
    profile = models.validate(json.loads(args.local_profile)) if args.local_profile else None
    if profile:
        args.host, args.model, args.num_predict = profile['host'], profile['model'], profile['num_predict']
    if not 0<=args.context_budget<=500:
        parser.error('context-budget 范围 0–500')
    if args.chunk_chars < 100 or args.num_predict < 1 or (args.limit is not None and args.limit < 1):
        parser.error('chunk-chars 至少 100，num-predict 和 limit 必须为正数')
    output = args.output or args.input.with_name(args.input.stem + ('.preview.zh' if args.limit else '.zh') + args.input.suffix)
    profile_token = models.CURRENT.set(profile)
    ledger, ledger_token, run_status = None, None, 'failed'
    try:
        if args.input.resolve() == output.resolve():
            raise RuntimeError('输出路径不能与原文件相同。')
        if output.exists() and not args.replace_output:
            raise RuntimeError(f'输出文件已存在：{output}。请用 -o 指定新的文件名。')
        paired_path = bilingual_path(output) if args.layout == 'alternating' else None
        if paired_path and paired_path.exists() and not args.replace_output:
            raise RuntimeError(f'双语文件已存在：{paired_path}。请指定新输出名或允许备份更新。')
        format = file_format(args.input)
        source = read_source(args.input, args.encoding)
        document = document_from_source(source, format, args.source_language, args.all_text)
        language = document.source_language
        article_glossary = args.input.with_name(args.input.stem + '.terms.json')
        glossary_paths = ([article_glossary] if article_glossary.exists() else []) + args.glossary
        glossary, provenance = load_glossary(source, glossary_paths, args.work, args.terms_db,
                                              args.project_id, args.target_language, language)
        state_file, state = knowledge.article_state(args.input, source, language, args.work)
        if args.target_language.casefold() in {'chinese','zh','zh-cn','中文','简体中文'}:
            glossary = knowledge.apply_terms(glossary, state)
            if state['terms']:
                provenance.append(str(state_file))
        else:
            state['memory'] = {}
        count = len(document.runs())
        scope_label = 'TXT 非空行（保留换行和空行）' if format == 'txt' else ('AO3 正文章节' if document.content_id else '页面文本（跳过代码、样式等）')
        print(f'待翻译段落：{count}；范围：{scope_label}；源语言：{language}', flush=True)
        print(f'启用术语：{len(glossary)} 条；来源：{", ".join(provenance) or "无匹配词表"}', flush=True)
        if not count:
            raise RuntimeError('没有找到可翻译的正文，请检查源语言和文件编码。')
        if args.dry_run:
            return 0
        ledger = UsageLedger(Path(__file__).resolve().parents[1] / 'logs', args.model, args.host)
        ledger_token = CURRENT_LEDGER.set(ledger)
        tags = request_json(args.host, '/api/tags', timeout=15)
        names = [item.get('name') for item in tags.get('models', [])]
        if args.model not in names and args.model + ':latest' not in names:
            raise RuntimeError(f'本地服务未列出 {args.model}，请检查模型管理。')
        cache_path = args.input.with_name(args.input.name + '.hy-mt2-cache.jsonl')
        cache = {}
        if cache_path.exists():
            for line in cache_path.read_text(encoding='utf-8').splitlines():
                try:
                    row = json.loads(line)
                    if isinstance(row['translation'], str):
                        cache[row['key']] = row['translation']
                except (ValueError, KeyError, TypeError):
                    continue
        settings = {'host': args.host, 'model': args.model, 'source_language': language,
                    'target_language': args.target_language, 'num_predict': args.num_predict, 'timeout': args.timeout}
        counters = {'cache_hits': 0, 'requests': 0, 'invalidated': 0}
        cache_version = 5 if format == 'txt' or language == 'Japanese' else 4

        def translate(text, force=False, note='', probe=False, store=None, batch=False):
            active = relevant_terms(text, glossary)
            signature = [cache_version, settings, active, text]
            if profile and profile != models.DEFAULT:
                signature.append(profile)
            if active:
                signature.append(context_plan.references(text,glossary,args.context_budget)[0])
            if note or batch:
                signature.extend([note, 'batch-v1' if batch else 'guided-v1'])
            key = hashlib.sha256(json.dumps(signature, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
            legacy = hashlib.sha256(json.dumps([2, settings, text], sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
            cached = cache.get(key)
            if cached is None and (not profile or profile == models.DEFAULT) and not active and cache_version == 4 and not note and not batch:
                cached = cache.get(legacy)
            if cached is not None and not force:
                if TOKEN.findall(cached) == TOKEN.findall(text) and not quality_issues(text, cached, glossary, args.target_language, language):
                    counters['cache_hits'] += 1
                    return cached
                counters['invalidated'] += 1
            if probe:
                return None
            target = store
            if target is None:
                counters['requests'] += 1
                target = ollama_translate(text, **settings, glossary=glossary, context=note, max_extra=args.context_budget)
            if quality_issues(text, target, glossary, args.target_language, language):
                raise RuntimeError('译文未通过完整性或术语检查，不会保存为完整译稿。')
            with cache_path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps({'key': key, 'translation': target}, ensure_ascii=False) + '\n')
            cache[key] = target
            return target

        style = (Path(__file__).resolve().parents[1] / 'prompts' / 'literary.txt').read_text('utf8').strip() if args.literary else ''
        counters.update(batch_calls=0, batch_recovered=0, memory_hits=0, guided_segments=0)

        planner=context_plan.Planner(args.input,args.encoding,language,glossary,args.context_budget,args.use_examples)
        counters.update(rule_hits={},example_hits=0,context_budget=args.context_budget,context_plans={})

        def prepare():
            runs = document.runs()[:args.limit]
            previous = ''
            failures = 0
            for start in range(0, len(runs), args.batch_size):
                ready, notes, pending = {}, {}, {}
                for i, run in enumerate(runs[start:start+args.batch_size], start+1):
                    if id(run) in document.scene_starts:
                        previous = ''
                        if pending:
                            pending.clear()  # Earlier items fall back to individual calls at scene breaks.
                    text = encode_run(run, format != 'txt')[0].strip()
                    plan=planner.plan(i,text,previous,style,args.contextual)
                    note=plan['note']
                    counters['context_plans'][i]=planner.trace(plan)
                    ids=[x['id'] for x in plan['items'] if x['state']=='采用' and x['kind']=='偏好']
                    if ids:
                        counters['rule_hits'][i]=ids
                    counters['example_hits']+=int(any(x['kind']=='记忆' and x['state']=='采用' for x in plan['items']))
                    previous = TOKEN.sub('', text)
                    notes[i] = note
                    if note:
                        counters['guided_segments'] += 1
                    remembered = state['memory'].get(str(i))
                    if remembered and remembered['source'] == text:
                        value = remembered['target']
                        if TOKEN.findall(value) == TOKEN.findall(text) and not quality_issues(text,value,glossary,args.target_language,language):
                            counters['rule_hits'].pop(i,None)
                            ready[i] = value
                            counters['memory_hits'] += 1
                            continue
                    if (args.batch_size == 1 or failures >= 2 or note or plan['prefix'] or TOKEN.search(text)
                            or len(text) > min(300, args.chunk_chars) or args.target_language != 'Chinese'):
                        continue
                    hit = translate(text, note=note, probe=True)
                    if hit is None:
                        hit = translate(text, note=note, probe=True, batch=True)
                    if hit is not None:
                        ready[i] = hit
                    else:
                        pending[i] = text
                if len(pending) > 1:
                    counters['requests'] += 1
                    counters['batch_calls'] += 1
                    try:
                        valid = local_batch.generate(pending, settings, glossary, '', request_json, include_refs=False)
                    except RuntimeError as exc:
                        print('批量调用失败，改为逐段翻译：', exc, flush=True)
                        valid = {}
                    failures = failures + 1 if not valid else 0
                    counters['batch_recovered'] += len(pending) - len(valid)
                    for i, value in valid.items():
                        ready[i] = translate(pending[i], store=value, note='', batch=True)
                for i in notes:
                    yield ready.get(i), notes[i]

        result = translate_document(document, translate, args.chunk_chars, args.limit,
                                    retry_translate=lambda text: translate(text, force=True), prepared=prepare())
        translated_count = min(args.limit, count) if args.limit else count
        paired = render_bilingual(source,result,format,language,args.input.stem,args.all_text,args.limit) if paired_path else None
        if args.limit and format == 'txt':
            newline = '\r\n' if '\r\n' in source else '\n'
            result = f'【试译预览：仅前 {translated_count}/{count} 段，其余保留原文】' + newline + newline + result
        elif args.limit:
            banner = (f'<aside style="background:#fff1bf;padding:20px;color:#662b00">'
                      f'试译预览：只翻译前 {translated_count}/{count} 段，其余仍为原文。请勿作为完整译稿。</aside>')
            result = re.sub(r'(<body\b[^>]*>)', lambda m: m.group(0) + banner, result, count=1, flags=re.I)
            if '<body' not in result.lower():
                result = banner + result
            result = re.sub(r'(<title\b[^>]*>)', lambda m: m.group(0) + '【试译预览】', result, count=1, flags=re.I)
        backup = None
        if output.exists():
            backup = output.with_name(output.name + '.' + datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.bak')
            output.replace(backup)
        with output.open('x', encoding='utf-8-sig', newline='') as stream:
            stream.write(result)
        paired_backup = None
        if paired_path:
            if paired_path.exists():
                paired_backup = paired_path.with_name(paired_path.name+'.'+datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.bak')
                paired_path.replace(paired_backup)
            with paired_path.open('x',encoding='utf-8-sig',newline='') as stream:
                stream.write(paired)
        report = {'complete': not bool(args.limit), 'mode': 'preview' if args.limit else 'full',
                  'source': str(args.input.resolve()), 'source_sha256': hashlib.sha256(source.encode()).hexdigest(),
                  'output': str(output.resolve()), 'total_segments': count, 'translated_segments': translated_count,
                  'format': format, 'source_language': language, 'source_encoding': args.encoding,
                  'batch_size': args.batch_size, 'contextual': args.contextual, 'literary': args.literary,
                  'glossary_terms': len(glossary), 'glossary_sources': provenance, 'cache_version': cache_version,
                  'layout': args.layout, 'bilingual_output': str(paired_path.resolve()) if paired_path else None,
                  'bilingual_backup': str(paired_backup) if paired_backup else None,
                  'checks': ['format_tokens', 'untranslated_english', 'japanese_residue', 'term_targets', 'repeated_translation'], **counters,
                  'backup': str(backup) if backup else None, 'model_usage': ledger.summary()}
        output.with_name(output.name + '.quality.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f'完成{"（仅前 %s 段预览，其余保留原文）" % args.limit if args.limit else ""}：{output}', flush=True)
        if paired_path:
            print(f'双语对照：{paired_path}',flush=True)
        run_status = 'completed'
        return 0
    except (OSError, UnicodeError, RuntimeError, ValueError) as exc:
        print(f'翻译失败：{exc}\n已完成的请求已缓存，修复后执行同一命令即可续传。', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        run_status = 'interrupted'
        print('\n翻译已中断；重新执行同一命令可续传。', file=sys.stderr)
        return 130
    finally:
        models.CURRENT.reset(profile_token)
        if ledger_token is not None:
            CURRENT_LEDGER.reset(ledger_token)
        if ledger is not None:
            usage = ledger.finish(run_status)
            print(f'本次模型调用：{usage["model_calls"]}；已记录 token：{usage["known_total_tokens"]}；用量未知调用：{usage["calls_with_unknown_usage"]}', flush=True)
            print(f'用量报告：{ledger.summary_path}', flush=True)


if __name__ == '__main__':
    raise SystemExit(main())
