import copy
import json

import pytest

from kernel.material_flow import (MaterialError, compile_material_flow,
                                execute_material_flow)

SPEC = {
    'kind': 'material_archive', 'version': 1,
    'inputs': {
        'index': {'glob': 'index.tsv', 'format': 'tsv', 'header': True},
        'materials': {'glob': 'materials/*.txt', 'format': 'text'},
    },
    'index': {'source_field': 'source', 'title_field': 'title',
              'label_field': 'label', 'batch_field': 'batch'},
    'archive': {'root': 'archive', 'extension': '.txt'},
    'manifest': {'path': 'manifest.json', 'batch_key': 'batch',
                 'entries_key': 'entries', 'summary_key': 'summary'},
    'category_order': ['receipts', 'meeting_minutes', 'agenda', 'reports', 'memos'],
    'categories': {
        'receipts': {'description': '交付确认，必须列明收到的附件',
                     'label_aliases': ['回执'], 'require': ['收到附件|附件清单', '收到|签收']},
        'meeting_minutes': {'description': '会议纪要，含讨论和决定',
                            'label_aliases': ['会议纪要'],
                            'require': ['讨论|交换了意见', '决定|决议|拍板']},
        'agenda': {'description': '议程，只列议题', 'label_aliases': ['议程'],
                   'require': ['议题|拟讨论'], 'forbid': ['决定|决议']},
        'reports': {'description': '报告，含发现或结论', 'label_aliases': ['报告'],
                    'require': ['发现|结论']},
        'memos': {'description': '备忘录，含行动项', 'label_aliases': ['备忘录'],
                  'require': ['行动项|跟进']},
    },
    'held': {'insufficient_reason': 'insufficient_evidence',
             'conflict_reason': 'conflicting_category',
             'evidence_invalid_reason': 'evidence_invalid'},
    'dedupe': {'mode': 'sha256', 'keep': 'first'},
    'semantic': {'max_body_chars': 1200},
    'provenance': [{'condition': 'body decides', 'rule': 'manual'}],
}


def index(*rows):
    lines = ['batch\tsource\ttitle\tlabel']
    lines.extend('\t'.join(row) for row in rows)
    return '\n'.join(lines) + '\n'


def run(inputs, **kwargs):
    return execute_material_flow(SPEC, inputs, **kwargs)


def test_direct_archive_builds_manifest_and_preserves_originals():
    import hashlib
    body = '交付确认\n已收到附件：合同。\n'
    inputs = {
        'index.tsv': index(('b1', 'materials/r.txt', '交付', '交付确认')),
        'materials/r.txt': body,
    }
    result = run(inputs)
    output = json.loads(result['writes']['manifest.json'])
    assert output['entries'] == [{
        'source': 'materials/r.txt', 'title': '交付', 'status': 'archived',
        'category': 'receipts', 'archive_path': 'archive/receipts/r.txt',
        'sha256': hashlib.sha256(body.encode()).hexdigest(),
        'evidence': '已收到附件：合同。', 'evidence_line': 2}]
    assert result['writes']['archive/receipts/r.txt'] == body
    assert 'materials/r.txt' not in result['writes']
    assert result['material_trace'][0]['branch'] == 'body'


def test_body_resolves_label_conflict():
    inputs = {
        'index.tsv': index(('b1', 'materials/n.txt', '记录', '会议纪要')),
        'materials/n.txt': '议题：预算、排期。\n本次只排了讨论顺序。\n',
    }
    result = run(inputs)
    entry = json.loads(result['writes']['manifest.json'])['entries'][0]
    assert entry['category'] == 'agenda'
    assert result['material_trace'][0]['branch'] == 'body'


def test_semantic_judge_must_cite_real_evidence():
    inputs = {
        'index.tsv': index(('b1', 'materials/s.txt', '记录', '其他')),
        'materials/s.txt': '会上大家聊了预算，最后拍板下周提交。\n',
    }
    bad = run(inputs, judge=lambda material, context: {
        'category': 'meeting_minutes', 'evidence': '正文里没有这句话'})
    assert json.loads(bad['writes']['manifest.json'])['entries'][0]['reason'] == 'evidence_invalid'
    good = run(inputs, judge=lambda material, context: {
        'category': 'meeting_minutes', 'evidence': '最后拍板'})
    entry = json.loads(good['writes']['manifest.json'])['entries'][0]
    assert entry['status'] == 'archived'
    assert good['material_trace'][0]['decider'] == 'qwen'


def test_second_review_recovers_qualifying_hold_once():
    inputs = {
        'index.tsv': index(('b1', 'materials/s.txt', '记录', '其他')),
        'materials/s.txt': '本次会议只排了要聊的话题，后续再定。\n',
    }
    calls = []

    def escalate(material, context):
        return {'needs_review': True, 'reason': 'insufficient_evidence'}

    def second(material, context):
        calls.append(context['trigger'])
        return {'category': 'agenda', 'evidence': '本次会议只排了要聊的话题'}

    result = run(inputs, escalate=escalate, second_judge=second, enable_second=True)
    entry = json.loads(result['writes']['manifest.json'])['entries'][0]
    assert entry['status'] == 'archived'
    assert entry['category'] == 'agenda'
    assert len(calls) == 1 and 'agenda' in calls[0]
    assert result['material_trace'][0]['second']['result'] == 'archived'


