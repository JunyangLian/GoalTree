"""Evaluate a base model or a LoRA adapter on the frozen holdout tasks.

Success is decided by the pristine external verifier, never by the generated
text. Base and adapter are compared on the same prompts; the adapter must pass
the independent non-regression gate before it can be approved.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pico.evaluation.repair_suite import install, verify_pristine  # noqa: E402
from training.sft_format import task_prompt  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    'run_small_model_eval', ROOT / 'scripts' / 'run_small_model_eval.py')
_eval = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_eval)
extract_code = _eval.extract_code


def eval_prompt(task):
    return task_prompt(task['prompt'], task['files'], task['editable_files'][0])


def _generate(model, tokenizer, prompt, max_new_tokens, max_prompt_tokens=1024):
    import torch
    inputs = tokenizer(prompt, return_tensors='pt', truncation=True, max_length=max_prompt_tokens)
    inputs = {key: value.to('cuda') for key, value in inputs.items()}
    with torch.no_grad():
        output = model.generate(**inputs, max_new_tokens=max_new_tokens,
                                do_sample=False, pad_token_id=tokenizer.eos_token_id)
    return tokenizer.decode(output[0][inputs['input_ids'].shape[1]:], skip_special_tokens=True)


def _score(task, raw, out, label):
    code = extract_code(raw or '')
    workspace = out / 'runs' / f"{label}-{task['id']}" / 'workspace'
    install(workspace, task['files'])
    module = task['editable_files'][0]
    if code is None:
        return {'task_id': task['id'], 'passed': False, 'error': 'no_complete_file',
                'raw_preview': (raw or '')[:300]}
    (workspace / module).write_text(code, encoding='utf-8', newline='\n')
    verifier = verify_pristine(task, {module: code.encode()},
                               workspace.parent / 'pristine')
    return {'task_id': task['id'], 'passed': bool(verifier['accepted']),
            'tests_run': verifier.get('tests_run'),
            'expected_tests': task['expected_tests'],
            'raw_preview': (raw or '')[:300]}


def evaluate(model_path, adapter, tasks, out, max_new_tokens=512, max_prompt_tokens=1536):
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    tokenizer = AutoTokenizer.from_pretrained(model_path)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    quantization = BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_quant_type='nf4',
        bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.bfloat16)
    base = AutoModelForCausalLM.from_pretrained(
        model_path, quantization_config=quantization, device_map={'': 0},
        torch_dtype=torch.bfloat16, low_cpu_mem_usage=True)
    model = PeftModel.from_pretrained(base, adapter) if adapter else base
    model.eval()
    results = {'base': [], 'adapter': []}
    for task in tasks:
        prompt = eval_prompt(task)
        if adapter:
            with model.disable_adapter():
                results['base'].append(_score(task, _generate(model, tokenizer, prompt, max_new_tokens,
                                                             max_prompt_tokens),
                                              out, 'base'))
            raw = _generate(model, tokenizer, prompt, max_new_tokens, max_prompt_tokens)
            results['adapter'].append(_score(task, raw, out, 'adapter'))
        else:
            results['base'].append(_score(task, _generate(model, tokenizer, prompt, max_new_tokens,
                                                         max_prompt_tokens),
                                          out, 'base'))
    summary = {}
    for label, rows in results.items():
        if rows:
            summary[label] = {'tasks': len(rows),
                              'passed': sum(row['passed'] for row in rows)}
    return {'model': model_path, 'adapter': adapter, 'results': results, 'summary': summary}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', default=r'D:\models\Qwen2.5-Coder-1.5B-Instruct')
    parser.add_argument('--adapter', default=None)
    parser.add_argument('--suite', default=str(ROOT / 'benchmarks' / 'small_model_v1'))
    parser.add_argument('--tasks', default='', help='comma-separated task ids; default holdout')
    parser.add_argument('--out', required=True)
    parser.add_argument('--max-new-tokens', type=int, default=512)
    parser.add_argument('--max-prompt-tokens', type=int, default=1536)
    args = parser.parse_args(argv)
    tasks = json.loads((Path(args.suite) / 'tasks.json').read_text(encoding='utf-8'))['tasks']
    wanted = [item.strip() for item in args.tasks.split(',') if item.strip()]
    tasks = [task for task in tasks if task['cohort'] == 'holdout'] if not wanted else [
        task for task in tasks if task['id'] in set(wanted)]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    report = evaluate(args.model, args.adapter, tasks, out, args.max_new_tokens,
                      args.max_prompt_tokens)
    (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n',
                                     encoding='utf-8', newline='\n')
    print(json.dumps(report['summary'], ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
