"""Versioned local guidance. Never inject a whole chapter or automatic Wiki prose."""
import json
import re
from library.db import Library, dumps, now
from library.paths import data_root
import bookshelf

LEVELS = ['canon','global','language','fandom','character','relationship','series','article','au','chapter','segment']
LABELS = ['原作事实','全局','语言','原作偏好','人物','人物关系','系列','本篇偏好','本篇 AU','章节状态','当前段落']
LABEL = dict(zip(LEVELS,LABELS))


def ensure(lib):
    if not lib.one("SELECT 1 FROM sqlite_master WHERE name='literary_rules'"):
        lib.backup('before-rules')
        lib.execute("""CREATE TABLE IF NOT EXISTS literary_rules(
           id INTEGER PRIMARY KEY, level TEXT NOT NULL, binding TEXT NOT NULL,
           name TEXT NOT NULL, cue TEXT NOT NULL, value TEXT NOT NULL, active INTEGER NOT NULL,
           since INTEGER NOT NULL, created TEXT NOT NULL)""")


def clean(s,limit):
    if not isinstance(s,str) or len(s)>limit or re.search(r'[\x00-\x1f⟦⟧]',s):
        raise ValueError(f'请输入不超过 {limit} 字的单行文本。')
    return s.strip()


class Rules:
    def __init__(self,lib,wid,vid,language):
        self.wid,self.vid=wid,vid
        self.bindings={}
        self.segments={}
        self.au=[]
        def bind(level,key,label=''):
            self.bindings[dumps([level,key])]=dict(level=level,label=LABEL[level]+(' · '+label if label else ''))
        bind('global','*')
        bind('language',language,language)
        if wid:
            bind('article',wid)
            bind('au',wid)
            self.au=[r['key'] for r in lib.all("SELECT key FROM work_settings WHERE work_id=? AND kind='au' AND status!='rejected'",(wid,))]
            self.segments={r['position']:r for r in lib.all("""SELECT s.position,s.source,c.chapter_id,c.position AS chapter
              FROM segments s JOIN chapters c USING(chapter_id) WHERE c.version_id=?""",(vid,))}
            fids=lib.all('SELECT fandom_id FROM work_fandoms WHERE work_id=?',(wid,))
            if len(fids)==1:
                fid=fids[0]['fandom_id']
                bind('canon',fid,fid)
                bind('fandom',fid,fid)
                for t in lib.all("SELECT kind,name FROM work_tags WHERE work_id=? AND kind IN ('character','relationship')",(wid,)):
                    bind(t['kind'],[fid,t['name']],t['name'])
                work=lib.one('SELECT series,author FROM works WHERE work_id=?',(wid,))
                for series in json.loads(work['series']):
                    if isinstance(series,dict) and series.get('name'):
                        ident=series.get('id') or [work['author'],series['name']]
                        bind('series',[fid,ident],series['name'])
        self.rows=lib.all('SELECT * FROM literary_rules ORDER BY id DESC')

    def resolve(self,n,source):
        choices=dict(self.bindings)
        seg=self.segments.get(n)
        if seg and seg['source'].strip()==re.sub(r'⟦\d+⟧','',source).strip():
            for level,key in [('chapter',seg['chapter_id']),('segment',[self.vid,n])]:
                choices[dumps([level,key])]=dict(level=level,label=LABEL[level]+f" · 第 {seg['chapter']} 章 / 第 {n} 段")
        rows=[]
        seen=set()
        for item in self.rows:
            if item['binding'] not in choices or item['since']>n:
                continue
            key=(item['binding'],item['name'],item['since'])
            state='历史版本' if key in seen else '' if item['active'] else '已停用'
            seen.add(key)
            if not state and item['cue'] and item['cue'].casefold() not in re.sub(r'⟦\d+⟧','',source).casefold():
                state='未命中关键词'
            rows.append(dict(item,label=choices[item['binding']]['label'],state=state))
        rows.sort(key=lambda x:(LEVELS.index(x['level']),x['since'],x['id']),reverse=True)
        au=bool(self.au or any(x['level']=='au' and x['active'] and x['state']!='历史版本' for x in rows))
        used={}
        lines=[]
        for r in rows:
            if r['state']:
                continue
            if au and r['level']=='canon':
                r['state']='AU 隔离'
            elif r['name'] in used:
                r['state']='被覆盖 · '+used[r['name']]
            else:
                line=r['name']+'：'+r['value']
                if sum(map(len,lines))+len(line)>440:
                    r['state']='超过提示长度'
                    continue
                lines.append(line)
                used[r['name']]=r['label']
                r['state']='生效'
        note=('仅作参考，原文事实和格式优先，不补写背景：\n'+'\n'.join(lines)) if lines else ''
        return dict(choices=choices,rows=rows,au=self.au,note=note,archived=bool(self.wid))


def load(path,encoding,language):
    if not (data_root()/'library.sqlite3').exists():
        return None
    with Library() as lib:
        if not lib.one("SELECT 1 FROM sqlite_master WHERE name='literary_rules'"):
            return None
        wid,vid=bookshelf.locate(lib,path,encoding)
        return Rules(lib,wid,vid,language)


def manage(path,data,source,language):
    n=data['number']
    with Library() as lib:
        ensure(lib)
        wid,vid=bookshelf.locate(lib,path,data.get('encoding','utf-8-sig'))
        with lib.transaction():
            rules=Rules(lib,wid,vid,language)
            result=rules.resolve(n,source)
            action=data.get('action','list')
            if action=='list':
                return result
            if action=='save':
                binding=data['binding']
                if binding not in result['choices']:
                    raise ValueError('当前段落不能使用该范围。')
                level=result['choices'][binding]['level']
                name=clean(data['key'],48)
                value=clean(data['text'],200)
                cue=clean(data.get('cue',''),64)
                if not name or not value or (level=='character' and not cue):
                    raise ValueError('请填写名称和内容。人物规则还需要原文关键词。')
                if level=='relationship' and not cue and sum(x['level']==level for x in result['choices'].values())>1:
                    raise ValueError('本文有多组人物关系，请填写本段适用的关键词。')
                since=n if level in ('chapter','segment') else 0
                active=1
            elif action in ('disable','restore'):
                row=next((x for x in result['rows'] if x['id']==data['rule']),None)
                if not row:
                    raise ValueError('未找到当前范围内的规则。')
                level,binding,name,value,cue,since=[row[k] for k in ('level','binding','name','value','cue','since')]
                active=int(action=='restore')
            else:
                raise ValueError('未知操作')
            lib.execute('INSERT INTO literary_rules(level,binding,name,cue,value,active,since,created) VALUES(?,?,?,?,?,?,?,?)',
                        (level,binding,name,cue,value,active,since,now()))
            return Rules(lib,wid,vid,language).resolve(n,source)
