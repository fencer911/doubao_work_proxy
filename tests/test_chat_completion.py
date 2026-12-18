import importlib.util
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
spec = importlib.util.spec_from_file_location('chat_completion', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)


def text_patch(block_id, text):
    return {
        'patch_op': [
            {
                'patch_object': 1,
                'patch_type': 1,
                'patch_value': {
                    'content_block': [
                        {
                            'block_type': 10000,
                            'block_id': block_id,
                            'content': {'text_block': {'text': text}},
                        }
                    ]
                },
            }
        ]
    }


class ChatRequestTests(unittest.TestCase):
    def test_single_user_message_is_forwarded_verbatim(self):
        body = media.build_chat_request(
            [{'role': 'user', 'content': '你好'}],
            {'client_meta': {'bot_id': 'fixture-bot'}},
        )
        self.assertEqual(
            body['messages'][0]['content_block'][0]['content']['text_block']['text'],
            '你好',
        )
        self.assertNotIn('chat_ability', body)
        self.assertEqual(body['client_meta']['bot_id'], 'fixture-bot')
        self.assertEqual(
            json.loads(body['option']['aggregate_params']['mention_skill_list']), []
        )
        self.assertNotIn('resourcemention', body['ext'])

    def test_system_and_history_are_flattened(self):
        body = media.build_chat_request(
            [
                {'role': 'system', 'content': '只回答一句'},
                {'role': 'user', 'content': '第一问'},
                {'role': 'assistant', 'content': '第一答'},
                {'role': 'user', 'content': '第二问'},
            ],
            {'client_meta': {}},
        )
        text = body['messages'][0]['content_block'][0]['content']['text_block']['text']
        self.assertTrue(text.startswith('系统指令：\n只回答一句'))
        self.assertIn('用户：第一问', text)
        self.assertIn('助手：第一答', text)
        self.assertIn('用户：第二问', text)
        self.assertIn('回复最后一条用户消息', text)

    def test_text_parts_are_joined(self):
        body = media.build_chat_request(
            [{
                'role': 'user',
                'content': [{'type': 'text', 'text': '前'}, {'type': 'input_text', 'text': '后'}],
            }],
            {'client_meta': {}},
        )
        text = body['messages'][0]['content_block'][0]['content']['text_block']['text']
        self.assertEqual(text, '前后')

    def test_invalid_messages_are_rejected(self):
        cases = [
            [],
            [{'role': 'assistant', 'content': '没有用户'}],
            [{'role': 'tool', 'content': '未知角色'}],
            [{'role': 'user', 'content': '   '}],
            [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {}}]}],
            [{'role': 'user', 'content': None}],
        ]
        for messages in cases:
            with self.assertRaises(media.DoubaoError):
                media.build_chat_request(messages, {'client_meta': {}})


class ChatStreamTests(unittest.TestCase):
    def make_client(self, envelopes):
        client = object.__new__(media.DoubaoClient)
        client.config = SimpleNamespace(body_template={'client_meta': {}}, bot_id='fixture-bot')
        client._bot_id = 'fixture-bot'
        client._generation_slots = threading.BoundedSemaphore(1)
        client._iter_sse_envelopes = lambda path, body: iter(
            ('STREAM_CHUNK', envelope) for envelope in envelopes
        )
        return client

    def test_stream_extracts_text_and_ignores_thinking(self):
        client = self.make_client([
            {'event_type': 2001, **text_patch('block-1', '你')},
            {
                'patch_op': [{
                    'patch_value': {'content_block': [{
                        'block_type': 10040,
                        'content': {'thinking_block': {'finish_title': '正在思考'}},
                    }]},
                }]
            },
            {
                'patch_op': [{
                    'patch_value': {'content_block': [{
                        'block_type': 10000,
                        'block_id': 'block-1',
                        'content': {'text_block': {'summary': '正在思考'}},
                    }]},
                }]
            },
            text_patch('block-1', '好'),
        ])
        messages = [{'role': 'user', 'content': '测试'}]
        self.assertEqual(''.join(client.chat_stream(messages)), '你好')
        self.assertEqual(client.chat(messages), '你好')
        self.assertTrue(client._generation_slots.acquire(blocking=False))
        client._generation_slots.release()

    def test_stream_error_releases_slot(self):
        client = self.make_client([{'event_type': 2005}])
        with self.assertRaises(media.DoubaoError):
            list(client.chat_stream([{'role': 'user', 'content': '测试'}]))
        self.assertTrue(client._generation_slots.acquire(blocking=False))
        client._generation_slots.release()

    def test_stream_error_carries_upstream_detail(self):
        client = self.make_client([{
            'event_type': 2005,
            'event_data': {
                'error_code': 710022004,
                'error_msg': 'rate limited',
                'type': 'verify',
            },
        }])
        with self.assertRaises(media.DoubaoError) as raised:
            list(client.chat_stream([{'role': 'user', 'content': '测试'}]))
        message = str(raised.exception)
        self.assertIn('error_code=710022004', message)
        self.assertIn('error_msg=rate limited', message)
        self.assertIn('type=verify', message)