def test_second_review_skips_placeholder_and_failed_second_keeps_hold():
    inputs = {
        'index.tsv': index(('b1', 'materials/ack.txt', '确认', '其他')),
        'materials/ack.txt': '见附件。\n',
    }
    calls = []
    result = run(inputs, escalate=lambda material, context:
                 {'needs_review': True, 'reason': 'insufficient_evidence'},
                 second_judge=lambda material, context: calls.append(1) or
                 {'category': 'receipts', 'evidence': '见附件。'},
                 enable_second=True)
    entry = json.loads(result['writes']['manifest.json'])['entries'][0]
    assert entry['status'] == 'held'
    assert calls == []


def test_worker_disabled_still_escalates_semantic_materials():
    inputs = {
        'index.tsv': index(('b1', 'materials/s.txt', '记录', '其他'),
                           ('b1', 'materials/r.txt', '交付', '回执')),
        'materials/s.txt': '与会者各抒己见，最终敲定下周提交。\n',
        'materials/r.txt': '交付确认\n已收到附件：合同。\n',
    }
    calls = []

    def escalate(material, context):
        calls.append(material['source'])
        if material['source'] == 'materials/s.txt':
            return {'category': 'meeting_minutes', 'evidence': '最终敲定下周提交。'}
        return {'needs_review': True, 'reason': 'insufficient_evidence'}

    result = run(inputs, escalate=escalate, enable_worker=False)
    entries = {item['source']: item for item in
               json.loads(result['writes']['manifest.json'])['entries']}
    assert entries['materials/s.txt']['status'] == 'archived'
    assert entries['materials/s.txt']['category'] == 'meeting_minutes'
    assert entries['materials/r.txt']['status'] == 'archived'
    assert calls == ['materials/s.txt']


def test_unresolved_material_is_held_without_judge():
    inputs = {
        'index.tsv': index(('b1', 'materials/a.txt', '确认', '其他')),
        'materials/a.txt': '已收到，谢谢。\n',
    }
    result = run(inputs)
    entry = json.loads(result['writes']['manifest.json'])['entries'][0]
    assert entry['status'] == 'held'
    assert entry['reason'] == 'insufficient_evidence'
    assert result['material_trace'][0]['decider'] == 'policy'


def test_identical_content_duplicate_keeps_first():
    body = '交付确认\n已收到附件：合同。\n'
    inputs = {
        'index.tsv': index(('b1', 'materials/d1.txt', '一', '回执'),
                           ('b1', 'materials/d2.txt', '二', '回执')),
        'materials/d1.txt': body,
        'materials/d2.txt': body,
    }
    result = run(inputs)
    entries = json.loads(result['writes']['manifest.json'])['entries']
    assert [item['status'] for item in entries] == ['archived', 'duplicate']
    assert entries[1]['duplicate_of'] == 'materials/d1.txt'
    assert 'archive/receipts/d2.txt' not in result['writes']


def test_conflicting_duplicate_escalates_then_archives_first():
    body = '参会人聊了预算，稍后再说。\n'
    inputs = {
        'index.tsv': index(('b1', 'materials/c1.txt', '一', '会议纪要'),
                           ('b1', 'materials/c2.txt', '二', '议程')),
        'materials/c1.txt': body,
        'materials/c2.txt': body,
    }
    held = run(inputs)
    entries = json.loads(held['writes']['manifest.json'])['entries']
    assert [item['status'] for item in entries] == ['held', 'held']
    assert entries[0]['reason'] == 'conflicting_category'

    def escalate(material, context):
        assert context['reason'] == 'conflicting_category'
        return {'category': 'meeting_minutes', 'evidence': '聊了预算'}

    resolved = run(inputs, escalate=escalate)
    entries = json.loads(resolved['writes']['manifest.json'])['entries']
    assert [item['status'] for item in entries] == ['archived', 'duplicate']
    assert entries[0]['category'] == 'meeting_minutes'


def test_safe_name_collision_appends_index():
    inputs = {
        'index.tsv': index(('b1', 'materials/a.txt', '一', '回执'),
                           ('b1', 'materials/A.txt', '二', '回执')),
        'materials/a.txt': '交付确认\n已收到附件：甲。\n',
        'materials/A.txt': '交付确认\n已收到附件：乙。\n',
    }
    result = run(inputs)
    assert 'archive/receipts/a.txt' in result['writes']
    assert 'archive/receipts/a-2.txt' in result['writes']


def test_compile_rejects_unknown_category_and_bad_manifest():
    broken = copy.deepcopy(SPEC)
    broken['category_order'].append('unknown')
    with pytest.raises(MaterialError):
        compile_material_flow(broken)
    broken = copy.deepcopy(SPEC)
    broken['manifest']['path'] = '../manifest.json'
    with pytest.raises(MaterialError):
        compile_material_flow(broken)
