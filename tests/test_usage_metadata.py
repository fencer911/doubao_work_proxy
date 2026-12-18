import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
spec = importlib.util.spec_from_file_location('usage_metadata', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)


def result():
    return dict(urls=[], media_urls=[], video_urls=[], media_ids=[], texts=[], errors=[], events={})


def message(usage='17.95 点', model='Seedance 2.0 Fast'):
    ext = {}
    if usage is not None:
        ext['commerce_usage_data_v1'] = json.dumps({
            'summary': {'label': '消耗', 'value': usage},
        })
    if model is not None:
        ext['commerce_model_data_v1'] = json.dumps({
            'items': [{'label': '模型', 'value': model}],
            'tracking_params': {'feature_keys': ['doubao_create_video']},
        })
    return {'message_id': 'm1', 'ext': ext}


class UsageMetadata(unittest.TestCase):
    def test_extracts_points_and_model_from_json_string_ext(self):
        r = result()
        media._scan_result(message(), r)
        self.assertEqual(r['upstream_points'], 17.95)
        self.assertEqual(r['upstream_work_model'], 'Seedance 2.0 Fast')

    def test_keeps_largest_points_across_chain_messages(self):
        r = result()
        media._scan_result(
            {'messages': [message('5 点'), message('12.5 点'), message('0 点')]},
            r,
        )
        self.assertEqual(r['upstream_points'], 12.5)

    def test_ignores_missing_or_malformed_usage(self):
        r = result()
        media._scan_result(message(usage=None, model=None), r)
        self.assertNotIn('upstream_points', r)
        self.assertNotIn('upstream_work_model', r)
        media._scan_result({'commerce_usage_data_v1': 'not-json'}, r)
        self.assertNotIn('upstream_points', r)

    def test_accepts_object_ext(self):
        r = result()
        media._scan_result({'commerce_usage_data_v1': {'summary': {'value': '3 点'}}}, r)
        self.assertEqual(r['upstream_points'], 3)


if __name__ == '__main__':
    unittest.main()