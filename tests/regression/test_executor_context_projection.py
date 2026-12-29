"""Verify the real executor uses projected context for both model phases."""
import importlib
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

from forge_pge.forge_runtime.sandbox import HostWorkspace


def test_executor_projects_both_requests_and_records_only_metadata(monkeypatch, tmp_path, sqlite_db):
    executor = importlib.import_module('forge_pge.engine.nodes.executor_node')
    auditor = importlib.import_module('forge_pge.engine.nodes.auditor_node')
    steward = importlib.import_module('forge_pge.engine.steward')
    (tmp_path / 'first.txt').write_text('OLD_FILE_PAYLOAD ' * 200)
    (tmp_path / 'second.txt').write_text('RECENT_FILE_PAYLOAD ' * 200)
    (tmp_path / 'third.txt').write_text('THIRD_FILE_PAYLOAD ' * 200)
    from forge_pge.app.models import ForgeEvent, ForgeGoal, ForgeProject, ForgeTask
    from forge_pge.app.services import MemoryService

    sqlite_db.add(ForgeProject(id='p', name='synthetic project'))
    sqlite_db.add(ForgeGoal(id='goal', project_id='p', title='synthetic goal'))
    sqlite_db.add(ForgeTask(id='task', project_id='p', goal_id='goal',
                            title='synthetic task', status='active'))
    sqlite_db.commit()
    service = Mock()
    service.record_event.side_effect = MemoryService(sqlite_db).record_event
    service.build_context_pack.return_value = {'PROJECT': {'goal': 'Keep the instructions intact.'}}
    service.classify_task_alignment.return_value = 'aligned'
    model = Mock()
    model.reason.return_value = ''
    model.generate_chat.side_effect = [
        json.dumps({'type': 'tool_call', 'name': 'read_file', 'arguments': {'path': 'first.txt'}}),
        json.dumps({'type': 'tool_call', 'name': 'read_file', 'arguments': {'path': 'second.txt'}}),
        json.dumps({'type': 'tool_call', 'name': 'read_file', 'arguments': {'path': 'third.txt'}}),
        json.dumps({'type': 'heartbeat', 'progress_summary': 'Inspected files'}),
    ]
    monkeypatch.setattr(executor, 'SessionLocal', Mock())
    monkeypatch.setattr(executor, 'MemoryService', lambda db: service)
    monkeypatch.setattr(executor, 'project_workspace', lambda db, project: str(tmp_path))
    monkeypatch.setattr(executor, 'record_tool_msg', Mock())
    monkeypatch.setattr(executor, 'get_workspace', lambda project, workspace: HostWorkspace(str(tmp_path)))
    monkeypatch.setattr(executor, 'executor_llm', model)
    monkeypatch.setattr(auditor, 'load_audit_tests', lambda db, project: [])
    monkeypatch.setattr(steward, 'compact_context', lambda project, title: 'Protected briefing. ' * 4000)
    monkeypatch.delenv('PGE_MAX_EXECUTOR_ITERATIONS', raising=False)
    monkeypatch.delenv('PGE_CONTEXT_COMPACT_THRESHOLD', raising=False)
    monkeypatch.delenv('PGE_CONTEXT_COMPACT_KEEP', raising=False)
    raw_snapshots = []
    real_compactor = executor.compact_messages
    def capture(messages):
        raw_snapshots.append(deepcopy(messages))
        return real_compactor(messages)
    monkeypatch.setattr(executor, 'compact_messages', capture)
    result = executor.executor_node({'project_id': 'p', 'active_task': SimpleNamespace(
        id='task', title='Inspect files', description='Use actual observations.')})
    assert result['heartbeat'].progress_summary == 'Inspected files'
    reasoning_messages = model.reason.call_args_list[-1].args[0]
    acting_messages = model.generate_chat.call_args_list[-1].args[0]
    assert reasoning_messages[:-1] == acting_messages
    assert acting_messages[0] == raw_snapshots[0][0] == raw_snapshots[-1][0]
    assert acting_messages[-4:] == raw_snapshots[-1][-4:]
    assert 'RECENT_FILE_PAYLOAD' in acting_messages[-3]['content']
    assert 'THIRD_FILE_PAYLOAD' in acting_messages[-1]['content']
    assert [m['role'] for m in acting_messages] == ['user', 'assistant', 'user', 'assistant', 'user', 'assistant', 'user']
    assert 'CONTEXT COMPACTED' in acting_messages[1]['content']
    assert 'OLD_FILE_PAYLOAD' not in acting_messages[1]['content']
    assert 'OLD_FILE_PAYLOAD' in str(raw_snapshots[-1])
    events = [call.kwargs for call in service.record_event.call_args_list]
    last = events[-1]
    assert last['event_type'] == 'executor_context_projection'
    assert last['project_id'] == 'p' and last['task_id'] == 'task'
    assert last['metadata']['compacted'] and last['metadata']['iteration'] == 4
    assert last['metadata']['tokens_after'] < last['metadata']['tokens_before']
    assert last['metadata']['still_over_threshold']
    assert 'OLD_FILE_PAYLOAD' not in json.dumps(events) and 'RECENT_FILE_PAYLOAD' not in json.dumps(events)
    rows = sqlite_db.query(ForgeEvent).filter_by(project_id='p', task_id='task').all()
    assert len(rows) == len(events)
    matching = [row for row in rows if row.event_metadata.get('iteration') == 4]
    assert len(matching) == 1 and matching[0].event_metadata == last['metadata']
    assert all(row.event_type == 'executor_context_projection' for row in rows)
    assert all('not verification evidence' in row.content for row in rows)
    service.record_file_change.assert_not_called()
    service.record_test_run.assert_not_called()


