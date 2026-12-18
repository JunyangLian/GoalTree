"""HTTP-level evidence for the retail Workbench fixes (no API keys).

Scenarios: privacy block/allow, rejected-write resume with zero model calls,
and the over-budget context stop. Writes docs/workbench-fix-evidence.json.
"""
import argparse
import json
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kernel import privacy
from kernel.privacy import PrivacyStore
from kernel.providers.clients import FakeModelClient
from kernel.retail_admission import NEGATIVE_RULES
from kernel.retail_flow import FAMILY
from kernel.retail_samples import (DEMO_ITEMS, DEMO_REVIEW, NEW_INPUTS,
                                 NEW_ITEMS, TEACHER_RULES)
from kernel.web import Workbench, make_server

CALLS = []


class DemoModel:
    model = 'offline-scripted-fixture / no LLM'
    supports_prompt_cache = False
    last_completion_metadata = {}

    def complete(self, prompt, max_new_tokens, **kwargs):
        CALLS.append(prompt)
        self.last_completion_metadata = {'input_tokens': None, 'output_tokens': None,
                                         'source': 'scripted_fixture_no_model'}
        if 'Complete one verified after-sales demonstration' in prompt:
            return json.dumps(DEMO_REVIEW, ensure_ascii=False)
        if 'Extract the reusable extraction rules' in prompt:
            rules = NEGATIVE_RULES if 'deprecated' in prompt else TEACHER_RULES
            return json.dumps({'rules': rules, 'escalations': []},
                              ensure_ascii=False)
        if 'Extract every after-sales request' in prompt:
            items = DEMO_ITEMS if '554495' in prompt else NEW_ITEMS
            return json.dumps({'items': items}, ensure_ascii=False)
        return 'invalid extraction'


class GuardedModel(DemoModel):
    model = 'guarded-http-fixture'

    def __init__(self, url, sent):
        self.url, self.sent = url, sent

    def complete(self, prompt, max_new_tokens, **kwargs):
        privacy.outbound(self.url, json.dumps({'messages': [{'content': prompt}]}),
                         {'content-type': 'application/json'}, 'model')
        self.sent.append(1)
        return super().complete(prompt, max_new_tokens, **kwargs)


def serve(app):
    server = make_server(app, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f'http://127.0.0.1:{server.server_port}'


def config(base):
    return json.load(urllib.request.urlopen(base + '/api/config', timeout=10))


def get_json(base, path):
    return json.load(urllib.request.urlopen(base + path, timeout=30))


def post_json(base, path, token, body):
    request = urllib.request.Request(
        base + path, data=json.dumps(body).encode(),
        headers={'Content-Type': 'application/json', 'X-Kernel-Token': token})
    return json.load(urllib.request.urlopen(request, timeout=60))


def post_error(base, path, token, body):
    try:
        post_json(base, path, token, body)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode('utf-8'))
    raise AssertionError('request unexpectedly succeeded')


