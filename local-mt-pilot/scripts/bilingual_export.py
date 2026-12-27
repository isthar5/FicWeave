"""A paired reader with explicit source/translation roles and stable segment IDs."""
import hashlib
import html
from html.parser import HTMLParser
from pathlib import Path
import re
from urllib.parse import urlsplit

ALLOWED = {'em','i','strong','b','span','a','br','img','sup','sub','s','u','small','mark','q'}
VOID = {'br','img'}


class InlineCleaner(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.output, self.stack = [], []

    def handle_starttag(self, tag, attrs):
        if tag not in ALLOWED:
            return
        kept = []
        for key, value in attrs:
            if value is None:
                continue
            if key in {'href','src'}:
                scheme = urlsplit(value).scheme.lower()
                if scheme not in {'','http','https','mailto'}:
                    continue
            if (tag == 'a' and key == 'href') or (tag == 'img' and key in {'src','alt'}) or key == 'title':
                kept.append((key,value))
        extra = ''.join(' ' + key + '="' + html.escape(value, quote=True) + '"' for key,value in sorted(kept))
        self.output.append('<'+tag+extra+'>')
        if tag not in VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in self.stack:
            while self.stack:
                item=self.stack.pop()
                self.output.append('</'+item+'>')
                if item == tag:
                    break

    def handle_data(self, data):
        self.output.append(html.escape(data, quote=False))


def clean_inline(value):
    parser=InlineCleaner();parser.feed(value);parser.close()
    for tag in reversed(parser.stack):
        parser.output.append('</'+tag+'>')
    return ''.join(parser.output)


def output_path(path):
    path=Path(path)
    stem=path.stem[:-3] if path.stem.endswith('.zh') else path.stem
    return path.with_name(stem+'.bilingual.zh.html')


def source_units(source, format, language, all_text=False):
    from translate_html_ollama import document_from_source
    doc=document_from_source(source,format,language,all_text)
    return doc,[p for p in doc.parts if isinstance(p,list)],{id(p) for p in doc.runs()}


def render(source, target, format='html', language='English', title='双语对照', all_text=False, limit=None):
    from translate_html_ollama import document_from_source
    doc, originals, selected=source_units(source,format,language,all_text)
    translated=[p for p in document_from_source(target,format,doc.source_language,all_text).parts if isinstance(p,list)]
    if len(originals)!=len(translated):
        raise ValueError('双语导出失败：原文与译文的段落容器数量不一致。')
    blocks=[]
    for old,new in zip(originals,translated):
        if id(old) not in selected:
            continue
        if limit is not None and len(blocks)>=limit:
            break
        original=''.join(v for _,v in old)
        translation=''.join(v for _,v in new)
        if format=='txt':
            original,translation=html.escape(original),html.escape(translation)
        number=len(blocks)+1
        blocks.append(f'<section class="pair" data-hy-pair="{number}"><div class="source" data-hy-role="source">{clean_inline(original)}</div><div class="translation" data-hy-role="translation">{clean_inline(translation)}</div></section>')
    digest=hashlib.sha256(source.encode('utf-8')).hexdigest()
    css='body{margin:40px auto;padding:0 24px;max-width:800px;color:#233044;background:#f7f9fc;font:18px/1.9 Georgia,"Microsoft YaHei",serif}header{margin-bottom:32px}h1{font-size:26px}.note{font:14px/1.7 system-ui;color:#53657c}.pair{margin:24px 0;padding:20px;background:white;border:1px solid #dee5ee;border-radius:12px;break-inside:avoid}.source{color:#627087;font:16px/1.8 Georgia,serif;margin-bottom:14px;white-space:pre-wrap}.translation{white-space:pre-wrap}a{color:#215ea6}img{max-width:100%}@media print{body{background:white}.pair{border:0;padding:0}}'
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="hy-layout" content="alternating">'
            f'<meta name="hy-source-sha256" content="{digest}"><meta name="hy-source-format" content="{format}">'
            f'<meta name="hy-target-sha256" content="{hashlib.sha256(target.encode("utf-8")).hexdigest()}">'
            + (f'<meta name="hy-preview-limit" content="{limit}">' if limit else '') +
            f'<title>{html.escape(title)} · 双语对照</title><style>{css}</style></head><body>'
            f'<header><h1>{html.escape(title)}</h1><p class="note">{"试译预览，非完整译稿 · " if limit else ""}双语对照 · 每段先原文、后译文 · 共 {len(blocks)} 段。纯译文另行保留。</p></header>'
            + ''.join(blocks)+'</body></html>')


