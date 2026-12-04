"""Child server used by the crash-after-result-persisted scenario.

The write runs for real and the journal row is marked ``completed`` with its
after-hash. Only then does the host die, before the tool result is emitted to
the agent. On restart the durable record therefore proves the effect happened.

Never imported by the product; only launched by ``run_scenarios.py``.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pico.providers.clients import FakeModelClient  # noqa: E402
from pico.runtime import Pico, SessionStore  # noqa: E402
from pico.web import Workbench, make_server  # noqa: E402
from pico.workspace import WorkspaceContext  # noqa: E402

TOOL_WRITE = ('<tool>{"name":"write_file","args":{"path":"result.txt",'
              '"content":"done"}}</tool>')
FINAL = '<final>done</final>'


def build_workbench(root):
    def model():
        client = FakeModelClient([TOOL_WRITE, FINAL])
        client.model = 'scripted-fixture'
        return client

    def factory(session_id, policy, steps):
        options = dict(model_client=model(), workspace=WorkspaceContext.build(root, repo_root_override=root),
                       session_store=SessionStore(root / '.pico/sessions'),
                       approval_policy=policy, read_only=False, max_steps=steps,
                       harness_profile='workbench', max_depth=0)
        agent = Pico.from_session(session_id=session_id, **options) if session_id else Pico(**options)
        original = agent.operations.complete

        def complete_then_exit(*args, **kwargs):
            result = original(*args, **kwargs)
            os._exit(78)  # result persisted, never delivered to the agent

        agent.operations.complete = complete_then_exit
        return agent

    return Workbench(root, factory=factory, model_factory=model,
                     harness_profile='workbench', load_env=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--port', type=int, required=True)
    args = parser.parse_args(argv)
    workbench = build_workbench(Path(args.workspace))
    server = make_server(workbench, args.port)
    print('READY', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    raise SystemExit(main())
