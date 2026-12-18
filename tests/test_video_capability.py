import importlib.util
import os
from pathlib import Path
import sys
import unittest

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
spec = importlib.util.spec_from_file_location('video_capability', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)

from doubao_proxy.errors import DoubaoError  # noqa: E402
from doubao_proxy.protocol import validate_video_capability  # noqa: E402


class VideoCapability(unittest.TestCase):
    def test_all_tiers_accepted_for_every_model(self):
        # 上游原生只出 720p，其余档位由适配器提示词重建，模型上限不再拦截。
        for model in ('seedance_2.0', 'seedance_2.0_fast', 'seedance_2.5', '',
                      'some_custom_video_model'):
            for resolution in ('480p', '720p', '1080p', '1k', '2k', '4k'):
                with self.subTest(model=model, resolution=resolution):
                    validate_video_capability(
                        {'model': model, 'resolution': resolution})

    def test_invalid_resolution_tier_is_rejected(self):
        for model in ('seedance_2.0', 'seedance_2.0_fast', ''):
            for resolution in ('500p', '360p', '8k'):
                with self.assertRaises(DoubaoError) as ctx:
                    validate_video_capability({'model': model, 'resolution': resolution})
                self.assertIn('480p, 720p, 1080p, 1k, 2k, or 4k', str(ctx.exception))
                self.assertIn(resolution, str(ctx.exception))

    def test_resolution_case_is_normalized(self):
        validate_video_capability({'model': 'seedance_2.0', 'resolution': '2K'})
        validate_video_capability({'model': 'seedance_2.0_fast', 'resolution': '720P'})
        validate_video_capability({'model': 'seedance_2.0', 'resolution': ''})


if __name__ == '__main__':
    unittest.main()
