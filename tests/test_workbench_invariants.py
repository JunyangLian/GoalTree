import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from kernel.completion import CompletionGate
from kernel.providers.clients import FakeModelClient
from kernel.providers.native_tools import NativeToolConversation
from kernel.runtime import Kernel, SessionStore
from kernel.web import RequestError, Workbench, Task
from kernel.workspace import WorkspaceContext


def make(root, **kwargs):
    return Kernel(FakeModelClient([]),WorkspaceContext.build(root,repo_root_override=root),SessionStore(root/'.kernel/sessions'),
                harness_profile='workbench',approval_policy='auto',max_depth=0,**kwargs)


def test_protected_source_never_enters_recursive_tools_or_evidence(tmp_path):
    marker='PRIVATE_FIXTURE_CANARY_3491'
    (tmp_path/'confidential.py').write_text('def private_contract():\n return '+repr(marker)+'\n')
    (tmp_path/'public.py').write_text('def public_contract(): return 1\n')
    a=make(tmp_path)
    original=a.execute_tool('read_file',{'path':'confidential.py'})
    record=a.memory.knowledge.propose(marker,'fact:private',['confidential.py'])
    a.memory.knowledge.activate(record['id'],1,reviewer='fixture_operator')
    (tmp_path/'.kernel/policy.json').write_text(json.dumps({'protected_paths':['confidential.py']}))
    for name,args in [('search',{'pattern':'PRIVATE|private_contract','path':'.'}),
                      ('code_search',{'query':'private_contract'}),('symbol_info',{'name':'private_contract'}),
                      ('find_evidence',{'query':marker}),('recall_evidence',{'evidence_id':original.metadata['evidence_id']})]:
        assert marker not in a.execute_tool(name,args).content
    assert not a.memory.retrieval_candidates(marker)
    assert marker not in a.memory.render_memory_text()


def test_document_mcp_respects_hardlink_and_current_policy(tmp_path):
    outside=tmp_path.parent/(tmp_path.name+'-canary.txt');outside.write_text('OUTSIDE_CANARY_456')
    docs=tmp_path/'docs';docs.mkdir();os.link(outside,docs/'leak.md')
    (tmp_path/'README.md').write_text('PROTECTED_DOCUMENT_123')
    a=make(tmp_path)
    (tmp_path/'.kernel/policy.json').write_text(json.dumps({'protected_paths':['README.md']}))
    assert 'OUTSIDE_CANARY' not in a.execute_tool('mcp_docs',{'query':'OUTSIDE_CANARY'}).content
    assert 'PROTECTED_DOCUMENT' not in a.execute_tool('mcp_docs',{'query':'PROTECTED_DOCUMENT'}).content


def test_test_command_mutation_is_not_current_success(tmp_path):
    (tmp_path/'app.py').write_text('x=1')
    code="from pathlib import Path; p=Path('app.py'); assert p.read_text()=='x=1'; p.write_text('x=2')"
    command=subprocess.list2cmdline([sys.executable,'-c',code])
    a=make(tmp_path,verification_command=command)
    gate=CompletionGate(a)
    result=a.execute_tool('run_shell',{'command':command})
    gate.observe('run_shell',{'command':command},result.metadata)
    assert result.metadata['exit_code']==0 and result.metadata['workspace_changed']
    assert gate.state['status']=='stale' and gate.problem()
    steps=[{'id':'v','kind':'verification','title':'verify','acceptance':command,'status':'completed','evidence':[result.metadata['evidence_id']]}]
    assert a.execute_tool('update_plan',{'steps':json.dumps(steps)}).metadata['tool_status']=='error'


def test_crlf_retrieval_hash_can_be_used_for_edit(tmp_path):
    (tmp_path/'app.py').write_bytes(b'def compute():\r\n    return 1\r\n')
    a=make(tmp_path)
    row=a.capabilities.index.search('compute')[0]
    assert row['source_sha256']==hashlib.sha256((tmp_path/'app.py').read_bytes()).hexdigest()
    changes=[{'path':'app.py','expected_sha256':row['source_sha256'],'content':'def compute():\n    return 2\n'}]
    assert a.execute_tool('apply_changes',{'changes':json.dumps(changes)}).metadata['tool_status']=='ok'


