"""Local review operations, using registered sources only."""
import html
import sqlite3
import bookshelf
import context_plan
from pathlib import Path
import re
import time

import article_knowledge as knowledge
from audit_html_translation import audit
from bilingual_export import render, output_path, extract_for_audit
from html_quality import load_glossary, quality_issues
from text_support import file_format, read_source
from translate_html_ollama import document_from_source, encode_run, TOKEN


def glossary(path, source, language, work):
    terms_file = path.with_name(path.stem + '.terms.json')
    base, provenance = load_glossary(source, [terms_file] if terms_file.exists() else [],
                                     work=work, source_lang=language)
    file, state = knowledge.article_state(path, source, language, work)
    if state['terms']:
        provenance.append(str(file))
    return knowledge.apply_terms(base, state), provenance


def clean_name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 120 or re.search(r'[\x00-\x1f⟦⟧]', value):
        raise ValueError('请填写 1–120 字的单行术语，不含格式标记。')
    return value.strip()


def recover_paired(doc, raw, path, fmt, lang):
    units, errors, _ = extract_for_audit(raw, read_source(path), fmt, lang)
    if errors:
        raise ValueError(errors[0])
    values = iter(units)
    selected = {id(r) for r in doc.runs()}
    chunks = []
    for part in doc.parts:
        if isinstance(part, str):
            chunks.append(part)
        elif id(part) not in selected:
            chunks.append(''.join(v for _, v in part))
        else:
            original, value = next(values)
            if '\r\n' not in raw:
                value = value.replace('\r\n', '\n')
            if TOKEN.findall(original) != TOKEN.findall(value):
                raise ValueError('双语版省略了原文标签，需提供纯译稿才能校订。')
            if fmt != 'txt':
                tokens = encode_run(part)[1]
                value = TOKEN.sub(lambda m: tokens[m[0]], html.escape(value, quote=False))
            chunks.append(value)
    return ''.join(chunks)


