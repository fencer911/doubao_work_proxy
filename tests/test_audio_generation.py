import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import wave

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
spec = importlib.util.spec_from_file_location('audio_generation', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)

from doubao_proxy import audio as audio_module
from doubao_proxy import reference_media

WAV_BYTES = b'RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00'


SKILL_TEMPLATE = {
    'client_meta': {},
    'option': {'aggregate_params': {}, 'general_task_param': {}},
    'ext': {'general_task_param': '{}'},
}


class AudioGeneration(unittest.TestCase):
    def test_routed_request_is_prompt_only(self):
        body = media.build_request(
            'audio', '男性 (青年): "你好呀!"', {'duration': 30}, SKILL_TEMPLATE)
        text = body['messages'][0]['content_block'][0]['content']['text_block']['text']
        self.assertNotIn('skill://', text)
        self.assertTrue(text.startswith('生成一段音频：'))
        self.assertIn('时长 30 秒', text)
        self.assertEqual(
            json.loads(body['option']['aggregate_params']['mention_skill_list']),
            [])
        self.assertEqual(
            json.loads(body['option']['aggregate_params']['mention_ext']), [])
        self.assertNotIn('chat_ability', body)
        # 视频/图片专用的「按默认值生成」提示不加到音频。
        self.assertNotIn('【重要】', text)

    def test_duration_is_optional(self):
        body = media.build_request(
            'audio', '雨夜，远处偶尔传来几声犬吠', {}, SKILL_TEMPLATE)
        text = body['messages'][0]['content_block'][0]['content']['text_block']['text']
        self.assertNotIn('skill://', text)
        self.assertNotIn('时长', text)

    def test_rejects_invalid_duration(self):
        for value in (0, 121, 'abc', object()):
            with self.assertRaises(media.DoubaoError):
                media.build_request('audio', '音频', {'duration': value})

    def test_requires_skill_route_template(self):
        with self.assertRaisesRegex(media.DoubaoError, 'skill-route'):
            media.build_request('audio', '音频', {})

    def test_sse_scan_collects_audio_urls(self):
        sample = (
            'event: STREAM_MSG_NOTIFY\n'
            'data: {"message":{"audio_url":"https://example.test/clip.mp3",'
            '"cover_url":"https://example.test/cover.png"}}\n\n'
        )
        result = media.consume_sse(io.BytesIO(sample.encode('utf-8')))
        self.assertEqual(result['audio_urls'], ['https://example.test/clip.mp3'])
        self.assertIn('https://example.test/clip.mp3', result['media_urls'])
        self.assertIn('https://example.test/cover.png', result['media_urls'])
        self.assertEqual(result['video_urls'], [])

    def test_sse_scan_collects_local_file_audio(self):
        # 音色克隆（audio_to_audio_plus）在 local 环境以 local_file_block(10063)
        # 交付，块里只有本机 path、没有 http URL；应归类成 file:// 音频链接。
        path = str(Path.cwd() / 'voice_clone_output.wav')
        block = {
            'type': 'wav', 'name': 'voice_clone_output.wav', 'uri': '',
            'path': path, 'file_source': 1,
        }
        sample = (
            'event: STREAM_MSG_NOTIFY\n'
            'data: ' + json.dumps({'content_block': [
                {'block_type': 10063, 'content': {'local_file_block': block}}]}) + '\n\n'
        )
        result = media.consume_sse(io.BytesIO(sample.encode('utf-8')))
        expected = Path(path).resolve().as_uri()
        self.assertEqual(result['audio_urls'], [expected])
        self.assertIn(expected, result['media_urls'])
        self.assertEqual(result['video_urls'], [])

    def test_sse_scan_ignores_non_media_local_file(self):
        path = str(Path.cwd() / 'notes.txt')
        block = {'type': 'txt', 'name': 'notes.txt', 'uri': '', 'path': path}
        sample = (
            'event: STREAM_MSG_NOTIFY\n'
            'data: ' + json.dumps({'content_block': [
                {'block_type': 10063, 'content': {'local_file_block': block}}]}) + '\n\n'
        )
        result = media.consume_sse(io.BytesIO(sample.encode('utf-8')))
        self.assertEqual(result['audio_urls'], [])
        self.assertEqual(result['media_urls'], [])


    def test_resolve_audio_media_classifies_by_content_type(self):
        class FakeResponse:
            headers = {'Content-Type': 'audio/wav'}

            def geturl(self):
                return 'https://v26-vdl.doubao.com/x?mime_type=audio_wav'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        client = object.__new__(media.DoubaoClient)
        result = {'urls': [], 'media_urls': ['https://aka.doubaocdn.com/s/abc'],
                  'audio_urls': [], 'errors': []}
        with mock.patch.object(media, 'urlopen', return_value=FakeResponse()):
            self.assertTrue(client._resolve_audio_media(result))
        self.assertEqual(result['audio_urls'], ['https://aka.doubaocdn.com/s/abc'])

    def test_resolve_audio_media_skips_non_audio(self):
        class FakeResponse:
            headers = {'Content-Type': 'image/png'}

            def geturl(self):
                return 'https://example.test/cover.png'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        client = object.__new__(media.DoubaoClient)
        result = {'urls': [], 'media_urls': ['https://example.test/cover.png'],
                  'audio_urls': [], 'errors': []}
        with mock.patch.object(media, 'urlopen', return_value=FakeResponse()):
            self.assertFalse(client._resolve_audio_media(result))
        self.assertEqual(result['audio_urls'], [])


