"""Record server-reported local model tokens, including rejected responses."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import uuid

CURRENT_LEDGER = ContextVar('hy_mt_usage_ledger', default=None)
CURRENT_PHASE = ContextVar('hy_mt_usage_phase', default='translation')
CURRENT_EXTRA = ContextVar('hy_mt_extra', default=0)


@contextmanager
def usage_phase(phase,extra_estimate=0):
    token = CURRENT_PHASE.set(phase)
    extra = CURRENT_EXTRA.set(extra_estimate)
    try:
        yield
    finally:
        CURRENT_PHASE.reset(token)
        CURRENT_EXTRA.reset(extra)


def record_response(host, payload, response=None, error=None):
    ledger = CURRENT_LEDGER.get()
    if ledger is not None:
        ledger.record(host, payload, response, error)


def aggregate(rows):
    def valid(value):
        return type(value) is int and value >= 0
    known_input = sum(r['prompt_tokens'] for r in rows if valid(r['prompt_tokens']))
    known_output = sum(r['generated_tokens'] for r in rows if valid(r['generated_tokens']))
    missing = sum(not valid(r['prompt_tokens']) or not valid(r['generated_tokens']) for r in rows)
    return {'model_calls': len(rows), 'calls_with_unknown_usage': missing,
            'estimated_extra_tokens':sum(r.get('estimated_extra_tokens',0) for r in rows),
            'known_prompt_tokens': known_input, 'known_generated_tokens': known_output,
            'known_total_tokens': known_input + known_output,
            'prompt_tokens': None if any(not valid(r['prompt_tokens']) for r in rows) else known_input,
            'generated_tokens': None if any(not valid(r['generated_tokens']) for r in rows) else known_output,
            'total_tokens': None if missing else known_input + known_output,
            'accounting_complete': missing == 0}


class UsageLedger:
    def __init__(self, directory, model, host):
        self.run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex[:10]
        self.model, self.host, self.rows = model, host, []
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / (self.run_id + '.usage.jsonl')
        self.summary_path = directory / (self.run_id + '.usage.summary.json')
        self.path.touch(exist_ok=False)

    def record(self, host, payload, response=None, error=None):
        response = response if isinstance(response, dict) else {}
        def count(field):
            value = response.get(field)
            return value if type(value) is int and value >= 0 else None
        row = {'run_id': self.run_id, 'time_utc': datetime.now(timezone.utc).isoformat(),
               'host': host, 'model': payload.get('model'), 'phase': CURRENT_PHASE.get(),
               'estimated_extra_tokens':CURRENT_EXTRA.get(),
               'prompt_sha256': hashlib.sha256(payload.get('prompt', '').encode('utf-8')).hexdigest(),
               'prompt_tokens': count('prompt_eval_count'), 'generated_tokens': count('eval_count'),
               'done': response.get('done'), 'done_reason': response.get('done_reason'),
               'error_type': error, 'total_duration_ns': response.get('total_duration')}
        with self.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')
        self.rows.append(row)

    def summary(self):
        phases = sorted({row['phase'] for row in self.rows})
        return {'run_id': self.run_id, 'model': self.model, 'host': self.host,
                'basis': 'Ollama server-reported prompt_eval_count and eval_count',
                'scope': 'this_run_only; cached historical generation not included',
                'assistant_chat_tokens': None,
                'historical_tokens_before_logging': None,
                'usage_log': str(self.path.resolve()), **aggregate(self.rows),
                'by_phase': {phase: aggregate([r for r in self.rows if r['phase'] == phase]) for phase in phases}}

    def finish(self, status):
        result = {**self.summary(), 'status': status}
        self.summary_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        return result