def test_projection_helper_failure_preserves_model_action(monkeypatch, tmp_path):
    executor = importlib.import_module('forge_pge.engine.nodes.executor_node')
    auditor = importlib.import_module('forge_pge.engine.nodes.auditor_node')
    steward = importlib.import_module('forge_pge.engine.steward')
    service = Mock()
    service.build_context_pack.return_value = {}
    model = Mock()
    model.generate_chat.return_value = '{"type":"heartbeat","progress_summary":"No writing"}'
    monkeypatch.setattr(executor, 'SessionLocal', Mock())
    monkeypatch.setattr(executor, 'MemoryService', lambda db: service)
    monkeypatch.setattr(executor, 'project_workspace', lambda db, project: str(tmp_path))
    monkeypatch.setattr(executor, 'executor_llm', model)
    monkeypatch.setattr(auditor, 'load_audit_tests', lambda db, project: [])
    monkeypatch.setattr(steward, 'compact_context', lambda project, title: '')
    monkeypatch.setattr(executor, 'compact_messages', Mock(side_effect=RuntimeError('synthetic failure')))
    monkeypatch.setenv('PGE_MAX_EXECUTOR_ITERATIONS', '1')
    result = executor.executor_node({'project_id': 'p', 'active_task': SimpleNamespace(
        id='task', title='Inspect', description='Keep instructions')})
    assert 'No writing' in result['heartbeat'].progress_summary
    assert 'Keep instructions' in model.generate_chat.call_args.args[0][0]['content']
    service.record_event.assert_not_called()


def test_projection_event_write_failure_does_not_block_model(monkeypatch, tmp_path):
    executor = importlib.import_module('forge_pge.engine.nodes.executor_node')
    auditor = importlib.import_module('forge_pge.engine.nodes.auditor_node')
    steward = importlib.import_module('forge_pge.engine.steward')
    service = Mock()
    service.build_context_pack.return_value = {}
    service.record_event.side_effect = RuntimeError('synthetic DB unavailable')
    model = Mock()
    model.generate_chat.return_value = '{"type":"heartbeat","progress_summary":"Still responsive"}'
    monkeypatch.setattr(executor, 'SessionLocal', Mock())
    monkeypatch.setattr(executor, 'MemoryService', lambda db: service)
    monkeypatch.setattr(executor, 'project_workspace', lambda db, project: str(tmp_path))
    monkeypatch.setattr(executor, 'executor_llm', model)
    monkeypatch.setattr(auditor, 'load_audit_tests', lambda db, project: [])
    monkeypatch.setattr(steward, 'compact_context', lambda project, title: '')
    monkeypatch.setenv('PGE_CONTEXT_COMPACT_THRESHOLD', '1')
    monkeypatch.setenv('PGE_MAX_EXECUTOR_ITERATIONS', '1')
    result = executor.executor_node({'project_id': 'p', 'active_task': SimpleNamespace(
        id='task', title='Inspect', description='Preserve instructions')})
    assert 'Still responsive' in result['heartbeat'].progress_summary
    model.generate_chat.assert_called_once()
    service.record_event.assert_called_once()
    service.record_test_run.assert_not_called()


def test_projected_role_sequence_survives_both_provider_adapters(monkeypatch):
    import forge_pge.forge_runtime.llm as llm
    from forge_pge.forge_runtime import usage
    from forge_pge.forge_runtime.context_compactor import compact_messages

    history = [{'role': 'user', 'content': 'original instructions'}]
    for index in range(3):
        history.extend([{'role': 'assistant', 'content': '{"name":"read_file"}'},
                        {'role': 'user', 'content': 'Tool execution result:\n' + 'error in file.py\n' * 100}])
    projected, report = compact_messages(history, threshold_tokens=50, keep_recent=4)
    assert report['compacted']
    assert [msg['role'] for msg in projected] == ['user', 'assistant', 'user', 'assistant', 'user', 'assistant', 'user']
    client = Mock()
    client._forge_model = 'synthetic-local'
    client.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='ok'))])
    monkeypatch.setattr(llm, 'client_for', lambda role: client)
    monkeypatch.setattr(llm.forge_config, 'llm_dialect', lambda role: 'openai')
    monkeypatch.setattr(usage, 'record_response_usage', lambda result: None)
    assert llm.LLM('executor').generate_chat(projected) == 'ok'
    assert client.chat.completions.create.call_args.kwargs['messages'] == projected
    captured = {}
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self): return b'{"message":{"content":"ok"}}'
    def urlopen(request, timeout):
        captured['messages'] = json.loads(request.data)['messages']
        return Response()
    monkeypatch.setattr(llm.forge_config, 'llm_dialect', lambda role: 'ollama')
    monkeypatch.setattr(llm.forge_config, 'provider_for', lambda role: {'base_url': 'http://127.0.0.1:11434/v1', 'api_key': 'fake', 'timeout': 1})
    monkeypatch.setattr(llm.urllib.request, 'urlopen', urlopen)
    assert llm.LLM('executor').generate_chat(projected) == 'ok'
    assert captured['messages'] == projected
