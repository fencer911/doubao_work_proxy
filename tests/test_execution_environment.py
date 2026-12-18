import importlib.util
import json
import os
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(ROOT / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(ROOT / 'src'))
spec = importlib.util.spec_from_file_location('execution_environment', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)


def local_template():
    with (ROOT / 'runtime/request-body.json').open(encoding='utf-8') as fh:
        return json.load(fh)


def question_chain(question, options):
    lines = [f'{index + 1}. {label}' for index, label in enumerate(options)]
    text = question + '\n' + '\n'.join(lines)
    return {'messages': [dict(
        conversation_id='conversation', section_id='section',
        index_in_conv='2', user_type=2,
        content_block=[{'content': {'text_block': {'text': text}}}],
    )]}


@unittest.skipUnless(
    (ROOT / 'runtime/request-body.json').exists(),
    '需要本地捕获的 runtime/request-body.json（不在仓库内，未捕获时跳过）')
class CloudRequestRewriteTests(unittest.TestCase):
    def cloud_general_task_param(self, body, json_field):
        value = body['option']['general_task_param']
        return json.loads(value) if json_field == 'json' else value

    def test_cloud_rewrites_local_template_for_media_generation(self):
        body = media.build_request(
            'video', '演示', {'execution_environment': 'cloud'}, local_template()
        )
        task_param = self.cloud_general_task_param(body, 'dict')
        self.assertEqual(task_param['runtime_type'], 1)
        self.assertIs(task_param['enable_steer'], True)
        self.assertEqual(task_param['agent_task_param'], {'runtime_type': 1})
        client_option = task_param['client_option']
        self.assertIs(client_option['enable_sandbox'], False)
        self.assertEqual(client_option['shared_folder_path'], [])
        for key in ('client_env_id', 'sandbox_id', 'sandbox_env_id',
                    'sandbox_auth_type', 'workspace', 'agent_workspace'):
            self.assertNotIn(key, client_option)
        self.assertEqual(json.loads(task_param['task_input_json']), {'project_context': {}})
        self.assertIs(body['option']['support_lazy_fetch_stream'], False)

        init_task_param = body['option']['conversation_init_ext']['agent_task_param']
        init_task_param = json.loads(init_task_param) if isinstance(init_task_param, str) else init_task_param
        self.assertEqual(init_task_param['runtime_type'], 1)
        for key in ('device_name', 'local_device_id', 'workspace'):
            self.assertNotIn(key, init_task_param)

        ext_task_param = json.loads(body['ext']['general_task_param'])
        self.assertEqual(ext_task_param['runtime_type'], 1)
        self.assertNotIn('client_env_id', ext_task_param['client_option'])

    def test_auto_and_local_keep_template_shape(self):
        template = local_template()
        for mode in ('', None, 'local', 'bogus'):
            with self.subTest(mode=mode):
                body = media.build_request(
                    'video', '演示', {'execution_environment': mode}, template
                )
                task_param = body['option']['general_task_param']
                self.assertEqual(task_param['runtime_type'], 2)
                self.assertIs(body['option']['support_lazy_fetch_stream'], True)
                self.assertIn('client_env_id', task_param['client_option'])

    def test_chat_request_follows_execution_environment(self):
        cloud = media.build_chat_request(
            [{'role': 'user', 'content': '你好'}], local_template(), '', 'cloud'
        )
        task_param = cloud['option']['general_task_param']
        self.assertEqual(task_param['runtime_type'], 1)
        self.assertIs(task_param['client_option']['enable_sandbox'], False)
        self.assertIs(cloud['option']['support_lazy_fetch_stream'], False)

        auto = media.build_chat_request(
            [{'role': 'user', 'content': '你好'}], local_template()
        )
        self.assertEqual(auto['option']['general_task_param']['runtime_type'], 2)

    def test_normalize_execution_environment(self):
        self.assertEqual(media.normalize_execution_environment(' Cloud '), 'cloud')
        self.assertEqual(media.normalize_execution_environment('local'), 'local')
        self.assertEqual(media.normalize_execution_environment(''), '')
        self.assertEqual(media.normalize_execution_environment('remote'), '')


class InteractionSelectionTests(unittest.TestCase):
    OPTIONS = ['工作任务 本地电脑', '工作任务 云电脑']

    def test_structured_answer_picks_first_option(self):
        questions = [{
            'question_id': 'env',
            'display_message': '请选择执行环境',
            'options': [
                {'option_id': 'local', 'label': '本地电脑'},
                {'option_id': 'cloud', 'label': '云电脑'},
            ],
        }]
        block = media.build_interaction_answer_block('tool', questions)
        self.assertEqual(block['questions'][0]['answer']['selected_option_ids'], ['local'])

    def test_text_question_with_options_uses_default_execution(self):
        chain = question_chain('请选择执行环境', self.OPTIONS)
        self.assertEqual(media._media_interaction_reply(chain), '按默认执行')


class FakeEnvironmentClient:
    transport = 'http'
    config = SimpleNamespace(generation_mode='protocol', generation_concurrency=1, timeout=5)

    def __init__(self):
        self.generation_options = []
        self.chat_modes = []

    def generate(self, kind, prompt, options):
        self.generation_options.append(dict(options))
        return {'status': 'succeeded', 'urls': [], 'media_urls': [], 'video_urls': [],
                'audio_urls': [], 'local_files': [], 'errors': [],
                'conversation_id': 'conversation'}

    def chat_stream(self, messages, execution_environment=''):
        self.chat_modes.append(execution_environment)
        return iter(['ok'])

    def chat(self, messages, execution_environment=''):
        return ''.join(self.chat_stream(messages, execution_environment))


class HeaderInjectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = FakeEnvironmentClient()
        cls.server = ThreadingHTTPServer(
            ('127.0.0.1', 0), media.make_handler(cls.client, 'fixture-token')
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = 'http://127.0.0.1:%d' % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def post(self, path, payload, environment=None):
        data = json.dumps(payload).encode('utf-8')
        headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer fixture-token'}
        if environment is not None:
            headers[media.EXECUTION_ENVIRONMENT_HEADER] = environment
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method='POST'
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))

    def test_media_generation_gets_header_value(self):
        self.post('/v1/images/generations', {'prompt': '演示'}, 'cloud')
        self.assertEqual(self.client.generation_options[-1].get('execution_environment'), 'cloud')
        self.post('/v1/images/generations', {'prompt': '演示'}, 'local')
        self.assertEqual(self.client.generation_options[-1].get('execution_environment'), 'local')
        self.post('/v1/images/generations', {'prompt': '演示'})
        self.assertNotIn('execution_environment', self.client.generation_options[-1])

    def test_invalid_header_is_ignored(self):
        self.post('/v1/images/generations', {'prompt': '演示'}, 'remote')
        self.assertNotIn('execution_environment', self.client.generation_options[-1])

    def test_chat_forwards_header_value(self):
        self.post('/v1/chat/completions', {
            'messages': [{'role': 'user', 'content': '你好'}],
        }, 'cloud')
        self.assertEqual(self.client.chat_modes[-1], 'cloud')
        self.post('/v1/chat/completions', {
            'messages': [{'role': 'user', 'content': '你好'}],
        })
        self.assertEqual(self.client.chat_modes[-1], '')


if __name__ == '__main__':
    unittest.main()
