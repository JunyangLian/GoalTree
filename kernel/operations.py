"""Write-ahead risk-operation journal. Unknown effects are never auto-replayed."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from .security import redact_artifact


def snapshot_hash(snapshot):
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def pid_alive(pid):
    """Return True/False for a concrete process id, None when unknown.

    Used to decide whether an unstarted approval belongs to a host that can
    still be running. ``os.kill(pid, 0)`` is not portable to Windows (it would
    terminate the process), so Windows uses OpenProcess instead.
    """
    if type(pid) is not int or pid <= 0:
        return None
    if pid == os.getpid():
        return True
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return None
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class RecoveryRequired(RuntimeError):
    pass


class OperationJournal:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.path = self.root / '.kernel/operations.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS operations (
                id TEXT PRIMARY KEY, session_id TEXT, run_id TEXT, name TEXT,
                arguments_hash TEXT, arguments TEXT, status TEXT, before_hash TEXT,
                after_hash TEXT, result TEXT, metadata TEXT, updated REAL)''')
            db.execute('CREATE TABLE IF NOT EXISTS events (id TEXT, event TEXT, at REAL, details TEXT)')
            columns = {row[1] for row in db.execute('PRAGMA table_info(operations)')}
            if 'host_pid' not in columns:
                db.execute('ALTER TABLE operations ADD COLUMN host_pid INTEGER')

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def event(self, db, operation_id, event, details=''):
        db.execute('INSERT INTO events VALUES (?,?,?,?)', (operation_id, event, time.time(), details))

    def unresolved(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT id,session_id,run_id,name,status,before_hash,updated FROM operations WHERE status IN ('awaiting_approval','executing','uncertain')")]

    def begin(self, name, args, before, session_id, run_id, call_id=None):
        operation_id = run_id + ':' + call_id if run_id and call_id else 'op_' + uuid.uuid4().hex
        # Raw values are hashed for binding; only redacted parameters are stored.
        args_hash = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
        before_hash = snapshot_hash(before)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT * FROM operations WHERE id=?', (operation_id,)).fetchone()
            if previous:
                if previous['arguments_hash'] != args_hash or previous['name'] != name:
                    raise RecoveryRequired('Operation ID was reused with different arguments')
                if previous['status'] == 'completed' and previous['after_hash'] == before_hash:
                    return operation_id, {'content': previous['result'], 'metadata': json.loads(previous['metadata'])}
                raise RecoveryRequired('Existing operation requires inspection; no automatic replay: ' + operation_id)
            pending = db.execute("SELECT id FROM operations WHERE status IN ('awaiting_approval','executing','uncertain') LIMIT 1").fetchone()
            if pending:
                raise RecoveryRequired('Unresolved operation requires operator inspection: ' + pending['id'])
            db.execute('INSERT INTO operations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (operation_id, session_id, run_id, name, args_hash,
                        json.dumps(redact_artifact(args)), 'awaiting_approval', before_hash,
                        '', '', '{}', time.time(), os.getpid()))
            self.event(db, operation_id, 'intent_persisted', before_hash)
        return operation_id, None

    def start(self, operation_id, current_snapshot):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM operations WHERE id=?', (operation_id,)).fetchone()
            if not row or row['status'] != 'awaiting_approval':
                raise RecoveryRequired('Approval is absent or already consumed')
            if row['before_hash'] != snapshot_hash(current_snapshot):
                db.execute("UPDATE operations SET status='approval_invalidated',updated=? WHERE id=?", (time.time(), operation_id))
                self.event(db, operation_id, 'approval_invalidated', 'workspace_changed')
                invalid = True
            else:
                db.execute("UPDATE operations SET status='executing',updated=? WHERE id=?", (time.time(), operation_id))
                self.event(db, operation_id, 'execution_started')
                invalid = False
        if invalid:
            raise RecoveryRequired('Workspace changed while awaiting approval; request new approval')

    def reject(self, operation_id, reason='denied'):
        if reason not in {'denied', 'timeout'}:
            raise ValueError('reject reason must be denied or timeout')
        with self.connect() as db:
            changed = db.execute("UPDATE operations SET status='rejected',updated=? WHERE id=? AND status='awaiting_approval'", (time.time(), operation_id)).rowcount
            if changed != 1:
                raise RecoveryRequired('Approval is no longer pending')
            self.event(db, operation_id, 'approval_timed_out' if reason == 'timeout' else 'approval_denied')

    def complete(self, operation_id, snapshot, content, metadata, uncertain=False):
        with self.connect() as db:
            changed = db.execute("UPDATE operations SET status=?,after_hash=?,result=?,metadata=?,updated=? WHERE id=? AND status='executing'",
                ('uncertain' if uncertain else 'completed', snapshot_hash(snapshot), content,
                 json.dumps(redact_artifact(metadata)), time.time(), operation_id)).rowcount
            if changed != 1:
                raise RecoveryRequired('Operation is not executing')
            self.event(db, operation_id, 'uncertain' if uncertain else 'result_persisted')

    def abandon(self, operation_id, inspected_hash, reason, current_snapshot):
        """Operator-only reconciliation; does not claim unknown Shell effects succeeded."""
        if not reason.strip() or inspected_hash != snapshot_hash(current_snapshot):
            raise ValueError('Current workspace hash and explicit inspection reason are required')
        with self.connect() as db:
            changed = db.execute("UPDATE operations SET status='abandoned_no_replay',updated=? WHERE id=? AND status IN ('awaiting_approval','executing','uncertain')",
                                 (time.time(), operation_id)).rowcount
            if changed != 1:
                raise RecoveryRequired('Operation is no longer unresolved')
            self.event(db, operation_id, 'operator_abandoned_no_replay', json.dumps({'inspected_hash': inspected_hash, 'reason': reason}))

    def for_run(self, run_id, limit=20):
        """Operations recorded for one run, oldest first (redacted args)."""
        if not run_id:
            return []
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                'SELECT id,session_id,run_id,name,status,arguments,after_hash,updated '
                'FROM operations WHERE run_id=? ORDER BY updated LIMIT ?', (run_id, limit))]

    def expire_unstarted(self, reason):
        """Close approvals that were never started and whose host is gone.

        ``awaiting_approval`` is written before the approval prompt and only
        becomes ``executing`` after consent and the snapshot check, so a host
        that died in that window proves the tool never ran. A *live* host may
        still be waiting for the user: its rows must stay untouched. Rows with
        no recorded host are kept as unknown to avoid closing a live approval.
        """
        if not reason.strip():
            raise ValueError('An explicit expiry reason is required')
        expired = []
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute("SELECT id,host_pid FROM operations WHERE status='awaiting_approval'").fetchall()
            for row in rows:
                if pid_alive(row['host_pid']) is not False:
                    continue  # live owner or unknown: never expire
                db.execute("UPDATE operations SET status='abandoned_no_replay',updated=? WHERE id=?",
                           (time.time(), row['id']))
                self.event(db, row['id'], 'stale_approval_no_replay',
                           json.dumps({'reason': reason}))
                expired.append(row['id'])
        return expired


def main(argv=None):
    from .providers.clients import FakeModelClient
    from .runtime import Kernel, SessionStore
    from .workspace import WorkspaceContext
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--abandon')
    parser.add_argument('--inspected-hash')
    parser.add_argument('--reason', default='')
    args = parser.parse_args(argv)
    root = Path(args.workspace).resolve()
    agent = Kernel(FakeModelClient([]), WorkspaceContext.build(root, repo_root_override=root), SessionStore(root / '.kernel/sessions'))
    snapshot = agent.capture_workspace_snapshot()
    if args.abandon:
        agent.operations.abandon(args.abandon, args.inspected_hash, args.reason, snapshot)
    print(json.dumps({'workspace_hash': snapshot_hash(snapshot), 'unresolved': agent.operations.unresolved()}, indent=2))


if __name__ == '__main__':
    main()
