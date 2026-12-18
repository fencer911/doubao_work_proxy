import importlib.util
import base64
import io
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import doubao_ark_assets as ark
spec = importlib.util.spec_from_file_location('ark_asset_refs', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)

PNG_BYTES = b'\x89PNG\r\n\x1a\nfixture-image-bytes'
VIDEO_BYTES = b'\x00\x00\x00\x18ftypmp42fixture-video-bytes'
AUDIO_BYTES = b'ID3fixture-audio-bytes'
FIXTURE_VID = 'v0123456789fixturevid'
FIXTURE_SPACE = 'flow_pc_media'


def make_upload_token_fixture():
    policy = json.dumps({'Statement': [{'Condition': {'StoreRegion': 'cn-north-1'}}]})
    sts_token = 'STS:' + base64.b64encode(
        json.dumps({'PolicyString': policy}).encode('utf-8')).decode('utf-8')
    return {'data': {
        'sts_token': {'access_key_id': 'AKSTS', 'secret_access_key': 'SKSTS',
                      'session_token': sts_token},
        'upload_info': {'space_name': FIXTURE_SPACE,
                        'video_host': 'https://vod.bytedanceapi.com'},
    }}


APPLY_RESPONSE = {
    'ResponseMetadata': {'RequestId': 'apply-fixture'},
    'Result': {'InnerUploadAddress': {'UploadNodes': [{
        'UploadHost': 'upload.fixture.test',
        'SessionKey': 'session-key-fixture',
        'StoreInfos': [{'StoreUri': 'tosv-vod/fixture-store-key',
                        'Auth': 'store-auth-fixture'}],
    }]}},
}

COMMIT_RESPONSE = {
    'ResponseMetadata': {'RequestId': 'commit-fixture'},
    'Result': {'Results': [{
        'Vid': FIXTURE_VID,
        'VideoMeta': {'Duration': 3.2, 'Size': 1024, 'Md5': 'md5fixture',
                      'Format': 'mp4', 'Codec': 'h264', 'Width': 640,
                      'Height': 360, 'Bitrate': 2500},
    }]},
}


def make_vod_urlopen(calls, media_payload=VIDEO_BYTES, media_content_type='video/mp4'):
    def fake_urlopen(request, timeout=None):
        url = request.full_url
        calls.append(url)
        if 'Action=ApplyUploadInner' in url:
            return io.BytesIO(json.dumps(APPLY_RESPONSE).encode('utf-8'))
        if 'Action=CommitUploadInner' in url:
            return io.BytesIO(json.dumps(COMMIT_RESPONSE).encode('utf-8'))
        if '/upload/v1/' in url:
            return io.BytesIO(b'{"code":2000}')
        response = io.BytesIO(media_payload)
        response.headers = {'Content-Type': media_content_type}
        return response
    return fake_urlopen


def get_asset_response(asset_id, status='Active', url=None):
    return json.dumps({
        'ResponseMetadata': {'RequestId': 'fixture', 'Action': 'GetAsset'},
        'Result': {'Id': asset_id, 'AssetType': 'Image', 'Status': status,
                   'URL': url or f'https://tos.test/{asset_id}.jpeg'},
    }).encode('utf-8')


class StubArkClient:
    def __init__(self, fail_ids=()):
        self.calls = []
        self.fail_ids = set(fail_ids)

    def resolve(self, asset_id):
        self.calls.append(asset_id)
        if asset_id in self.fail_ids:
            raise ark.ArkAssetError(f'ark asset {asset_id} is not Active')
        return {'id': asset_id, 'url': f'https://tos.test/{asset_id}.jpeg',
                'asset_type': 'Image', 'status': 'Active'}


class FakeMediaClient:
    def __init__(self, token_fixture=None):
        self.config = SimpleNamespace(
            timeout=60, transcode_download_dir='', transcode_download_base_url='',
            transcode_upload_asset=False,
        )
        self.uploads = []
        self.generate_calls = []
        self.post_json_calls = []
        self.token_fixture = token_fixture if token_fixture is not None \
            else make_upload_token_fixture()

    def upload_reference_image(self, raw, filename, content_type):
        self.uploads.append((raw, filename, content_type))
        return {'type': 1, 'identifier': f'upload-{len(self.uploads)}',
                'image': {'uri': f'fixture/{len(self.uploads)}.png'}, 'upload_status': 1}

    def generate(self, kind, prompt, options):
        self.generate_calls.append((kind, prompt, dict(options)))
        return {'status': 'succeeded', 'urls': [], 'media_urls': [],
                'video_urls': ['https://video.test/v.mp4'], 'audio_urls': [],
                'errors': [], 'texts': [], 'media_ids': []}

    def _post_json(self, path, payload=None):
        self.post_json_calls.append((path, payload))
        if path == '/samantha/media/get_upload_token':
            return self.token_fixture
        raise AssertionError(f'unexpected _post_json path {path}')