def review(path, data, regenerate=None):
    work = data.get('work', '')
    if not isinstance(work, str) or len(work) > 200:
        raise ValueError('原作名称无效')
    raw = read_source(path, data.get('encoding', 'utf-8-sig'))
    fmt = file_format(path)
    doc = document_from_source(raw, fmt, data.get('language', 'auto'))
    lang = doc.source_language
    file, state = knowledge.article_state(path, raw, lang, work)
    terms, _ = glossary(path, raw, lang, work)
    out = path.with_name(path.stem + '.zh' + path.suffix)
    target = read_source(out) if out.exists() else None
    def aligned(value):
        if value is None:
            return None
        other=document_from_source(value,fmt,lang)
        if len(doc.parts)!=len(other.parts):
            return None
        for a,b in zip(doc.parts,other.parts):
            if type(a)!=type(b):
                return None
            if isinstance(a,str):
                if a!=b and (fmt=='txt' or a.replace('\r\n','\n')!=b.replace('\r\n','\n')):
                    return None
            elif encode_run(a,fmt!='txt')[1]!=encode_run(b,fmt!='txt')[1]:
                return None
        return other
    translated=aligned(target)
    problem = ''
    if translated is None and output_path(out).is_file():
        try:
            target = recover_paired(doc, raw, output_path(out), fmt, lang)
            translated=aligned(target)
            problem = '已从现有双语稿载入，导出时另存。'
        except ValueError as exc:
            problem = str(exc)
    revision = knowledge.digest([file.name, state, target, terms])
    op = data['op']
    if op != 'open' and data.get('revision') != revision:
        raise ValueError('原文、词表或译稿已变更，请重新打开校订。')
    runs = doc.runs()
    lines = [encode_run(run, fmt != 'txt')[0] for run in runs]
    def plan(n):
        previous=TOKEN.sub('',lines[n-2]) if n>1 and id(runs[n-1]) not in doc.scene_starts else ''
        style=(Path(__file__).resolve().parents[1]/'prompts/literary.txt').read_text('utf8').strip() if data.get('literary') is True else ''
        planner=context_plan.Planner(path,data.get('encoding','utf-8-sig'),lang,terms,
                                     data.get('context_budget',500),data.get('use_examples') is True)
        return planner.plan(n,lines[n-1],previous,style,data.get('contextual') is True)
    if op=='rules':
        import literary_rules
        n=data.get('number')
        if type(n)!=int or not 1<=n<=len(lines):
            raise ValueError('段落不存在')
        context_plan.budget(data.get('context_budget',500))
        result=literary_rules.manage(path,data,lines[n-1],lang)
        result['context']=plan(n)
        return result
    if op in ('term', 'remove'):
        name = clean_name(data['name'])
        if not any(name.casefold() in TOKEN.sub('', s).casefold() for s in lines):
            raise ValueError('术语未在正文中出现。')
        state['terms'] = [t for t in state['terms'] if t['source'].casefold() != name.casefold()]
        if op == 'term':
            state['terms'].append({'source': name, 'target': clean_name(data['value'])})
        knowledge.persist(file, state)
        return {'saved': True}
    pairs, positions = [], []
    if target is not None and translated is None:
        problem = '译稿结构与原文不一致，仅可管理术语。'
    selected = {id(p) for p in runs}
    group = state['history'].get(knowledge.digest(target), {})
    for index, run in enumerate(doc.parts):
        if id(run) not in selected:
            continue
        positions.append(index)
        n = str(len(positions))
        text = lines[int(n)-1]
        base = encode_run(translated.parts[index], fmt != 'txt')[0] if translated else ''
        versions = group.get(n, [])
        value = versions[-1]['target'] if versions else base
        memory = state['memory'].get(n)
        tags=[re.match(r'<(/?[a-z0-9]+)',v.lower()) for k,v in run if k=='tag']
        pairs.append({'source': text, 'base': base, 'value': value, 'versions': versions,
                      'tags':[m[1] if m else '' for m in tags],
                      'confirmed': bool(memory and memory['target'] == value.strip()),
                      'issues': quality_issues(text, value, terms, source_lang=lang) if translated else []})
    if op == 'open':
        plain = [TOKEN.sub('', s) for s in lines]
        try:
            from library_bridge import suggestions as wiki_suggestions
            suggestions = knowledge.candidates(plain, terms, extra=wiki_suggestions(path,data.get('encoding','utf-8-sig')))
        except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
            problem = f'外部归档读取失败，已仅使用本篇和内置词表：{exc}'
            suggestions = knowledge.candidates(plain, terms, root=None)
        return dict(revision=revision, pairs=pairs, editable=bool(translated), warning=problem,
                    shelf=bookshelf.attach(path,data,lang,pairs),
                    candidates=suggestions, overrides=state['terms'])
    if not translated:
        raise ValueError('请先生成结构匹配的全文译稿。')
    if op in ('save', 'confirm', 'revoke', 'regenerate', 'api'):
        number = data['number']
        if type(number) is not int or not 1 <= number <= len(pairs):
            raise ValueError('段落不存在')
        pair, n = pairs[number-1], str(number)
        if op == 'api':
            import custom_api
            return custom_api.translate(pair['source'], lang, terms, pair['value'], data)
        if op == 'regenerate':
            if not regenerate:
                raise ValueError('此入口未连接本地模型。')
            previous = lines[number-2] if number>1 and id(runs[number-1]) not in doc.scene_starts else ''
            hint=plan(number)['note']
            return regenerate(pair['source'], lang, terms, previous, dict(data,rule_note=hint))
        if op == 'revoke':
            state['memory'].pop(n, None)
        else:
            value = data['value']
            if (not isinstance(value, str) or not value.strip() or len(value) > 100000 or '\x00' in value
                    or (fmt == 'txt' and re.search(r'[\r\n]', value))
                    or TOKEN.findall(value) != TOKEN.findall(pair['source'])):
                raise ValueError('译文为空、过长、改变了 TXT 行数或格式标记。')
            if op == 'confirm':
                errors = quality_issues(pair['source'], value, terms, source_lang=lang)
                if errors:
                    raise ValueError('请先处理：' + '、'.join(errors))
                state['memory'][n] = dict(source=pair['source'].strip(), target=value.strip())
            versions = state['history'].setdefault(knowledge.digest(target), {}).setdefault(n, [])
            versions.append(dict(time=time.time(), target=value, action=op))
        bookshelf.edit(path,data,lang,pair,value if op!='revoke' else None,lambda:knowledge.persist(file,state))
        return {'saved': True}
    if op != 'export':
        raise ValueError('未知校订操作')
    chunks = [part if isinstance(part,str) else ''.join(v for _,v in part) for part in translated.parts]
    for pair, index in zip(pairs, positions):
        if not pair['versions']:
            continue
        value = pair['value']
        if fmt != 'txt':
            tokens = encode_run(doc.parts[index])[1]
            value = TOKEN.sub(lambda m: tokens[m[0]], html.escape(value, quote=False))
        chunks[index] = value
    edited = ''.join(chunks)
    report = audit(raw, edited, terms, lang, fmt)
    if not report['passed']:
        raise ValueError('校订稿检验未通过：' + '、'.join(
            f"第{x.get('segment','?')}段 {x['message']}" for x in report['issues'][:5]))
    bilingual = data.get('bilingual', True)
    result = render(raw, edited, fmt, lang, path.stem) if bilingual else edited
    return dict(content=result, name=path.stem + ('.review.bilingual.zh.html' if bilingual else '.review.zh'+path.suffix),
                warnings=len(report['warnings']))
