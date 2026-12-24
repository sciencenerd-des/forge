"""Exercise the same tool menu, structured-output envelope and executor used in Forge."""
import importlib
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from forge_pge.forge_runtime.llm import EXECUTOR_SCHEMA
from forge_pge.forge_runtime.sandbox import HostWorkspace
from forge_pge.forge_runtime.tool_catalog import (
    model_tool_names,
    tool_manifest,
    tool_prompt,
    validate_tool_call,
)


def test_cli_manifest_equals_constrained_model_menu_and_prompt():
    run = subprocess.run([sys.executable, '-m', 'forge_pge.forge_cli', 'tools', '--json'],
                         capture_output=True, text=True, check=True)
    output = json.loads(run.stdout)
    assert output['version'] == 1
    assert output['tools'] == tool_manifest()
    names = EXECUTOR_SCHEMA['json_schema']['schema']['properties']['name']['enum']
    assert names == model_tool_names() == [tool['name'] for tool in output['tools'] if tool['advertised']]
    assert {'edit_file', 'multi_edit', 'git_diff', 'list_files', 'search_text'} <= set(names)
    assert not {'install_deps', 'browser_fetch', 'fetch_doc', 'recall_memory', 'notebook_cell', 'bash'} & set(names)
    assert all(tool['signature'] in tool_prompt() for tool in output['tools'] if tool['advertised'])
    assert EXECUTOR_SCHEMA['json_schema']['strict'] is False
    assert 'record_test_run' not in names and 'record_file_change' not in names


@pytest.mark.parametrize('name,args', [
    ('record_test_run', {'status': 'passed'}),
    (['read_file'], {'path': 'x'}),
    ('read_file', ['x']),
    ('write_file', {'path': 'x', 'content': 1}),
    ('edit_file', {'path': 'x', 'old_string': '', 'new_string': 'changed'}),
    ('edit_file', {'path': 'x', 'old_string': 'old', 'new_string': 'new', 'replace_all': 'false'}),
    ('multi_edit', {'path': 'x', 'edits': []}),
    ('multi_edit', {'path': 'x', 'edits': [{'old_string': 'old'}]}),
    ('run_command', {'argv': ['echo'], 'command': ['ls']}),
    ('run_command', {'command': ['echo', 1]}),
    ('bash', {'command': 'echo', 'timeout_seconds': True}),
    ('read_file', {'path': 'x', 'allow_network': True}),
])
def test_invalid_actions_rejected_before_execution(name, args):
    with pytest.raises(ValueError):
        validate_tool_call(name, args)


def test_valid_legacy_argv_and_exact_edit_normalized():
    assert validate_tool_call('run_command', {'argv': ['ls', '-R']}) == {'command': ['ls', '-R']}
    assert validate_tool_call('edit_file', {'path': 'f', 'old_string': 'old', 'new_string': ''}) == {
        'path': 'f', 'old_string': 'old', 'new_string': '',
    }


@pytest.fixture
def run_executor(monkeypatch, tmp_path):
    executor = importlib.import_module('forge_pge.engine.nodes.executor_node')
    auditor = importlib.import_module('forge_pge.engine.nodes.auditor_node')
    steward = importlib.import_module('forge_pge.engine.steward')
    service = Mock()
    service.build_context_pack.return_value = {}
    service.classify_task_alignment.return_value = 'aligned'
    model = Mock()
    model.reason.return_value = ''
    get_workspace = Mock(return_value=HostWorkspace(str(tmp_path)))
    monkeypatch.setattr(executor, 'SessionLocal', Mock())
    monkeypatch.setattr(executor, 'MemoryService', lambda db: service)
    monkeypatch.setattr(executor, 'project_workspace', lambda db, project: str(tmp_path))
    monkeypatch.setattr(executor, 'record_tool_msg', Mock())
    monkeypatch.setattr(executor, 'get_workspace', get_workspace)
    monkeypatch.setattr(executor, 'executor_llm', model)
    monkeypatch.setattr(auditor, 'load_audit_tests', lambda db, project: [])
    monkeypatch.setattr(steward, 'compact_context', lambda project, title: '')
    monkeypatch.setenv('PGE_MAX_EXECUTOR_ITERATIONS', '2')
    def invoke(name, arguments):
        model.generate_chat.side_effect = [json.dumps({'type': 'tool_call', 'name': name, 'arguments': arguments}),
                                           json.dumps({'type': 'heartbeat', 'progress_summary': 'Finished'})]
        state = {'project_id': 'p', 'active_task': SimpleNamespace(id='t', title='Change test file', description='change')}
        result = executor.executor_node(state)
        assert model.generate_chat.call_args_list[0].kwargs['schema'] == EXECUTOR_SCHEMA
        feedback = model.generate_chat.call_args_list[-1].args[0][-1]['content']
        return result, feedback, service, get_workspace
    return invoke