class ArkAssetIdTests(unittest.TestCase):
    def test_parse_accepts_scheme_and_bare_ids(self):
        self.assertEqual(ark.parse_asset_id('asset://asset-20261024153536-4phk8'),
                         'asset-20261024153536-4phk8')
        self.assertEqual(ark.parse_asset_id('asset-20261024153536-4phk8'),
                         'asset-20261024153536-4phk8')

    def test_parse_rejects_garbage(self):
        for value in ('', None, 'asset://', 'asset:///x', 'asset://foo bar',
                      'asset://notanasset', 'https://tos.test/a.jpeg'):
            self.assertIsNone(ark.parse_asset_id(value), value)


class ArkSigningTests(unittest.TestCase):
    def test_signature_is_deterministic_v4(self):
        now = datetime(2026, 10, 26, 3, 27, 7, tzinfo=timezone.utc)
        payload = b'{"Id":"asset-1"}'
        first = ark.sign_headers('AK', 'SK', '', payload, 'GetAsset', now=now)
        second = ark.sign_headers('AK', 'SK', '', payload, 'GetAsset', now=now)
        self.assertEqual(first['Authorization'], second['Authorization'])
        self.assertTrue(first['Authorization'].startswith(
            'HMAC-SHA256 Credential=AK/20261026/cn-beijing/ark/request,'))
        self.assertIn('SignedHeaders=content-type;host;x-content-sha256;x-date',
                      first['Authorization'])
        self.assertEqual(first['X-Date'], '20261026T032707Z')
        self.assertNotEqual(first['Authorization'],
                            ark.sign_headers('AK', 'SK', '', payload + b' ', 'GetAsset', now=now)['Authorization'])

    def test_session_token_is_signed(self):
        now = datetime(2026, 10, 26, 3, 27, 7, tzinfo=timezone.utc)
        headers = ark.sign_headers('AK', 'SK', 'TOKEN', b'{}', 'GetAsset', now=now)
        self.assertIn('x-security-token', headers['Authorization'].split('SignedHeaders=')[1].split(',')[0])


class ArkAssetClientTests(unittest.TestCase):
    def client(self, urlopen_fn):
        return ark.ArkAssetClient(access_key='AK', secret_key='SK', urlopen_fn=urlopen_fn)

    def test_resolve_active_asset_and_cache_hit(self):
        calls = []

        def urlopen_fn(request, timeout=None):
            calls.append(request)
            return io.BytesIO(get_asset_response('asset-20261024153536-4phk8'))

        client = self.client(urlopen_fn)
        info = client.resolve('asset-20261024153536-4phk8')
        self.assertEqual(info['url'], 'https://tos.test/asset-20261024153536-4phk8.jpeg')
        self.assertEqual(info['status'], 'Active')
        self.assertEqual(client.resolve('asset-20261024153536-4phk8')['url'], info['url'])
        self.assertEqual(len(calls), 1, 'second resolve must hit the cache')

    def test_resolve_inactive_asset_raises_and_negative_caches(self):
        calls = []

        def urlopen_fn(request, timeout=None):
            calls.append(request)
            return io.BytesIO(get_asset_response('asset-20261024153536-4phk8', status='Processing'))

        client = self.client(urlopen_fn)
        with self.assertRaises(ark.ArkAssetError):
            client.resolve('asset-20261024153536-4phk8')
        with self.assertRaises(ark.ArkAssetError):
            client.resolve('asset-20261024153536-4phk8')
        self.assertEqual(len(calls), 1, 'failed lookups are negative-cached')

    def test_openapi_error_maps_to_ark_asset_error(self):
        def urlopen_fn(request, timeout=None):
            return io.BytesIO(json.dumps({
                'ResponseMetadata': {'Error': {'Code': 'NotFound', 'Message': 'missing'}},
            }).encode('utf-8'))

        client = self.client(urlopen_fn)
        with self.assertRaises(ark.ArkAssetError) as raised:
            client.resolve('asset-20261024153536-4phk8')
        self.assertIn('NotFound', str(raised.exception))

    def test_missing_credentials_raise(self):
        client = ark.ArkAssetClient(access_key='', secret_key='')
        with self.assertRaises(ark.ArkAssetError) as raised:
            client.resolve('asset-20261024153536-4phk8')
        self.assertIn('VOLC_ACCESS_KEY', str(raised.exception))