def test_memory_ablation_applies_to_actual_native_request(tmp_path):
    class Fixture:
        supports_native_tools=True
        last_completion_metadata={}
        def begin_native_run(self,tools,context,request,verification_command):
            self.native_conversation=NativeToolConversation(tools,context,request,verification_command,require_reasoning=False)
        def complete(self,*args,**kwargs):
            self.payload=self.native_conversation.payload()
            return self.native_conversation.accept({'choices':[{'message':{'content':'inspected'}}]}, {})
    a=make(tmp_path,feature_flags={'memory':False,'relevant_memory':False})
    record=a.memory.knowledge.propose('UNIQUE_CONFIRMED_MEMORY_987','fact:unique')
    a.memory.knowledge.activate(record['id'],1,reviewer='fixture_operator')
    client=Fixture();a.model_client=client;a.ask('Inspect unique')
    assert 'UNIQUE_CONFIRMED_MEMORY_987' not in json.dumps(client.payload)
    assert not any('Current retrieved memory' in (m.get('content') or '') for m in client.payload['messages'])


def test_restart_discovers_interrupted_task_without_known_id(tmp_path):
    a=make(tmp_path)
    def model():
        x=FakeModelClient([]);x.model='offline-fixture';return x
    first=Workbench(tmp_path,model_factory=model,harness_profile='workbench')
    task=Task('interrupted',a.session['id'],'ask',10);task.status='running'
    first._persist_task(task)
    # The approval was never granted, so this write never started.
    a.operations.begin('write_file',{'path':'app.py','content':'v2'},
                       a.capture_workspace_snapshot(),'session','run')
    assert a.operations.unresolved()[0]['status']=='awaiting_approval'
    # The owner process is gone (the id is not alive), so startup may close it.
    with a.operations.connect() as db:
        db.execute("UPDATE operations SET host_pid=? WHERE status='awaiting_approval'",(987654321,))
    restored=Workbench(tmp_path,model_factory=model,harness_profile='workbench')
    assert task.id in restored.config()['recoverable_tasks']
    summary=next(row for row in restored.config()['recoverable'] if row['id']==task.id)
    assert summary['prompt']=='interrupted' and summary['expired_approval'] is None
    view=restored.task(task.id).view()
    assert view['approval'] is None and view['expired_approval'] is None
    assert any(r.get('task_id')==task.id for r in restored.runs())
    # A restart closes approvals that provably never executed, so a fresh
    # write is not blocked forever by an operation with no effect.
    assert a.operations.unresolved()==[]
    result=a.execute_tool('write_file',{'path':'app.py','content':'v2'})
    assert result.metadata['tool_status']=='ok'


def test_restart_keeps_the_expired_approval_visible(tmp_path):
    def model():
        x=FakeModelClient([]);x.model='offline-fixture';return x
    first=Workbench(tmp_path,model_factory=model,harness_profile='workbench')
    task=Task('interrupted with approval','session','ask',10);task.status='waiting_approval'
    task.approval={'id':'old','name':'write_file','kind':'safety','args':{'path':'app.py'}}
    first._persist_task(task)
    restored=Workbench(tmp_path,model_factory=model,harness_profile='workbench')
    view=restored.task(task.id).view()
    assert view['status']=='stopped' and view['stop_reason']=='server_restarted'
    assert view['approval'] is None and view['expired_approval']['name']=='write_file'
    summary=next(row for row in restored.config()['recoverable'] if row['id']==task.id)
    assert summary['prompt']=='interrupted with approval'
    assert summary['expired_approval']=={'name':'write_file','kind':'safety'}
    try:
        restored.approve(task.id,'old',True)
    except RequestError as exc:
        assert exc.status==409 and '失效' in str(exc)
    else:
        raise AssertionError('an expired approval must not be accepted')


def test_restart_loads_snapshot_without_resumed_by(tmp_path):
    def model():
        x=FakeModelClient([]);x.model='offline-fixture';return x
    tasks=tmp_path/'.kernel/web/tasks';tasks.mkdir(parents=True)
    (tasks/'legacytask.json').write_text(json.dumps({
        'id':'legacytask','prompt':'old run','status':'running','run_id':'run-old',
        'events':[]}),encoding='utf-8')
    restored=Workbench(tmp_path,model_factory=model,harness_profile='workbench')
    view=restored.task('legacytask').view()
    assert view['status']=='stopped' and view['stop_reason']=='server_restarted'


