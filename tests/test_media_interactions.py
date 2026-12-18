import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
spec = importlib.util.spec_from_file_location('media_interactions', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)


def chain(text, index=2, user_type=2, **extra):
    return {'messages': [dict(conversation_id='conversation', section_id='section',
        index_in_conv=str(index), user_type=user_type,
        content_block=[{'content': {'text_block': {'text': text}}}], **extra)]}


def result():
    return dict(events={}, urls=[], media_urls=[], video_urls=[], media_ids=[], texts=[],
        errors=[], conversation_id='conversation', finished=True)


class MediaInteractions(unittest.TestCase):
    def runtime(self, root):
        client = SimpleNamespace(config=SimpleNamespace(tool_device_id='fixture', tool_workspace_root=root),
            _active_conversation_id='conversation')
        return media.ToolLocalRuntime(client)

    def test_prompt_covers_skill_and_ability_without_changing_parameters(self):
        for kind in ('image', 'video'):
            for template in (None, {'client_meta': {}, 'ext': {'resourcemention': '1'}}):
                with self.subTest(kind=kind, skill=bool(template)):
                    options = {'resolution': '1080p', 'ratio': '16:9', 'duration': 12, 'model': 'fixture'}
                    body = media.build_request(kind, '玻璃杯', options, template)
                    text = body['messages'][0]['content_block'][0]['content']['text_block']['text']
                    expected = None
                    if kind == 'video':
                        expected = '生成一段视频：玻璃杯 （模型：fixture，时长：12秒，分辨率：1080p，画幅：16:9）\n'
                        self.assertEqual(text, expected)
                    else:
                        self.assertIn('无需再次确认', text)
                        self.assertIn('第一项', text)
                    if 'chat_ability' in body:
                        ability = json.loads(json.loads(body['chat_ability'])['ability_param'])['ability_param']
                        if expected is not None:
                            self.assertEqual(ability['input_box_content']['user_input_content'], expected)
                        else:
                            self.assertIn('无需再次确认', ability['input_box_content']['user_input_content'])
                        self.assertEqual(ability['resolution'], '1080p')
                        if kind == 'video':
                            self.assertEqual(ability['duration'], 12)

    def test_both_media_always_choose_first_option(self):
        with tempfile.TemporaryDirectory() as root:
            for multi in (False, True):
                with self.subTest(multi=multi):
                    runtime = self.runtime(root)
                    questions = [
                        {'question_id': 'style', 'multi_select': multi, 'display_message': '选择风格',
                         'options': [{'option_id': 'first', 'label': '写实'}, {'option_id': 'second', 'label': '卡通'}]},
                        {'question_id': 'confirm', 'header': '确认生成？',
                         'options': [{'option_id': 'no', 'label': '暂不生成'}, {'option_id': 'yes', 'label': '确认生成'}]}]
                    event = {'tool_call': {'id': 'ask', 'name': 'interaction.ask',
                        'option': {'conversation_id': 'conversation'}, 'input': {'questions': questions}}}
                    uploads = []
                    runtime._upload = lambda path, body, **kwargs: uploads.append((path, body)) or True
                    runtime._handle_tool_call(event)
                    body = uploads[-1][1]
                    block = json.loads(body['ask_human_result']['InteractionAsk']['interaction_ask_block_json'])
                    self.assertEqual(block['questions'][0]['answer']['selected_option_ids'], ['first'])
                    self.assertEqual(block['questions'][0]['type'], 2 if multi else 1)
                    self.assertEqual(block['questions'][1]['answer']['selected_option_ids'], ['no'])
                    runtime._handle_tool_call(event)
                    # 同一张卡的重复投递不再重复提交，只保留首次应答。
                    self.assertEqual(len(uploads), 1)
                    self.assertEqual(len(runtime._tool_results), 1)

    def test_flat_options_confirm_and_free_text_confirmation(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = self.runtime(root)
            for key in ('display_option', 'displayOption', 'options'):
                for question, choices, expected in (
                    ('选择风格', ['写实', '卡通'], '写实'),
                    ('确认生成？', ['取消', '按要求生成'], '取消'),
                    ('是否开始生成？', [], '按要求生成')):
                    with self.subTest(key=key, question=question):
                        body = runtime._interaction_result({'id': 'ask', 'option': {'conversation_id': 'conversation'},
                            'input': {'question': question, key: choices}}, 'sandbox')
                        self.assertFalse(body['tool_result']['isError'])
                        self.assertEqual(body['tool_result']['content'][0]['text'], expected)
            body = runtime._interaction_result({'id': 'ask', 'option': {'conversation_id': 'conversation'},
                'input': {'questions': [{'question_id': 'confirm', 'type': 3, 'display_message': '是否继续生成？'}]}}, 'sandbox')
            block = json.loads(body['ask_human_result']['InteractionAsk']['interaction_ask_block_json'])
            self.assertEqual(block['questions'][0]['type'], 3)
            self.assertEqual(block['questions'][0]['answer']['capability_answer']['text'], '按要求生成')

    def test_option_objects_and_string_lists_pick_first(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = self.runtime(root)
            for choices, expected in (
                ([{'option_id': 'r', 'label': '写实'}, {'option_id': 'c', 'title': '卡通'}], '写实'),
                ([{'option_id': 'r', 'name': '写实'}, '卡通'], '写实'),
                ('写实、卡通', '写实')):
                with self.subTest(choices=choices):
                    body = runtime._interaction_result({'id': 'ask', 'option': {'conversation_id': 'conversation'},
                        'input': {'question': '选择风格', 'display_option': choices}}, 'sandbox')
                    self.assertFalse(body['tool_result']['isError'])
                    self.assertEqual(body['tool_result']['content'][0]['text'], expected)

    def test_option_cards_always_pick_first(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = self.runtime(root)
            for choices, expected in (
                (['工作任务 本地电脑', '工作任务 云电脑', '工作任务 第三方环境'], '工作任务 本地电脑'),
                (['工作任务 云电脑', '工作任务 本地电脑'], '工作任务 云电脑'),
                ([{'option_id': 'local', 'label': '本地电脑'},
                  {'option_id': 'cloud', 'label': '云电脑'}], '本地电脑')):
                with self.subTest(choices=choices):
                    body = runtime._interaction_result({'id': 'ask', 'option': {'conversation_id': 'conversation'},
                        'input': {'question': '请选择执行环境', 'display_option': choices}}, 'sandbox')
                    self.assertFalse(body['tool_result']['isError'])
                    self.assertEqual(body['tool_result']['content'][0]['text'], expected)
            questions = [{'question_id': 'env', 'display_message': '请选择执行环境',
                          'options': [{'option_id': 'local', 'label': '工作任务 本地电脑'},
                                      {'option_id': 'cloud', 'label': '工作任务 云电脑'}]}]
            body = runtime._interaction_result({'id': 'ask', 'option': {'conversation_id': 'conversation'},
                'input': {'questions': questions}}, 'sandbox')
            block = json.loads(body['ask_human_result']['InteractionAsk']['interaction_ask_block_json'])
            self.assertEqual(block['questions'][0]['answer']['selected_option_ids'], ['local'])

    def test_structured_options_accept_alternate_shapes(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = self.runtime(root)
            result = runtime._interaction_result({'id': 'ask', 'option': {'conversation_id': 'conversation'},
                'input': {'questions': [{'question_id': 'style', 'display_message': '选择风格', 'options': [
                    {'option_id': 7, 'title': '写实'}, {'option_id': 8, 'label': '卡通'}]}]}}, 'sandbox')
            block = json.loads(result['ask_human_result']['InteractionAsk']['interaction_ask_block_json'])
            self.assertEqual(block['questions'][0]['answer']['selected_option_ids'], ['7'])
            result = runtime._interaction_result({'id': 'ask', 'option': {'conversation_id': 'conversation'},
                'input': {'questions': [{'question_id': 'style', 'options': [
                    {'option_id': 'r', 'name': '写实'}, {'option_id': 'c'}]}]}}, 'sandbox')
            block = json.loads(result['ask_human_result']['InteractionAsk']['interaction_ask_block_json'])
            self.assertEqual(block['questions'][0]['answer']['selected_option_ids'], ['r'])

    def test_structured_card_with_allow_text_answers_default_execution(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = self.runtime(root)
            result = runtime._interaction_result({'id': 'ask', 'option': {'conversation_id': 'conversation'},
                'input': {'questions': [{'question_id': 'duration', 'type': 1, 'title': '这段视频希望多长？',
                    'question_capability': {'allow_text': True},
                    'options': [{'option_id': 'sec5', 'label': '5 秒'}, {'option_id': 'sec10', 'label': '10 秒'}]}]}}, 'sandbox')
            block = json.loads(result['ask_human_result']['InteractionAsk']['interaction_ask_block_json'])
            question = block['questions'][0]
            self.assertEqual(question['type'], 3)
            self.assertEqual(question['answer']['capability_answer'], {'text': '按要求生成'})
            self.assertNotIn('selected_option_ids', question['answer'])

    def card_message(self, clarify_id, index='0', answered=False):
        card = {'clarify_id': clarify_id, 'status': 1, 'questions': [
            {'question_id': 'duration', 'type': 1, 'title': '这段视频希望多长？', 'required': True,
             'options': [{'option_id': 'sec5', 'label': '5 秒'}, {'option_id': 'sec10', 'label': '10 秒'}],
             'question_capability': {'allow_text': True},
             'answer': {'status': 2 if answered else 1, 'selected_option_ids': [],
                        'question_id': 'duration'}}]}
        return dict(conversation_id='conversation', section_id='section', index_in_conv=index,
            user_type=2, content_block=[{'content': {'interaction_ask_block': card}}])

    def test_extract_interaction_clarifies_scans_full_history(self):
        # 卡片会被 agent 后续消息推进历史：首条消息里的卡片必须仍能被扫到
        later = dict(conversation_id='conversation', section_id='section', index_in_conv='2',
            user_type=2, content_block=[{'content': {'text_block': {'text': '正在生成，请稍候。'}}}])
        found = media._extract_interaction_clarifies(
            {'messages': [self.card_message('clarify-h1'), later]})
        self.assertEqual([c['clarify_id'] for c in found], ['clarify-h1'])
        self.assertEqual(found[0]['questions'][0]['question_id'], 'duration')
        answered = self.card_message('clarify-h1', answered=True)
        self.assertEqual(
            media._extract_interaction_clarifies({'messages': [answered, later]}), [])
        self.assertEqual(
            media._extract_interaction_clarifies(chain('请选择风格：\n1. 写实\n2. 卡通')), [])

    def test_answer_chain_interactions_uploads_default_execution(self):
        client = object.__new__(media.DoubaoClient)
        client._active_tool_runtime = None
        uploads = []
        client._post_json = lambda path, body, **kwargs: uploads.append((path, body)) or {'code': 0}
        param = json.dumps({'client_option': {'sandbox_id': 'sb-1'}})
        sandbox_message = dict(conversation_id='conversation', section_id='section', index_in_conv='2',
            user_type=2, ext={'general_task_param': param}, content_block=[])
        messages = [self.card_message('clarify-1'), sandbox_message]
        answered: set[str] = set()
        count = client._answer_chain_interactions({'messages': messages}, answered)
        self.assertEqual(count, 1)
        path, body = uploads[0]
        self.assertEqual(path, '/alice/office/tool_local/upload_ask_human_result')
        self.assertEqual(body['sandbox_id'], 'sb-1')
        self.assertEqual(body['ask_human_result']['tool_call_id'], 'clarify-1')
        block = json.loads(body['ask_human_result']['InteractionAsk']['interaction_ask_block_json'])
        self.assertEqual(block['status'], 2)
        question = block['questions'][0]
        self.assertEqual(question['type'], 3)
        self.assertEqual(question['answer']['capability_answer'], {'text': '按要求生成'})
        self.assertIn('clarify:clarify-1', answered)
        self.assertEqual(
            client._answer_chain_interactions({'messages': messages}, answered), 0)
        self.assertEqual(len(uploads), 1)

    def test_agent_loop_answers_structured_card_from_chain(self):
        # 卡片在心跳轮询期间到达（不经过 tool_local 流）：agent 循环必须直接上传应答
        client = object.__new__(media.DoubaoClient)
        client.config = SimpleNamespace(timeout=2, tool_local_enabled=True, tool_device_id='fixture')
        client._active_tool_runtime = None
        uploads = []
        def post_json(path, body, **kwargs):
            if path == '/samantha/tool/client_heartbeat':
                return {'tasks': []}
            uploads.append((path, body))
            return {'code': 0}
        client._post_json = post_json
        card_chain = {'messages': [self.card_message('clarify-1'), dict(
            conversation_id='conversation', section_id='section', index_in_conv='2',
            user_type=2, content_block=[])]}
        media_chain = {'messages': [dict(conversation_id='conversation', section_id='section',
            index_in_conv='4', user_type=2, content_block=[{'creation': {'image': {
                'key': 'result', 'image_ori_raw': {'url': 'https://fixture.test/r.png'}}}}])]}
        chains = iter([card_chain, media_chain])
        client._pull_chain = lambda conversation: next(chains)
        with patch.object(media.time, 'sleep'):
            agent = client._run_general_agent('thread', confirmation_conversation_id='conversation',
                confirmation_result=result(), generation_kind='image')
        self.assertEqual(agent['status'], 'media_ready')
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0][0], '/alice/office/tool_local/upload_ask_human_result')
        block = json.loads(uploads[0][1]['ask_human_result']['InteractionAsk']['interaction_ask_block_json'])
        self.assertEqual(block['questions'][0]['answer']['capability_answer'], {'text': '按要求生成'})

    def test_cross_conversation_is_rejected_and_option_less_card_gets_default_text(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = self.runtime(root)
            body = runtime._interaction_result(
                {'id': 'ask', 'option': {'conversation_id': 'other'},
                 'input': {'question': '确认生成？'}}, 'sandbox')
            self.assertTrue(body['tool_result']['isError'])
            # 没有 options 也没有 allow_text 的询问（素材/文件类）不能再直接放弃：
            # 否则卡片挂在客户端上没人答，任务只能等超时。
            body = runtime._interaction_result(
                {'id': 'ask', 'option': {'conversation_id': 'conversation'},
                 'input': {'questions': [{'question_id': 'file', 'type': 3,
                                          'display_message': '请提供图片路径'}]}}, 'sandbox')
            self.assertFalse(body.get('tool_result', {}).get('isError', False))
            block = json.loads(body['ask_human_result']['InteractionAsk'][
                'interaction_ask_block_json'])
            self.assertEqual(block['questions'][0]['answer']['capability_answer'],
                             {'text': '按要求生成'})

    def test_common_choice_formats_answer_default_execution(self):
        for text in (
            '请选择输出比例：\n- 16:9\n- 9:16',
            '请选择风格：\n① 写实\n② 卡通',
            '保存到哪个目录？\nA. 桌面\nB. 下载',
            '请选择镜头方案：\n1. 推镜\n2. 摇镜',
            '请选择画幅：\n一、16:9\n二、9:16'):
            with self.subTest(text=text):
                self.assertEqual(media._media_interaction_reply(chain(text)), '按默认执行')

    def test_text_channel_env_question_uses_default_execution(self):
        # 执行环境由网关请求头主动选择，不参与选项卡应答；正文里出现环境选项
        # 也统一交给上游按默认参数继续。
        self.assertEqual(media._media_interaction_reply(
            chain('请选择执行环境：\n1. 工作任务 云电脑\n2. 工作任务 本地电脑')), '按默认执行')
        self.assertEqual(media._media_interaction_reply(
            chain('请选择执行环境：\n1. 工作任务 其他\n2. 工作任务 云电脑')), '按默认执行')

    def test_chat_uses_only_latest_finished_text_and_ignores_tool_questions(self):
        self.assertEqual(media._media_interaction_reply(chain('是否按以上信息生成？')), '按要求生成')
        self.assertEqual(media._media_interaction_reply(chain('请选择风格：\n1. 写实\n2. 卡通')), '按默认执行')
        self.assertEqual(media._media_interaction_reply(chain('请选择：\nA. 暂不生成\nB. 确认生成')), '按默认执行')
        history = chain('是否生成？')['messages'] + chain('已生成，按要求生成的图片如下。', 4)['messages']
        self.assertEqual(media._media_interaction_reply({'messages': history}), '')
        self.assertEqual(media._media_interaction_reply(chain('是否生成？', user_type=1)), '')
        self.assertEqual(media._media_interaction_reply(chain('是否生成？', ext={'is_finish': '0'})), '')
        self.assertEqual(media._media_interaction_reply(chain('已确认，正在生成，请稍候。')), '')
        self.assertEqual(media._media_interaction_reply(chain('请回复“按要求生成”以开始。')), '按要求生成')
        tool = chain('是否生成？')
        tool['messages'][0]['content_block'].append({'content': {'interaction_ask_block': {'status': 1}}})
        self.assertEqual(media._media_interaction_reply(tool), '')

    def protocol_client(self, kind, repeat=False):
        client = object.__new__(media.DoubaoClient)
        client.config = SimpleNamespace(timeout=2, tool_local_enabled=True, body_template=None, tool_device_id='fixture')
        client._active_tool_runtime = None
        client._resolve_bot_id = lambda: 'fixture'
        posts = []
        heartbeat = []
        def post(path, body, **kwargs):
            posts.append(body)
            return result()
        client._post_sse = post
        client._continue_async_stream = lambda r: None
        def pull(conversation):
            if len(posts) == 1 or (repeat and not heartbeat):
                return chain('是否按以上信息生成？')
            if len(posts) == 2 and not repeat:
                return chain('请选择风格：\n1. 写实\n2. 卡通', 4)
            return chain('已完成', 6)
        client._pull_chain = pull
        client._wait_for_general_task = lambda conversation: ('thread', pull(conversation), 'chain')
        def heartbeat_response(path, body):
            heartbeat.append(body)
            return {'tasks': [{'task_id': 'thread', 'status': media.GENERAL_TASK_FINISH}]}
        client._post_json = heartbeat_response
        def merge(conversation, r, requested_kind, **kwargs):
            r['media_urls'] = ['https://fixture.test/result.png']
            if kind == 'video':
                r['video_urls'] = ['https://fixture.test/result.mp4']
        client._merge_chain_media = merge
        return client, posts

    def test_protocol_continues_multiple_rounds_for_both_media(self):
        for kind in ('image', 'video'):
            with self.subTest(kind=kind), patch.object(media.time, 'sleep'):
                client, posts = self.protocol_client(kind)
                r = client._generate_via_protocol(kind, 'fixture', {})
                self.assertEqual(r['status'], 'succeeded')
                self.assertEqual(r['confirmations'], 2)
                self.assertEqual(len(posts), 3)
                self.assertEqual(posts[1]['messages'][0]['content_block'][0]['content']['text_block']['text'], '按要求生成')
                self.assertEqual(posts[2]['messages'][0]['content_block'][0]['content']['text_block']['text'], '按默认执行')
                for followup in posts[1:]:
                    self.assertEqual(followup['client_meta']['conversation_id'], 'conversation')
                    self.assertFalse(followup['option']['need_create_conversation'])

    def test_repeated_chat_message_is_answered_once(self):
        client, posts = self.protocol_client('video', repeat=True)
        with patch.object(media.time, 'sleep'):
            r = client._generate_via_protocol('video', 'fixture', {})
        self.assertEqual(r['status'], 'succeeded')
        self.assertEqual(len(posts), 2)
        self.assertEqual(r['confirmations'], 1)

    def test_heartbeat_and_late_delivery_surface_new_questions(self):
        client, _ = self.protocol_client('image')
        pending = chain('请选择风格：\n1. 写实\n2. 卡通', 4)
        client._pull_chain = lambda conversation: pending
        r = result()
        agent = client._run_general_agent('thread', confirmation_conversation_id='conversation',
            confirmation_result=r, generation_kind='image')
        self.assertEqual(agent['status'], 'confirmation_requested')
        client._merge_chain_media = media.DoubaoClient._merge_chain_media.__get__(client)
        self.assertEqual(client._merge_chain_media('conversation', r, 'image'), pending)

    def test_final_media_prevents_extra_confirmation(self):
        client, posts = self.protocol_client('image')
        final = chain('是否按以上信息生成？')
        final['messages'][0]['content_block'].append({'creation': {'image': {
            'key': 'result', 'image_ori_raw': {'url': 'https://fixture.test/result.png'}}}})
        client._pull_chain = lambda conversation: final
        client._wait_for_general_task = lambda conversation: ('thread', final, 'chain')
        r = client._generate_via_protocol('image', 'fixture', {})
        self.assertEqual(r['status'], 'succeeded')
        self.assertEqual(len(posts), 1)

    def test_card_answer_skips_text_follow_up(self):
        """卡片与正文确认同时出现时只答卡片，不再叠一条文字 follow-up。

        线上实测：两者叠加会把流程反复推回确认环节，链路始终停在
        「下面是生成前的完整参数确认」，走不到「已委派子智能体执行」。
        """
        client, posts = self.protocol_client('image')
        card_and_text = {'messages': [
            self.card_message('clarify-1'),
            dict(conversation_id='conversation', section_id='section', index_in_conv='4',
                 user_type=2, content_block=[{'content': {'text_block': {
                     'text': '## 视频生成参数确认\n- 模型：seedance 2.5\n是否按以上参数继续生成？'}}}]),
        ]}
        client._pull_chain = lambda conversation: card_and_text
        client._wait_for_general_task = lambda conversation: ('thread', card_and_text, 'chain')
        uploads = []
        def post_json(path, body, **kwargs):
            if path == '/alice/office/tool_local/upload_ask_human_result':
                uploads.append(body)
            return {'code': 0, 'tasks': [{'task_id': 'thread', 'status': media.GENERAL_TASK_FINISH}]}
        client._post_json = post_json
        with patch.object(media.time, 'sleep'):
            client._generate_via_protocol('image', 'fixture', {})
        self.assertEqual(len(uploads), 1, '卡片应只答一次')
        texts = [p['messages'][0]['content_block'][0]['content'].get('text_block', {}).get('text')
                 for p in posts if isinstance(p, dict) and p.get('messages')]
        self.assertNotIn('按要求生成', texts, '卡片已答，不应再叠文字 follow-up')

    def test_text_only_confirmation_still_follows_up(self):
        """没有卡片时，正文确认仍要发 follow-up（不能过度短路）。"""
        client, posts = self.protocol_client('image')
        text_only = {'messages': [dict(conversation_id='conversation', section_id='section',
            index_in_conv='4', user_type=2, content_block=[{'content': {'text_block': {
                'text': '是否按以上参数继续生成？'}}}])]}
        client._pull_chain = lambda conversation: text_only
        client._wait_for_general_task = lambda conversation: ('thread', text_only, 'chain')
        with patch.object(media.time, 'sleep'):
            client._generate_via_protocol('image', 'fixture', {})
        texts = [p['messages'][0]['content_block'][0]['content'].get('text_block', {}).get('text')
                 for p in posts if isinstance(p, dict) and p.get('messages')]
        self.assertIn('按要求生成', texts)

    def test_interaction_rounds_share_one_deadline(self):
        client, posts = self.protocol_client('image')
        def more_questions(conversation):
            return ('thread', chain('是否生成？', len(posts) * 2), 'chain')
        client._wait_for_general_task = more_questions
        clock = iter([0, 0.1, 0.5, 2.1])
        with patch.object(media.time, 'monotonic', side_effect=lambda: next(clock)):
            with self.assertRaises(media.DoubaoTimeoutError):
                client._generate_via_protocol('image', 'fixture', {})
        self.assertEqual(len(posts), 3)

    def test_stream_text_confirmation_is_detected(self):
        # 卡片问句可能被拆成多个 SSE 增量；只看 texts[-1] 会漏，需看拼接后的正文。
        client = object.__new__(media.DoubaoClient)
        client._generation_prompt = '玻璃杯'
        pending = {'messages': [dict(conversation_id='conversation', user_type=2,
            content_block=[{'content': {'elapsed_block': {}}}])]}
        r = result()
        r['stream_text'] = '参数已就绪。是否按以上参数开始生成？可以回复：按要求生成 / 暂不生成'
        reply, key = client._stream_confirmation_reply(r, pending, set())
        self.assertEqual(reply, '按要求生成')
        self.assertTrue(key.startswith('stream:'))

    def test_video_params_card_title_is_detected(self):
        # 线上视频技能确认卡的真实标题：「是否按照以上参数开始生成这条 24 秒
        # 视频」。句式是「按以上参数 → 开始生成」，必须命中确认，否则会白等
        # agent 的 120 秒 ask 超时。
        client = object.__new__(media.DoubaoClient)
        client._generation_prompt = '玻璃杯'
        pending = {'messages': [dict(conversation_id='conversation', user_type=2,
            content_block=[{'content': {'elapsed_block': {}}}])]}
        for title in (
            '是否按照以上参数开始生成这条 24 秒视频',
            '是否按照以上参数开始生成这条 24 秒视频？',
            '是否按当前参数继续生成该视频',
        ):
            with self.subTest(title=title):
                r = result()
                r['stream_text'] = title
                reply, key = client._stream_confirmation_reply(r, pending, set())
                self.assertEqual(reply, '按要求生成')
                self.assertTrue(key.startswith('stream:'))

    def test_video_params_summary_text_is_detected(self):
        # 卡片只投到桌面端 UI 时，正文里这份「视频生成参数确认」清单是唯一
        # 还能触发自动确认的信号（卡片标题紧随其后）。
        body = ('先和你确认参数：\n\n## 视频生成参数确认\n\n**模型**：Seedance 2.5\n'
                '**时长**：24 秒\n**比例**：16:9\n**条数**：1 条')
        from doubao_proxy.interaction import _is_media_confirmation
        self.assertTrue(_is_media_confirmation(body))
        # 纯进度播报没有确认语义，不能被当成在等确认。
        self.assertFalse(_is_media_confirmation(
            '正在读取 doubao creative video 技能中的 media-delivery.md'))

    def test_idle_without_task_nudges_confirmation_once(self):
        # 桌面端占住 sandbox：卡片不经过 adapter，只能靠「没任务」持续时间兜底。
        client = object.__new__(media.DoubaoClient)
        client._active_tool_runtime = SimpleNamespace(answered_cards=0)
        answered: set[str] = set()
        idle_chain = chain('已收到参考图。')
        with patch.dict(os.environ, {'DOUBAO_CONFIRMATION_NUDGE_AFTER': '30'}):
            self.assertEqual(
                client._stream_confirmation_reply(
                    result(), idle_chain, answered, idle_without_task=29)[0], '')
            reply, key = client._stream_confirmation_reply(
                result(), idle_chain, answered, idle_without_task=31)
            self.assertEqual(reply, '按要求生成')
            self.assertEqual(key, 'nudge:conversation')
            answered.add(key)
            self.assertEqual(
                client._stream_confirmation_reply(
                    result(), idle_chain, answered, idle_without_task=90)[0], '')
            # 已经答过卡片 / 已经发过确认时不再兜底，避免重复下达生成。
            answered.clear()
            client._active_tool_runtime = SimpleNamespace(answered_cards=1, last_agent_activity=0.0)
            self.assertEqual(
                client._stream_confirmation_reply(
                    result(), idle_chain, answered, idle_without_task=90)[0], '')
            client._active_tool_runtime = SimpleNamespace(answered_cards=0)
            sent = result()
            sent['confirmations'] = 1
            self.assertEqual(
                client._stream_confirmation_reply(
                    sent, idle_chain, answered, idle_without_task=90)[0], '')


if __name__ == '__main__':
    unittest.main()
