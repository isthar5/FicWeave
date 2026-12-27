"""Per-segment local context, with deterministic selection and auditable estimates."""
import re
from collections import defaultdict
from html_quality import term_matches, quality_issues
from local_batch import guidance

CAPS=(0,80,150,300,500)
PREFIX='参考下面的翻译：\n'
HEADER='\n以下信息仅供理解语境，不要翻译或复述：\n'
TAIL='\n\n仅翻译以下当前片段：'
SAFETY='仅作参考，原文事实和格式优先，不补写背景：\n'


def budget(value):
    if type(value) is not int or not 0<=value<=500:
        raise ValueError('每段额外提示预算应为 0–500 的整数。')
    return value


def estimate(text):
    # Local heuristic, not the model tokenizer. Count punctuation and non-ASCII conservatively.
    return sum((len(x)+2)//3 if x.isascii() and x.isalnum() else (len(x)*5+3)//4 if not x.isascii() else 1
               for x in re.findall('[a-zA-Z0-9]+|[^\\x00-\\x7f]+|.',text,re.S))


def wrap(note):
    return HEADER+note+TAIL if note else ''


def references(text,terms,cap):
    chosen=[]
    audit=[]
    for line in dict.fromkeys(text[a:b]+' 翻译成 '+t['target'] for a,b,t in term_matches(text,terms)):
        candidate=PREFIX+'\n'.join(chosen+[line])+'\n\n'
        ok=estimate(candidate)<=min(80,cap)
        if ok:
            chosen.append(line)
        audit.append(dict(kind='术语',text=line,state='采用' if ok else '术语提示超限，保留程序校验'))
    return (PREFIX+'\n'.join(chosen)+'\n\n' if chosen else ''),audit


class Planner:
    def __init__(self,path,encoding,language,terms,limit=500,examples=False):
        import literary_rules
        import bookshelf
        from library import knowledge
        from library.db import Library
        from library.paths import data_root
        self.limit=budget(limit)
        self.language=language
        self.terms=terms
        self.rules=None
        self.refs=defaultdict(dict)
        self.names=[]
        if not (data_root()/'library.sqlite3').is_file():
            return
        with Library() as lib:
            wid,vid=bookshelf.locate(lib,path,encoding)
            if lib.one("SELECT 1 FROM sqlite_master WHERE name='literary_rules'"):
                self.rules=literary_rules.Rules(lib,wid,vid,language)
            if not wid:
                return
            if examples and lib.one("SELECT 1 FROM sqlite_master WHERE name='shared_examples'"):
                for x in bookshelf.examples(lib,wid,language):
                    self.refs[x['source']][x['target']]=x['id']
            ids=lib.all('SELECT fandom_id FROM work_fandoms WHERE work_id=?',(wid,))
            if len(ids)!=1:
                return
            for e in knowledge.entries(lib,ids[0]['fandom_id'],category='character_name',status_in=('verified','human')):
                names=e['content'].get('names',{})
                src=knowledge._first_name(names.get('ja' if language=='Japanese' else 'en', '')) or e['key']
                dst=knowledge._first_name(names.get('zh-CN',''))
                if src and dst and not re.search(r'[\r\n⟦⟧]',src+dst) and len(src)+len(dst)<=96:
                    self.names.append(dict(source=src,target=dst,id=e['entry_id']))

    def plan(self,n,text,previous='',style='',contextual=False):
        text=text.strip()
        prefix,audit=references(text,self.terms,self.limit)
        candidates=[]
        def add(kind,value,level,ident=None,reason=''):
            item=dict(kind=kind,text=value,id=ident,state=reason,level=level)
            audit.append(item)
            if not reason:
                candidates.append(item)
        resolved=self.rules.resolve(n,text) if self.rules else {'rows':[]}
        for r in resolved['rows']:
            if r['state'] in ('历史版本','已停用','未命中关键词'):
                continue
            level=3 if r['level'] in ('chapter','segment','au') else 2
            add('偏好',r['name']+'：'+r['value'],level,r['id'],'' if r['state']=='生效' else r['state'])
        active=term_matches(text,self.terms)
        by_name=defaultdict(dict)
        for t in self.names:
            by_name[t['source']][t['target']]=t
        for a,b,t in term_matches(text,self.names):
            if t['source'] not in by_name:
                continue
            options=by_name.pop(t['source'])
            reason='已有明确术语' if any(a<j and i<b for i,j,_ in active) else '多个译名冲突' if len(options)>1 else ''
            add('Wiki',text[a:b]+' → '+t['target'],2,t['id'],reason)
        if style:
            add('文风',style,3 if candidates or prefix else 2)
        examples=self.refs.get(text,{})
        if examples:
            val,ident=next(iter(examples.items()))
            reason=''
            if len(examples)>1:
                reason='多个译例冲突'
            elif resolved.get('note'):
                reason='本段偏好优先'
            elif not 12<=len(text)<=300 or '⟦' in text or quality_issues(text,val,self.terms,source_lang=self.language):
                reason='长度、格式或质量不符'
            add('记忆','同原作确认译例：'+val,3,ident,reason)
        prev=guidance(text,previous,'',contextual)
        # Prefer unresolved pronouns, speaker changes and short replies.
        if prev:
            starts=re.match(r'^[“"「『\s]*(?:he\b|she\b|they\b|it\b|彼|それ|あの)',text,re.I)
            dialogue=re.search(r'[“"「『]',text) and len(text)<100
            ambiguous=len(active)>1 or len(set(re.findall(r'\b(?:he|she|they|you|him|her|them)\b',text.lower())))>=2
            if not (starts or dialogue or ambiguous):
                add('前文','未引用上一段',3,reason='指代风险较低')
                prev=''
        if prev:
            add('前文',prev,4 if len(active)>1 or len(candidates)>1 else 3)
        level=max([1 if prefix or any(x['kind']=='术语' for x in audit) else 0]+[x['level'] for x in candidates])
        cap=min(self.limit,CAPS[level])
        lines=[]
        note=''
        for item in candidates:
            trial=SAFETY+'\n'.join(lines+[item['text']])
            if estimate(prefix+wrap(trial))>cap:
                item['state']='预算不足'
                continue
            item['state']='采用'
            lines.append(item['text'])
            note=trial
        return dict(level=level if cap else 0,cap=cap,estimate=estimate(prefix+wrap(note)),note=note,
                    prefix=prefix,items=audit)

    @staticmethod
    def trace(plan):
        return dict(level=plan['level'],cap=plan['cap'],estimate=plan['estimate'],
                    items=[{k:v for k,v in row.items() if k!='text'} for row in plan['items']])
