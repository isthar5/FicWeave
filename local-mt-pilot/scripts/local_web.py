"""Loopback-only HTML translation workbench; no extra Python dependencies."""
from __future__ import annotations

import argparse
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit, parse_qs, quote
import uuid

from audit_html_translation import audit
import article_review
import custom_api
import sqlite3
import library_bridge
import bookshelf
import context_plan
from model_usage import UsageLedger, CURRENT_LEDGER
from translate_html_ollama import document_from_source, request_json, ollama_translate, TOKEN, split_chunks
from text_support import file_format, read_source, SUPPORTED_SUFFIXES, SUPPORTED_ENCODINGS, canonical_language, KANA
from bilingual_export import render as render_bilingual, output_path as bilingual_path, PairReader

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parent
STATIC = ROOT / 'web'
MAX_FILE = 25 * 1024 * 1024
import model_center as models
MODEL_HOST = models.DEFAULT['host']


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


class Workbench:
    def __init__(self, directory=None, source_dirs=None):
        self.directory = Path(directory or ROOT / '.web-data')
        self.directory.mkdir(parents=True, exist_ok=True)
        self.profile_file = self.directory / 'local-model.json'
        self.profile = models.validate(read_json(self.profile_file) if self.profile_file.exists() else dict(models.DEFAULT, host=MODEL_HOST))
        self.jobs_dir = self.directory / 'jobs'
        self.jobs_dir.mkdir(exist_ok=True)
        self.source_dirs = source_dirs or [WORKSPACE / '需要翻译的列表', WORKSPACE]
        self.files, self.jobs, self.processes = {}, {}, {}
        self.lock = threading.RLock()
        self.token = secrets.token_urlsafe(32)
        self.service_lock = threading.Lock()
        self.reviewing = False
        self.owned_service = None
        for path in self.jobs_dir.glob('*.json'):
            try:
                job = read_json(path)
                if job['status'] in {'queued', 'running', 'stopping'}:
                    job.update(status='interrupted', message='网页服务重启；已完成的缓存保留，可重新开始。')
                self.jobs[job['id']] = job
            except (OSError, ValueError, KeyError):
                continue

    def register(self, path):
        path = Path(path).resolve()
        ident = hashlib.sha256(str(path).encode()).hexdigest()[:24]
        self.files[ident] = path
        return {'id': ident, 'name': path.name, 'location': str(path.parent)}

    def list_files(self):
        with self.lock:
            for folder in self.source_dirs:
                if folder.exists():
                    for path in folder.iterdir():
                        if path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES and not re.search(r'\.(?:zh|preview|repair-preview)(?:\.|$)|_中文', path.name, re.I):
                            self.register(path)
            return [self.register(p) for p in sorted(self.files.values(), key=lambda p: p.name.casefold()) if p.is_file()]

    def upload(self, name, content, glossary=None):
        if (not isinstance(name, str) or len(name) > 180 or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
                or name.endswith((' ', '.')) or Path(name).suffix.lower() not in SUPPORTED_SUFFIXES):
            raise ValueError('请选择 HTML / HTM / XHTML / TXT 文件。')
        try:
            raw = base64.b64decode(content, validate=True)
        except (ValueError, TypeError):
            raise ValueError('文件上传数据无效。') from None
        if not raw or len(raw) > MAX_FILE:
            raise ValueError('文件不能为空，最大 25 MB。')
        term_bytes = b''
        if glossary is not None:
            if not isinstance(glossary, dict) or len(json.dumps(glossary)) > 2 * 1024 * 1024:
                raise ValueError('附加词表必须是小于 2 MB 的 JSON 对象。')
            from html_quality import validate_terms
            validate_terms(glossary.get('terms'))
            term_bytes = json.dumps(glossary, ensure_ascii=False).encode('utf-8')
        digest = hashlib.sha256(raw + b'\0' + name.encode('utf-8') + b'\0' + term_bytes).hexdigest()
        folder = self.directory / 'uploads' / digest
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        # Content-addressed uploads reuse the same cache on a later visit.
        if not path.exists():
            with path.open('xb') as stream:
                stream.write(raw)
        if glossary is not None:
            path.with_name(path.stem + '.terms.json').write_bytes(term_bytes)
        with self.lock:
            return self.register(path)

    def source(self, ident):
        with self.lock:
            path = self.files.get(ident)
        if not path or not path.is_file():
            raise ValueError('找不到原文，请重新选择或上传文件。')
        return path

    def inspect(self, ident, language='auto', encoding='utf-8-sig', work=''):
        path = self.source(ident)
        try:
            source = read_source(path, encoding)
        except UnicodeError:
            raise ValueError('无法按当前编码读取，请尝试 UTF-8、UTF-16、CP932（日文）或 GB18030。') from None
        format = file_format(path)
        doc = document_from_source(source, format, language)
        language = doc.source_language
        terms, provenance = article_review.glossary(path, source, language, work)
        text = ' '.join(v for p in doc.parts if isinstance(p, list) for k, v in p if k == 'text')
        kana, latin = len(re.findall(KANA, text)), len(re.findall('[A-Za-z]', text))
        mismatch = language == 'English' and kana > 0 and (latin < 10 or kana > latin * 0.25)
        target = path.with_name(path.stem + '.zh' + path.suffix)
        return {'id': ident, 'name': path.name, 'segments': len(doc.runs()), 'glossary_count': len(terms),
                'paired_exists': bilingual_path(target).exists(),
                'glossary_sources': provenance, 'scope': 'TXT 非空行' if format == 'txt' else ('AO3 正文章节' if doc.content_id else '页面正文'),
                'format': format, 'source_language': language, 'encoding': encoding,
                'output_exists': target.exists(), 'output_name': target.name,
                'supported': not mismatch and bool(doc.runs()),
                'warning': '正文主要是日文，请将源语言改为日语或自动识别。' if mismatch else ('没有找到可翻译的正文，请检查编码和源语言。' if not doc.runs() else '')}

    def model_status(self):
        try:
            p = self.profile
            ready = any(name in {p['model'], p['model'] + ':latest'} for name in models.discover(p, 2))
            return {'ready': ready, 'reachable': True, 'message': '本地模型已就绪' if ready else '未找到所选模型，请打开模型管理'}
        except RuntimeError:
            return {'ready': False, 'reachable': False, 'message': '开始翻译时将尝试启动 Ollama' if p['host']==models.DEFAULT['host'] else '请先启动所选本地服务'}

    def ensure_model(self):
        with self.service_lock:
            state = self.model_status()
            if state['ready']:
                return
            if self.profile['host'] != models.DEFAULT['host'] or state.get('reachable') and self.profile['model'] != models.DEFAULT['model']:
                raise ValueError(state['message'])
            if state.get('reachable'):
                raise ValueError('Ollama 中缺少 hy-mt2-p0，请先使用 configs/Modelfile.hy-mt2 创建模型。')
            executable = shutil.which('ollama') or str(Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'Ollama' / 'ollama.exe')
            if not Path(executable).is_file():
                raise ValueError('未找到 Ollama，请先安装并创建 hy-mt2-p0 模型。')
            env = {**os.environ, 'OLLAMA_HOST': '127.0.0.1:18080', 'OLLAMA_LLM_LIBRARY': 'cuda_v12'}
            flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            logs = ROOT / 'logs'
            logs.mkdir(exist_ok=True)
            with (logs / 'web-ollama.stdout.log').open('a') as out, (logs / 'web-ollama.stderr.log').open('a') as err:
                self.owned_service = subprocess.Popen([executable, 'serve'], env=env, stdout=out, stderr=err, creationflags=flags)
            for _ in range(20):
                if self.model_status()['ready']:
                    return
                time.sleep(0.5)
            raise ValueError('本地模型未就绪。请检查 logs/web-ollama.stderr.log 和模型安装情况。')

    def regenerate(self, text, language, terms, previous, data):
        token = models.CURRENT.set(self.profile)
        try:
            return self._regenerate(text, language, terms, previous, data)
        finally:
            models.CURRENT.reset(token)

    def _regenerate(self, text, language, terms, previous, data):
        from text_support import translatable
        from html_quality import quality_issues
        self.ensure_model()
        note = data.get('rule_note','')
        ledger = UsageLedger(ROOT / 'logs', self.profile['model'], self.profile['host'])
        token = CURRENT_LEDGER.set(ledger)
        status = 'failed'
        try:
            parts = []
            for chunk in split_chunks(text, 1600):
                if not translatable(chunk, language):
                    parts.append(chunk)
                    continue
                value = ollama_translate(chunk.strip(), host=self.profile['host'], model=self.profile['model'], source_language=language,
                                         target_language='Chinese', num_predict=self.profile['num_predict'], timeout=600, glossary=terms,
                                         context=note, max_extra=data.get('context_budget',500), _phase='manual_retranslation')
                parts.append(chunk[:len(chunk)-len(chunk.lstrip())] + value + chunk[len(chunk.rstrip()):])
            result = ''.join(parts)
            if TOKEN.findall(text) != TOKEN.findall(result) or quality_issues(text, result, terms, source_lang=language):
                raise ValueError('重译未通过格式或质量检查，已保留当前译文。')
            status = 'completed'
            return {'value': result, 'usage': ledger.summary()}
        finally:
            CURRENT_LEDGER.reset(token)
            ledger.finish(status)

    def save(self, job):
        path = self.jobs_dir / (job['id'] + '.json')
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(path)

    def update(self, ident, **values):
        with self.lock:
            job = self.jobs[ident]
            job.update(values)
            self.save(job)

    def snapshot(self, ident):
        with self.lock:
            if ident not in self.jobs:
                raise ValueError('找不到任务。')
            return json.loads(json.dumps(self.jobs[ident]))

    def start(self, data):
        language = canonical_language(data.get('language', 'auto'))
        encoding = data.get('encoding', 'utf-8-sig')
        work = data.get('work', '')
        if not isinstance(work, str) or len(work) > 200:
            raise ValueError('原作名最多 200 字符。')
        action = data.get('action')
        if action not in {'translate', 'audit'}:
            raise ValueError('无效任务类型。')
        info = self.inspect(data.get('file_id'), language, encoding, work)
        if not info['supported']:
            raise ValueError(info['warning'])
        path = self.source(data['file_id'])
        mode = data.get('mode', 'full')
        batch_size = data.get('batch_size', 1)
        context_budget=context_plan.budget(data.get('context_budget',500))
        if type(batch_size) is not int or batch_size not in (1,2,4):
            raise ValueError('批量大小只能为 1、2 或 4。')
        layout = data.get('layout','alternating')
        if layout not in {'alternating','translated'}:
            raise ValueError('请选择双语对照或纯译文。')
        if mode not in {'full', 'preview'}:
            raise ValueError('无效翻译范围。')
        output = path.with_name(path.stem + ('.preview.zh' if mode == 'preview' else '.zh') + path.suffix)
        if action == 'audit' and mode != 'full':
            raise ValueError('预览不是完整译稿，请选择全文进行检验。')
        if action == 'audit' and not output.exists():
            raise ValueError('还没有对应的全文译稿，请先翻译。')
        replace = data.get('replace', False) is True
        if action == 'translate' and (output.exists() or (layout=='alternating' and bilingual_path(output).exists())) and not replace:
            raise ValueError('译稿已存在。可直接检验，或勾选“备份并更新已有译稿”。')
        with self.lock:
            if self.reviewing or any(j['status'] in {'queued', 'running', 'stopping'} for j in self.jobs.values()):
                raise ValueError('已有任务正在执行，请等待完成或停止后再开始。')
            ident = uuid.uuid4().hex
            job = {'id': ident, 'action': action, 'mode': mode, 'layout':layout, 'status': 'queued',
                   'batch_size': batch_size, 'literary': data.get('literary') is True,
                   'contextual': data.get('contextual') is True,
                   'use_examples': data.get('use_examples') is True,
                   'context_budget':context_budget,
                   'name': path.name, 'source_path': str(path), 'output_path': str(output),
                   'format': info['format'], 'source_language': info['source_language'], 'encoding': encoding, 'work': work,
                   'done': 0, 'total': min(5, info['segments']) if mode == 'preview' else info['segments'],
                   'message': '准备开始', 'logs': [], 'glossary_count': info['glossary_count'],
                   'glossary_sources': info['glossary_sources'], 'created_at': time.time(), 'artifacts': {}}
            self.jobs[ident] = job
            self.save(job)
            threading.Thread(target=self.run, args=(ident, path, output, replace), daemon=True).start()
            return self.snapshot(ident)

    def run(self, ident, source, output, replace):
        try:
            self.update(ident, status='running', message='正在检验（纯代码，0 模型 token）')
            job = self.snapshot(ident)
            if job['action'] == 'translate':
                self.update(ident, message='正在准备本地模型 ' + self.profile['model'])
                self.ensure_model()
                if self.snapshot(ident)['status'] == 'stopping':
                    self.update(ident, status='interrupted', message='已停止，缓存保留')
                    return
                args = [sys.executable, '-X', 'utf8', '-u', str(ROOT / 'scripts' / 'translate_html_ollama.py'), str(source), '-o', str(output)]
                args.extend(['--source-language', job['source_language'], '--encoding', job['encoding'], '--work', job['work']])
                args.extend(['--local-profile', json.dumps(self.profile)])
                args.extend(['--layout',job.get('layout','alternating')])
                args.extend(['--batch-size', str(job['batch_size'])])
                args.extend(['--context-budget',str(job['context_budget'])])
                if job['literary']:
                    args.append('--literary')
                if job['contextual']:
                    args.append('--contextual')
                if job['use_examples']:
                    args.append('--use-examples')
                if replace:
                    args.append('--replace-output')
                if job['mode'] == 'preview':
                    args.extend(['--limit', '5'])
                flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
                process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           text=True, encoding='utf-8', errors='replace', creationflags=flags)
                with self.lock:
                    self.processes[ident] = process
                    if self.jobs[ident]['status'] == 'stopping':
                        process.terminate()
                assert process.stdout is not None
                with process.stdout:
                    for line in process.stdout:
                        line = line.rstrip()
                        with self.lock:
                            current = self.jobs[ident]
                            current['logs'] = (current['logs'] + [line])[-160:]
                            current['message'] = line
                            match = re.search(r'已翻译段落：(\d+)/(\d+)', line)
                            if match:
                                current['done'], current['total'] = map(int, match.groups())
                            if line.startswith('用量报告：'):
                                try:
                                    current['usage'] = read_json(line.partition('：')[2])
                                except (OSError, ValueError):
                                    pass
                            self.save(current)
                code = process.wait()
                with self.lock:
                    self.processes.pop(ident, None)
                if self.snapshot(ident)['status'] == 'stopping':
                    self.update(ident, status='interrupted', message='已停止，缓存保留；中断请求的 token 用量可能未知，模型可能仍在完成当前片段', usage_incomplete=True)
                    return
                if code:
                    raise ValueError('翻译未完成。请查看下方日志；已完成请求的缓存保留。')
                report_path = output.with_name(output.name + '.quality.json')
                quality = read_json(report_path)
                quality.pop('context_plans',None)
                generated={'txt' if job['format'] == 'txt' else 'html': str(output), 'quality': str(report_path)}
                if quality.get('bilingual_output') and Path(quality['bilingual_output']).is_file():
                    generated['bilingual']=quality['bilingual_output']
                self.update(ident, quality=quality, artifacts=generated)
                if job['mode'] == 'preview':
                    self.update(ident, status='preview', message=f'试译完成：仅前 {job["total"]} 段，不是完整译稿')
                    return
            if self.snapshot(ident)['status'] == 'stopping':
                self.update(ident, status='interrupted', message='已停止')
                return
            self.update(ident, message='正在逐段检验译文，检验不调用模型')
            raw = read_source(source, job.get('encoding', 'utf-8-sig'))
            terms, _ = article_review.glossary(source, raw, job['source_language'], job['work'])
            translated=read_source(output)
            result = audit(raw, translated, terms, job.get('source_language','English'), job.get('format','html'))
            paired_path=None
            if result['passed'] and job.get('layout','alternating')=='alternating':
                paired_path=bilingual_path(output)
                target_sha=hashlib.sha256(translated.encode('utf-8')).hexdigest()
                stale=not paired_path.exists() or PairReader(read_source(paired_path)).meta.get('hy-target-sha256')!=target_sha
                if stale:
                    rendered=render_bilingual(raw,translated,job.get('format','html'),job.get('source_language','English'),source.stem)
                    if paired_path.exists():
                        paired_path.replace(paired_path.with_name(paired_path.name+'.'+str(time.time_ns())+'.bak'))
                    paired_path.write_text(rendered,encoding='utf-8-sig',newline='')
                paired_result=audit(raw,read_source(paired_path),terms,job.get('source_language','English'),job.get('format','html'))
                paired_result['monolingual_passed']=result['passed']
                result=paired_result
            report_path = self.jobs_dir / (ident + '.audit.json')
            report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
            current = self.snapshot(ident)
            artifacts = {**current['artifacts'], 'txt' if job.get('format') == 'txt' else 'html': str(output), 'audit': str(report_path)}
            if paired_path:
                artifacts['bilingual']=str(paired_path)
            quality_path = output.with_name(output.name + '.quality.json')
            quality = read_json(quality_path) if quality_path.exists() else None
            if quality:
                quality.pop('context_plans',None)
            accepted = result['passed'] and not result.get('requires_review')
            self.update(ident, status='completed' if accepted else 'needs_review',
                        message='全文检验通过' if accepted else '检验发现问题或待人工复核项，请查看报告',
                        done=current['total'], audit=result, quality=quality, artifacts=artifacts)
        except Exception as exc:
            self.update(ident, status='failed', message=str(exc))

    def cancel(self, ident):
        with self.lock:
            job = self.jobs.get(ident)
            if not job or job['status'] not in {'queued', 'running', 'stopping'}:
                raise ValueError('该任务当前没有运行。')
            self.update(ident, status='stopping', message='正在停止；已保存的缓存可续用')
            process = self.processes.get(ident)
            if process and process.poll() is None:
                process.terminate()


