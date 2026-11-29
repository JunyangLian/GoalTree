"""Plan a QLoRA run from verified SFT samples; never fake a training result.

Without ``--execute`` this is a dry-run planner. With ``--execute`` it refuses
unless a CUDA device and the optional training stack are present, and this
repository still does not ship a verified training backend: the dedicated GPU
environment must add one and record its results in the adapter registry.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from training.sft_format import task_prompt  # noqa: E402
from training.validate_sft import load_jsonl, validate_samples  # noqa: E402

DEFAULT_CONFIG = Path(__file__).with_name('qlora_config.json')
REQUIRED = {'schema_version', 'base_model', 'dataset', 'output_dir', 'cohort',
            'max_seq_len', 'epochs', 'batch_size', 'grad_accum', 'learning_rate',
            'lora_r', 'lora_alpha', 'lora_dropout', 'seed', 'registry'}


def load_config(path=DEFAULT_CONFIG):
    config = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(config, dict) or set(config) != REQUIRED:
        raise ValueError('QLoRA config fields do not match the schema')
    if config['schema_version'] != 1:
        raise ValueError('Unsupported QLoRA config version')
    if config['cohort'] != 'train':
        raise ValueError('QLoRA training may only use cohort=train samples')
    for name in ('max_seq_len', 'epochs', 'batch_size', 'grad_accum', 'lora_r', 'lora_alpha'):
        if isinstance(config[name], bool) or not isinstance(config[name], int) or config[name] < 1:
            raise ValueError(f'{name} must be a positive integer')
    if not 0 < config['learning_rate'] < 1:
        raise ValueError('learning_rate must be between 0 and 1')
    if not 0 <= config['lora_dropout'] < 1:
        raise ValueError('lora_dropout must be in [0, 1)')
    for name in ('base_model', 'dataset', 'output_dir', 'registry'):
        if type(config[name]) is not str or not config[name].strip():
            raise ValueError(f'{name} must be a non-empty string')
    return config


def build_plan(config, samples, dataset=None):
    errors, counts = validate_samples(samples)
    if errors:
        raise ValueError('SFT samples are invalid: ' + '; '.join(errors))
    train = [sample for sample in samples if sample['cohort'] == 'train']
    if not train:
        raise ValueError('No cohort=train samples to train on')
    effective_batch = config['batch_size'] * config['grad_accum']
    steps_per_epoch = math.ceil(len(train) / effective_batch)
    return {
        'status': 'planned',
        'base_model': config['base_model'],
        'dataset': dataset or config['dataset'],
        'train_samples': len(train),
        'holdout_samples': counts['holdout'],
        'effective_batch': effective_batch,
        'steps_per_epoch': steps_per_epoch,
        'total_steps': steps_per_epoch * config['epochs'],
        'output_dir': config['output_dir'],
        'registry': config['registry'],
        'training_executed': False,
    }


def _not_run(reason):
    print(json.dumps({'status': 'Not Run', 'reason': reason,
                      'training_executed': False}, ensure_ascii=False, indent=2))
    return 3


def run_training(config, samples, max_steps=None):
    """Run a short 4-bit LoRA SFT. Metrics are real; they are not a capability claim."""
    import torch
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import (AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig,
                              Trainer, TrainingArguments)

    train = [sample for sample in samples if sample['cohort'] == 'train']
    tokenizer = AutoTokenizer.from_pretrained(config['base_model'])
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    def prompt_text(sample):
        # Generation-only HumanEval samples (``humaneval_<n>``) carry no visible
        # tests; repair samples (``humaneval_repair_<n>``) must use the exact
        # evaluation prompt so the adapter is not trained on a different input.
        if sample['task_id'].startswith('humaneval_') and \
                not sample['task_id'].startswith('humaneval_repair_'):
            return sample['input']['prompt']
        return task_prompt(sample['input']['prompt'], sample['input']['files'],
                           sample['target']['editable_file'])

    rows, skipped_long = [], []
    for sample in train:
        prompt_ids = tokenizer(prompt_text(sample), add_special_tokens=False)['input_ids']
        target_ids = tokenizer(sample['target']['content'], add_special_tokens=False)['input_ids']
        target_ids = target_ids + [tokenizer.eos_token_id]
        if len(prompt_ids) + len(target_ids) > config['max_seq_len']:
            skipped_long.append(sample['task_id'])
            continue
        labels = [-100] * len(prompt_ids) + target_ids
        rows.append({'input_ids': prompt_ids + target_ids, 'labels': labels})
    if not rows:
        raise ValueError('No training sample fits within max_seq_len')
    dataset = Dataset.from_list(rows)

    def collate(batch):
        width = max(len(row['input_ids']) for row in batch)
        pad = tokenizer.pad_token_id
        return {
            'input_ids': torch.tensor([row['input_ids'] + [pad] * (width - len(row['input_ids']))
                                       for row in batch]),
            'attention_mask': torch.tensor([[1] * len(row['input_ids']) +
                                            [0] * (width - len(row['input_ids']))
                                            for row in batch]),
            'labels': torch.tensor([row['labels'] + [-100] * (width - len(row['labels']))
                                    for row in batch]),
        }
    torch.cuda.reset_peak_memory_stats()
    quantization = BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_quant_type='nf4',
        bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.bfloat16)
    model = AutoModelForCausalLM.from_pretrained(
        config['base_model'], quantization_config=quantization, device_map={'': 0},
        torch_dtype=torch.bfloat16, low_cpu_mem_usage=True)
    model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
    model = get_peft_model(model, LoraConfig(
        r=config['lora_r'], lora_alpha=config['lora_alpha'],
        lora_dropout=config['lora_dropout'], bias='none', task_type='CAUSAL_LM',
        target_modules=['q_proj', 'k_proj', 'v_proj', 'o_proj',
                        'gate_proj', 'up_proj', 'down_proj']))
    model.config.use_cache = False
    training_args = TrainingArguments(
        output_dir=config['output_dir'],
        per_device_train_batch_size=config['batch_size'],
        gradient_accumulation_steps=config['grad_accum'],
        num_train_epochs=config['epochs'],
        max_steps=max_steps if max_steps else -1,
        learning_rate=config['learning_rate'],
        logging_steps=1,
        save_strategy='no',
        report_to=[],
        optim='adamw_torch',
        bf16=True,
        gradient_checkpointing=True,
        remove_unused_columns=False,
        dataloader_pin_memory=False,
        disable_tqdm=True,
        seed=config['seed'],
    )
    trainer = Trainer(
        model=model, args=training_args, train_dataset=dataset, data_collator=collate)
    result = trainer.train()
    model.save_pretrained(config['output_dir'])
    tokenizer.save_pretrained(config['output_dir'])
    return {
        'status': 'ok',
        'training_executed': True,
        'base_model': config['base_model'],
        'train_samples': len(train),
        'used_samples': len(rows),
        'skipped_long_samples': len(skipped_long),
        'steps': trainer.state.global_step,
        'loss': getattr(result, 'training_loss', None),
        'max_seq_tokens': max(len(row['input_ids']) for row in rows),
        'max_memory_allocated_mib': round(torch.cuda.max_memory_allocated() / 2 ** 20, 1),
        'max_memory_reserved_mib': round(torch.cuda.max_memory_reserved() / 2 ** 20, 1),
        'adapter_dir': config['output_dir'],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(DEFAULT_CONFIG))
    parser.add_argument('--dataset', required=True, help='JSONL built by build_sft_samples.py')
    parser.add_argument('--execute', action='store_true',
                        help='Run the short 4-bit LoRA SFT; refuses without CUDA and a training stack')
    parser.add_argument('--max-steps', type=int, default=None,
                        help='Optional step override for short pipeline runs')
    parser.add_argument('--output-dir', default=None, help='Override the adapter output directory')
    parser.add_argument('--max-seq-len', type=int, default=None, help='Override max sequence length')
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.output_dir:
            config['output_dir'] = args.output_dir
        if args.max_seq_len:
            config['max_seq_len'] = args.max_seq_len
        plan = build_plan(config, load_jsonl(args.dataset), args.dataset)
    except (OSError, ValueError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        return 2
    if not args.execute:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    try:
        import torch
    except ImportError:
        return _not_run('torch_missing')
    if not torch.cuda.is_available():
        return _not_run('cuda_unavailable')
    try:
        import peft  # noqa: F401
        import transformers  # noqa: F401
        import trl  # noqa: F401
    except ImportError:
        return _not_run('training_stack_missing')
    try:
        report = run_training(config, load_jsonl(args.dataset), args.max_steps)
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'error': f'{type(exc).__name__}: {exc}',
                          'training_executed': False}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
