"""P3 interfaces: verified SFT data gate and adapter approval/rollback registry."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from training.adapter_registry import AdapterRegistry  # noqa: E402
from training.build_humaneval_repair_samples import build_samples as build_repair_samples  # noqa: E402
from training.build_humaneval_repair_samples import mutate, suite_tasks  # noqa: E402
from training.build_humaneval_samples import build_samples as build_humaneval_samples  # noqa: E402
from training.build_sft_samples import build_samples  # noqa: E402
from training.train_qlora import build_plan, load_config  # noqa: E402
from training.train_qlora import main as train_main  # noqa: E402
from training.validate_sft import main as validate_main  # noqa: E402
from training.validate_sft import validate_samples  # noqa: E402

SUITE = ROOT / 'benchmarks' / 'small_model_v1'


def _sample(**overrides):
    sample = {
        'task_id': 'task_1',
        'cohort': 'train',
        'source': {
            'run_id': 'run_1',
            'trace_sha256': 'a' * 64,
            'verifier': 'python -B -m unittest discover -v',
        },
        'input': {'prompt': 'fix demo.py', 'files': {'demo.py': 'def f():\n    return 2\n'}},
        'target': {'editable_file': 'demo.py', 'content': 'def f():\n    return 1\n'},
        'verified': True,
    }
    sample.update(overrides)
    return sample


def _evaluation(**overrides):
    evaluation = {'independent': True, 'n': 12, 'pass_rate': 0.75,
                  'baseline_pass_rate': 0.5, 'evidence': 'holdout run report'}
    evaluation.update(overrides)
    return evaluation


def test_verified_sample_passes_and_counts_cohorts():
    errors, counts = validate_samples([_sample(), _sample(task_id='task_2', cohort='holdout')])
    assert errors == []
    assert counts == {'train': 1, 'holdout': 1}


def test_unverified_samples_and_bad_targets_are_rejected():
    errors, _ = validate_samples([_sample(verified=False)])
    assert any('verified must be true' in error for error in errors)
    errors, _ = validate_samples([
        _sample(target={'editable_file': 'missing.py', 'content': 'x = 1\n'})])
    assert any('target.editable_file' in error for error in errors)
    errors, _ = validate_samples([{**_sample(), 'script': 'rm -rf /'}])
    assert any('unknown fields' in error for error in errors)


def test_duplicate_and_train_holdout_leakage_are_rejected():
    errors, _ = validate_samples([_sample(), _sample()])
    assert any('duplicate task_id' in error for error in errors)
    errors, _ = validate_samples([_sample(), _sample(cohort='holdout')])
    assert any('both train and holdout' in error for error in errors)


def test_cli_returns_nonzero_for_invalid_jsonl(tmp_path):
    path = tmp_path / 'samples.jsonl'
    path.write_text(json.dumps(_sample(verified=False)) + '\n', encoding='utf-8')
    assert validate_main([str(path)]) == 1
    path.write_text(json.dumps(_sample()) + '\n', encoding='utf-8')
    assert validate_main([str(path)]) == 0


def _fake_eval_run(eval_root, task_id, cohort, repeat=0, passed=True, with_target=True):
    references = json.loads((SUITE / 'reference_solutions.json').read_text(encoding='utf-8'))
    module = next(iter(references[task_id]))
    workspace = eval_root / 'runs' / f'small-executor-{task_id}-r{repeat}' / 'workspace'
    run_dir = workspace / '.pico' / 'runs' / f'run_test_r{repeat}'
    run_dir.mkdir(parents=True)
    (run_dir / 'trace.jsonl').write_text(
        json.dumps({'event': 'run_started'}) + '\n', encoding='utf-8')
    if with_target:
        (workspace / module).write_text(references[task_id][module], encoding='utf-8')
    line = {'mode': 'small-executor', 'task_id': task_id, 'cohort': cohort,
            'repeat': repeat, 'passed': passed}
    with (eval_root / 'runs.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(line) + '\n')


def test_builder_uses_only_externally_passed_runs_and_real_trace_hashes(tmp_path):
    _fake_eval_run(tmp_path, 'clamp_value', 'dev')
    _fake_eval_run(tmp_path, 'top_k', 'holdout')
    _fake_eval_run(tmp_path, 'format_bytes', 'holdout', passed=False)
    samples, summary = build_samples(tmp_path, SUITE)
    assert summary['errors'] == []
    assert summary['samples'] == 2
    assert {sample['cohort'] for sample in samples} == {'train', 'holdout'}
    assert all(len(sample['source']['trace_sha256']) == 64 for sample in samples)
    assert all(sample['verified'] is True for sample in samples)
    train_only, train_summary = build_samples(tmp_path, SUITE, cohort='train')
    assert train_summary['samples'] == 1 and train_only[0]['task_id'] == 'clamp_value'


def test_builder_can_keep_one_sample_per_verified_run(tmp_path):
    _fake_eval_run(tmp_path, 'clamp_value', 'dev', repeat=0)
    _fake_eval_run(tmp_path, 'clamp_value', 'dev', repeat=1)
    single, single_summary = build_samples(tmp_path, SUITE)
    assert single_summary['samples'] == 1
    assert single_summary['skipped'][0]['reason'] == 'duplicate_run'
    multiple, multiple_summary = build_samples(tmp_path, SUITE, allow_multiple=True)
    assert multiple_summary['samples'] == 2
    assert len({sample['source']['run_id'] for sample in multiple}) == 2


def test_builder_skips_missing_target_files(tmp_path):
    _fake_eval_run(tmp_path, 'clamp_value', 'dev', with_target=False)
    samples, summary = build_samples(tmp_path, SUITE)
    assert samples == []
    assert summary['skipped'][0]['reason'] == 'missing_run_or_target'


def _humaneval_task(solution='    return a + b\n'):
    return {
        'task_id': 'HumanEval/0',
        'prompt': 'def add(a, b):\n    """Return a + b."""\n',
        'entry_point': 'add',
        'canonical_solution': solution,
        'test': '\ndef check(candidate):\n    assert candidate(1, 2) == 3\n',
    }


def test_humaneval_assembles_body_only_and_drops_test_sections():
    from training.evaluate_humaneval import assemble

    task = _humaneval_task()
    body = '    return a + b\n'
    assembled = assemble(task, body)
    assert assembled == task['prompt'] + body.rstrip()
    full = task['prompt'] + body
    assert assemble(task, full) == full
    with_tests = body + '\n# Test cases\nassert add(1, 2) == 3\n'
    assert assemble(task, with_tests) == task['prompt'] + body.rstrip()


def test_humaneval_converter_keeps_only_verified_canonical_solutions():
    samples, summary = build_humaneval_samples([_humaneval_task()])
    assert summary['errors'] == []
    assert summary['samples'] == 1
    assert summary['skipped'] == []
    sample = samples[0]
    assert sample['target']['content'] == _humaneval_task()['prompt'] + _humaneval_task()['canonical_solution']
    invalid, invalid_summary = build_humaneval_samples([_humaneval_task('    return a - b\n')])
    assert invalid == []
    assert invalid_summary['skipped'][0]['reason'] == 'canonical_failed'


def test_humaneval_repair_mutation_fails_tests_and_keeps_fixed_solution():
    task = _humaneval_task()
    mutation = mutate(task)
    assert mutation is not None
    name, buggy = mutation
    assert name and buggy != task['prompt'] + task['canonical_solution']
    samples, summary = build_repair_samples([task])
    assert summary['errors'] == []
    assert summary['samples'] == 1
    sample = samples[0]
    assert 'test_case.py' in sample['input']['files']
    assert sample['target']['content'] == task['prompt'] + task['canonical_solution']
    assert len(suite_tasks(samples)) == 1  # HumanEval/0 is a holdout task


def test_repair_prompt_is_identical_for_training_and_evaluation():
    from training.evaluate_adapter import eval_prompt
    from training.sft_format import task_prompt

    samples, summary = build_repair_samples([_humaneval_task()])
    assert summary['errors'] == []
    task = suite_tasks(samples)[0]
    prompt = eval_prompt(task)
    assert prompt == task_prompt(task['prompt'], task['files'], task['editable_files'][0])
    module = task['editable_files'][0]
    assert task['files'][module] in prompt  # the buggy module is visible
    assert 'test_case.py' in prompt  # visible tests are visible
    assert prompt.rstrip().endswith('```')


def test_qlora_plan_uses_train_only_and_never_claims_execution():
    config = load_config(ROOT / 'training' / 'qlora_config.json')
    samples = [_sample(task_id=f'task_{index}') for index in range(3)]
    samples.append(_sample(task_id='holdout_1', cohort='holdout'))
    plan = build_plan(config, samples)
    assert plan['train_samples'] == 3
    assert plan['holdout_samples'] == 1
    assert plan['effective_batch'] == 8
    assert plan['steps_per_epoch'] == 1
    assert plan['total_steps'] == 3
    assert plan['training_executed'] is False


def test_4gb_profile_is_valid_and_bounded():
    config = load_config(ROOT / 'training' / 'qlora_config_4gb.json')
    assert config['max_seq_len'] == 512
    assert config['batch_size'] == 1
    plan = build_plan(config, [_sample(task_id=f'task_{index}') for index in range(3)])
    assert plan['training_executed'] is False


def test_qlora_config_refuses_holdout_training(tmp_path):
    config = json.loads((ROOT / 'training' / 'qlora_config.json').read_text(encoding='utf-8'))
    config['cohort'] = 'holdout'
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(config), encoding='utf-8')
    with pytest.raises(ValueError, match='cohort=train'):
        load_config(path)


def test_qlora_dry_run_reports_plan_without_training(tmp_path, capsys):
    dataset = tmp_path / 'samples.jsonl'
    dataset.write_text(''.join(json.dumps(_sample(task_id=f'task_{index}')) + '\n'
                               for index in range(2)), encoding='utf-8')
    assert train_main(['--dataset', str(dataset)]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output['status'] == 'planned'
    assert output['train_samples'] == 2
    assert output['training_executed'] is False


def test_registry_requires_an_independent_non_regressing_evaluation(tmp_path):
    registry = AdapterRegistry(tmp_path / 'adapters.json')
    registry.register('a1', base_model='qwen2.5-coder-1.5b', adapter_path='adapters/a1',
                      dataset_sha256='b' * 64, training_config={'lr': 1e-4})
    with pytest.raises(ValueError, match='independent'):
        registry.approve('a1', reviewer='operator')
    registry.state['adapters'][0]['evaluation'] = _evaluation(independent=False)
    with pytest.raises(ValueError, match='independent'):
        registry.approve('a1', reviewer='operator')
    registry.state['adapters'][0]['evaluation'] = _evaluation(pass_rate=0.4)
    with pytest.raises(ValueError, match='regress'):
        registry.approve('a1', reviewer='operator')
    registry.state['adapters'][0]['evaluation'] = _evaluation()
    assert registry.approve('a1', reviewer='operator')['status'] == 'approved'


def test_registry_approval_supersedes_and_rollback_restores(tmp_path):
    path = tmp_path / 'adapters.json'
    registry = AdapterRegistry(path)
    registry.register('a1', base_model='base', adapter_path='a1', dataset_sha256='b' * 64,
                      training_config={}, evaluation=_evaluation())
    registry.approve('a1', reviewer='operator')
    registry.register('a2', base_model='base', adapter_path='a2', dataset_sha256='c' * 64,
                      training_config={}, evaluation=_evaluation())
    registry.approve('a2', reviewer='operator')
    assert registry.get('a1')['status'] == 'superseded'
    assert registry.approved()['adapter_id'] == 'a2'

    reopened = AdapterRegistry(path)
    assert reopened.approved()['adapter_id'] == 'a2'
    restored = reopened.rollback(reviewer='operator')
    assert restored['adapter_id'] == 'a1'
    assert reopened.approved()['adapter_id'] == 'a1'
    assert reopened.get('a2')['status'] == 'rolled_back'
    assert reopened.state['events'][-1]['action'] == 'rolled_back'