class ResolveReferenceMediaTests(unittest.TestCase):
    def setUp(self):
        self.previous_client = media._ark_asset_client
        self.previous_urlopen = media.urlopen
        self.ark_stub = StubArkClient()
        media._ark_asset_client = self.ark_stub

    def tearDown(self):
        media._ark_asset_client = self.previous_client
        media.urlopen = self.previous_urlopen

    def serve(self, payload=PNG_BYTES, content_type='image/png'):
        def fake_urlopen(request, timeout=None):
            response = io.BytesIO(payload)
            response.headers = {'Content-Type': content_type}
            return response
        media.urlopen = fake_urlopen

    def test_image_asset_is_resolved_downloaded_and_uploaded(self):
        self.serve()
        client = FakeMediaClient()
        items = [{'media_type': 'image', 'role': 'first_frame',
                  'url': 'asset://asset-20261024153536-4phk8'}]
        attachments, registrations = media.resolve_reference_media(client, items)
        self.assertEqual(self.ark_stub.calls, ['asset-20261024153536-4phk8'])
        self.assertEqual(len(attachments), 1)
        self.assertEqual(registrations, [])
        raw, filename, content_type = client.uploads[0]
        self.assertEqual(raw, PNG_BYTES)
        self.assertEqual(content_type, 'image/png')
        self.assertEqual(filename, 'asset-20261024153536-4phk8.jpeg')

    def test_https_image_downloads_directly(self):
        self.serve()
        client = FakeMediaClient()
        attachments, registrations = media.resolve_reference_media(
            client, [{'media_type': 'image', 'url': 'https://tos.test/a.jpeg'}])
        self.assertEqual(self.ark_stub.calls, [])
        self.assertEqual(len(attachments), 1)
        self.assertEqual(registrations, [])
        self.assertEqual(client.uploads[0][1], 'a.jpeg')

    def test_video_downloaded_uploaded_and_registered(self):
        calls = []
        media.urlopen = make_vod_urlopen(calls)
        client = FakeMediaClient()
        attachments, registrations = media.resolve_reference_media(client, [
            {'media_type': 'video', 'url': 'https://tos.test/clip.mp4'}])
        self.assertEqual(self.ark_stub.calls, [])
        self.assertEqual(len(attachments), 1)
        self.assertEqual(len(registrations), 1)
        attachment = attachments[0]
        self.assertEqual(attachment['type'], 2)
        self.assertEqual(attachment['media']['media_type'], 2)
        self.assertEqual(attachment['media']['vid'], FIXTURE_VID)
        self.assertEqual(attachment['media']['duration'], 3.2)
        self.assertEqual(attachment['media']['size'], 1024)
        self.assertEqual(attachment['media']['name'], 'clip.mp4')
        self.assertEqual(attachment['media']['resource_uri'],
                         f'vod://{FIXTURE_SPACE}/{FIXTURE_VID}')
        self.assertEqual(attachment['upload_status'], 1)
        registration = registrations[0]
        self.assertEqual(registration['kind'], 'video')
        self.assertEqual(registration['uri'], attachment['media']['resource_uri'])
        self.assertEqual(registration['identifier'], attachment['identifier'])
        self.assertEqual(registration['duration_ms'], 3200)
        self.assertEqual(registration['width'], 640)
        self.assertEqual(registration['codec'], 'h264')
        self.assertEqual(client.post_json_calls,
                         [('/samantha/media/get_upload_token', {})])
        apply_calls = [u for u in calls if 'Action=ApplyUploadInner' in u]
        binary_calls = [u for u in calls if '/upload/v1/' in u]
        commit_calls = [u for u in calls if 'Action=CommitUploadInner' in u]
        self.assertEqual(len(apply_calls), 1)
        self.assertEqual(len(binary_calls), 1)
        self.assertEqual(len(commit_calls), 1)
        self.assertIn('FileType=video', apply_calls[0])
        self.assertIn(f'SpaceName={FIXTURE_SPACE}', apply_calls[0])

    def test_audio_asset_resolved_and_uploaded_via_video_pipeline(self):
        calls = []
        media.urlopen = make_vod_urlopen(calls, AUDIO_BYTES, 'audio/mpeg')
        client = FakeMediaClient()
        attachments, registrations = media.resolve_reference_media(client, [
            {'media_type': 'audio', 'url': 'asset://asset-20261024153536-audio'}],
            execution_environment='cloud')
        self.assertEqual(self.ark_stub.calls, ['asset-20261024153536-audio'])
        self.assertEqual(len(attachments), 1)
        self.assertEqual(len(registrations), 1)
        self.assertEqual(attachments[0]['media']['media_type'], 1)
        self.assertEqual(attachments[0]['media']['vid'], FIXTURE_VID)
        self.assertEqual(registrations[0]['kind'], 'audio')
        apply_calls = [u for u in calls if 'Action=ApplyUploadInner' in u]
        self.assertEqual(len(apply_calls), 1)
        self.assertIn('FileType=video', apply_calls[0],
                      'VOD only accepts FileType=video in flow_pc_media')

    def test_video_token_failure_fails_task(self):
        calls = []
        media.urlopen = make_vod_urlopen(calls)
        client = FakeMediaClient(token_fixture={'data': {}})
        with self.assertRaises(media.DoubaoError):
            media.resolve_reference_media(client, [
                {'media_type': 'video', 'url': 'https://tos.test/clip.mp4'}])
        self.assertEqual([u for u in calls if 'Action=' in u], [],
                         'no VOD API call after token failure')

    def test_video_download_failure_fails_task(self):
        def failing_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 404, 'not found', {},
                                         io.BytesIO(b''))
        media.urlopen = failing_urlopen
        client = FakeMediaClient()
        with self.assertRaises(media.DoubaoError):
            media.resolve_reference_media(client, [
                {'media_type': 'video', 'url': 'https://tos.test/clip.mp4'}])
        self.assertEqual(client.post_json_calls, [],
                         'download failure must happen before token request')

    def test_unknown_media_type_rejected(self):
        with self.assertRaises(media.DoubaoError):
            media.resolve_reference_media(FakeMediaClient(), [{'media_type': 'doc', 'url': 'https://tos.test/a'}])

    def test_invalid_asset_reference_rejected(self):
        with self.assertRaises(media.DoubaoError):
            media.resolve_reference_media(
                FakeMediaClient(), [{'media_type': 'image', 'url': 'asset://bogus'}])