class AudioRequestShape(unittest.TestCase):
    def test_text_prompt_accepts_official_field_and_aliases(self):
        self.assertEqual(
            audio_module.extract_audio_text_prompt({'text_prompt': ' 你好 '}),
            '你好')
        self.assertEqual(
            audio_module.extract_audio_text_prompt({'prompt': '旁白'}), '旁白')
        self.assertEqual(
            audio_module.extract_audio_text_prompt({'input': '雨声'}), '雨声')

    def test_text_prompt_is_required_and_limited(self):
        with self.assertRaisesRegex(media.DoubaoError, 'text_prompt is required'):
            audio_module.extract_audio_text_prompt({})
        with self.assertRaisesRegex(media.DoubaoError, 'non-empty'):
            audio_module.extract_audio_text_prompt({'text_prompt': '   '})
        with self.assertRaisesRegex(media.DoubaoError, 'at most 3000'):
            audio_module.extract_audio_text_prompt({'text_prompt': 'a' * 3001})

    def test_audio_config_maps_rates_and_rejects_unsupported_output(self):
        hints = audio_module.normalize_audio_config({
            'format': 'wav',
            'sample_rate': 48000,
            'speech_rate': -10,
            'loudness_rate': 5,
            'pitch_rate': 0,
            'enable_subtitle': False,
        })
        self.assertEqual(
            hints,
            ['采样率：48000Hz', '语速：-10', '音量：5', '音高：0'])
        with self.assertRaisesRegex(media.DoubaoError, 'wav only'):
            audio_module.normalize_audio_config({'format': 'mp3'})
        with self.assertRaisesRegex(media.DoubaoError, 'enable_subtitle'):
            audio_module.normalize_audio_config({'enable_subtitle': True})
        with self.assertRaisesRegex(media.DoubaoError, 'sample_rate'):
            audio_module.normalize_audio_config({'sample_rate': '48000'})
        with self.assertRaisesRegex(media.DoubaoError, 'speech_rate'):
            audio_module.normalize_audio_config({'speech_rate': 'fast'})

    def test_compose_audio_prompt_keeps_text_prompt_first(self):
        prompt = audio_module.compose_audio_prompt(
            '朗读旁白', ['第1个附件音频（对应 @音频1）'], ['语速：-10'])
        self.assertTrue(prompt.startswith('朗读旁白'))
        self.assertIn('@音频1', prompt)
        self.assertIn('语速：-10', prompt)


