"""Loopback inference profiles for the workbench and its translation worker."""
import http.client
import json
import re
from contextvars import ContextVar
from urllib.parse import urlsplit

CURRENT = ContextVar('local_profile', default=None)
DEFAULT = dict(engine='ollama', host='http://127.0.0.1:18080', model='hy-mt2-p0',
               temperature=0.7, top_p=0.6, num_ctx=8192, num_predict=4096, keep_alive=5)


def validate(data):
    if not isinstance(data, dict) or data.keys() != DEFAULT.keys():
        raise ValueError('模型配置字段不完整或不受支持')
    p = data.copy()
    if p['engine'] not in ('ollama', 'openai'):
        raise ValueError('不支持的本地接口')
    host = str(p['host']).rstrip('/')
    if not re.fullmatch(r'https?://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}(?:/v1)?', host) or not urlsplit(host).port:
        raise ValueError('本地服务仅支持本机地址和端口，例如 http://127.0.0.1:18080')
    p['host'] = host.removesuffix('/v1') + ('/v1' if p['engine']=='openai' else '')
    if not isinstance(p['model'], str) or not re.fullmatch(r'[\w./:@+-]{1,180}', p['model']):
        raise ValueError('请填写有效的模型 ID')
    for key, low, high in [('temperature',0,2), ('top_p',0.01,1), ('num_ctx',1024,65536),
                           ('num_predict',64,32768), ('keep_alive',0,120)]:
        types = (int,float) if key in ('temperature','top_p') else (int,)
        if type(p[key]) not in types or not low <= p[key] <= high:
            raise ValueError(f'{key} 应在 {low} 到 {high} 之间')
    if p['engine']=='ollama' and p['num_predict'] >= p['num_ctx']:
        raise ValueError('输出上限需小于上下文窗口')
    return p


def fetch(p, path, body=None, timeout=5):
    url = urlsplit(p['host'])
    cls = http.client.HTTPSConnection if url.scheme=='https' else http.client.HTTPConnection
    conn = cls(url.hostname, url.port, timeout=timeout)
    try:
        conn.request('GET' if body is None else 'POST', url.path + path,
                     None if body is None else json.dumps(body).encode(), {'Content-Type':'application/json'})
        res = conn.getresponse()
        if res.status != 200:
            raise RuntimeError(f'本机接口返回 HTTP {res.status}，请检查协议和模型')
        result = json.loads(res.read(4194304))
        if not isinstance(result, dict) or result.get('error'):
            raise RuntimeError('本机模型返回异常')
        return result
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise RuntimeError('本机接口无响应或数据无效，请检查地址与服务状态') from exc
    finally:
        conn.close()


def discover(p, timeout=5):
    chat = p['engine']=='openai'
    data = fetch(p, '/models' if chat else '/api/tags', timeout=timeout)
    rows = data.get('data' if chat else 'models')
    if not isinstance(rows,list):
        raise RuntimeError('无法解析模型列表')
    return [r['id' if chat else 'name'] for r in rows if isinstance(r,dict)
            and isinstance(r.get('id' if chat else 'name'),str)]


def request(p, route, payload, timeout):
    if route == '/api/tags':
        return {'models':[{'name':n} for n in discover(p, timeout)]}
    opts = dict(payload['options'], top_p=p['top_p'], num_ctx=p['num_ctx'])
    # Preserve the conservative batch default for the original Hy-MT profile.
    if p != DEFAULT or 'temperature' not in opts:
        opts['temperature'] = p['temperature']
    if p['engine']=='ollama':
        return fetch(p, '/api/generate', dict(payload, options=opts, keep_alive=f"{p['keep_alive']}m"), timeout)
    body = dict(model=p['model'], messages=[dict(role='user',content=payload['prompt'])],
                temperature=opts['temperature'], top_p=opts['top_p'], max_tokens=opts['num_predict'], stream=False)
    result = fetch(p,'/chat/completions',body,timeout)
    try:
        choice = result['choices'][0]
        usage = result.get('usage') or {}
        return dict(response=choice['message']['content'], done=choice['finish_reason']=='stop',
                    done_reason=choice['finish_reason'], prompt_eval_count=usage.get('prompt_tokens'),
                    eval_count=usage.get('completion_tokens'))
    except (IndexError, KeyError, TypeError, AttributeError) as exc:
        raise RuntimeError('本机 Chat Completions 响应格式错误') from exc


def handle(app, data):
    op = data.get('op')
    if op=='read':
        return dict(profile=app.profile, defaults=DEFAULT)
    p = validate(data.get('profile'))
    if op=='discover':
        names = discover(p)
        return dict(names=names)
    if op=='test':
        result = request(p,'/api/generate',dict(model=p['model'],stream=False,
            prompt='Translate into Chinese: The moon rose over the quiet lake.',
            options=dict(num_predict=min(128,p['num_predict']))), 120)
        if result.get('done') is not True or result.get('done_reason')=='length' or not str(result.get('response') or '').strip():
            raise ValueError('未返回完整试译')
        return dict(sample=result['response'])
    if op=='save':
        with app.lock:
            if app.reviewing or any(j['status'] in {'queued','running','stopping'} for j in app.jobs.values()):
                raise ValueError('任务进行中，请结束后再切换模型')
            tmp = app.profile_file.with_suffix('.tmp')
            tmp.write_text(json.dumps(p), encoding='utf8')
            tmp.replace(app.profile_file)
            app.profile = p
        return dict(profile=p)
    raise ValueError('未知模型操作')
