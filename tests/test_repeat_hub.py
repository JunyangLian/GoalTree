"""M5 desktop repeat-task hub: offline demo isolation, condition switch, negative/positive publish, approval."""
import http.cookiejar
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from kernel.web import Workbench, make_server


class Client:
    def __init__(self, base):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar),
                                                  urllib.request.ProxyHandler({}))
        self.csrf = ''

    def get(self, path):
        req = urllib.request.Request(self.base + path)
        with self.opener.open(req, timeout=15) as r:
            raw = r.read().decode('utf-8')
            ct = r.headers.get('Content-Type', '')
            return r.status, (json.loads(raw) if 'json' in ct else raw)

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode('utf-8'),
                                     headers={'Content-Type': 'application/json', 'X-Kernel-Token': self.csrf},
                                     method='POST')
        try:
            with self.opener.open(req, timeout=30) as r:
                return r.status, json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode('utf-8'))

    def wait_task(self, task_id, approve=True):
        for _ in range(300):
            _, st = self.get(f'/api/tasks/{task_id}')
            if st.get('approval') and approve:
                self.post(f"/api/tasks/{task_id}/approvals/{st['approval']['id']}", {'allowed': True})
            if st.get('approval') and not approve:
                self.post(f"/api/tasks/{task_id}/approvals/{st['approval']['id']}", {'allowed': False})
            if st.get('status') in {'completed', 'failed', 'stopped'}:
                return st
            time.sleep(0.05)
        raise TimeoutError('task timeout')