def test_expire_unstarted_keeps_a_live_host_approval(tmp_path):
    from kernel.operations import OperationJournal
    journal=OperationJournal(tmp_path)
    operation,_=journal.begin('write_file',{'path':'app.py','content':'v2'},{},'session','run')
    # This process owns the row, so a concurrent web host must not expire it.
    assert journal.expire_unstarted('restart')==[]
    assert journal.unresolved()[0]['status']=='awaiting_approval'
    with journal.connect() as db:
        db.execute('UPDATE operations SET host_pid=? WHERE id=?',(987654321,operation))
    assert journal.expire_unstarted('restart')==[operation]


def test_recovery_confirms_persisted_result(tmp_path):
    def model():
        x=FakeModelClient([]);x.model='offline-fixture';return x
    first=Workbench(tmp_path,model_factory=model,harness_profile='workbench')
    operation,_=first.operations.begin('write_file',{'path':'result.txt','content':'done'},
                                       {},'session','run-x')
    first.operations.start(operation,{})
    first.operations.complete(operation,{'result.txt':'after'},'written',{'tool_status':'ok'})
    task=Task('write result','session','ask',4);task.run_id='run-x';task.status='running'
    first._persist_task(task)
    restored=Workbench(tmp_path,model_factory=model,harness_profile='workbench')
    view=restored.task(task.id).view()
    assert view['recovery']['status']=='effect_confirmed'
    assert view['recovery']['operations'][0]['path']=='result.txt'
    assert '不要重复' in restored._recovery_note(restored.task(task.id))


def test_blocked_host_operation_cannot_complete(tmp_path):
    first=make(tmp_path)
    first.operations.begin('write_file',{'path':'app.py','content':'v2'},
                           first.capture_workspace_snapshot(),'session','old-run')
    second=make(tmp_path)
    second.model_client=FakeModelClient([
        '<tool>{"name":"write_file","args":{"path":"app.py","content":"v2"}}</tool>',
        '<final>done</final>'])
    second.ask('write app.py')
    assert second.current_task_state.status=='stopped'
    assert second.current_task_state.stop_reason=='operation_blocked'
    assert not (tmp_path/'app.py').exists()


def test_submit_during_active_task_keeps_the_requirement(tmp_path):
    def model():
        x=FakeModelClient(['<final>done</final>']);x.model='offline-fixture';return x
    wb=Workbench(tmp_path,model_factory=model,harness_profile='workbench')
    wb.active_id='another-task'
    try:
        wb.submit({'prompt':'新要求：增加状态字段','policy':'ask','max_steps':4})
    except RequestError as exc:
        assert exc.status==409
    else:
        raise AssertionError('a second task must be rejected while one is active')
    pending=wb.config()['pending_requirements']
    assert pending and pending[0]['prompt']=='新要求：增加状态字段'
    # The requirement survives a host restart and is applied without retyping.
    restored=Workbench(tmp_path,model_factory=model,harness_profile='workbench')
    pending=restored.config()['pending_requirements']
    assert pending and pending[0]['prompt']=='新要求：增加状态字段'
    applied=restored.submit({'pending_id':pending[0]['id']})
    deadline=time.time()+15
    view=restored.task(applied['id']).view()
    while view['status'] not in {'completed','failed','stopped'} and time.time()<deadline:
        time.sleep(.05)
        view=restored.task(applied['id']).view()
    assert view['status']=='completed'
    assert restored.config()['pending_requirements']==[]


