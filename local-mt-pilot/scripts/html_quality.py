"""Scoped glossary loading and deterministic translation checks."""
import html
import json
import re
import sqlite3
from pathlib import Path
from text_support import KANA
from repetition_quality import repetition_signals

ROOT = Path(__file__).resolve().parents[1]
KEEP_WORDS = {'alpha', 'beta', 'omega', 'ph', 'twt', 'bsky', 'tumblr', 'twitter', 'youtube',
              'reddit', 'ao3', 'npc', 'ooc', 'rpg', 'au', 'abo'}


def validate_terms(terms):
    if not isinstance(terms, list):
        raise ValueError('术语必须是数组')
    result = {}
    for term in terms:
        if not isinstance(term, dict) or not all(isinstance(term.get(k), str) and term[k].strip() for k in ('source', 'target')):
            raise ValueError('每个术语必须包含 source 和 target 字符串')
        for field in ('aliases', 'wrong_targets'):
            if not isinstance(term.get(field, []), list) or not all(isinstance(x, str) for x in term.get(field, [])):
                raise ValueError(f'术语 {field} 必须是字符串数组')
        result[term['source'].casefold()] = dict(term)
    return list(result.values())


def load_glossary(source, paths=(), work='', database=None, project_id=None, target_lang='Chinese', source_lang='English'):
    terms, provenance = [], []
    chinese = target_lang.casefold() in {'chinese', 'zh', 'zh-cn', '中文', '简体中文'}
    if chinese and work in ('abo','soulmate','sentinel','hanahaki','au'):
        paths = [ROOT / 'presets' / (work + '.json'), *paths]
    for path in paths:
        path = Path(path)
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if isinstance(data, dict) and data.get('target_lang'):
            canonical = lambda lang: 'zh-CN' if lang.casefold() in {'chinese', 'zh', 'zh-cn', '中文', '简体中文'} else lang.casefold()
            if canonical(data['target_lang']) != canonical(target_lang):
                raise ValueError('术语包目标语言与当前任务不一致')
        terms.extend(validate_terms(data['terms'] if isinstance(data, dict) else data))
        provenance.append(str(path.resolve()))
    if database:
        # Read-only connection; never construct Store (it mutates active jobs).
        with sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            lang = 'zh-CN' if chinese else target_lang
            if project_id:
                project = db.execute('SELECT work,target_lang FROM projects WHERE id=?', (project_id,)).fetchone()
                if not project or project['target_lang'] != lang:
                    raise ValueError('数据库项目不存在或目标语言不同')
                work = project['work']
            if not work:
                raise ValueError('--terms-db 需要同时指定 --work 或 --project-id')
            scopes = ['work:' + work.casefold()]
            if project_id:
                scopes.append('project:' + project_id)
            for scope in scopes:
                for row in db.execute('SELECT source,target,aliases FROM terms WHERE scope=? AND target_lang=? ORDER BY created_at', (scope, lang)):
                    term = dict(row)
                    term['aliases'] = json.loads(term['aliases'])
                    terms.append(term)
        provenance.append(str(Path(database).resolve()))
    return validate_terms(terms), provenance


def term_matches(text, terms):
    candidates = []
    for term in terms:
        flags = 0 if term.get('case_sensitive') else re.I
        for name in [term['source'], *term.get('aliases', [])]:
            if name:
                # Japanese has no spaces around names and particles. Western
                # aliases still require Western word boundaries to avoid substrings.
                if re.search(r'[\u30a1-\u30fa\uff66-\uff9f]', name) and not re.search(r'[\u3400-\u9fff]', name):
                    pattern = r'(?<![\u30a1-\u30fa\u30fc\uff66-\uff9f])' + re.escape(name) + r'(?![\u30a1-\u30fa\u30fc\uff66-\uff9f])'
                elif re.search(r'[\u3040-\u30ff\u3400-\u9fff\uff66-\uff9f]', name):
                    pattern = re.escape(name)
                else:
                    pattern = r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])'
                for match in re.finditer(pattern, text, flags):
                    candidates.append((match.start(), match.end(), term))
    selected = []
    for start, end, term in sorted(candidates, key=lambda x: (-(x[1] - x[0]), x[0])):
        if not any(start < right and end > left for left, right, _ in selected):
            selected.append((start, end, term))
    return sorted(selected, key=lambda x: x[0])