class DownloadRetryTests(unittest.TestCase):
    """参考素材下载：网络类错误重试、4xx 不重试、错误带脱敏 URL。"""

    def setUp(self):
        self.previous_urlopen = media.urlopen
        self.previous_delays = media.reference_media._DOWNLOAD_RETRY_DELAYS
        media.reference_media._DOWNLOAD_RETRY_DELAYS = (0.0, 0.0)

    def tearDown(self):
        media.urlopen = self.previous_urlopen
        media.reference_media._DOWNLOAD_RETRY_DELAYS = self.previous_delays

    def serve_after(self, failures, payload=PNG_BYTES, content_type='image/png'):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request.full_url)
            if len(calls) <= failures:
                raise urllib.error.URLError('ssl eof')
            response = io.BytesIO(payload)
            response.headers = {'Content-Type': content_type}
            return response

        media.urlopen = fake_urlopen
        return calls

    def test_transient_network_error_is_retried(self):
        calls = self.serve_after(2)
        raw, content_type = media.reference_media._download_reference_media(
            'https://tos.test/ref.png')
        self.assertEqual(raw, PNG_BYTES)
        self.assertEqual(content_type, 'image/png')
        self.assertEqual(len(calls), 3)

    def test_retry_gives_up_and_reports_url_without_query(self):
        calls = self.serve_after(10)
        with self.assertRaises(media.DoubaoError) as raised:
            media.reference_media._download_reference_media(
                'https://tos.test/ref.mp3?X-Tos-Signature=secret', 1024)
        self.assertEqual(len(calls), 3)
        message = str(raised.exception)
        self.assertIn('reference media download failed', message)
        self.assertIn('https://tos.test/ref.mp3', message)
        self.assertNotIn('secret', message)

    def test_client_4xx_is_not_retried(self):
        calls = []

        def missing(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(
                request.full_url, 404, 'not found', {}, io.BytesIO(b''))

        media.urlopen = missing
        with self.assertRaises(media.DoubaoError) as raised:
            media.reference_media._download_reference_media('https://tos.test/a.png')
        self.assertEqual(len(calls), 1)
        self.assertIn('HTTP 404', str(raised.exception))


class HandlerReferenceMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = FakeMediaClient()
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
        self.previous_client = media._ark_asset_client
        self.previous_urlopen = media.urlopen
        self.ark_stub = StubArkClient()
        media._ark_asset_client = self.ark_stub
        self.client.generate_calls = []
        self.client.uploads = []
        self.client.post_json_calls = []
        self.http_calls = []
        media.urlopen = make_vod_urlopen(
            self.http_calls, media_payload=PNG_BYTES, media_content_type='image/png')

    def tearDown(self):
        media._ark_asset_client = self.previous_client
        media.urlopen = self.previous_urlopen

    def post(self, payload):
        data = json.dumps(payload).encode('utf-8')
        request = urllib.request.Request(
            self.base + '/v1/videos/generations', data=data,
            headers={'Content-Type': 'application/json',
                     'Authorization': 'Bearer fixture-token'},
            method='POST')
        return urllib.request.urlopen(request, timeout=10)

    def test_reference_media_merges_after_existing_attachments(self):
        with self.post({
            'prompt': '海浪拍打礁石',
            'reference_images': [{'type': 1, 'image': {'uri': 'existing.png'}, 'upload_status': 1}],
            'reference_media': [
                {'media_type': 'video', 'url': 'https://tos.test/clip.mp4'},
                {'media_type': 'image', 'role': 'first_frame',
                 'url': 'asset://asset-20261024153536-4phk8'},
            ],
        }) as response:
            self.assertEqual(response.status, 200)
        kind, prompt, options = self.client.generate_calls[0]
        self.assertEqual(kind, 'video')
        self.assertEqual(prompt, '海浪拍打礁石')
        self.assertNotIn('reference_media', options)
        references = options['reference_images']
        self.assertEqual(references[0]['image']['uri'], 'existing.png')
        video_attachment = references[1]
        self.assertEqual(video_attachment['type'], 2)
        self.assertEqual(video_attachment['media']['vid'], FIXTURE_VID)
        self.assertEqual(references[2]['image']['uri'], 'fixture/1.png')
        self.assertEqual(self.ark_stub.calls, ['asset-20261024153536-4phk8'])
        registrations = options['_reference_registrations']
        self.assertEqual(len(registrations), 1)
        self.assertEqual(registrations[0]['kind'], 'video')
        self.assertEqual(registrations[0]['uri'],
                         video_attachment['media']['resource_uri'])
        self.assertEqual(self.client.post_json_calls,
                         [('/samantha/media/get_upload_token', {})])
        self.assertEqual(len([u for u in self.http_calls
                              if '/upload/v1/' in u]), 1)

    def test_smart_duration_matches_reference_video(self):
        with self.post({
            'prompt': '把视频改成夜景',
            'duration': -1,
            'reference_media': [{'media_type': 'video', 'url': 'https://tos.test/clip.mp4'}],
        }) as response:
            self.assertEqual(response.status, 200)
        kind, prompt, options = self.client.generate_calls[0]
        self.assertEqual(kind, 'video')
        # VOD fixture 时长 3.2 秒，按豆包下限夹到 4 秒。
        self.assertEqual(options['duration'], 4)
        self.assertNotIn('duration_match_reference', options)

    def test_duration_marker_matches_reference_video(self):
        with self.post({
            'prompt': '保持动作节奏',
            'duration_match_reference': True,
            'reference_media': [{'media_type': 'video', 'url': 'https://tos.test/clip.mp4'}],
        }) as response:
            self.assertEqual(response.status, 200)
        _, _, options = self.client.generate_calls[0]
        self.assertEqual(options['duration'], 4)
        self.assertNotIn('duration_match_reference', options)

    def test_smart_duration_without_reference_video_is_omitted(self):
        with self.post({'prompt': '海浪拍打礁石', 'duration': -1}) as response:
            self.assertEqual(response.status, 200)
        _, _, options = self.client.generate_calls[0]
        self.assertNotIn('duration', options)

    def test_bad_reference_media_returns_400(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self.post({'prompt': '海浪', 'reference_media': [{'media_type': 'doc', 'url': 'x'}]})
        self.assertEqual(raised.exception.code, 400)


if __name__ == '__main__':
    unittest.main()
