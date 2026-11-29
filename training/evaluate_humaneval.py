"""Evaluate base vs LoRA adapter on HumanEval holdout samples with real tests.

The generated code is executed by the original HumanEval `check` function, not
judged by text similarity. Base and adapter see the same prompts.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from training.build_humaneval_samples import (load_tasks, module_name,  # noqa: E402
                                              unittest_source)

_spec = importlib.util.spec_from_file_location(
    'run_small_model_eval', ROOT / 'scripts' / 'run_small_model_eval.py')
_eval = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_eval)
extract_code = _eval.extract_code


def _body_text(raw):
    text = (raw or '').replace('\r\n', '\n').strip('\n')
    lines = []
    for line in text.splitlines():
        # Top-level test/example sections are not part of the function body.
        if re.match(r'^(#\s*(test|example|usage|check)|assert\s|if __name__)', line, re.I):
            break
        lines.append(line)
    return '\n'.join(lines).rstrip()


def assemble(task, raw):
    code = extract_code(raw or '')
    if code is None:
        code = _body_text(raw)
    if not code:
        return None
    if f"def {task['entry_point']}" in code:
        return code
    prompt = task['prompt']
    if not prompt.endswith('\n'):
        prompt += '\n'
    return prompt + code


def score_task(task, code):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / module_name(task)).write_text(code, encoding='utf-8')
        (root / 'test_case.py').write_text(unittest_source(task), encoding='utf-8')
        try:
            process = subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-v'],
                                     cwd=root, capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            return False
        return process.returncode == 0


def _generate(model, tokenizer, prompt, max_new_tokens):
    import torch
    inputs = tokenizer(prompt, return_tensors='pt', truncation=True, max_length=1024)
    inputs = {key: value.to('cuda') for key, value in inputs.items()}
    with torch.no_grad():
        output = model.generate(**inputs, max_new_tokens=max_new_tokens,
                                do_sample=False, pad_token_id=tokenizer.eos_token_id)
    return tokenizer.decode(output[0][inputs['input_ids'].shape[1]:], skip_special_tokens=True)


def evaluate(model_path, adapter, samples, tasks, out, max_new_tokens, limit=None):
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    if limit:
        samples = samples[:limit]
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
    for index, sample in enumerate(samples, 1):
        number = sample['task_id'].split('_')[-1]
        task = tasks[int(number)]
        prompt = sample['input']['prompt']
        if adapter:
            with model.disable_adapter():
                raw = _generate(model, tokenizer, prompt, max_new_tokens)
            base_code = assemble(task, raw)
            results['base'].append({'task_id': sample['task_id'],
                                    'passed': bool(base_code and score_task(task, base_code)),
                                    'raw_preview': raw[:200]})
        raw = _generate(model, tokenizer, prompt, max_new_tokens)
        code = assemble(task, raw)
        results['adapter' if adapter else 'base'].append({
            'task_id': sample['task_id'],
            'passed': bool(code and score_task(task, code)),
            'raw_preview': raw[:200],
        })
        print(json.dumps({'done': index, 'total': len(samples),
                          'task_id': sample['task_id']}), flush=True)
    summary = {label: {'tasks': len(rows), 'passed': sum(row['passed'] for row in rows)}
               for label, rows in results.items() if rows}
    return {'model': model_path, 'adapter': adapter, 'results': results, 'summary': summary}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', default=r'D:\models\Qwen2.5-Coder-1.5B-Instruct')
    parser.add_argument('--adapter', default=None)
    parser.add_argument('--source', default=r'D:\tmp\HumanEval.jsonl.gz')
    parser.add_argument('--samples', default=r'D:\tmp\humaneval_samples.jsonl')
    parser.add_argument('--out', required=True)
    parser.add_argument('--max-new-tokens', type=int, default=512)
    parser.add_argument('--limit', type=int, default=None)
    args = parser.parse_args(argv)
    raw_tasks = load_tasks(args.source)
    tasks = {int(task['task_id'].split('/')[-1]): task for task in raw_tasks}
    samples = [json.loads(line) for line in Path(args.samples).read_text(
        encoding='utf-8').splitlines() if line.strip()]
    samples = [sample for sample in samples if sample['cohort'] == 'holdout']
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    report = evaluate(args.model, args.adapter, samples, tasks, out,
                      args.max_new_tokens, args.limit)
    (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n',
                                     encoding='utf-8', newline='\n')
    print(json.dumps(report['summary'], ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
