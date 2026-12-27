"""Exercise a clean install with synthetic input and a loopback model stub."""
import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import build_opener, ProxyHandler
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import local_web as web
import model_center
from library.db import Library
from html_quality import load_glossary, relevant_terms


class Stub(BaseHTTPRequestHandler):
    def reply(self, data):
        raw = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.reply({"models": [{"name": "test"}]})

    def do_POST(self):
        prompt = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["prompt"]
        text = "窗外下雪了。" if "雪" in prompt else "信息素消散了。"
        self.reply(dict(done=True, response=text, prompt_eval_count=10, eval_count=6))

    def log_message(self, *args):
        pass


class PublicTest(unittest.TestCase):
    def test_presets(self):
        self.assertFalse(load_glossary("pheromones")[0])
        for name in ("abo", "au", "sentinel", "soulmate", "hanahaki"):
            self.assertTrue(load_glossary("", work=name)[0])
        terms = load_glossary("", work="abo")[0]
        for name in ("pheromones", "フェロモン"):
            self.assertEqual(relevant_terms(name, terms)[0]["target"], "信息素")

    def serve(self, server):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:" + str(server.server_port)

    def test_reader_and_translation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HY_MT_DATA_DIR": tmp + "/data"}):
            with Library() as lib:
                self.assertEqual(lib.count("works"), 0)
            app = web.Workbench(Path(tmp)/"app", [Path(tmp)])
            host = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), Stub))
            profile = dict(model_center.DEFAULT, host=host, model="test")
            model_center.handle(app, dict(op="save", profile=profile))
            url = self.serve(web.make_server(0, app))
            client = build_opener(ProxyHandler({}))
            for path in ("/", "/models.js", "/reader.css", "/api/state"):
                with client.open(url+path, timeout=5) as resp:
                    self.assertTrue(resp.read())
            for name, text, lang, preset, expected in [
                ("sample.html", '<html><body><div id="chapters"><div class="userstuff"><p>The pheromones faded.</p></div></div></body></html>', "English", "abo", "信息素"),
                ("sample.txt", "窓の外に雪が降った。", "Japanese", "", "窗外")]:
                item = app.upload(name, base64.b64encode(text.encode()).decode())
                job = app.start(dict(file_id=item["id"], action="translate", language=lang, work=preset))
                for _ in range(400):
                    job = app.snapshot(job["id"])
                    if job["status"] not in ("running", "queued"):
                        break
                    time.sleep(.05)
                self.assertEqual(job["status"], "completed", job)
                pair = app.source(item["id"]).with_name("sample.bilingual.zh.html")
                self.assertIn(expected, pair.read_text(encoding="utf8"))


if __name__ == "__main__":
    unittest.main()
