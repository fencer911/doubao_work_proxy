import importlib.util
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
spec = importlib.util.spec_from_file_location('video_resolution_rebuild', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)


def chain(text='已完成', index=6):
    return {'messages': [dict(conversation_id='conversation', section_id='section',
        index_in_conv=str(index), user_type=2,
        content_block=[{'content': {'text_block': {'text': text}}}])]}


def empty_result():
    return dict(events={}, urls=[], media_urls=[], video_urls=[], media_ids=[],
        texts=[], errors=[], conversation_id='conversation', finished=True)


def base_client():
    client = object.__new__(media.DoubaoClient)
    client.config = SimpleNamespace(timeout=2, tool_local_enabled=True,
        body_template=None, tool_device_id='fixture')
    client._active_tool_runtime = None
    client._generation_deadline = None
    client._resolve_bot_id = lambda: 'fixture'
    return client


class VideoResolutionRebuild(unittest.TestCase):
    def protocol_client(self):
        """基片生成阶段的客户端：每轮链路都已完成、媒体 URL 直接落盘。"""
        client = base_client()
        posts = []
        def post_sse(path, body, **kwargs):
            posts.append(body)
            return empty_result()
        client._post_sse = post_sse
        client._continue_async_stream = lambda result: None
        client._pull_chain = lambda conversation: chain()
        client._wait_for_general_task = lambda conversation: (
            'thread', chain(), 'chain')
        client._post_json = lambda path, body, **kwargs: {
            'tasks': [{'task_id': 'thread', 'status': media.GENERAL_TASK_FINISH}]}
        def merge(conversation, result, kind, **kwargs):
            result['video_urls'] = ['https://fixture.test/base-720.mp4']
        client._merge_chain_media = merge
        return client, posts

    def test_720p_or_unset_keeps_single_generation(self):
        for resolution in ({}, {'resolution': '720p'}):
            with self.subTest(resolution=resolution):
                client, posts = self.protocol_client()
                calls = []
                client._rebuild_video_resolution = lambda *args, **kwargs: calls.append(args)
                with patch.object(media.time, 'sleep'):
                    result = client._generate_via_protocol('video', 'fixture', dict(resolution))
                self.assertEqual(result['status'], 'succeeded')
                self.assertEqual(calls, [])
                self.assertEqual(len(posts), 1)

    def test_non_720p_generates_base_at_720p_then_rebuilds(self):
        for target in ('480p', '1080p', '1k', '2k', '4k'):
            with self.subTest(target=target):
                client, posts = self.protocol_client()
                calls = []
                client._rebuild_video_resolution = (
                    lambda result, body, value, **kwargs: calls.append(value))
                options = {'resolution': target, 'model': 'fixture'}
                with patch.object(media.time, 'sleep'):
                    result = client._generate_via_protocol('video', 'fixture', options)
                self.assertEqual(options['resolution'], target)
                self.assertEqual(calls, [target])
                prompt = posts[0]['messages'][0]['content_block'][0]['content']['text_block']['text']
                self.assertIn('分辨率：720p', prompt)
                ability = json.loads(json.loads(posts[0]['chat_ability'])['ability_param'])
                self.assertEqual(ability['ability_param']['resolution'], '720p')
                self.assertEqual(result['status'], 'succeeded')

    def test_rebuild_keeps_only_the_new_video(self):
        client = base_client()
        result = empty_result()
        base_asset = {'kind': 'video', 'key': 'base720', 'info': {}}
        result['_original_assets'] = [base_asset]
        result['video_urls'] = ['https://fixture.test/base-720.mp4']
        result['urls'] = ['https://fixture.test/base-720.mp4']
        result['media_urls'] = ['https://fixture.test/base-720.mp4']
        submitted = []
        client._pull_chain = lambda conversation: chain()
        client._submit_follow_up = lambda body, latest, text, target_result: (
            submitted.append(text) or body)
        client._wait_for_general_task = lambda conversation: (
            'thread', chain(), 'chain')
        def general_agent(thread_id, *, confirmation_result=None, **kwargs):
            # 链路回放基片，同时给出重建后的新片。
            confirmation_result['_original_assets'].append(base_asset)
            confirmation_result['_original_assets'].append(
                {'kind': 'video', 'key': 'upscaled2k', 'info': {}})
            confirmation_result['video_urls'].append(
                'https://fixture.test/upscaled-2k.mp4')
            return {'polls': 1, 'status': 'media_ready'}
        client._run_general_agent = general_agent
        with patch.object(media.time, 'sleep'):
            client._rebuild_video_resolution(
                result, {'client_meta': {}}, '2k', require_original=True)
        self.assertEqual(submitted, ['将这个视频的分辨率改为2k'])
        self.assertEqual(
            [asset['key'] for asset in result['_original_assets']], ['upscaled2k'])
        self.assertEqual(result['video_urls'], ['https://fixture.test/upscaled-2k.mp4'])
        self.assertEqual(result['resolution_rebuild'], '2k')

    def test_rebuild_without_new_video_falls_back_to_base(self):
        client = base_client()
        result = empty_result()
        result['_original_assets'] = [{'kind': 'video', 'key': 'base720', 'info': {}}]
        result['video_urls'] = ['https://fixture.test/base-720.mp4']
        client._pull_chain = lambda conversation: chain()
        client._submit_follow_up = lambda body, latest, text, target_result: body
        client._wait_for_general_task = lambda conversation: (
            'thread', chain(), 'chain')
        client._run_general_agent = lambda *args, **kwargs: {
            'polls': 1, 'status': 'finished'}
        client._merge_chain_media = lambda *args, **kwargs: chain()
        # 重建窗口设为 0：模型回「已改」但没有新视频时立即回退，不再等满预算。
        with patch.dict(media.os.environ, {'DOUBAO_REBUILD_WAIT_SECONDS': '0'}):
            with patch.object(media.time, 'sleep'):
                client._rebuild_video_resolution(
                    result, {'client_meta': {}}, '2k', require_original=True)
        self.assertEqual(result['video_urls'], ['https://fixture.test/base-720.mp4'])
        self.assertEqual(result['resolution_rebuild'], '2k')
        self.assertEqual(result['resolution_rebuild_fallback'], 'no_new_media')

    def test_rebuild_falls_back_when_chain_poll_times_out(self):
        # 线上形态：轮询吃满整个重建窗口后 _merge_chain_media 抛超时，
        # 异常不能穿出重建流程，必须回退基片交付。
        client = base_client()
        result = empty_result()
        result['_original_assets'] = [{'kind': 'video', 'key': 'base720', 'info': {}}]
        result['video_urls'] = ['https://fixture.test/base-720.mp4']
        client._pull_chain = lambda conversation: chain()
        client._submit_follow_up = lambda body, latest, text, target_result: body
        client._wait_for_general_task = lambda conversation: (
            'thread', chain(), 'chain')
        client._run_general_agent = lambda *args, **kwargs: {
            'polls': 1, 'status': 'finished'}
        def timed_out(*args, **kwargs):
            raise media.DoubaoTimeoutError(
                'Media delivery timed out after 121 chain polls')
        client._merge_chain_media = timed_out
        with patch.object(media.time, 'sleep'):
            client._rebuild_video_resolution(
                result, {'client_meta': {}}, '480p', require_original=True)
        self.assertEqual(result['video_urls'], ['https://fixture.test/base-720.mp4'])
        self.assertEqual(result['resolution_rebuild'], '480p')
        self.assertEqual(result['resolution_rebuild_fallback'], 'no_new_media')

    def test_chain_poll_accepts_finished_rebuild_video(self):
        from doubao_proxy.media import _media_baseline
        client = base_client()
        result = empty_result()
        result['_original_assets'] = [{'kind': 'video', 'key': 'base720', 'info': {}}]
        result['video_urls'] = ['https://fixture.test/base-720.mp4']
        result['urls'] = ['https://fixture.test/base-720.mp4']
        result['media_urls'] = ['https://fixture.test/base-720.mp4']
        baseline = _media_baseline(result)
        new_link = 'https://aka.doubaocdn.com/s/upscaled'
        chain_data = {'messages': [dict(conversation_id='conversation',
            section_id='section', index_in_conv='9', user_type=2, content_block=[
                {'is_finish': True, 'content': {'rich_media_layout_block': {'media': [
                    {'video_item': {'uri': 'tos/upscaled.mp4',
                                    'resource': new_link}}]}}},
            ])]}
        client._pull_chain = lambda conversation: chain_data
        client._raise_on_media_refusal = lambda *args, **kwargs: None
        client._answer_chain_interactions = lambda *args, **kwargs: None
        client._probe_video_url = lambda url: url == new_link
        with patch.object(media.time, 'sleep'):
            client._merge_chain_media(
                'conversation', result, 'video',
                deadline=media.time.monotonic() + 5,
                require_original=True, media_baseline=baseline)
        self.assertEqual(result['video_urls'], [new_link])
        self.assertEqual(result['media_urls'], [new_link])
        self.assertEqual(result['media_source'], 'prose_link')
        self.assertEqual(result['chain_polls'], 1)

    def test_scan_marks_only_finished_rich_media(self):
        data = {'messages': [dict(conversation_id='conversation', section_id='section',
            index_in_conv='1', user_type=2, content_block=[
                {'is_finish': False, 'content': {'rich_media_layout_block': {'media': [
                    {'video_item': {'uri': 'tos/intermediate.mp4',
                                    'resource': 'https://aka.doubaocdn.com/s/intermediate'}}]}}},
                {'is_finish': True, 'content': {'rich_media_layout_block': {'media': [
                    {'video_item': {'uri': 'tos/upscaled.mp4',
                                    'resource': 'https://aka.doubaocdn.com/s/upscaled'},
                     'creation': {'video': {'download_url': 'https://cdn.test/upscaled.mp4'}}}]}}},
            ])]}
        result = empty_result()
        media._scan_result(data, result, 'chain')
        self.assertEqual(result['_finished_video_urls'],
                         ['https://aka.doubaocdn.com/s/upscaled',
                          'https://cdn.test/upscaled.mp4'])

    def test_rebuild_accepts_finished_rich_media_video(self):
        client = base_client()
        result = empty_result()
        result['_original_assets'] = [{'kind': 'video', 'key': 'base720', 'info': {}}]
        result['video_urls'] = ['https://fixture.test/base-720.mp4']
        result['_finished_video_urls'] = ['https://fixture.test/base-720.mp4']
        new_link = 'https://aka.doubaocdn.com/s/upscaled'
        client._pull_chain = lambda conversation: chain()
        client._submit_follow_up = lambda body, latest, text, target_result: body
        client._wait_for_general_task = lambda conversation: (
            'thread', chain(), 'chain')
        client._merge_chain_media = lambda *args, **kwargs: chain()
        def general_agent(thread_id, *, confirmation_result=None, **kwargs):
            # 豆包在 sandbox 里直接转码：成片只有 is_finish 富媒体块，
            # 同一条链上还混着源片和中间文件的 URL。
            confirmation_result['_finished_video_urls'].append(new_link)
            confirmation_result['video_urls'].extend([
                'https://fixture.test/intermediate.mp4', new_link])
            return {'polls': 1, 'status': 'finished'}
        client._run_general_agent = general_agent
        client._probe_video_url = lambda url: url == new_link
        with patch.object(media.time, 'sleep'):
            client._rebuild_video_resolution(
                result, {'client_meta': {}}, '480p', require_original=True)
        self.assertEqual(result['video_urls'], [new_link])
        self.assertEqual(result['media_urls'], [new_link])
        self.assertEqual(result['media_source'], 'prose_link')
        self.assertEqual(result['_original_assets'], [])
        self.assertNotIn('resolution_rebuild_fallback', result)

    def test_rebuild_does_not_extend_generation_deadline(self):
        client = base_client()
        client._generation_deadline = 100.0
        result = empty_result()
        result['_original_assets'] = [{'kind': 'video', 'key': 'base720', 'info': {}}]
        result['video_urls'] = ['https://fixture.test/base-720.mp4']
        client._pull_chain = lambda conversation: chain()
        client._submit_follow_up = lambda body, latest, text, target_result: body
        client._wait_for_general_task = lambda conversation: (
            'thread', chain(), 'chain')
        def general_agent(thread_id, *, confirmation_result=None, **kwargs):
            confirmation_result['_original_assets'].append(
                {'kind': 'video', 'key': 'upscaled2k', 'info': {}})
            confirmation_result['video_urls'].append(
                'https://fixture.test/upscaled-2k.mp4')
            return {'polls': 1, 'status': 'media_ready'}
        client._run_general_agent = general_agent
        with patch.object(media.time, 'monotonic', return_value=5.0):
            client._rebuild_video_resolution(
                result, {'client_meta': {}}, '2k', require_original=True)
        self.assertEqual(client._generation_deadline, 100.0)
        self.assertEqual(result['video_urls'], ['https://fixture.test/upscaled-2k.mp4'])


if __name__ == '__main__':
    unittest.main()