class Handler(BaseHTTPRequestHandler):
    server_version = 'HyMTLocal/1.0'

    @property
    def app(self):
        return self.server.workbench

    def send_data(self, body, content_type='application/json; charset=utf-8', status=200, filename=None):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
        if filename:
            self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(filename, safe=''))
        self.end_headers()
        self.wfile.write(body)

    def json(self, value, status=200):
        self.send_data(json.dumps(value, ensure_ascii=False).encode('utf-8'), status=status)

    def valid_host(self):
        port = self.server.server_address[1]
        return self.headers.get('Host') in {f'127.0.0.1:{port}', f'localhost:{port}'}

    def do_GET(self):
        if not self.valid_host():
            return self.json({'error': '只允许本机访问'}, 403)
        route = urlsplit(self.path)
        try:
            if route.path in {'/', '/index.html','/app.js', '/style.css', '/review.css', '/review.js','/library.js','/shelf.js','/rules.js','/reader.css','/reader.js','/models.js','/models.css'}:
                name = 'index.html' if route.path == '/' else route.path[1:]
                mime = {'.html':'text/html', '.js':'text/javascript', '.css':'text/css'}[Path(name).suffix] + '; charset=utf-8'
                return self.send_data((STATIC / name).read_bytes(), mime)
            if route.path == '/api/health':
                return self.json({'app': 'ficweave-public', 'version': 11})
            if route.path == '/api/state':
                self.app.list_files()
                with self.app.lock:
                    jobs = sorted(self.app.jobs.values(), key=lambda j: j['created_at'], reverse=True)[:20]
                    jobs = json.loads(json.dumps(jobs))
                return self.json({'token': self.app.token, 'files': self.app.list_files(), 'jobs': jobs,
                                  'model': self.app.profile['model'], 'host': self.app.profile['host'], 'service': self.app.model_status()})
            if route.path == '/api/inspect':
                params = parse_qs(route.query)
                return self.json(self.app.inspect(params.get('id', [''])[0], params.get('language', ['auto'])[0],
                                                   params.get('encoding', ['utf-8-sig'])[0], params.get('work', [''])[0]))
            match = re.fullmatch(r'/api/jobs/([a-f0-9]{32})(/download)?', route.path)
            if match:
                job = self.app.snapshot(match[1])
                if not match[2]:
                    return self.json(job)
                kind = parse_qs(route.query).get('kind', [''])[0]
                path = job['artifacts'].get(kind)
                if path and Path(path).is_file():
                    return self.send_data(Path(path).read_bytes(), 'application/octet-stream', filename=Path(path).name)
                raise ValueError('文件尚未生成。')
            return self.json({'error': '页面不存在'}, 404)
        except (ValueError, OSError) as exc:
            return self.json({'error': str(exc)}, 400)

    def do_POST(self):
        port = self.server.server_address[1]
        origin = self.headers.get('Origin')
        if (not self.valid_host() or (origin and origin not in {f'http://127.0.0.1:{port}', f'http://localhost:{port}'})
                or self.headers.get('X-Local-Token') != self.app.token):
            return self.json({'error': '请求不来自当前本机网页，请刷新后重试。'}, 403)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 40 * 1024 * 1024:
                raise ValueError('请求大小无效，文件最大 25 MB。')
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError('无效请求')
            if self.path == '/api/shelf':
                return self.json(bookshelf.handle(self.app,data))
            if self.path == '/api/library':
                path = self.app.source(data['id'])
                with library_bridge.Library() as lib:
                    result = library_bridge.handle(lib,path,data)
                return self.json(result)
            if self.path == '/api/models':
                return self.json(models.handle(self.app, data))
            if self.path == '/api/provider':
                if data.get('op') == 'validate':
                    return self.json(custom_api.settings(data.get('provider')))
                if data.get('op') == 'test' and data.get('allow_send') is True:
                    return self.json(custom_api.probe(data.get('provider')))
                raise ValueError('请确认测试请求。')
            if self.path == '/api/upload':
                return self.json(self.app.upload(data.get('name'), data.get('content'), data.get('glossary')))
            if self.path == '/api/review':
                with self.app.lock:
                    if self.app.reviewing or any(j['status'] in {'queued','running','stopping'} for j in self.app.jobs.values()):
                        raise ValueError('任务进行中，请完成后再校订。')
                    self.app.reviewing = True
                try:
                    result = article_review.review(self.app.source(data['id']), data, self.app.regenerate)
                finally:
                    with self.app.lock:
                        self.app.reviewing = False
                return self.json(result)
            if self.path == '/api/jobs':
                return self.json(self.app.start(data), 202)
            match = re.fullmatch(r'/api/jobs/([a-f0-9]{32})/cancel', self.path)
            if match:
                self.app.cancel(match[1])
                return self.json({'stopping': True})
            return self.json({'error': '接口不存在'}, 404)
        except (ValueError, OSError, TypeError, KeyError, RuntimeError, sqlite3.Error) as exc:
            return self.json({'error': str(exc)}, 400)


def make_server(port=18082, workbench=None):
    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.workbench = workbench or Workbench()
    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=18082)
    args = parser.parse_args()
    server = make_server(args.port)
    print(f'Local workbench: http://127.0.0.1:{server.server_address[1]}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