class AudioReferences(unittest.TestCase):
    @staticmethod
    def _attachment():
        return {
            'type': 2,
            'identifier': 'local-id',
            'media': {'vid': 'vid-1', 'resource_uri': 'vod://space/vid-1'},
            'upload_status': 1,
        }

    def test_speaker_reference_becomes_prompt_note(self):
        uploaded = []
        with mock.patch.object(
                reference_media, 'upload_vod_media',
                side_effect=lambda *args: uploaded.append(args)):
            attachments, registrations, notes = reference_media.resolve_audio_references(
                object(), [{'speaker': 'zh_female_1'}])
        self.assertEqual((attachments, registrations), ([], []))
        self.assertEqual(notes, ['音色：zh_female_1'])
        self.assertEqual(uploaded, [])

    def test_audio_data_is_uploaded_as_audio_attachment(self):
        import base64
        payload = base64.b64encode(WAV_BYTES).decode('ascii')
        captured = {}

        def fake_upload(_client, raw, filename, content_type, media_type):
            captured.update(raw=raw, filename=filename,
                            content_type=content_type, media_type=media_type)
            return self._attachment(), {'kind': 'audio', 'duration_ms': 1500}

        with mock.patch.object(reference_media, 'upload_vod_media', fake_upload):
            attachments, registrations, notes = reference_media.resolve_audio_references(
                object(), [{'audio_data': payload}], execution_environment='cloud')
        self.assertEqual(captured['raw'], WAV_BYTES)
        self.assertEqual(captured['filename'], 'reference.wav')
        self.assertEqual(captured['media_type'], 'audio')
        self.assertEqual(len(attachments), 1)
        self.assertEqual(registrations[0]['kind'], 'audio')
        self.assertIn('@音频1', notes[0])

    def test_audio_url_downloads_then_uploads(self):
        def fake_upload(_client, raw, filename, _content_type, _media_type):
            return self._attachment(), {'kind': 'audio', 'duration_ms': 1000}

        with mock.patch.object(
                reference_media, '_download_reference_media',
                return_value=(WAV_BYTES, 'audio/wav')), \
                mock.patch.object(reference_media, 'upload_vod_media', fake_upload):
            attachments, registrations, notes = reference_media.resolve_audio_references(
                object(), [{'audio_url': 'https://example.test/voice.wav'}],
                execution_environment='cloud')
        self.assertEqual(len(attachments), 1)
        self.assertEqual(len(registrations), 1)
        self.assertIn('@音频1', notes[0])

    def test_audio_url_note_carries_download_link(self):
        # 纯提示词通用 agent 读不到 VOD 附件句柄；audio_url 本就有公网直链，
        # 指引里必须带上直链 + 下载动作，agent 才能自取参考音频。
        def fake_upload(_client, raw, filename, _content_type, _media_type):
            return self._attachment(), {'kind': 'audio', 'duration_ms': 1000}

        with mock.patch.object(
                reference_media, '_download_reference_media',
                return_value=(WAV_BYTES, 'audio/wav')), \
                mock.patch.object(reference_media, 'upload_vod_media', fake_upload):
            _, _, notes = reference_media.resolve_audio_references(
                object(), [{'audio_url': 'https://example.test/voice.wav'}],
                execution_environment='cloud')
        self.assertIn('https://example.test/voice.wav', notes[0])
        self.assertIn('@音频1', notes[0])

    def test_audio_data_note_has_no_download_link(self):
        import base64
        payload = base64.b64encode(WAV_BYTES).decode('ascii')

        def fake_upload(_client, raw, filename, _content_type, _media_type):
            return self._attachment(), {'kind': 'audio', 'duration_ms': 1000}

        with mock.patch.object(reference_media, 'upload_vod_media', fake_upload):
            _, _, notes = reference_media.resolve_audio_references(
                object(), [{'audio_data': payload}], execution_environment='cloud')
        self.assertNotIn('http', notes[0])

    def test_reference_constraints(self):
        with self.assertRaisesRegex(media.DoubaoError, 'at most 3'):
            reference_media.resolve_audio_references(
                object(), [{'speaker': 'a'}] * 4)
        with self.assertRaisesRegex(media.DoubaoError, 'exactly one'):
            reference_media.resolve_audio_references(
                object(), [{'speaker': 'a', 'audio_url': 'https://example.test/a.wav'}])
        with self.assertRaisesRegex(media.DoubaoError, 'Base64'):
            reference_media.resolve_audio_references(
                object(), [{'audio_data': 'not base64 !!'}])
        with self.assertRaisesRegex(media.DoubaoError, 'wav, mp3, pcm, or ogg_opus'):
            reference_media.resolve_audio_references(
                object(), [{'audio_data': 'R0lGODlh'}])

    def test_reference_audio_longer_than_30s_is_rejected(self):
        import base64
        payload = base64.b64encode(WAV_BYTES).decode('ascii')

        def fake_upload(_client, _raw, _filename, _content_type, _media_type):
            return self._attachment(), {'kind': 'audio', 'duration_ms': 31000}

        with mock.patch.object(reference_media, 'upload_vod_media', fake_upload):
            with self.assertRaisesRegex(media.DoubaoError, '30 seconds'):
                reference_media.resolve_audio_references(
                    object(), [{'audio_data': payload}], execution_environment='cloud')


def _make_wav(seconds=1, rate=8000):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b'\x00\x00' * int(rate * seconds))
    return buf.getvalue()


def _make_mp3(frames=40):
    # MPEG1 Layer III, 128kbps, 44100Hz, no padding -> 417 bytes/frame.
    frame = b'\xff\xfb\x90\x00' + b'\x00' * 413
    return frame * frames


class _LocalClient:
    def __init__(self, root):
        from types import SimpleNamespace
        self.config = SimpleNamespace(tool_workspace_root=str(root))


