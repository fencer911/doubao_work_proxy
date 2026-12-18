import importlib.util
import json
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py'
sys.path.insert(0, str(SOURCE.parent))
spec = importlib.util.spec_from_file_location('media_portability', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)


class VideoRuntimePortability(unittest.TestCase):
    def test_windows_template_uses_host_workspace(self):
        raw = {'client_option': {'os': 'Windows', 'workspace': 'C:\\old',
                'shared_folder_path': ['C:\\old', 'C:\\old\\skills'],
                'agent_workspace': {'agent_workspace': 'C:\\old', 'local_skill_paths': ['C:\\skills']}},
               'agent_task_param': {'workspace': 'C:\\old'}}
        value = media._refresh_general_task_param(raw, 'message', 'fixture', ext_copy=False, shared_env_id='env')
        option = value['client_option']
        workspace = media._request_workspace('fixture')
        self.assertEqual(option['os'], 'Windows')
        self.assertEqual(option['agent_workspace']['agent_workspace'], workspace)
        self.assertEqual(option['shared_folder_path'], [workspace])
        self.assertEqual(option['agent_workspace']['local_skill_paths'], [str(Path(workspace) / '.skills')])

    def runtime(self, root):
        client = SimpleNamespace(config=SimpleNamespace(tool_device_id='fixture', tool_workspace_root=root), _active_conversation_id='conversation')
        return media.ToolLocalRuntime(client)

    def test_nested_workspace_can_receive_skill_files(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = self.runtime(root)
            nested = str(Path(root) / 'date' / 'conversation')
            response = runtime._apply_workspace({'request_id': 'fixture', 'workspace': {'root': nested},
                'operations': [{'type': 'write_file', 'path': '.skills/sample/SKILL.md', 'content': 'fixture'}]})
            self.assertTrue(response['workspace_ready'])
            self.assertEqual((Path(nested) / '.skills/sample/SKILL.md').read_text(), 'fixture')
            with self.assertRaises(ValueError):
                runtime._apply_workspace({'workspace': {'root': str(Path(root).parent)}, 'operations': []})

    def test_desktop_chats_root_is_available_to_skills(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base) / 'adapter-workspace'
            chats = Path(base) / 'DoubaoWork' / 'chats'
            with mock.patch.object(media, '_desktop_chats_root', return_value=chats.resolve()):
                runtime = self.runtime(root)
                conversation = chats / '2026-10-21' / 'api-0123456789ab'
                skill = conversation / '.skills' / 'seed-audio' / 'references' / 'T2A.md'
                response = runtime._apply_workspace({
                    'request_id': 'fixture',
                    'workspace': {'root': str(conversation)},
                    'operations': [{'type': 'write_file', 'path': str(skill), 'content': 'fixture skill'}],
                })
                self.assertTrue(response['workspace_ready'])
                self.assertEqual(skill.read_text(), 'fixture skill')
                read = runtime._read_result({
                    'id': 'read', 'name': 'Read',
                    'input': json.dumps({'file_path': str(skill)}),
                }, 'fixture')
                self.assertFalse(read['tool_result']['isError'])
                self.assertEqual(read['tool_result']['structured_result']['data']['read_success_text']['body'], 'fixture skill')
                outside = Path(base) / 'outside.txt'
                outside.write_text('outside')
                with self.assertRaises(ValueError):
                    runtime._checked_path(root, str(outside))

    def test_stop_shuts_down_sse_before_close(self):
        calls = []

        class FakeSocket:
            def shutdown(self, how):
                calls.append(('shutdown', how))

        class FakeResponse:
            fp = SimpleNamespace(raw=SimpleNamespace(_sock=FakeSocket()))

            def close(self):
                calls.append(('close', None))

        with tempfile.TemporaryDirectory() as root:
            runtime = self.runtime(root)
            runtime._response = FakeResponse()
            runtime.stop()
        self.assertEqual(calls, [('shutdown', socket.SHUT_RDWR), ('close', None)])

    def test_media_confirmation_and_first_option_use_native_protocol(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = self.runtime(root)
            uploaded = []
            runtime._upload = lambda path, body, **kwargs: uploaded.append((path, body)) or True
            event = {'sandbox_id': 'fixture', 'tool_call': {'id': 'confirm', 'name': 'interaction.ask',
                'option': {'conversation_id': 'conversation'}, 'input': json.dumps({'questions': [{
                    'question_id': 'confirm_generate', 'multi_select': False,
                    'options': [{'option_id': 'generate', 'label': '按要求生成'}, {'option_id': 'cancel', 'label': '暂不生成'}]}]})}}
            runtime._handle_tool_call(event)
            path, result = uploaded[-1]
            self.assertEqual(path, '/alice/office/tool_local/upload_ask_human_result')
            self.assertEqual(result['ask_human_result']['tool_call_id'], 'confirm')
            block = json.loads(result['ask_human_result']['InteractionAsk']['interaction_ask_block_json'])
            self.assertEqual(block['clarify_id'], 'confirm')
            self.assertEqual(block['status'], 2)
            answer = block['questions'][0]['answer']
            self.assertEqual(answer['status'], 2)
            self.assertEqual(answer['question_id'], 'confirm_generate')
            self.assertEqual(answer['selected_option_ids'], ['generate'])
            runtime._handle_tool_call(event)
            self.assertEqual(len(uploaded), 1, 'SSE replay must not answer the same card twice')
            event['tool_call']['id'] = 'other-conversation'
            event['tool_call']['option']['conversation_id'] = 'other'
            runtime._handle_tool_call(event)
            self.assertTrue(uploaded[-1][1]['tool_result']['isError'])
            event['tool_call']['option']['conversation_id'] = 'conversation'
            event['tool_call']['id'] = 'unrelated'
            event['tool_call']['input'] = json.dumps({'questions': [{'question_id': 'style', 'options': [{'option_id': 'realistic', 'label': '写实'}]}]})
            runtime._handle_tool_call(event)
            block = json.loads(uploaded[-1][1]['ask_human_result']['InteractionAsk']['interaction_ask_block_json'])
            self.assertEqual(block['questions'][0]['answer']['selected_option_ids'], ['realistic'])

    def test_confirmation_preserves_question_metadata_and_normalizes_conversation_id(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = self.runtime(root)
            runtime.client._active_conversation_id = '123'
            result = runtime._interaction_result({'id': 'confirm', 'option': {'conversation_id': 123},
                'input': {'questions': [{'question_id': 'confirm_generate', 'header': '生成确认',
                    'display_message': '5 seconds / 720p', 'multi_select': False,
                    'options': [{'option_id': 'confirm_yes', 'label': '按要求生成'},
                                {'option_id': 'cancel', 'label': '暂不生成'}]}]}}, 'fixture')
            block = json.loads(result['ask_human_result']['InteractionAsk']['interaction_ask_block_json'])
            question = block['questions'][0]
            self.assertEqual(question['title'], '5 seconds / 720p')
            self.assertEqual(question['options'][1]['option_id'], 'cancel')
            self.assertEqual(question['type'], 1)
            self.assertEqual(question['answer']['selected_option_ids'], ['confirm_yes'])

    def test_native_flat_confirmation_returns_text_tool_result(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = self.runtime(root)
            result = runtime._interaction_result({'id': 'flat', 'option': {'conversation_id': 'conversation'},
                'input': json.dumps({'question': '确认按上述方案生成视频？',
                    'display_option': ['按要求生成', '暂不生成']})}, 'fixture')
            self.assertNotIn('ask_human_result', result)
            self.assertFalse(result['tool_result']['isError'])
            self.assertEqual(result['tool_result']['content'], [{'type': 'text', 'text': '按要求生成'}])
            self.assertNotIn('structured_result', result['tool_result'])
            result = runtime._interaction_result({'id': 'style', 'option': {'conversation_id': 'conversation'},
                'input': {'question': '选择风格', 'display_option': ['写实', '卡通']}}, 'fixture')
            self.assertFalse(result['tool_result']['isError'])
            self.assertEqual(result['tool_result']['content'][0]['text'], '写实')


if __name__ == '__main__':
    unittest.main()
