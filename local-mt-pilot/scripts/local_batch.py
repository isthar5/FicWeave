"""Optional short, plain-paragraph batches. No remote fallback."""
from collections import Counter
import json
import re

from html_quality import quality_issues, normalize_terms, term_matches
from model_usage import usage_phase


def guidance(text, previous, style, contextual):
    notes = []
    if style:
        notes.append(style)
    if contextual and previous and re.search(r'\b(he|her|she|they|him|it|you)\b|[「“"]|彼|あの|それ', text, re.I):
        notes.append('前文仅供判断指代，不要输出：' + previous[-120:])
    return '\n'.join(notes)


def parse_reply(reply, items, terms, language, target):
    try:
        rows = json.loads(reply)
    except (ValueError, TypeError):
        return {}
    if not isinstance(rows, list) or not all(
            isinstance(row, dict) and set(row) == {'id', 'text'} and type(row['id']) is int
            and row['id'] in items and isinstance(row['text'], str) for row in rows):
        return {}
    counts = Counter(r['id'] for r in rows)
    values = Counter(r['text'].strip() for r in rows)
    result = {}
    for row in rows:
        i, value = row['id'], row['text'].strip()
        if counts[i] != 1 or values[value] != 1 or re.search(r'[\r\n⟦⟧{}\[\]]', value):
            continue
        source = items[i]
        value = normalize_terms(source, value, terms)
        if value == source or not re.search('[一-龥]', value) or quality_issues(source, value, terms, target, language):
            continue
        result[i] = value
    return result


def generate(items, settings, terms, style, request, include_refs=True):
    refs = sorted({s[a:b] + '→' + t['target'] for s in items.values() for a, b, t in term_matches(s, terms)}) if include_refs else []
    prompt = (f"将以下各项从{settings['source_language']}翻译成{settings['target_language']}。"
              "仅返回 JSON 数组，每项保留整数 id，text 只含该项译文。不合并、不遗漏、不重复。\n"
              + style + '\n' + '；'.join(refs) + '\n'
              + json.dumps([dict(id=i, text=s) for i, s in items.items()], ensure_ascii=False))
    with usage_phase('batch'):
        response = request(settings['host'], '/api/generate', {
            'model': settings['model'], 'prompt': prompt, 'stream': False,
            'options': {'num_ctx': 8192, 'num_predict': settings['num_predict'], 'seed': 42, 'temperature': 0.2}
        }, settings['timeout'])
    if response.get('done') is not True or response.get('done_reason') == 'length':
        return {}
    return parse_reply(response.get('response'), items, terms, settings['source_language'], settings['target_language'])