@pytest.mark.parametrize('name,arguments', [
    ('edit_file', {'old_string': 'head', 'new_string': 'HEAD'}),
    ('multi_edit', {'edits': [{'old_string': 'head', 'new_string': 'HEAD'}]}),
    ('write_file', {'content': 'replacement'}),
])
def test_incomplete_read_preserves_large_file_through_real_executor(run_executor, tmp_path, name, arguments):
    f = tmp_path / 'large.txt'
    before = b'head\n' + b'x' * 65_000 + b'\nIMPORTANT SUFFIX\n'
    f.write_bytes(before)
    _result, feedback, service, _workspace = run_executor(name, {'path': f.name, **arguments})
    assert 'incomplete' in feedback or 'completely' in feedback
    assert f.read_bytes() == before
    service.record_file_change.assert_not_called()


def test_valid_exact_edit_records_actual_file_change(run_executor, tmp_path):
    f = tmp_path / 'small.txt'
    f.write_text('prefix\nold\nsuffix\n')
    _, feedback, service, _workspace = run_executor('edit_file', {
        'path': f.name, 'old_string': 'old', 'new_string': 'new',
    })
    assert '"ok": true' in feedback
    assert f.read_text() == 'prefix\nnew\nsuffix\n'
    service.record_file_change.assert_called_once()


def test_multi_edit_atomic_on_second_missing_snippet(run_executor, tmp_path):
    f = tmp_path / 'small.txt'
    f.write_text('one\ntwo\n')
    _, feedback, service, _workspace = run_executor('multi_edit', {'path': f.name, 'edits': [
        {'old_string': 'one', 'new_string': 'ONE'}, {'old_string': 'missing', 'new_string': 'other'},
    ]})
    assert 'NO changes applied' in feedback
    assert f.read_text() == 'one\ntwo\n'
    service.record_file_change.assert_not_called()


def test_ill_typed_model_action_never_reaches_sandbox_or_alignment(run_executor, tmp_path):
    result, feedback, service, workspace = run_executor('write_file', {'path': 'x', 'content': ['bad']})
    assert 'Tool request rejected' in feedback
    assert 'NO-ACTION TURN' in result['heartbeat'].progress_summary
    service.classify_task_alignment.assert_not_called()
    workspace.assert_not_called()
    assert not (tmp_path / 'x').exists()


def test_lossy_decode_does_not_overwrite_binary_bytes(run_executor, tmp_path):
    f = tmp_path / 'binary.txt'
    f.write_bytes(b'old\n\xff')
    _, feedback, service, _workspace = run_executor('edit_file', {'path': f.name, 'old_string': 'old', 'new_string': 'new'})
    assert 'lossy' in feedback
    assert f.read_bytes() == b'old\n\xff'
    service.record_file_change.assert_not_called()


def test_openai_compatible_transport_keeps_existing_schema_envelope(monkeypatch):
    import forge_pge.forge_runtime.llm as llm
    from forge_pge.forge_runtime import usage
    client = Mock()
    client._forge_model = 'synthetic-local-model'
    client.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"type":"heartbeat"}'))])
    monkeypatch.setattr(llm, 'client_for', lambda role: client)
    monkeypatch.setattr(llm.forge_config, 'llm_dialect', lambda role: 'openai')
    monkeypatch.setattr(usage, 'record_response_usage', lambda response: None)
    result = llm.LLM('executor').generate_chat([{'role': 'user', 'content': 'test'}], EXECUTOR_SCHEMA)
    assert result == '{"type":"heartbeat"}'
    assert client.chat.completions.create.call_args.kwargs['response_format'] == EXECUTOR_SCHEMA


def test_workspace_search_rejects_escape_before_call(tmp_path):
    from forge_pge.forge_runtime.tools import ToolContext, ToolRequest, default_registry
    workspace = Mock()
    context = ToolContext(workspace=tmp_path, sandbox=workspace, allow_write=False, allow_shell=False)
    for path in ('../outside', '/etc/passwd'):
        result = default_registry().execute(context, ToolRequest('search_text', {'query': 'name', 'path': path}))
        assert not result.ok
        assert 'workspace' in result.error
    workspace.run.assert_not_called()


def test_legacy_glob_avoids_host_mirror_and_rejects_parent_pattern(run_executor, tmp_path):
    (tmp_path / 'hello.py').write_text('pass')
    _, feedback, _, _ = run_executor('glob', {'pattern': '**/*.py'})
    assert 'hello.py' in feedback
    _, feedback, _, _ = run_executor('glob', {'pattern': '../*.py'})
    assert 'glob pattern must stay in the workspace' in feedback