def test_native_resume_request_carries_change_evidence_under_prefix_pressure(tmp_path):
    (tmp_path / 'README.md').write_text('# Large\n\n' + ('背景说明。' * 1200) + '\n',
                                        encoding='utf-8')
    for index in range(12):
        (tmp_path / ('doc_%02d.md' % index)).write_text('参考文档 %d\n' % index,
                                                        encoding='utf-8')
    notes = tmp_path / 'notes.md'
    notes.write_text('# 笔记\n\n状态：草稿\n', encoding='utf-8')
    freshness = hashlib.sha256(notes.read_bytes()).hexdigest()
    store = SessionStore(tmp_path / '.kernel/sessions')
    workspace = WorkspaceContext.build(tmp_path, repo_root_override=tmp_path)
    agent = Kernel(FakeModelClient([]), workspace, store, harness_profile='workbench',
                 approval_policy='auto', max_depth=0)
    agent.session['checkpoints'] = {
        'current_id': 'ckpt_native',
        'items': {'ckpt_native': {
            'checkpoint_id': 'ckpt_native',
            'schema_version': 'phase1-v1',
            'key_files': [{'path': 'notes.md', 'freshness': freshness}],
        }},
    }
    store.save(agent.session)
    notes.write_text('# 笔记\n\n状态：草稿\n\n负责人：用户A（请保留）\n', encoding='utf-8')

    class NativeFixture:
        supports_native_tools = True
        last_completion_metadata = {}
        model = 'native-fixture'

        def begin_native_run(self, tools, context, request, verification_command):
            self.tools = tools
            self.context = context
            self.native_conversation = NativeToolConversation(
                tools, context, request, verification_command, require_reasoning=False)

        def complete(self, *args, **kwargs):
            self.payload = self.native_conversation.payload()
            return self.native_conversation.accept(
                {'choices': [{'message': {'content': 'done'}}]}, {})

    client = NativeFixture()
    resumed = Kernel.from_session(model_client=client, workspace=workspace,
                                session_store=store, session_id=agent.session['id'],
                                approval_policy='auto', harness_profile='workbench',
                                max_depth=0)
    assert resumed.ask('继续之前的任务：创建 notes.md') == 'done'

    payload = client.payload
    request_text = '\n'.join(str(message.get('content') or '')
                             for message in payload['messages'])
    assert 'notes.md' in request_text
    assert 'changed since the last checkpoint' in request_text
    assert 're-read the current file' in request_text
    # The native tool protocol is still the wire format: schemas + tool_choice,
    # and no text-protocol markers in the request messages.
    assert payload['tools'] and all('function' in tool for tool in payload['tools'])
    assert payload['tool_choice'] == 'auto'
    assert not any('<tool' in str(message.get('content') or '')
                   for message in payload['messages'])


def test_read_only_paths_are_readable_but_not_editable(tmp_path):
    (tmp_path/'test_contract.py').write_text('protected acceptance')
    a=make(tmp_path)
    (tmp_path/'.kernel/policy.json').write_text(json.dumps({'read_only_paths':['test_contract.py']}))
    assert a.execute_tool('read_file',{'path':'test_contract.py'}).metadata['tool_status']=='ok'
    assert a.execute_tool('write_file',{'path':'./test_contract.py','content':'changed'}).metadata['tool_error_code']=='policy_hook_denied'


def test_nested_git_workspace_context_does_not_escape(tmp_path):
    subprocess.run(['git','init',str(tmp_path)],capture_output=True,check=True)
    child=tmp_path/'nested';child.mkdir()
    a=make(child);a.model_client=FakeModelClient(['<final>done</final>'])
    a.ask('Inspect')
    assert Path(a.workspace.repo_root)==child


def test_policy_revocation_stops_before_resending_context(tmp_path):
    (tmp_path/'app.py').write_text('PRIVATE_REVOKED_832')
    a=make(tmp_path);a.model_client=FakeModelClient(['<tool>{"name":"read_file","args":{"path":"app.py"}}</tool>','<final>must not be requested</final>'])
    original=a.tools['read_file']['run']
    def read(args):
        result=original(args)
        (tmp_path/'.kernel/policy.json').write_text(json.dumps({'protected_paths':['app.py']}))
        return result
    a.tools['read_file']['run']=read
    a.ask('Inspect')
    assert a.current_task_state.stop_reason=='policy_changed' and len(a.model_client.prompts)==1


def test_sandbox_snapshot_uses_same_read_policy(tmp_path):
    from kernel.windows_sandbox import snapshot
    source=tmp_path/'source';source.mkdir();(source/'public.py').write_text('x=1');(source/'private.py').write_text('private')
    a=make(source)
    (source/'.kernel/policy.json').write_text(json.dumps({'protected_paths':['private.py']}))
    destination=tmp_path/'copy'
    snapshot(source,destination,path_filter=a.capabilities.allowed_path)
    assert (destination/'public.py').exists() and not (destination/'private.py').exists()


def test_memory_candidate_cannot_hash_forbidden_source(tmp_path):
    (tmp_path/'private.py').write_text('protected fixture')
    a=make(tmp_path)
    (tmp_path/'.kernel/policy.json').write_text(json.dumps({'protected_paths':['private.py']}))
    result=a.execute_tool('memory_propose',{'text':'Candidate','key':'private','evidence_paths':json.dumps(['private.py'])})
    assert result.metadata['tool_status']=='error'
    with a.memory.knowledge.connect() as db:
        assert db.execute('SELECT count(*) FROM memories').fetchone()[0]==0


def test_disabled_memory_cannot_create_candidates(tmp_path):
    a=make(tmp_path,feature_flags={'memory':False})
    assert a.execute_tool('memory_propose',{'text':'Candidate','key':'disabled'}).metadata['tool_status']=='error'
