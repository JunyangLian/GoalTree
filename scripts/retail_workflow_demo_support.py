"""Deterministic fixture for the Workbench retail teacher/worker demo.

No API requests and no model intelligence: the fixture returns the same
structured artifacts the real teacher and worker are asked to produce. It is
used only to demonstrate and test the Workbench entry points offline.
"""
import json

from pico.retail_admission import NEGATIVE_RULES
from pico.retail_samples import (DEMO_ITEMS, DEMO_REVIEW, NEW_ITEMS,
                                 TEACHER_RULES)


class RetailWorkflowDemoClient:
    model = 'offline-scripted-fixture / no LLM'
    supports_prompt_cache = False
    last_completion_metadata = {}

    def __init__(self):
        self.prompts = []

    def complete(self, prompt, max_new_tokens, **kwargs):
        self.prompts.append(prompt)
        self.last_completion_metadata = {
            'input_tokens': None, 'output_tokens': None,
            'source': 'scripted_fixture_no_model', 'api_requests': 0}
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