class FakeChatClient:
    transport = 'http'
    config = SimpleNamespace(generation_mode='protocol', generation_concurrency=1)
    fail = False

    def chat_stream(self, messages, execution_environment=''):
        if self.fail:
            raise media.DoubaoError('fixture rejected')
        return iter(['你', '好'])

    def chat(self, messages, execution_environment=''):
        if self.fail:
            raise media.DoubaoError('fixture rejected')
        return ''.join(self.chat_stream(messages, execution_environment))


class ChatHandlerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = FakeChatClient()
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), media.make_handler(cls.client, 'fixture-token'))
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = 'http://127.0.0.1:%d' % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        FakeChatClient.fail = False

    def post(self, payload, token='fixture-token'):
        data = json.dumps(payload).encode('utf-8')
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        request = urllib.request.Request(
            self.base + '/v1/chat/completions', data=data, headers=headers, method='POST'
        )
        return urllib.request.urlopen(request, timeout=10)

    def test_non_stream_response(self):
        with self.post({'messages': [{'role': 'user', 'content': '你好'}]}) as response:
            payload = json.loads(response.read().decode('utf-8'))
        self.assertEqual(payload['object'], 'chat.completion')
        self.assertEqual(payload['choices'][0]['message']['content'], '你好')
        self.assertEqual(payload['choices'][0]['finish_reason'], 'stop')

    def test_stream_response(self):
        with self.post({
            'messages': [{'role': 'user', 'content': '你好'}],
            'stream': True,
        }) as response:
            self.assertIn('text/event-stream', response.headers['Content-Type'])
            raw = response.read().decode('utf-8')
        events = []
        for chunk in raw.split('\n\n'):
            if chunk.startswith('data: '):
                data = chunk[6:]
                if data != '[DONE]':
                    events.append(json.loads(data))
        self.assertEqual(''.join(
            event['choices'][0]['delta'].get('content', '')
            for event in events
        ), '你好')
        self.assertEqual(events[-1]['choices'][0]['finish_reason'], 'stop')
        self.assertTrue(raw.rstrip().endswith('data: [DONE]'))

    def test_unauthorized_uses_openai_error(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self.post({'messages': [{'role': 'user', 'content': '你好'}]}, token=None)
        self.assertEqual(raised.exception.code, 401)
        payload = json.loads(raised.exception.read().decode('utf-8'))
        self.assertEqual(payload['error']['type'], 'authentication_error')

    def test_upstream_error_uses_openai_error(self):
        FakeChatClient.fail = True
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self.post({'messages': [{'role': 'user', 'content': '你好'}]})
        self.assertEqual(raised.exception.code, 400)
        payload = json.loads(raised.exception.read().decode('utf-8'))
        self.assertEqual(payload['error']['type'], 'invalid_request_error')
        self.assertIn('fixture rejected', payload['error']['message'])

    def test_stream_flag_must_be_boolean(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self.post({'messages': [{'role': 'user', 'content': '你好'}], 'stream': 'yes'})
        self.assertEqual(raised.exception.code, 400)
        payload = json.loads(raised.exception.read().decode('utf-8'))
        self.assertEqual(payload['error']['type'], 'invalid_request_error')


if __name__ == '__main__':
    unittest.main()