class AudioLocalAttachment(unittest.TestCase):
    def test_build_local_file_attachment_shape_and_bytes(self):
        with tempfile.TemporaryDirectory() as root:
            raw = _make_wav()
            attachment, abs_path = reference_media.build_local_file_attachment(
                raw, 'voice.wav', root)
            self.assertEqual(Path(abs_path).read_bytes(), raw)
        self.assertEqual(attachment['type'], 8)
        self.assertEqual(attachment['upload_status'], 1)
        self.assertEqual(attachment['progress'], 100)
        self.assertNotIn('media', attachment)
        local_item = attachment['local_item']
        self.assertEqual(local_item['name'], 'voice.wav')
        self.assertEqual(local_item['file_type'], 1)
        self.assertEqual(local_item['abs_path'], abs_path)
        self.assertEqual(Path(abs_path).name, 'voice.wav')

    def test_audio_duration_ms_wav(self):
        self.assertEqual(
            reference_media._audio_duration_ms(_make_wav(seconds=2), 'wav'), 2000)

    def test_audio_duration_ms_mp3(self):
        ms = reference_media._audio_duration_ms(_make_mp3(40), 'mp3')
        self.assertEqual(ms, round(40 * 1152 / 44100 * 1000))

    def test_audio_duration_ms_unparseable_is_zero(self):
        self.assertEqual(reference_media._audio_duration_ms(WAV_BYTES, 'wav'), 0)
        self.assertEqual(reference_media._audio_duration_ms(b'garbage', 'pcm'), 0)

    def test_local_audio_data_becomes_type8_without_upload(self):
        import base64
        payload = base64.b64encode(_make_wav()).decode('ascii')
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(
                    reference_media, 'upload_vod_media',
                    side_effect=AssertionError('local must not upload to VOD')):
                attachments, registrations, notes = \
                    reference_media.resolve_audio_references(
                        _LocalClient(root), [{'audio_data': payload}])
            self.assertTrue(
                Path(attachments[0]['local_item']['abs_path']).exists())
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0]['type'], 8)
        self.assertEqual(registrations, [])
        self.assertIn('@音频1', notes[0])
        self.assertIn('本地文件附件', notes[0])

    def test_local_audio_url_note_has_no_download_link(self):
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(
                    reference_media, '_download_reference_media',
                    return_value=(_make_wav(), 'audio/wav')), \
                    mock.patch.object(
                        reference_media, 'upload_vod_media',
                        side_effect=AssertionError('local must not upload to VOD')):
                attachments, registrations, notes = \
                    reference_media.resolve_audio_references(
                        _LocalClient(root),
                        [{'audio_url': 'https://example.test/voice.wav'}])
        self.assertEqual(attachments[0]['type'], 8)
        self.assertEqual(registrations, [])
        self.assertNotIn('http', notes[0])
        self.assertIn('本地文件附件', notes[0])

    def test_local_audio_longer_than_30s_is_rejected(self):
        import base64
        payload = base64.b64encode(_make_wav(seconds=31)).decode('ascii')
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(
                    reference_media, 'upload_vod_media',
                    side_effect=AssertionError('local must not upload to VOD')):
                with self.assertRaisesRegex(media.DoubaoError, '30 seconds'):
                    reference_media.resolve_audio_references(
                        _LocalClient(root), [{'audio_data': payload}])

    def test_video_task_audio_reference_local_is_type8_no_registration(self):
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(
                    reference_media, '_download_reference_media',
                    return_value=(_make_wav(), 'audio/wav')), \
                    mock.patch.object(
                        reference_media, 'upload_vod_media',
                        side_effect=AssertionError('local audio must not use VOD')):
                attachments, registrations = reference_media.resolve_reference_media(
                    _LocalClient(root),
                    [{'media_type': 'audio', 'url': 'https://example.test/v.wav'}])
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0]['type'], 8)
        self.assertEqual(registrations, [])

    def test_build_request_accepts_type8_local_attachment(self):
        attachment = {
            'type': 8, 'identifier': 'id-1',
            'local_item': {'name': 'v.wav', 'abs_path': '/tmp/v.wav', 'file_type': 1},
            'upload_status': 1,
        }
        body = media.build_request(
            'audio', '克隆音色', {'reference_images': [attachment]}, SKILL_TEMPLATE)
        block = body['messages'][0]['content_block'][0]
        self.assertEqual(block['block_type'], 10052)
        self.assertEqual(
            block['content']['attachment_block']['attachments'][0]['type'], 8)

    def test_build_request_rejects_type8_without_abs_path(self):
        attachment = {
            'type': 8, 'identifier': 'id-1',
            'local_item': {'name': 'v.wav', 'abs_path': '', 'file_type': 1},
            'upload_status': 1,
        }
        with self.assertRaises(media.DoubaoError):
            media.build_request(
                'audio', '克隆音色', {'reference_images': [attachment]}, SKILL_TEMPLATE)


if __name__ == '__main__':
    unittest.main()
