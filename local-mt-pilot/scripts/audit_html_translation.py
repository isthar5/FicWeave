"""Check the complete HTML against source, including archived term coverage."""
import argparse
import html
import json
import re
from collections import Counter
from pathlib import Path

from html_quality import load_glossary, quality_issues, relevant_terms
from translate_html_ollama import document_from_source, encode_run
from text_support import KANA, translatable, file_format, read_source
from bilingual_export import is_bilingual, extract_for_audit


def audit(source, target, glossary, source_language='English', format='html', all_text=False):
    a = document_from_source(source, format, source_language, all_text)
    language = a.source_language
    issues, residual, term_counts, kana_residual, warnings = [], Counter(), Counter(), Counter(), []
    paired = is_bilingual(target)
    if paired:
        units,errors,language=extract_for_audit(source,target,format,language,all_text)
        issues.extend({'level':'error','message':error} for error in errors)
        structure_equal=not errors
        tags_equal=structure_equal
    else:
        b = document_from_source(target, format, language, all_text)
        original = [p for p in a.parts if isinstance(p, list)]
        translated = [p for p in b.parts if isinstance(p, list)]
        units=[(encode_run(old,format!='txt')[0],encode_run(new,format!='txt')[0]) for old,new in zip(original,translated)]
        tags_equal = re.findall(r'<[^>]*>', source) == re.findall(r'<[^>]*>', target) if format == 'html' else None
        structure_equal = tags_equal if format == 'html' else (
            re.findall(r'\r\n|\r|\n', source) == re.findall(r'\r\n|\r|\n', target)
            and [not line.strip() for line in source.splitlines()] == [not line.strip() for line in target.splitlines()])
        if len(original) != len(translated):
            issues.append({'level': 'error', 'message': '正文文本容器数量不同'})
    if not structure_equal:
        issues.append({'level': 'error', 'message': 'HTML 标签发生变化' if format == 'html' else 'TXT 行数、换行或空行结构发生变化'})
    total, unchanged, chinese = 0, 0, 0
    for source_text,target_text in units:
        if not translatable(source_text, language):
            continue
        total += 1
        plain_source = re.sub(r'⟦\d+⟧', '', source_text).strip()
        plain_target = re.sub(r'⟦\d+⟧', '', target_text).strip()
        unchanged += plain_source == plain_target
        chinese += bool(re.search(r'[\u3400-\u9fff]', plain_target))
        for issue in quality_issues(source_text, target_text, glossary, source_lang=language):
            issues.append({'segment': total, 'level': 'error', 'message': issue})
        residual.update(re.findall(r'[A-Za-z]{3,}', plain_target))
        kana_residual.update(re.findall(KANA + r'[\u3041-\u3096\u30a1-\u30fa\uff66-\uff9f\u30fc]*', plain_target))
        if (language == 'Japanese' and plain_source == plain_target and re.search(r'[\u3400-\u9fff]', plain_source)
                and not re.search(KANA, plain_source)
                and not any(t['target'] == plain_target for t in relevant_terms(source_text, glossary))):
            warnings.append({'segment': total, 'message': '纯汉字段落与原文相同，中日共用汉字无法仅靠字符规则判定，请人工核对。'})
        for term in relevant_terms(source_text, glossary):
            term_counts[term['source'] + '→' + term['target']] += 1
    if not total:
        issues.append({'level': 'error', 'message': '没有识别到可核验的正文，不能判为检验通过。'})
    return {'checked_segments': total, 'segments_with_chinese': chinese, 'source_language': language, 'format': format,
            'layout': 'alternating' if paired else 'translated',
            'structure_basis': 'paired-source-and-inline-format' if paired else 'original-document',
            'unchanged_segments': unchanged, 'identical_markup': tags_equal,
            'identical_structure': structure_equal, 'warnings': warnings, 'requires_review': bool(warnings),
            'issues': issues, 'residual_latin_words': dict(residual.most_common()),
            'residual_japanese': dict(kana_residual.most_common()),
            'term_coverage_by_segment': dict(term_counts), 'passed': not issues,
            'execution': {'method': 'deterministic_code_only', 'model_calls': 0, 'model_tokens': 0}}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('target', type=Path)
    parser.add_argument('-o', '--output', type=Path)
    parser.add_argument('--source-language', default='auto')
    parser.add_argument('--encoding', default='utf-8-sig')
    parser.add_argument('--work', default='')
    args = parser.parse_args()
    source = read_source(args.source, args.encoding)
    format = file_format(args.source)
    language = document_from_source(source, format, args.source_language).source_language
    article_glossary = args.source.with_name(args.source.stem + '.terms.json')
    glossary, _ = load_glossary(source, [article_glossary] if article_glossary.exists() else [], work=args.work, source_lang=language)
    from article_knowledge import article_state, apply_terms
    glossary = apply_terms(glossary, article_state(args.source, source, language, args.work)[1])
    result = audit(source, read_source(args.target), glossary, language, format)
    formatted = json.dumps(result, ensure_ascii=False, indent=2)
    print(formatted)
    if args.output:
        args.output.write_text(formatted, encoding='utf-8')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