def poll(base, task_id, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        view = get_json(base, '/api/tasks/' + task_id)
        if view['status'] in {'completed', 'failed', 'stopped'}:
            return view
        time.sleep(0.2)
    raise TimeoutError(task_id)


def wait_approval(base, task_id, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        view = get_json(base, '/api/tasks/' + task_id)
        if view.get('approval'):
            return view['approval']
        if view['status'] in {'completed', 'failed', 'stopped'}:
            raise AssertionError('task finished before approval: ' + view['status'])
        time.sleep(0.2)
    raise TimeoutError('approval ' + task_id)


def workspace(root):
    for name, text in NEW_INPUTS.items():
        (root / name).write_text(text, encoding='utf-8')


def scenario_privacy(root, allowed):
    workspace(root)
    sent = []
    store = PrivacyStore(root)
    store.initialize('https://example.com/v1')
    store.label('file:messages.json', 'general' if allowed else 'core')
    app = Workbench(root, model_factory=lambda: GuardedModel('https://example.com/v1', sent),
                    harness_profile='workbench', shell_backend='host')
    server, base = serve(app)
    try:
        token = config(base)['csrf']
        if not allowed:
            code, body = post_error(base, '/api/workflows/teach', token,
                                    {'family': FAMILY, 'case_id': 'retail_teach_refund'})
            return {'http_status': code, 'error': body.get('error'),
                    'model_sends': len(sent)}
        taught = post_json(base, '/api/workflows/teach', token,
                           {'family': FAMILY, 'case_id': 'retail_teach_refund'})
        candidate = taught['candidate']
        publish_path = '/api/workflows/candidates/%s/publish' % candidate['id']
        publication = {key: candidate[key] for key in ('candidate_sha256', 'acceptance_sha256')}
        invalid_code, _ = post_error(base, publish_path, token,
                                     {**publication, 'acceptance_sha256': '0' * 64})
        visible_after_rejection = any(item.get('rules_sha256') == candidate['rules_sha256']
                                      for item in config(base)['workflows'])
        published = post_json(base, publish_path, token, publication)
        job = post_json(base, '/api/tasks', token, {
            'prompt': '审核当前批次', 'policy': 'auto',
            'workflow': {'name': published['workflow']['name'],
                         'version': published['workflow']['version'],
                         'sha256': published['workflow']['sha256']}})
        view = poll(base, job['id'])
        return {'http_status': 200, 'teaching': taught['status'],
                'admission': taught['acceptance']['classification'],
                'invalid_publish_http_status': invalid_code,
                'candidate_visible_after_invalid_publish': visible_after_rejection,
                'task': view['status'], 'model_sends': len(sent),
                'rules_sha256': (view.get('workflow_summary') or {}).get('rules', {}).get('sha256')}
    finally:
        server.shutdown()
        server.server_close()


def scenario_resume(root):
    CALLS.clear()
    workspace(root)
    app = Workbench(root, model_factory=DemoModel, harness_profile='workbench',
                    shell_backend='host')
    server, base = serve(app)
    try:
        token = config(base)['csrf']
        taught = post_json(base, '/api/workflows/teach', token,
                           {'family': FAMILY, 'case_id': 'retail_teach_refund'})
        candidate = taught['candidate']
        published = post_json(base, '/api/workflows/candidates/%s/publish'
                              % candidate['id'], token, {
                                  'candidate_sha256': candidate['candidate_sha256'],
                                  'acceptance_sha256': candidate['acceptance_sha256']})
        job = post_json(base, '/api/tasks', token, {
            'prompt': '审核当前批次', 'policy': 'ask',
            'workflow': {'name': published['workflow']['name'],
                         'version': published['workflow']['version'],
                         'sha256': published['workflow']['sha256']}})
        approval = wait_approval(base, job['id'])
        post_json(base, '/api/tasks/%s/approvals/%s' % (job['id'], approval['id']),
                  token, {'allowed': False})
        rejected = poll(base, job['id'])
        plan = rejected.get('workflow_plan') or {}
        calls_before = len(CALLS)
        resumed = post_json(base, '/api/tasks/%s/resume' % job['id'], token, {})
        approval = wait_approval(base, resumed['id'])
        post_json(base, '/api/tasks/%s/approvals/%s' % (resumed['id'], approval['id']),
                  token, {'allowed': True})
        view = poll(base, resumed['id'])
        summary = view.get('workflow_summary') or {}
        return {'rejected_status': rejected['status'],
                'plan_id': plan.get('plan_id'),
                'resumed_status': view['status'],
                'same_plan': summary.get('plan_id') == plan.get('plan_id'),
                'model_calls': summary.get('model_calls'),
                'calls_delta': len(CALLS) - calls_before,
                'output_exists': (root / 'after_sales_review.json').is_file()}
    finally:
        server.shutdown()
        server.server_close()


def scenario_candidate_blocked(root):
    app = Workbench(root, model_factory=DemoModel, harness_profile='workbench',
                    shell_backend='host')
    server, base = serve(app)
    try:
        token = config(base)['csrf']
        taught = post_json(base, '/api/workflows/teach', token,
                           {'family': FAMILY, 'case_id': 'retail_teach_deprecated'})
        candidate = taught['candidate']
        config_now = config(base)
        return {
            'teaching_status': taught['status'],
            'candidate_status': candidate['status'],
            'classification': taught['acceptance']['classification'],
            'failure': taught['acceptance'].get('failure'),
            'candidate_in_catalog': any(
                item.get('rules_sha256') == candidate['rules_sha256']
                for item in config_now.get('workflows', [])),
            'baseline_default': any(item.get('default')
                                    for item in config_now.get('workflows', [])),
        }
    finally:
        server.shutdown()
        server.server_close()


def scenario_budget(root):
    CALLS.clear()
    app = Workbench(root, model_factory=DemoModel, harness_profile='workbench',
                    shell_backend='host')
    server, base = serve(app)
    try:
        token = config(base)['csrf']
        job = post_json(base, '/api/tasks', token,
                        {'prompt': 'A' * 14_000, 'policy': 'auto'})
        view = poll(base, job['id'])
        return {'status': view['status'], 'error': view.get('error'),
                'answer': (view.get('answer') or '')[:200],
                'model_calls': len(CALLS)}
    finally:
        server.shutdown()
        server.server_close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path,
                        default=Path(__file__).resolve().parents[1]
                        / 'docs/workbench-fix-evidence.json')
    args = parser.parse_args(argv)
    evidence = {'mode': 'real Workbench HTTP entry / scripted fixtures / no API key'}
    evidence['privacy_denied'] = scenario_privacy(
        Path(tempfile.mkdtemp(prefix='gt-fix-private-deny-')), allowed=False)
    evidence['privacy_allowed'] = scenario_privacy(
        Path(tempfile.mkdtemp(prefix='gt-fix-private-allow-')), allowed=True)
    evidence['candidate_blocked'] = scenario_candidate_blocked(
        Path(tempfile.mkdtemp(prefix='gt-fix-candidate-')))
    evidence['resume'] = scenario_resume(
        Path(tempfile.mkdtemp(prefix='gt-fix-resume-')))
    evidence['budget'] = scenario_budget(
        Path(tempfile.mkdtemp(prefix='gt-fix-budget-')))
    evidence['checks'] = {
        'core_blocked_before_send': (evidence['privacy_denied']['http_status'] == 403
                                     and evidence['privacy_denied']['model_sends'] == 0),
        'authorized_data_runs': (evidence['privacy_allowed']['http_status'] == 200
                                 and evidence['privacy_allowed']['task'] == 'completed'
                                 and evidence['privacy_allowed']['admission'] == 'passed'
                                 and evidence['privacy_allowed']['model_sends'] > 0),
        'candidate_blocked_before_publish': (
            evidence['candidate_blocked']['candidate_status'] == 'blocked'
            and evidence['candidate_blocked']['classification'] == 'candidate_regression'
            and not evidence['candidate_blocked']['candidate_in_catalog']
            and (evidence['candidate_blocked']['failure'] or {}).get('expected_line_no') == 2
            and (evidence['candidate_blocked']['failure'] or {}).get('line_no') == 0),
        'baseline_default_before_publish': evidence['candidate_blocked']['baseline_default'],
        'invalid_publish_leaves_catalog_unchanged': (
            evidence['privacy_allowed']['invalid_publish_http_status'] == 409
            and not evidence['privacy_allowed']['candidate_visible_after_invalid_publish']),
        'resume_same_plan_zero_models': (evidence['resume']['resumed_status'] == 'completed'
                                         and evidence['resume']['same_plan']
                                         and evidence['resume']['model_calls'] == 0
                                         and evidence['resume']['calls_delta'] == 0
                                         and evidence['resume']['output_exists']),
        'over_budget_stops_before_model': (evidence['budget']['status'] in {'failed', 'stopped'}
                                           and '上下文预算不足' in evidence['budget']['answer']
                                           and evidence['budget']['model_calls'] == 0),
    }
    text = json.dumps(evidence, ensure_ascii=False, indent=2)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding='utf-8')
    print(json.dumps({'checks': evidence['checks'], 'out': str(args.out)},
                     ensure_ascii=False))
    return 0 if all(evidence['checks'].values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
