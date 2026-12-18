"""收尾（finalize）预算：生成预算用完之后，收尾只剩 DOUBAO_FINALIZE_TIMEOUT。

以前收尾完全在预算之外（下载 + ffmpeg 最长 600s + 抽帧 + 素材上传）：网关先超时、
适配器还在转码，客户端拿不到已经生成好的片子。现在每一步都取
min(步骤默认超时, 剩余预算)，预算不足就降级保留上游原链并标记 finalize_degraded。
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from doubao_proxy.transcode import (  # noqa: E402
    _FinalizeBudget,
    _FinalizeBudgetExceeded,
    finalize_video,
)


class FinalizeBudgetTest(unittest.TestCase):
    def test_step_timeout_raises_when_budget_is_gone(self):
        budget = _FinalizeBudget(0)
        with self.assertRaises(_FinalizeBudgetExceeded):
            budget.step_timeout(600)

    def test_step_timeout_never_exceeds_remaining_budget(self):
        budget = _FinalizeBudget(30)
        self.assertLessEqual(budget.step_timeout(600), 30)
        # 剩余预算比步骤默认值大时，仍按步骤默认值封顶。
        self.assertEqual(_FinalizeBudget(600).step_timeout(120), 120)

    def test_finalize_degrades_instead_of_blocking_when_budget_exhausted(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = SimpleNamespace(
                transcode_download_dir=tmp,
                transcode_download_base_url="https://files.test",
                transcode_upload_asset=False,
                finalize_timeout=0.0,
            )
            result = {
                "status": "succeeded",
                "video_urls": ["https://media.test/v.mp4"],
            }
            # output_format=mov 必须下载换容器，因此会走到下载这一步。
            finalize_video(config, {"output_format": "mov"}, result)

            # 关键不变量：成片 URL 保持可交付，响应不被收尾拖住。
            self.assertEqual(result["video_urls"], ["https://media.test/v.mp4"])
            marker = result.get("doubao_work_compatibility") or {}
            self.assertIn("finalize_degraded", marker)

    def test_failed_generation_is_not_finalized(self):
        result = {"status": "failed", "video_urls": []}
        finalize_video(SimpleNamespace(finalize_timeout=180.0), {}, result)
        self.assertEqual(result, {"status": "failed", "video_urls": []})


if __name__ == "__main__":
    unittest.main()
