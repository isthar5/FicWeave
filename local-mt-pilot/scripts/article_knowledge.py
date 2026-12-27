"""Offline suggestions and article-scoped, explicitly approved knowledge."""
import hashlib
import html
import json
from pathlib import Path
import re
import uuid
from collections import defaultdict

from html_quality import term_matches, validate_terms

WORKSPACE = Path(__file__).resolve().parents[2]
NAME = re.compile(r"\b[A-Z][a-zA-Z'’-]{2,}\b|[ァ-ヺー]{3,}|[一-龥]{2,5}(?=さん|様|君|ちゃん|先生)")
STOP = set('The And That This There Then They She His Her You Why How But Yes What When With Are Was Not Had Can For All One Just From Did Would Could Have Who Your Here'.lower().split())


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def article_state(path, source, language, work):
    scope = digest([source.replace('\r\n','\n'), language, work.strip()])
    file = path.with_name(path.name + '.p05.' + scope[:16] + '.json')
    state = json.loads(file.read_text('utf8')) if file.exists() else {'terms': [], 'history': {}, 'memory': {}}
    return file, state


def persist(file, state):
    temp = file.with_name(file.name + '.' + uuid.uuid4().hex + '.tmp')
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf8')
    temp.replace(file)


def apply_terms(base, state):
    overrides = validate_terms(state['terms'])
    keys = {t['source'].casefold() for t in overrides}
    result = []
    for item in base:
        if item['source'].casefold() in keys:
            continue
        result.append({**item, 'aliases': [n for n in item.get('aliases', []) if n.casefold() not in keys]})
    for t in overrides:
        old = next((x for x in base if x['source'].casefold() == t['source'].casefold()), {})
        result.append({**t, 'case_sensitive':old.get('case_sensitive',False),
                       'aliases': [n for n in old.get('aliases', []) if n.casefold() not in keys]})
    return result


def candidates(lines, terms, root=WORKSPACE, extra=()):
    choices = defaultdict(list)
    names = {}
    for name, value, origin in extra:
        key = name.casefold()
        names[key] = name
        choices[key].append({'value': value[:120], 'origin': origin})
    known = {n.casefold(): t['target'] for t in terms for n in [t['source'], *t.get('aliases', [])]}
    names.update({n.casefold(): n for t in terms for n in [t['source'], *t.get('aliases', [])] if n})
    sensitive = {n.casefold() for t in terms if t.get('case_sensitive')
                 for n in [t['source'], *t.get('aliases', [])]}
    entries = [{'source': n, 'case_sensitive': k in sensitive} for k,n in names.items()]
    found = {}
    for number, line in enumerate(lines, 1):
        hits = [(a, b) for a, b, _ in term_matches(line, entries)]
        covered = set()
        for a, b in hits:
            covered.update(range(a, b))
        hits += [(m.start(), m.end()) for m in NAME.finditer(line)
                 if m.start() not in covered and m[0].casefold() not in STOP]
        for a, b in sorted(hits):
            name = line[a:b]
            key = name.casefold()
            item = found.setdefault(key, dict(name=names.get(key, name), count=0, positions=[],
                                               active=known.get(key, ''), choices=choices.get(key, [])))
            item['count'] += 1
            if not item['positions'] or item['positions'][-1] != number:
                item['positions'].append(number)
    return sorted((v for v in found.values() if v['count'] >= 2 or v['active'] or v['choices']),
                  key=lambda v: (-v['count'], v['name']))
