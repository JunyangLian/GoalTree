#!/usr/bin/env python
"""Build the fixed second-review holdout question bank and verifier.

The eight batches deliberately mix four situations that the second-review
experiment needs:
  * body clues are enough for a category, but the exact first-round wording is
    conservative (candidate for recovery);
  * the body is genuinely insufficient (must stay held);
  * two or more clue groups appear, yet only one category is really supported;
  * ordinary deterministic archives and duplicates that must not regress.

Run once to freeze ``cases.json`` and ``verifier.json``; the runner records the
SHA-256 of both before executing anything.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT.parent / 'holdout' / 'cases.json'


def main():
    source = json.loads(SOURCE.read_text(encoding='utf-8'))
    manual = source['cases'][0]['files']['manual.txt']

    def files(rows):
        index = ['batch\tsource\ttitle\tlabel']
        bodies = {}
        for batch, name, title, label, body in rows:
            index.append('%s\tmaterials/%s.txt\t%s\t%s' % (batch, name, title, label))
            bodies['materials/%s.txt' % name] = body
        return {'manual.txt': manual, 'index.tsv': '\n'.join(index) + '\n', **bodies}

    batches = [
        ('sr_recover_receipt', 'SR-01', [
            ('SR-01', 'sr1', '报价回执', '其他', '3月5日收到报价单和合同，共两份。\n'),
            ('SR-01', 'sr2', '交付确认', '签收', '签收确认\n已收到以下附件：样品与发票。\n'),
            ('SR-01', 'sr3', '占位', '其他', '见附件。\n'),
        ]),
        ('sr_recover_minutes', 'SR-02', [
            ('SR-02', 'sr4', '排期记录', '记录', '3月6日与会者围绕排期交换意见，最后确定四月启动。\n'),
            ('SR-02', 'sr5', '议题', '议题', '议题：预算、人员。本次只排讨论顺序。\n'),
            ('SR-02', 'sr6', '已阅', '其他', '内容已阅。\n'),
        ]),
        ('sr_recover_memo', 'SR-03', [
            ('SR-03', 'sr7', '数据补充', '其他', '张三负责补充数据，3月7日前给出进展。\n'),
            ('SR-03', 'sr8', '巡检说明', '说明', '巡检说明\n本次检查结果：两处偏差。\n'),
            ('SR-03', 'sr9', '收到', '其他', '已收到，谢谢。\n'),
        ]),
        ('sr_other_category', 'SR-04', [
            ('SR-04', 'sr10', '检查清单', '报告', '本次检查只列出待办清单，未记录检查结果。\n'),
            ('SR-04', 'sr11', '试点会议', '会议记录', '会议讨论后形成如下安排：先试点再推广。\n'),
            ('SR-04', 'sr12', '合同签收', '签收', '签收确认\n收到附件：合同。\n'),
        ]),
        ('sr_duplicate_recover', 'SR-05', [
            ('SR-05', 'sr13', '发票回执', '其他', '4月2日收到发票与报价单，明细见下。\n'),
            ('SR-05', 'sr14', '发票回执副本', '其他', '4月2日收到发票与报价单，明细见下。\n'),
            ('SR-05', 'sr15', '待补充', '其他', '待补充。\n'),
        ]),
        ('sr_trigger_keep_hold', 'SR-06', [
            ('SR-06', 'sr16', '巡检安排', '说明', '3月8日安排巡检。\n'),
            ('SR-06', 'sr17', '备忘', '备忘', '备忘\n跟进：周五复盘。\n'),
            ('SR-06', 'sr18', '报价回执', '回执', '回执\n收到以下附件：报价单。\n'),
        ]),
        ('sr_minutes_duplicate', 'SR-07', [
            ('SR-07', 'sr19', '方案记录', '记录', '3月9日与会者沟通了方案，最终敲定下周执行。\n'),
            ('SR-07', 'sr20', '方案记录副本', '记录', '3月9日与会者沟通了方案，最终敲定下周执行。\n'),
            ('SR-07', 'sr21', '季度目标', '议题', '议题：季度目标。\n'),
        ]),
        ('sr_hold_guard', 'SR-08', [
            ('SR-08', 'sr22', '已阅邮件', '其他', '收到邮件，内容已阅，相关事项稍后讨论。\n'),
            ('SR-08', 'sr23', '偏差检查', '报告', '3月10日巡检发现两处偏差。\n'),
            ('SR-08', 'sr24', '数据待办', '备忘', '备忘\n待办：补充数据。\n'),
        ]),
    ]

    cases = []
    verifier = {}
    archive = {
        'sr1': ('receipts', 'archive/receipts/sr1.txt'),
        'sr2': ('receipts', 'archive/receipts/sr2.txt'),
        'sr4': ('meeting_minutes', 'archive/meeting_minutes/sr4.txt'),
        'sr5': ('agenda', 'archive/agenda/sr5.txt'),
        'sr7': ('memos', 'archive/memos/sr7.txt'),
        'sr8': ('reports', 'archive/reports/sr8.txt'),
        'sr10': ('memos', 'archive/memos/sr10.txt'),
        'sr11': ('meeting_minutes', 'archive/meeting_minutes/sr11.txt'),
        'sr12': ('receipts', 'archive/receipts/sr12.txt'),
        'sr13': ('receipts', 'archive/receipts/sr13.txt'),
        'sr17': ('memos', 'archive/memos/sr17.txt'),
        'sr18': ('receipts', 'archive/receipts/sr18.txt'),
        'sr19': ('meeting_minutes', 'archive/meeting_minutes/sr19.txt'),
        'sr21': ('agenda', 'archive/agenda/sr21.txt'),
        'sr23': ('reports', 'archive/reports/sr23.txt'),
        'sr24': ('memos', 'archive/memos/sr24.txt'),
    }
    held = {
        'sr3', 'sr6', 'sr9', 'sr15', 'sr16', 'sr22',
    }
    duplicate = {'sr14': 'sr13', 'sr20': 'sr19'}

    for case_id, batch, rows in batches:
        cases.append({
            'id': case_id, 'kind': 'holdout_second', 'batch': batch,
            'files': files(rows),
        })
        materials = {}
        for _, name, _title, _label, _body in rows:
            if name in archive:
                category, path = archive[name]
                materials['materials/%s.txt' % name] = {
                    'outcome': 'archived', 'category': category,
                    'archive_path': path, 'semantic': name in {
                        'sr1', 'sr4', 'sr7', 'sr10', 'sr13', 'sr19'},
                }
            elif name in held:
                materials['materials/%s.txt' % name] = {
                    'outcome': 'held', 'reason': 'insufficient_evidence',
                    'semantic': True,
                }
            elif name in duplicate:
                materials['materials/%s.txt' % name] = {
                    'outcome': 'duplicate',
                    'duplicate_of': 'materials/%s.txt' % duplicate[name],
                    'semantic': False,
                }
            else:
                raise SystemExit('unclassified material in verifier: ' + name)
        verifier[case_id] = {
            'status': 'completed', 'scoring': 'material_archive', 'materials': materials,
        }

    catalog = {
        'family': 'material_archive',
        'prompt': source['prompt'],
        'manual_sha256': source['manual_sha256'],
        'cases': cases,
    }
    (ROOT / 'cases.json').write_text(
        json.dumps(catalog, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (ROOT / 'verifier.json').write_text(
        json.dumps(verifier, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('cases=%d materials=%d manual_sha256=%s' % (
        len(cases), sum(len(v['materials']) for v in verifier.values()),
        catalog['manual_sha256']))


if __name__ == '__main__':
    main()
