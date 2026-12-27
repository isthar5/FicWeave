"""P0.6 offline import and local workbench endpoints."""
import json
import re
from pathlib import Path
from library import ao3, fandoms, knowledge, memory, wiki, works
from library.db import Library
from library.paths import data_root
from library.paths import PILOT, WORKSPACE
def suggestions(path, encoding):
    if not (data_root()/'library.sqlite3').exists():
        return []
    doc = ao3.parse_file(path,encoding)
    rows = []
    with Library(create=False) as lib:
        ident, version = works.find(lib,works.fields_of(doc),doc['content_sha256'])
        ids = [r['fandom_id'] for r in lib.all('SELECT fandom_id FROM work_fandoms WHERE work_id=?',(ident,))] if version else []
        if not ids:
            summary = fandoms.summary(lib,doc['metadata'],doc['language'])
            if summary['status']=='identified':
                ids=summary['fandom_ids']
        for fid in ids:
            for e in knowledge.entries(lib,fid,category='character_name'):
                names=e['content'].get('names',{})
                target=knowledge._first_name(names.get('zh-CN') or names.get('zh') or '')
                if target:
                    rows.append((e['key'],target,e['source_label'] or 'Wiki'))
    return rows


def handle(lib, path, data):
    fandoms.seed(lib)
    op = data.get('op')
    fid = data.get('fandom')
    name = str(data.get('name','')).strip()[:120]
    if op == 'register':
        if not name or fandoms.get(lib, fandoms.pick_id([name])):
            raise ValueError('请使用新的作品名称。')
        fid = fandoms.upsert(lib,name,[x.strip() for x in data.get('aliases','').split(',') if x.strip()],fandom_id=fandoms.pick_id([name]))
    if fid and not fandoms.get(lib,fid):
        raise ValueError('原作不存在')
    message = ''
    if op in ('add','toggle','delete','lookup','refresh','offline','import','manual','official'):
        if not fid:
            raise ValueError('请先选择原作')
        if op=='official':
            wiki.add_source(lib,fid,'official',name,data['url'])
        elif op in ('import','manual'):
            kind=data.get('kind') if op=='import' else 'manual'
            content=data.get('content','')
            if not isinstance(content,str) or len(content)>2000000 or not name:
                raise ValueError('请填写来源与内容，最多 200 万字符。')
            if kind=='local_json':
                from html_quality import validate_terms
                obj=json.loads(content)
                terms=validate_terms(obj.get('terms') if isinstance(obj,dict) else obj)
                pairs=[(t['source'],t['target']) for t in terms]
            elif kind=='local_markdown':
                cells=[[c.strip(' *') for c in line.strip().strip('|').split('|')]
                       for line in content.splitlines() if line.strip().startswith('|')]
                pairs=[(c[0],c[1]) for c in cells if len(c)>=2 and c[0] not in ('原文','原名','英文','日文','术语')
                       and re.search('[一-龥]',c[1])]
            elif kind=='manual':
                pairs=[(name,content)]
            else:
                raise ValueError('资料格式无效')
            if not pairs or len(pairs)>5000 or any(not a.strip() or not b.strip() or max(len(a),len(b))>200 for a,b in pairs):
                raise ValueError('请提供 1–5000 对有效名称，单项最多 200 字。')
            with lib.transaction():
                for source,target in pairs:
                    knowledge.record(lib,fid,'character_name',source,{'names':{'zh-CN':target}},
                                     source_label=name if op=='import' else '手动录入')
            message=f'已处理 {len(pairs)} 项，仅作候选。'
        elif op=='add':
            lang=data['lang']
            if lang not in ('en','ja','zh'):
                raise ValueError('无效语言')
            wiki.add_source(lib,fid,'wiki_'+lang,name,data['url'],lang)
        elif op in ('toggle','delete'):
            row=next((r for r in wiki.sources(lib,fid) if r['source_id']==data['source_id']),None)
            if not row:
                raise ValueError('来源不存在')
            if op=='toggle':
                wiki.update_source(lib,row['source_id'],enabled=int(not row['enabled']))
            else:
                wiki.remove_source(lib,row['source_id'])
        else:
            if op!='offline' and data.get('allow_network') is not True:
                raise ValueError('未确认联网')
            result=knowledge.lookup(lib,fid,name,offline=op=='offline',refresh=op=='refresh')
            message=json.dumps({k:result[k] for k in ('requests','candidates','errors')},ensure_ascii=False)
    doc=ao3.parse_file(path,data.get('encoding','utf-8-sig'))
    meta=doc['metadata']
    summary=fandoms.summary(lib,meta,doc['language'])
    if op=='inspect':
        wid, version = works.find(lib,works.fields_of(doc),doc['content_sha256'])
        linked = lib.all('SELECT fandom_id FROM work_fandoms WHERE work_id=?',(wid,)) if version else []
        if len(linked)==1:
            fid=linked[0]['fandom_id']
    if op=='archive':
        selected={'fandom_ids':[fid]} if fid else None
        if not selected and summary['status']!='identified':
            raise ValueError('存在未知或冲突标签，请先手动选择原作')
        result=works.archive(lib,doc,confirm=True,selection=selected)
        message='归档完成，文章编号 '+str(result['work_id'])
    ids=summary['fandom_ids']
    if not fid and len(ids)==1 and summary['status']=='identified':
        fid=ids[0]
    return dict(summary=summary,metadata=meta,selected=fid,message=message,
                fandoms=lib.all('SELECT fandom_id,canonical_name FROM fandoms WHERE enabled=1'),
                sources=wiki.sources(lib,fid) if fid else [],works=lib.count('works'),
                entries=knowledge.entries(lib,fid) if fid else [])
