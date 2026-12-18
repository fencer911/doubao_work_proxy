import importlib.util
import os
from pathlib import Path
import sys
import unittest

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
spec = importlib.util.spec_from_file_location('video_reference_capability', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)

from doubao_proxy.errors import DoubaoError  # noqa: E402
from doubao_proxy.protocol import (  # noqa: E402
    reference_video_duration_seconds,
    resolve_auto_video_duration,
    validate_video_reference_capability,
    video_model_supports_audio_only_reference,
)


def media_item(media_type, role=None):
    return {'media_type': media_type, 'role': role or 'reference_' + media_type, 'url': 'asset://asset-20261024153536-ref'}


class VideoReferenceCapability(unittest.TestCase):
    def test_seedance_25_is_detected(self):
        for model in ('seedance_2.5', 'doubao-seedance-2-5', 'seedance_2.5_pro'):
            self.assertTrue(video_model_supports_audio_only_reference(model))
        for model in ('seedance_2.0', 'doubao-seedance-2-0-fast', 'seedance_2.0_mini', ''):
            self.assertFalse(video_model_supports_audio_only_reference(model))

    def test_seedance_20_rejects_audio_only(self):
        for model in ('seedance_2.0', 'doubao-seedance-2-0', 'seedance_2.0_fast', 'seedance_2.0_mini'):
            with self.assertRaises(DoubaoError) as ctx:
                validate_video_reference_capability(model, [media_item('audio')])
            self.assertIn('audio-only reference is supported by Seedance 2.5 only', str(ctx.exception))

    def test_seedance_25_allows_audio_only(self):
        validate_video_reference_capability('seedance_2.5', [media_item('audio')])
        validate_video_reference_capability('doubao-seedance-2-5', [media_item('audio')])

    def test_seedance_20_allows_audio_with_visual_reference(self):
        validate_video_reference_capability('seedance_2.0', [media_item('audio'), media_item('image')])
        validate_video_reference_capability('seedance_2.0', [media_item('audio'), media_item('video', 'reference_video')])
        validate_video_reference_capability('seedance_2.0', [media_item('audio')], [{'type': 1}])

    def test_requests_without_audio_are_left_alone(self):
        validate_video_reference_capability('seedance_2.0', [media_item('image')])
        validate_video_reference_capability('seedance_2.0', [media_item('video', 'reference_video')])
        validate_video_reference_capability('seedance_2.0', None)
        validate_video_reference_capability('seedance_2.0', 'not-a-list')


def video_registration(duration_ms, kind='video'):
    return {'kind': kind, 'duration_ms': duration_ms, 'uri': f'vod://space/{kind}'}


class AutoVideoDuration(unittest.TestCase):
    def test_smart_duration_matches_first_reference_video(self):
        body = {'duration': -1}
        resolve_auto_video_duration(
            body,
            [video_registration(8060, 'audio'), video_registration(8060)],
        )
        self.assertEqual(body['duration'], 8)

    def test_marker_matches_reference_video(self):
        body = {}
        resolve_auto_video_duration(body, [video_registration(5990)], True)
        self.assertEqual(body['duration'], 6)

    def test_short_reference_video_clamps_to_minimum(self):
        body = {'duration': -1}
        resolve_auto_video_duration(body, [video_registration(1200)])
        self.assertEqual(body['duration'], 4)

    def test_long_reference_video_clamps_to_maximum(self):
        body = {'duration': -1}
        resolve_auto_video_duration(body, [video_registration(45000)])
        self.assertEqual(body['duration'], 30)

    def test_smart_duration_without_video_leaves_model_choice(self):
        body = {'duration': -1}
        resolve_auto_video_duration(body, [video_registration(8060, 'audio'), {'kind': 'video'}])
        self.assertNotIn('duration', body)

    def test_explicit_duration_wins_over_marker(self):
        body = {'duration': 12}
        resolve_auto_video_duration(body, [video_registration(8060)], True)
        self.assertEqual(body['duration'], 12)

    def test_missing_duration_without_marker_is_untouched(self):
        body = {}
        resolve_auto_video_duration(body, [video_registration(8060)])
        self.assertNotIn('duration', body)

    def test_reference_video_duration_skips_invalid_entries(self):
        self.assertIsNone(reference_video_duration_seconds(None))
        self.assertIsNone(reference_video_duration_seconds([{'kind': 'video', 'duration_ms': 0}]))
        self.assertIsNone(reference_video_duration_seconds([{'kind': 'video', 'duration_ms': 'bad'}]))


if __name__ == '__main__':
    unittest.main()