def relevant_terms(text, terms):
    found = {}
    for _, _, term in term_matches(text, terms):
        found[term['source']] = term
    return list(found.values())


def normalize_terms(source, target, terms):
    active = relevant_terms(source, terms)
    for term in sorted(active, key=lambda t: -len(t['source'])):
        for variant in term.get('wrong_targets', []):
            target = target.replace(variant, term['target'])
    # Replace only English entity strings that occur in the supplied source;
    # whole-word boundaries avoid changing unrelated substrings and attributes.
    replacements = term_matches(target, active)
    for start, end, term in reversed(replacements):
        target = target[:start] + term['target'] + target[end:]
    return target


def quality_issues(source, target, terms=(), target_lang='Chinese', source_lang='English'):
    issues = []
    chinese = target_lang.casefold() in {'chinese', 'zh', 'zh-cn', '中文', '简体中文'}
    source = re.sub(r'\s+', ' ', re.sub(r'⟦\d+⟧', ' ', html.unescape(source))).strip()
    target = re.sub(r'⟦\d+⟧', '', html.unescape(target)).strip()
    if not target:
        return ['empty']
    if chinese:
        if repetition_signals(source, target):
            issues.append('repeated_translation')
        kana_text = re.sub(r'https?://\S+|[\w.+-]+@[\w.-]+', '', target)
        for term in relevant_terms(source, terms):
            if re.search(KANA, term['target']):
                kana_text = kana_text.replace(term['target'], '')
        remaining_kana = re.findall(KANA + r'[\u3041-\u3096\u30a1-\u30fa\uff66-\uff9f\u30fc]*', kana_text)
        if remaining_kana:
            issues.append('japanese_residue:' + ','.join(dict.fromkeys(remaining_kana))[:120])
        if source_lang == 'Japanese' and re.search(KANA, source) and source == target:
            issues.append('untranslated_japanese')
        meaningful = re.sub(r'https?://\S+|\b[\w.+-]+@[\w.-]+\b', '', source)
        for term in relevant_terms(source, terms):
            for name in [term['source'], *term.get('aliases', [])]:
                meaningful = re.sub(r'(?<!\w)' + re.escape(name) + r'(?!\w)', '', meaningful, flags=re.I)
            if term['target'] not in target:
                issues.append('term:' + term['source'] + '→' + term['target'])
        words = re.findall(r'[A-Za-z]+', meaningful)
        cjk = len(re.findall(r'[\u3400-\u9fff]', target))
        latin = len(re.findall('[A-Za-z]', target))
        if cjk:
            residual_text = re.sub(r'https?://\S+|[\w.+-]+@[\w.-]+|@[\w_]+', '', target)
            for literal in re.findall(r'</?[A-Za-z][^>]*>',source):
                residual_text=residual_text.replace(literal,'')
            allowed = KEEP_WORDS | {t['target'].casefold() for t in terms}
            residual = sorted({word for word in re.findall(r'[A-Za-z]+', residual_text)
                               if word.islower() and len(word) >= 4 and word.casefold() not in allowed})
            if residual:
                issues.append('untranslated_words:' + ','.join(residual))
        if (len(words)>=2 and source==target and cjk==0) or (len(words) >= 3 and (cjk == 0 or (len(words) >= 6 and latin > max(50, cjk * 2)))):
            issues.append('untranslated')
        elif source == target and not cjk and len(words) == 1 and words[0].casefold() not in KEEP_WORDS:
            if words[0].islower() or words[0].casefold() in {'yes','no','hello','why','what','wait','please','sorry','thanks','stop','help','go','okay'}:
                issues.append('untranslated')
        if len(source) > 100 and len(target) < len(source) * 0.10:
            issues.append('too_short')
    return issues