def test_offline_repeat_hub_isolated_negative_positive_and_conditions(tmp_path):
    ws = tmp_path / 'real_workspace'
    ws.mkdir()
    (ws / 'private-note.txt').write_text('keep-private', encoding='utf-8')
    app = Workbench(ws, harness_profile='workbench', shell_backend='host', workflow_offline=False,
                    models_path=tmp_path / 'pool.json')
    server = make_server(app, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        c = Client(base)
        code, html = c.get('/?retail_demo=1')
        assert code == 200 and 'repeat-hub-dialog' in html and 'open-repeat-hub' in html
        _, cfg = c.get('/api/config')
        c.csrf = cfg['csrf']
        assert cfg['repeat_mode'] == 'offline'
        info = cfg['repeat_demo_info']
        assert info['no_external_requests'] is True and '模拟回复' in info['model_label']
        demo_root = Path(info['workspace'])
        assert demo_root != ws and demo_root.is_dir()
        assert (demo_root / '.kernel/demo-model-pool.json').is_file()
        assert (ws / 'private-note.txt').read_text(encoding='utf-8') == 'keep-private'
        # Negative teaching candidate blocked and cannot publish; baseline still available
        code, taught = c.post('/api/workflows/teach', {'family': 'retail_after_sales', 'case_id': 'retail_teach_deprecated'})
        assert code == 200 and taught['acceptance']['passed'] is False and taught['candidate']['status'] == 'blocked'
        code, bad = c.post(f"/api/workflows/candidates/{taught['candidate']['id']}/publish",
                           {'candidate_sha256': taught['candidate']['candidate_sha256'],
                            'acceptance_sha256': taught['candidate']['acceptance_sha256']})
        assert code == 409
        _, cfg = c.get('/api/config')
        base_wf = next(w for w in cfg['workflows'] if w['default'])
        assert base_wf['name'] == 'retail-after-sales-baseline'
        # Positive candidate passes, manual publish creates selectable version without crossing old failed candidate
        code, good = c.post('/api/workflows/teach', {'family': 'retail_after_sales', 'case_id': 'retail_teach_refund'})
        assert code == 200 and good['acceptance']['passed'] is True and good['candidate']['status'] == 'candidate'
        assert good['candidate']['id'] != taught['candidate']['id']
        code, pub = c.post(f"/api/workflows/candidates/{good['candidate']['id']}/publish",
                           {'candidate_sha256': good['candidate']['candidate_sha256'],
                            'acceptance_sha256': good['candidate']['acceptance_sha256']})
        assert code == 200
        wf = pub['workflow']
        _, cfg = c.get('/api/config')
        assert any(w['sha256'] == wf['sha256'] for w in cfg['workflows'])
        assert any(w['default'] for w in cfg['workflows'])  # baseline remains default
        # cups condition: same workflow hash, red refund 200, blue hold 0, evidence lines 2 and 3
        code, job = c.post('/api/tasks', {'prompt': 'demo cups', 'policy': 'ask',
                                          'workflow': {'name': wf['name'], 'version': wf['version'], 'sha256': wf['sha256'], 'input_dir': ''}})
        assert code == 202
        st = c.wait_task(job['id'])
        assert st['status'] == 'completed', st
        summary = st['workflow_summary']
        assert summary['sha256'] == wf['sha256'] and summary.get('status') == 'completed'
        assert summary.get('reviews') and len(summary['reviews']) == 2
        out = json.loads((demo_root / 'after_sales_review.json').read_text(encoding='utf-8'))['reviews']
        assert out['M1#A']['decision'] == 'refund' and out['M1#A']['refund_pence'] == 200
        assert out['M2#B']['decision'] == 'hold' and out['M2#B']['refund_pence'] == 0
        assert out['M2#B']['evidence'] == ['messages.json:M2', 'orders.json:700001:2', 'orders.json:700001:3', 'policy.json:v1']
        # condition switch to explicit line 2; same workflow hash; blue refund 900
        code, cond = c.post('/api/retail-demo/condition', {'condition': 'explicit'})
        assert code == 200 and cond['demo']['condition'] == 'explicit'
        # Condition switch removes only the demo-created draft from the previous condition.
        assert not (demo_root / 'after_sales_review.json').exists()
        code, job2 = c.post('/api/tasks', {'prompt': 'demo explicit', 'policy': 'ask',
                                           'workflow': {'name': wf['name'], 'version': wf['version'], 'sha256': wf['sha256'], 'input_dir': ''}})
        assert code == 202
        st2 = c.wait_task(job2['id'])
        assert st2['status'] == 'completed'
        assert st2['workflow_summary']['sha256'] == wf['sha256']
        out2 = json.loads((demo_root / 'after_sales_review.json').read_text(encoding='utf-8'))['reviews']
        assert out2['M1#A']['refund_pence'] == 200
        assert out2['M2#B']['decision'] == 'refund' and out2['M2#B']['line_no'] == 2 and out2['M2#B']['refund_pence'] == 900
        # reject approval -> zero write / conflict preserved; test on a third run after remove output
        (demo_root / 'after_sales_review.json').unlink(missing_ok=True)
        code, job3 = c.post('/api/tasks', {'prompt': 'demo reject', 'policy': 'ask',
                                           'workflow': {'name': wf['name'], 'version': wf['version'], 'sha256': wf['sha256'], 'input_dir': ''}})
        assert code == 202
        st3 = c.wait_task(job3['id'], approve=False)
        assert st3['status'] in {'completed', 'failed', 'stopped', 'needs_review'}
        assert st3['status'] != 'completed' or st3.get('workflow_summary', {}).get('writes') in ([], None)
        # reset only removes demo root; real workspace remains
        code, reset = c.post('/api/retail-demo/reset', {})
        assert code == 200 and reset['demo']['workspace'] != info['workspace']
        assert (ws / 'private-note.txt').read_text(encoding='utf-8') == 'keep-private'
        _, cfg_after_reset = c.get('/api/config')
        c.csrf = cfg_after_reset['csrf']
        # exit demo clears cookie and returns real workspace config
        code, ex = c.post('/api/retail-demo/exit', {})
        assert code == 200
        _, cfg_main = c.get('/api/config')
        c.csrf = cfg_main['csrf']
        assert cfg_main['repeat_mode'] == 'workspace'
        assert Path(cfg_main['workspace']) == ws.resolve()
    finally:
        server.shutdown()
        server.server_close()
