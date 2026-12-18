"""Reproduce the teacher->worker evidence chain without API keys.

Runs the bundled demonstration, freezes the teacher rules, executes the new
batch, and records the exact worker request so the rule use is auditable.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kernel.repeatable import RepeatableRunner
from kernel.retail_flow import RULES_VERSION, rules_digest
from kernel.retail_samples import (DEMO_INPUTS, DEMO_REVIEW, NEW_INPUTS,
                                 TEACHER_RULES)
from retail_workflow_demo_support import RetailWorkflowDemoClient


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, help='Write the evidence JSON here')
    args = parser.parse_args(argv)
    root = Path(tempfile.mkdtemp(prefix='goaltree-retail-evidence-'))
    teacher = RetailWorkflowDemoClient()
    worker = RetailWorkflowDemoClient()
    runner = RepeatableRunner(teacher, worker, root=root, family='retail_after_sales',
                              enable_worker=True, enable_escalation=True)
    demo = runner.demonstrate_retail(DEMO_INPUTS, ['after_sales_review.json'],
                                     reference=DEMO_REVIEW)
    assert demo['status'] == 'completed', demo
    learned = runner.learn_retail_contract(demo, DEMO_INPUTS, ['after_sales_review.json'])
    assert learned['status'] == 'completed', learned
    frozen = runner.workflow['frozen']
    workflow = frozen['workflow']
    rules = workflow['executable']['rules']
    execution = RepeatableRunner(teacher, worker, root=root, family='retail_after_sales',
                                 enable_worker=True, enable_escalation=True)
    result = execution.execute_retail_contract(workflow, NEW_INPUTS,
                                               ['after_sales_review.json'])
    assert result['status'] == 'completed', result
    prompt = worker.prompts[-1]
    rule_text = rules['request_detection'][0]
    trace = execution.last_trace[0]
    reviews = json.loads(result['writes']['after_sales_review.json'])['reviews']
    evidence = {
        'mode': 'scripted-offline / no API key',
        'frozen': {'name': frozen['name'], 'version': frozen['version'],
                   'sha256': frozen['sha256'], 'source': frozen['source']},
        'rules': {'version': RULES_VERSION, 'sha256': rules_digest(rules),
                  'content': rules},
        'worker_request': {'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(),
                           'contains_rule_text': rule_text in prompt,
                           'rule_text': rule_text,
                           'excerpt': prompt[:1200]},
        'execution': {'trace': trace, 'reviews': reviews,
                      'status': result['status']},
        'checks': {
            'rules_frozen': rules_digest(rules) == frozen['source']['rules_sha256'],
            'rule_in_worker_request': rule_text in prompt,
            'trace_matches_frozen_rules': trace['rules_sha256'] == rules_digest(rules),
            'worker_completed_without_escalation': trace['actor'] == 'primary',
            'partial_delivery_visible': (
                reviews['M1#A']['decision'] == 'refund'
                and reviews['M2#B']['decision'] == 'hold'),
        },
    }
    text = json.dumps(evidence, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding='utf-8')
    print(text)
    return 0 if all(evidence['checks'].values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
