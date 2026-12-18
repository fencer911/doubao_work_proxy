import base64
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
spec = importlib.util.spec_from_file_location('original_media', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)


def result():
    return dict(urls=[], media_urls=[], video_urls=[], media_ids=[], texts=[], errors=[], events={},
                conversation_id='conversation', finished=True, status='succeeded')


def model(url='https://video.test/original.mp4?lr=unwatermarked'):
    return json.dumps({'video_list': {'video_1': {'main_url': base64.b64encode(url.encode()).decode(),
                                                'vwidth': 720, 'vheight': 1280}}})


class OriginalMedia(unittest.TestCase):
    def client(self):
        client = object.__new__(media.DoubaoClient)
        client.config = SimpleNamespace(generation_mode='protocol', tool_local_enabled=False)
        client._generation_slots = threading.BoundedSemaphore(5)
        return client

    def test_image_raw_only_and_reference_excluded(self):
        r = result()
        image = {'key': 'generated.jpg', 'image_ori_raw': {'url': 'https://image.test/raw.png'},
                 'image_preview': {'url': 'https://image.test/watermark.png'}}
        reference = {'key': 'reference.jpg', 'image_ori_raw': {'url': 'https://image.test/reference.png'}}
        media._scan_result({'messages': [
            {'user_type': 1, 'content_block': [{'creation': {'image': reference}}]},
            {'user_type': 2, 'content_block': [{'creation': {'image': image}}]}]}, r)
        c = self.client()
        c._select_original_media('image', r)
        self.assertEqual(r['media_urls'], ['https://image.test/raw.png'])
        self.assertEqual(r['urls'], r['media_urls'])
        self.assertNotIn('https://image.test/reference.png', r['urls'])

    def test_unopened_canvas_is_initialized_then_original_stream_selected(self):
        c = self.client()
        r = result()
        media._scan_result({'creation': {'video': {'vid': 'fixture-video', 'width': 720, 'height': 1280}}}, r)
        r['video_urls'] = ['file:///tmp/watermarked.mp4', 'https://video.test/watermark.mp4']
        r['media_urls'] = list(r['video_urls'])
        r['local_files'] = ['/tmp/watermarked.mp4']
        calls = []
        def post(path, body):
            calls.append((path, body))
            if path.endswith('/get_by_asset'):
                return {'code': 0, 'data': {'canvas_workspace_id': 'canvas'}}
            if path.endswith('/actions'):
                action = body['req']['actions'][0]
                self.assertEqual(action['type'], 101)
                self.assertEqual(body['req']['workspace_version'], '4')
                self.assertEqual(action['target_item']['asset']['video_info'], {'vid': 'fixture-video'})
                return {'code': 0}
            items = {} if len(calls) == 2 else {'item': {'asset': {
                'asset_key': 'fixture-video', 'video_info': {'video_model': model(),
                    'download_url': 'https://video.test/watermarked-download.mp4'}}}}
            return {'code': 0, 'data': {'snapshot': {'version': '4', 'doc': {'items': items}}}}
        c._post_json = post
        c._select_original_media('video', r)
        self.assertEqual(r['video_urls'], ['https://video.test/original.mp4?lr=unwatermarked'])
        self.assertEqual(r['media_urls'], r['video_urls'])
        self.assertEqual(r['local_files'], [])
        self.assertEqual(len(calls), 4)

    def test_missing_original_fails_without_returning_watermark(self):
        c = self.client()
        r = result()
        media._scan_result({'creation': {'image': {'key': 'missing', 'image_preview': {'url': 'https://image.test/wm.png'}}}}, r)
        c._post_json = lambda *args: {'code': 1001, 'msg': 'not available'}
        with self.assertRaises(media.DoubaoError):
            c._select_original_media('image', r)

    def test_watermark_opt_out_and_final_generation_selection(self):
        c = self.client()
        def generate(*args):
            r = result()
            media._scan_result({'creation': {'image': {'key': 'output', 'image_ori_raw': {'url': 'https://image.test/raw.png'},
                                                       'image_preview': {'url': 'https://image.test/wm.png'}}}}, r)
            return r
        c._generate_via_protocol = generate
        self.assertEqual(c.generate('image', 'fixture', {})['media_urls'], ['https://image.test/raw.png'])
        self.assertIn('https://image.test/wm.png', c.generate('image', 'fixture', {'watermark': True})['media_urls'])

    def test_merge_keeps_multiple_images_and_decoded_stream_rejects_watermark(self):
        target = result()
        for key in ['one', 'two']:
            source = result()
            media._scan_result({'creation': {'image': {'key': key, 'image_ori_raw': {'url': 'https://image.test/'+key}}}}, source)
            media._merge_result(target, source)
        self.client()._select_original_media('image', target)
        self.assertEqual(target['media_urls'], ['https://image.test/one', 'https://image.test/two'])
        self.assertEqual(media._original_video_url(model('https://video.test/wm?lr=video_gen_watermark_dyn')), '')
        self.assertEqual(media._original_video_url('broken JSON'), '')

    def test_scan_records_structured_video_assets_and_skips_attachment(self):
        r = result()
        media._scan_result({'messages': [
            {'user_type': 1, 'content_block': [{'video': {
                'vid': 'vref0000000000000000000000', 'vwidth': 720, 'vheight': 1280}}]},
            {'user_type': 2, 'content_block': [{'video': {
                'vid': 'vout0000000000000000000000', 'video_model': {'video_list': {}},
                'vwidth': 720, 'vheight': 1280}}]}]}, r)
        self.assertEqual([item['vid'] for item in r['_video_assets']], ['vout0000000000000000000000'])

    def test_video_ready_requires_original_identity_unless_exempt(self):
        c = self.client()
        r = result()
        r['video_urls'] = ['https://video.test/watermark.mp4']
        self.assertFalse(c._video_ready(r, True))
        self.assertTrue(c._video_ready(r, False))
        r['local_files'] = ['/tmp/result.mp4']
        self.assertTrue(c._video_ready(r, True))
        r['local_files'] = []
        r['media_source'] = 'prose_link'
        self.assertTrue(c._video_ready(r, True))
        r.pop('media_source')
        media._scan_result({'creation': {'video': {
            'vid': 'v0269cg10004dbqo9u27dldf4sg41dr0', 'video_model': model()}}}, r)
        self.assertTrue(c._video_ready(r, True))

    def test_reference_video_identity_is_excluded(self):
        c = self.client()
        c._reference_ids = c._collect_reference_ids([
            {'uri': 'vod://space/vref0000000000000000000000', 'identifier': 'ref-key'}])
        self.assertTrue(c._is_reference_id('vref0000000000000000000000'))
        self.assertTrue(c._is_reference_id('vod://space/vref0000000000000000000000'))
        r = result()
        media._scan_result({'creation': {'video': {
            'vid': 'vref0000000000000000000000', 'video_model': model()}}}, r)
        media._scan_result({'creation': {'video': {
            'vid': 'v0269cg10004dbqo9u27dldf4sg41dr0', 'video_model': model()}}}, r)
        self.assertEqual(c._video_identity(r), 'v0269cg10004dbqo9u27dldf4sg41dr0')
        c._select_original_media('video', r)
        self.assertEqual(r['video_urls'], ['https://video.test/original.mp4?lr=unwatermarked'])

    def test_preference_waits_for_late_original_identity(self):
        c = self.client()
        r = result()
        r['video_urls'] = ['https://video.test/watermark.mp4']
        pulls = []
        def pull(conversation):
            pulls.append(conversation)
            if len(pulls) == 1:
                return {'messages': []}
            return {'creation': {'video': {
                'vid': 'v0269cg10004dbqo9u27dldf4sg41dr0', 'video_model': model()}}}
        c._pull_chain = pull
        with patch.dict(os.environ, {'DOUBAO_ORIGINAL_WAIT_SECONDS': '5',
                                     'DOUBAO_ORIGINAL_POLL_SECONDS': '0.05'}):
            r = c._apply_media_preference('video', r, {})
        self.assertEqual(r['status'], 'succeeded')
        self.assertEqual(r['video_urls'], ['https://video.test/original.mp4?lr=unwatermarked'])
        self.assertEqual(r['media_source'], 'canvas_original')
        self.assertGreaterEqual(len(pulls), 2)

    def test_preference_failure_stops_watchers_and_clears_urls(self):
        c = self.client()
        stopped = []
        class Watcher:
            def stop(self):
                stopped.append(True)
        c._chat_watchers = [Watcher()]
        c._pull_chain = lambda conversation: {'messages': []}
        r = result()
        r['video_urls'] = ['https://video.test/watermark.mp4']
        with patch.dict(os.environ, {'DOUBAO_ORIGINAL_WAIT_SECONDS': '0.2',
                                     'DOUBAO_ORIGINAL_POLL_SECONDS': '0.05'}):
            r = c._apply_media_preference('video', r, {})
        self.assertEqual(r['status'], 'failed')
        self.assertEqual(r['urls'], [])
        self.assertEqual(r['video_urls'], [])
        self.assertTrue(stopped)
        self.assertEqual(r['errors'][0]['code'], 'ORIGINAL_MEDIA_UNAVAILABLE')


if __name__ == '__main__':
    unittest.main()
