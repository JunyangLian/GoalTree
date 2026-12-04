"""A long-lived non-web host holding one unstarted approval.

Used by the concurrent-host scenario: the parent starts this process, waits for
READY, then starts a web host on the same workspace. The journal row belongs to
a live process, so a correct restart path must not expire it.

Never imported by the product; only launched by ``run_scenarios.py``.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pico.operations import OperationJournal  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', required=True)
    args = parser.parse_args(argv)
    journal = OperationJournal(Path(args.workspace))
    operation, cached = journal.begin(
        'write_file', {'path': 'app.py', 'content': 'v2'}, {},
        'cli-session', 'cli-run')
    if cached is not None:
        raise SystemExit('unexpected cached result')
    print('READY ' + operation, flush=True)
    try:
        time.sleep(120)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    raise SystemExit(main())
