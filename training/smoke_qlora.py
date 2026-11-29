"""One-step QLoRA smoke test on a local GPU. This is not a capability result.

It loads one verified train sample, runs exactly one optimizer step with 4-bit
weights and LoRA, records peak VRAM/loss, and saves the temporary adapter. Any
failure is reported verbatim; nothing is scored as a model improvement.
"""
from __future__ import annotations

import argparse
import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from training.sft_format import format_sample  # noqa: E402
from training.validate_sft import load_jsonl, validate_samples  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', default=r'D:\models\Qwen2.5-Coder-1.5B-Instruct')
    parser.add_argument('--dataset', default=r'D:\tmp\p3_samples_train.jsonl')
    parser.add_argument('--max-seq-len', type=int, default=512)
    parser.add_argument('--max-steps', type=int, default=1)
    parser.add_argument('--repeat', type=int, default=1,
                        help='Repeat the sample text to probe longer sequence memory')
    parser.add_argument('--out', default=r'D:\tmp\qlora_smoke_adapter')
    parser.add_argument('--lora-r', type=int, default=16)
    parser.add_argument('--lora-alpha', type=int, default=32)
    parser.add_argument('--lora-dropout', type=float, default=0.05)
    args = parser.parse_args(argv)

    torch = None
    try:
        samples = load_jsonl(args.dataset)
        errors, _ = validate_samples(samples)
        if errors:
            print(json.dumps({'status': 'failed', 'error': 'invalid dataset: ' + '; '.join(errors)},
                             ensure_ascii=False))
            return 1
        train = [sample for sample in samples if sample['cohort'] == 'train']
        if not train:
            print(json.dumps({'status': 'failed', 'error': 'no cohort=train samples'},
                             ensure_ascii=False))
            return 1

        import torch
        from datasets import Dataset
        from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
        from transformers import (AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig,
                                  DataCollatorForLanguageModeling, Trainer, TrainingArguments)

        if not torch.cuda.is_available():
            print(json.dumps({'status': 'Not Run', 'reason': 'cuda_unavailable'}, ensure_ascii=False))
            return 3

        torch.cuda.reset_peak_memory_stats()
        tokenizer = AutoTokenizer.from_pretrained(args.model)
        if tokenizer.pad_token is None:
            tokenizer.pad_token = tokenizer.eos_token
        encoded = tokenizer(format_sample(train[0]) * max(1, args.repeat), truncation=True,
                            max_length=args.max_seq_len, return_tensors=None)
        dataset = Dataset.from_dict({
            'input_ids': [encoded['input_ids']],
            'attention_mask': [encoded['attention_mask']],
        })
        quantization = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type='nf4',
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=torch.bfloat16,
        )
        model = AutoModelForCausalLM.from_pretrained(
            args.model, quantization_config=quantization, device_map={'': 0},
            torch_dtype=torch.bfloat16, low_cpu_mem_usage=True)
        model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
        model = get_peft_model(model, LoraConfig(
            r=args.lora_r, lora_alpha=args.lora_alpha, lora_dropout=args.lora_dropout,
            bias='none', task_type='CAUSAL_LM',
            target_modules=['q_proj', 'k_proj', 'v_proj', 'o_proj',
                            'gate_proj', 'up_proj', 'down_proj']))
        model.config.use_cache = False
        training_args = TrainingArguments(
            output_dir=args.out,
            per_device_train_batch_size=1,
            gradient_accumulation_steps=1,
            max_steps=args.max_steps,
            learning_rate=2e-4,
            logging_steps=1,
            save_strategy='no',
            report_to=[],
            optim='adamw_torch',
            bf16=True,
            gradient_checkpointing=True,
            remove_unused_columns=False,
            dataloader_pin_memory=False,
            disable_tqdm=True,
        )
        trainer = Trainer(
            model=model, args=training_args, train_dataset=dataset,
            data_collator=DataCollatorForLanguageModeling(tokenizer, mlm=False))
        result = trainer.train()
        model.save_pretrained(args.out)
        tokenizer.save_pretrained(args.out)
        report = {
            'status': 'ok',
            'training_executed': True,
            'gpu': torch.cuda.get_device_name(0),
            'vram_total_mib': round(torch.cuda.get_device_properties(0).total_memory / 2 ** 20, 1),
            'steps': args.max_steps,
            'train_samples_available': len(train),
            'seq_tokens': len(encoded['input_ids']),
            'loss': getattr(result, 'training_loss', None),
            'max_memory_allocated_mib': round(torch.cuda.max_memory_allocated() / 2 ** 20, 1),
            'max_memory_reserved_mib': round(torch.cuda.max_memory_reserved() / 2 ** 20, 1),
            'adapter_dir': args.out,
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        report = {'status': 'failed', 'error': f'{type(exc).__name__}: {exc}',
                  'traceback_tail': traceback.format_exc().splitlines()[-6:]}
        if torch is not None and torch.cuda.is_available():
            report['max_memory_reserved_mib'] = round(torch.cuda.max_memory_reserved() / 2 ** 20, 1)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