class PairReader(HTMLParser):
    def __init__(self, value):
        super().__init__(convert_charrefs=False)
        self.rows=[];self.row=None;self.role=None;self.depth=0;self.buffer=[];self.meta={};self.errors=[]
        self.feed(value);self.close()
        if self.row is not None or self.role is not None:
            self.errors.append('双语段落没有闭合。')

    def handle_starttag(self, tag, attrs):
        attrs=dict(attrs)
        if tag=='meta':
            self.meta[attrs.get('name','')]=attrs.get('content','')
        if self.role:
            if tag=='div': self.depth+=1
            self.buffer.append(self.get_starttag_text());return
        if tag=='section' and 'data-hy-pair' in attrs:
            if self.row is not None:self.errors.append('双语段落发生嵌套。')
            self.row={'id':attrs['data-hy-pair']}
        elif tag=='div' and attrs.get('data-hy-role') in {'source','translation'}:
            if self.row is None:
                self.errors.append('原文/译文位于段落外。');return
            self.role=attrs['data-hy-role'];self.depth=1;self.buffer=[]

    def handle_startendtag(self, tag, attrs):
        if self.role:self.buffer.append(self.get_starttag_text())
        elif tag=='meta':self.meta[dict(attrs).get('name','')]=dict(attrs).get('content','')

    def handle_endtag(self, tag):
        if self.role:
            if tag=='div':
                self.depth-=1
                if self.depth==0:
                    if self.role in self.row:self.errors.append('同一段原文或译文出现多次。')
                    self.row[self.role]=''.join(self.buffer);self.role=None;return
            self.buffer.append('</'+tag+'>')
        elif tag=='section' and self.row is not None:
            self.rows.append(self.row);self.row=None

    def handle_data(self, data):
        if self.role:self.buffer.append(data)
    def handle_entityref(self,name):
        if self.role:self.buffer.append('&'+name+';')
    def handle_charref(self,name):
        if self.role:self.buffer.append('&#'+name+';')


def is_bilingual(value):
    return bool(re.search(r'<meta\s+name=[\"\x27]hy-layout[\"\x27]\s+content=[\"\x27]alternating[\"\x27]',value,re.I))


def extract_for_audit(source, target, format, language, all_text=False):
    from translate_html_ollama import HtmlTranslator, encode_run
    doc,parts,selected=source_units(source,format,language,all_text)
    originals=[p for p in parts if id(p) in selected]
    reader=PairReader(target);errors=list(reader.errors);pairs=[]
    if 'hy-preview-limit' in reader.meta:
        errors.append('试译预览不能判为完整译稿。')
    if reader.meta.get('hy-source-sha256') != hashlib.sha256(source.encode('utf-8')).hexdigest():
        errors.append('双语文件的原文指纹不匹配。')
    if len(reader.rows)!=len(originals) or [r['id'] for r in reader.rows]!=[str(i+1) for i in range(len(originals))]:
        errors.append('双语段落缺失、重复或顺序改变。')
    for number,(original,row) in enumerate(zip(originals,reader.rows),1):
        raw=''.join(v for _,v in original)
        expected=clean_inline(html.escape(raw) if format=='txt' else raw)
        if 'source' not in row or 'translation' not in row:
            errors.append(f'第 {number} 段缺少原文或译文。');continue
        if clean_inline(row['source']).replace('\r\n','\n')!=expected.replace('\r\n','\n'):
            errors.append(f'第 {number} 段显示的原文发生变化。')
        if re.findall(r'<[^>]*>',expected)!=re.findall(r'<[^>]*>',clean_inline(row['translation'])):
            errors.append(f'第 {number} 段行内格式不一致。')
        units=[p for p in HtmlTranslator('<p>'+row['translation']+'</p>').parts if isinstance(p,list)]
        target_parts=[item for part in units for item in part]
        source_text,_=encode_run(original,format!='txt')
        translated_text,_=encode_run(target_parts)
        pairs.append((source_text,translated_text))
    return pairs,errors,doc.source_language