def test_ollama_json_mode_keeps_native_request_and_catalog_prompt(monkeypatch):
    import forge_pge.forge_runtime.llm as llm
    from forge_pge.forge_runtime import usage
    captured = {}
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self): return b'{"message": {"content": "{\\\"type\\\":\\\"heartbeat\\\"}"}}'
    def urlopen(request, timeout):
        captured['body'] = json.loads(request.data)
        return Response()
    monkeypatch.setattr(llm, 'client_for', lambda role: SimpleNamespace(_forge_model='synthetic-local'))
    monkeypatch.setattr(llm.forge_config, 'llm_dialect', lambda role: 'ollama')
    monkeypatch.setattr(llm.forge_config, 'provider_for', lambda role: {'base_url': 'http://127.0.0.1:11434/v1', 'api_key': 'fake', 'timeout': 1})
    monkeypatch.setattr(llm.urllib.request, 'urlopen', urlopen)
    monkeypatch.setattr(usage, 'record_response_usage', lambda response: None)
    assert llm.LLM('executor').generate_chat([{'role': 'user', 'content': tool_prompt()}], EXECUTOR_SCHEMA) == '{"type":"heartbeat"}'
    assert captured['body']['format'] == 'json'
    assert 'edit_file(' in captured['body']['messages'][0]['content']


@pytest.mark.parametrize('name,arguments', [
    ('bash', {'command': 'printf unsafe > marker'}),
    ('run_command', {'command': 'printf unsafe > marker'}),
    ('run_command', {'argv': ['printf', 'unsafe', '>marker']}),
])
def test_model_shell_can_not_bypass_host_opt_in(run_executor, tmp_path, monkeypatch, name, arguments):
    monkeypatch.delenv('FORGE_ALLOW_HOST_EXECUTION', raising=False)
    _, feedback, service, _workspace = run_executor(name, arguments)
    assert 'host command execution is disabled' in feedback
    assert not (tmp_path / 'marker').exists()
    service.record_test_run.assert_not_called()


def test_model_shell_with_explicit_host_opt_in_can_run_synthetic_command(run_executor, tmp_path, monkeypatch):
    monkeypatch.setenv('FORGE_ALLOW_HOST_EXECUTION', '1')
    _, feedback, service, _workspace = run_executor('bash', {'command': 'printf synthetic > marker'})
    assert (tmp_path / 'marker').read_text() == 'synthetic'
    assert '"exit_code": 0' in feedback
    service.record_test_run.assert_called_once()


def test_read_only_inspection_still_works_without_host_opt_in(run_executor, tmp_path, monkeypatch):
    monkeypatch.delenv('FORGE_ALLOW_HOST_EXECUTION', raising=False)
    (tmp_path / 'data.txt').write_text('synthetic')
    _, feedback, _, _ = run_executor('read_file', {'path': 'data.txt'})
    assert 'synthetic' in feedback and '"ok": true' in feedback


def test_lossy_existing_write_precondition_refuses_overwrite(run_executor, tmp_path):
    f = tmp_path / 'binary.txt'
    before = b'old\n\xff'
    f.write_bytes(before)
    _, feedback, service, _workspace = run_executor('write_file', {'path': f.name, 'content': 'different'})
    assert 'losslessly' in feedback
    assert f.read_bytes() == before
    service.record_file_change.assert_not_called()


def test_container_search_checks_resolved_path_before_rg(tmp_path):
    from forge_pge.forge_runtime.sandbox import CommandResult, ContainerSandbox
    from forge_pge.forge_runtime.tools import ToolContext, ToolRequest, default_registry
    workspace = object.__new__(ContainerSandbox)
    workspace.run = Mock(return_value=CommandResult(0, '/etc/passwd\n', ''))
    result = default_registry().execute(ToolContext(workspace=tmp_path, sandbox=workspace),
                                        ToolRequest('search_text', {'query': 'name', 'path': 'link'}))
    assert not result.ok and 'workspace' in result.error
    assert workspace.run.call_args.args[0] == ['realpath', '--', 'link']
    workspace.run.assert_called_once()


def test_container_search_runs_rg_only_after_contained_resolution(tmp_path):
    from forge_pge.forge_runtime.sandbox import CommandResult, ContainerSandbox
    from forge_pge.forge_runtime.tools import ToolContext, ToolRequest, default_registry
    workspace = object.__new__(ContainerSandbox)
    workspace.run = Mock(side_effect=[CommandResult(0, '/workspace/src\n', ''), CommandResult(0, 'synthetic', '')])
    result = default_registry().execute(ToolContext(workspace=tmp_path, sandbox=workspace),
                                        ToolRequest('search_text', {'query': 'name', 'path': 'src'}))
    assert result.ok and result.data['matches'] == 'synthetic'
    assert workspace.run.call_args.args[0][-2:] == ['name', '/workspace/src']
