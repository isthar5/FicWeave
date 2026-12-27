"""Local bookshelf and explicitly shared human examples."""
from collections import defaultdict
from pathlib import Path
from difflib import SequenceMatcher
from library import works, reading, fandoms, ao3
from library.db import Library, dumps, fingerprint, now
from library.paths import data_root

def prepare(lib):
    if not lib.one("SELECT 1 FROM sqlite_master WHERE name='shared_examples'"):
        lib.backup('before-shelf')
        lib.execute("""CREATE TABLE IF NOT EXISTS shared_examples(
          id INTEGER PRIMARY KEY, work_id INTEGER REFERENCES works ON DELETE CASCADE,
          version_id INTEGER REFERENCES work_versions ON DELETE CASCADE, number INTEGER,
          context TEXT, source TEXT, target TEXT, reason TEXT, created TEXT,
          UNIQUE(version_id,number))""")


def context(lib, wid, language):
    ids=lib.all('SELECT fandom_id FROM work_fandoms WHERE work_id=?',(wid,))
    if len(ids)!=1:
        return None
    au=lib.all("SELECT key,value FROM work_settings WHERE work_id=? AND kind='au' ORDER BY key",(wid,))
    relationships=lib.all("SELECT name FROM work_tags WHERE work_id=? AND kind='relationship' ORDER BY name",(wid,))
    if lib.one("SELECT 1 FROM sqlite_master WHERE name='literary_rules'"):
        rows=lib.all("""SELECT name,value,active FROM literary_rules WHERE id IN
          (SELECT MAX(id) FROM literary_rules WHERE binding=? GROUP BY name) ORDER BY name""",(dumps(['au',wid]),))
        au.extend(dict(key=x['name'],value=x['value']) for x in rows if x['active'])
    return dumps([ids[0]['fandom_id'],language,au,relationships])


def locate(lib,path,encoding):
    doc=ao3.parse_file(path,encoding)
    wid,v=works.find(lib,works.fields_of(doc),doc['content_sha256'])
    if v and lib.one('SELECT 1 FROM works WHERE work_id=? AND current_version_id=?',(wid,v['version_id'])):
        return wid,v['version_id']
    return None,None


def examples(lib,wid,lang):
    key=context(lib,wid,lang)
    if not key:
        return []
    rows=lib.all("""SELECT e.*,w.title FROM shared_examples e JOIN works w ON w.work_id=e.work_id
        AND w.current_version_id=e.version_id WHERE e.context=? AND e.work_id!=? ORDER BY e.id DESC""",(key,wid))
    valid={w for w in {r['work_id'] for r in rows} if context(lib,w,lang)==key}
    return [r for r in rows if r['work_id'] in valid]


def matches(text,rows):
    text=text.strip()
    if len(text)<8:
        return []
    out=[]
    for row in rows:
        other=row['source']
        if text==other:
            score=1
        elif max(len(text),len(other))<=600 and abs(len(text)-len(other))<=len(text)*.32:
            seq=SequenceMatcher(None,text,other)
            if seq.quick_ratio()<.85:
                continue
            score=seq.ratio()
        else:
            continue
        if score>=.85:
            out.append(dict(row,similarity=round(score*100,1)))
    return sorted(out,key=lambda x:-x['similarity'])[:3]


def for_file(path,encoding,lang):
    if not (data_root()/'library.sqlite3').exists():
        return []
    with Library() as lib:
        prepare(lib)
        wid,_=locate(lib,path,encoding)
        return examples(lib,wid,lang) if wid else []


def attach(path,data,lang,pairs):
    if not (data_root()/'library.sqlite3').exists():
        return {}
    with Library() as lib:
        prepare(lib)
        wid,vid=locate(lib,path,data.get('encoding','utf-8-sig'))
        if not wid:
            return {}
        row=lib.one('SELECT last_read_position,reading_status FROM works WHERE work_id=?',(wid,))
        shared={x['number']:x for x in lib.all('SELECT * FROM shared_examples WHERE version_id=?',(vid,))}
        refs=examples(lib,wid,lang)
        for i,p in enumerate(pairs,1):
            p['shared']=shared.get(i)
            p['examples']=matches(p['source'],refs)
        chapters=lib.all("""SELECT c.title,c.position,min(s.position) AS start FROM chapters c
            JOIN segments s USING(chapter_id) WHERE c.version_id=? GROUP BY c.chapter_id ORDER BY c.position""",(vid,))
        meta=lib.one('SELECT title,author FROM works WHERE work_id=?',(wid,))
        return dict(wid=wid,vid=vid,tracking=reading.enabled(lib),can_share=bool(context(lib,wid,lang)),
                    chapters=chapters,**meta,**row)


