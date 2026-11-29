"""One canonical prompt form for a repair sample (shared by train/eval)."""


def task_prompt(prompt, files, editable_file):
    """Render the exact prompt used for both training and evaluation.

    Showing the buggy module, the visible tests and the instruction in one place
    keeps the adapter's training distribution identical to its evaluation
    distribution; a mismatch made an earlier adapter emit an immediate EOS.
    """
    module = editable_file
    test_name = next(name for name in files if name != module)
    return (
        f'Fix {module}. Return ONLY the complete corrected file in one ```python block.\n\n'
        f'Task: {prompt}\n\n'
        f'{module}:\n```python\n{files[module]}\n```\n\n'
        f'{test_name}:\n```python\n{files[test_name]}\n```\n'
    )


def format_sample(sample):
    parts = ['Fix one Python file and return the complete corrected file.',
             'Task: ' + sample['input']['prompt'], 'Files:']
    for name, content in sample['input']['files'].items():
        parts.append(f'--- {name} ---\n{content}')
    parts.append(f"Corrected complete file {sample['target']['editable_file']}:")
    parts.append(sample['target']['content'])
    return '\n\n'.join(parts)