def edit(path,data,lang,pair,value,save):
    if not (data_root()/'library.sqlite3').exists():
        return save()
    with Library() as lib:
        prepare(lib)
        wid,vid=locate(lib,path,data.get('encoding','utf-8-sig'))
        if not wid:
            if data.get('share'):
                raise ValueError('请先归档本文。')
            return save()
        n=data['number']
        action=data['op']
        reason=str(data.get('reason',''))[:500]
        key=context(lib,wid,lang)
        with lib.transaction():
            lib.insert('correction_history',work_id=wid,fingerprint=fingerprint(pair['source']),
                       action=action,before_text=pair['value'],after_text=value,reason=reason,origin=f'local:{vid}:{n}')
            reading.record(lib,wid,'corrected',detail={'number':n,'action':action})
            if action in ('confirm','revoke'):
                lib.execute('DELETE FROM shared_examples WHERE version_id=? AND number=?',(vid,n))
            if action=='confirm' and data.get('share') is True:
                if not key or len(pair['source'].strip())<8:
                    raise ValueError('跨篇记忆需要单一原作和至少 8 字的原文。')
                lib.execute('INSERT INTO shared_examples(work_id,version_id,number,context,source,target,reason,created) VALUES(?,?,?,?,?,?,?,?)',
                            (wid,vid,n,key,pair['source'].strip(),value.strip(),reason,now()))
            save()


def patterns(lib):
    """Summarize distinct confirmed edits, never activate a substitution automatically."""
    changes=defaultdict(set)
    rows=lib.all("""SELECT origin,before_text,after_text,action FROM correction_history
        WHERE origin LIKE 'local:%' ORDER BY correction_id DESC LIMIT 5000""")
    confirmed=set()
    seen=set()
    for row in rows:
        key=row['origin']
        if key in seen:
            continue
        if row['action']=='revoke':
            seen.add(key)
            continue
        if row['action']=='confirm':
            confirmed.add(key)
        old,new=row['before_text'],row['after_text']
        if key not in confirmed or not old or not new or old==new:
            continue
        seen.add(key)
        if max(len(old),len(new))>1200:
            continue
        for op,a,b,c,d in SequenceMatcher(None,old,new).get_opcodes():
            if op in ('insert','delete'):
                a,c=max(0,a-1),max(0,c-1)
                b,d=min(len(old),b+1),min(len(new),d+1)
            if op!='equal' and 1<=b-a<=40 and 1<=d-c<=40:
                changes[(old[a:b],new[c:d])].add(key)
    rows=[dict(old=a,new=b,count=len(keys)) for (a,b),keys in changes.items() if len(keys)>1]
    return sorted(rows,key=lambda r:-r['count'])[:30]


def handle(app,data):
    with Library() as lib:
        prepare(lib)
        op=data.get('op')
        wid=data.get('wid')
        if op=='tracking':
            reading.set_enabled(lib,data['enabled'] is True)
        elif op=='clear':
            reading.clear(lib)
        elif op=='export':
            return dict(events=reading.events(lib,limit=lib.count('reading_events')))
        elif op=='favorite':
            works.set_favorite(lib,wid,data['value'] is True)
        elif op=='forget':
            lib.execute('DELETE FROM shared_examples WHERE id=?',(data['example'],))
        elif op=='status':
            works.set_reading(lib,wid,data['status'],0 if data['status']=='unread' else None)
        elif op=='progress':
            n=data['number']
            if type(n)!=int or n<1:
                raise ValueError('段号无效')
            with lib.transaction():
                row=lib.one('SELECT * FROM works WHERE work_id=? AND current_version_id=?',(wid,data['vid']))
                if row and reading.enabled(lib):
                    if row['reading_status']=='unread':
                        works.set_reading(lib,wid,'reading',str(n))
                    else:
                        lib.update('works','work_id',wid,last_read_position=str(n),last_read_at=now())
            return {'ok':True}
        elif op!='list':
            raise ValueError('未知图书馆操作')
        filters={k:v for k,v in data.get('filters',{}).items() if v and k in
                 ('author','character','relationship','series','tag','au','language','reading_status','favorite','search','fandom')}
        result=works.list_works(lib,**filters,limit=40,offset=max(0,int(data.get('offset',0))))
        for row in result['works']:
            v=lib.one('SELECT * FROM work_versions WHERE version_id=?',(row['current_version_id'],))
            if not v:
                continue
            p=Path(v['source_path']).resolve()
            if p.is_file() and p.suffix.lower() in ('.html','.htm','.txt','.xhtml') and (
                    p.parent in [Path(d).resolve() for d in app.source_dirs] or p.is_relative_to((app.directory/'uploads').resolve())):
                row['file']=app.register(p)
                row['translated']=any(p.with_name(p.stem+s).exists() for s in ('.zh'+p.suffix,'.bilingual.zh.html'))
            row.update(encoding=v['encoding'],segments=v['segment_count'])
        result.update(stats=reading.stats(lib),patterns=patterns(lib),fandoms=fandoms.list_fandoms(lib),
                      shared=lib.all('SELECT e.*,w.title FROM shared_examples e JOIN works w USING(work_id) ORDER BY e.id DESC'),
                      edits=lib.all('SELECT c.*,w.title FROM correction_history c JOIN works w USING(work_id) ORDER BY correction_id DESC LIMIT 50'))
        return result
