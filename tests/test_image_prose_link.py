"""生图短链交付回归：对齐视频已有的 prose_link 降级。

2026-11-23 实测：本地执行环境下生图产物只以 `aka.doubaocdn.com/s/...` 出现在
链路/执行 agent 正文里，没有 canvas `creation.image.key`。适配器在
`_apply_media_preference` 里等满 120s（50 次轮询）后仍判
`ORIGINAL_MEDIA_UNAVAILABLE`，并且把已经拿到的图片 URL 清空，网关只能回 502
换号——而豆包 Work 里图早就生成好了。

这里覆盖四件事：
1. 链路扫到的图片短链在缺少原始身份时也能交付（且不再空转 120s）；
2. 参考图回显短链不会被当成产物交付；
3. 执行 agent 正文里的产物短链（落在 `rc_gen_image` 下）可以交付；
4. canvas 原始身份在宽限期内补上时，仍然优先走原始资源。
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from doubao_proxy.client import DoubaoClient  # noqa: E402

# 就绪的成片短链与参考图回显短链（2026-11-23 两次真实请求里出现过的形态）。
GENERATED_SHORT_LINK = "https://aka.doubaocdn.com/s/KsoleoqE8Z"
REFERENCE_SHORT_LINK = "https://aka.doubaocdn.com/s/G6YY3mzI3r"
GENERATED_FINAL_URL = (
    "https://p26-flow-imagex-sign.byteimg.com/tos-cn-i-a9rns2rl98/"
    "rc_gen_image/fae5f77f1dbe48fcbdfd1ab034eab117.jpeg"
)
REFERENCE_FINAL_URL = (
    "https://p26-flow-imagex-sign.byteimg.com/tos-cn-i-a9rns2rl98/"
    "52b77c95089b41209b38972007bd5393.jpg"
)


class _ProbeResponse:
    """伪装 urlopen 的返回：只暴露 Content-Type 与跟随后落点。"""

    def __init__(self, content_type: str, url: str) -> None:
        self.headers = {"Content-Type": content_type}
        self._url = url

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "_ProbeResponse":
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _client(result: dict, conversation: str = "conversation") -> DoubaoClient:
    client = object.__new__(DoubaoClient)
    client.config = SimpleNamespace(
        generation_mode="protocol", tool_local_enabled=False, timeout=30)
    client._chat_watchers = []
    client._active_result = result
    client._active_conversation_id = conversation
    client._pull_chain = lambda conversation_id: {"messages": []}  # type: ignore[method-assign]
    return client


def _result(**overrides) -> dict:
    result = {
        "urls": [], "media_urls": [], "video_urls": [], "audio_urls": [],
        "media_ids": [], "texts": [], "errors": [], "events": {},
        "conversation_id": "conversation", "kind": "image",
        "finished": True, "status": "succeeded",
    }
    result.update(overrides)
    return result


class ImageProseLinkTest(unittest.TestCase):
    def test_chain_short_link_delivers_without_canvas_identity(self) -> None:
        result = _result(urls=[GENERATED_SHORT_LINK], media_urls=[GENERATED_SHORT_LINK])
        client = _client(result)
        started = time.monotonic()
        with patch.dict(os.environ, {"DOUBAO_IMAGE_PROSE_GRACE": "0"}), patch(
            "doubao_proxy.client.reference_media.urlopen",
            lambda *args, **kwargs: _ProbeResponse("image/jpeg", GENERATED_FINAL_URL),
        ):
            out = client._apply_media_preference(
                "image", result, {"watermark": False}, deadline=time.monotonic() + 60)

        self.assertEqual(out["status"], "succeeded")
        self.assertEqual(out["media_urls"], [GENERATED_SHORT_LINK])
        self.assertEqual(out["urls"], [GENERATED_SHORT_LINK])
        self.assertEqual(out["media_source"], "prose_link")
        self.assertEqual(out["errors"], [])
        # 关键回归：不再空转 `DOUBAO_ORIGINAL_WAIT_SECONDS`(120s) 才失败。
        self.assertLess(time.monotonic() - started, 5)

    def test_reference_echo_short_link_is_not_delivered(self) -> None:
        # 参考图回显只出现在执行 agent 正文里（不在 media_urls），落到 tos 原图路径。
        result = _result(_agent_outputs=["参考图：%s" % REFERENCE_SHORT_LINK])
        client = _client(result)
        with patch.dict(os.environ, {"DOUBAO_IMAGE_PROSE_GRACE": "0"}), patch(
            "doubao_proxy.client.reference_media.urlopen",
            lambda *args, **kwargs: _ProbeResponse("image/jpeg", REFERENCE_FINAL_URL),
        ):
            out = client._apply_media_preference(
                "image", result, {"watermark": False}, deadline=time.monotonic() + 60)

        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["errors"][0]["code"], "ORIGINAL_MEDIA_UNAVAILABLE")
        self.assertEqual(out["media_urls"], [])
        self.assertEqual(out["urls"], [])

    def test_agent_generated_short_link_is_delivered(self) -> None:
        # 链路一条 URL 都没有时，执行 agent 正文里落在 rc_gen_image 下的短链是产物。
        result = _result(_agent_outputs=["已完成图片生成 %s" % GENERATED_SHORT_LINK])
        client = _client(result)
        with patch.dict(os.environ, {"DOUBAO_IMAGE_PROSE_GRACE": "0"}), patch(
            "doubao_proxy.client.reference_media.urlopen",
            lambda *args, **kwargs: _ProbeResponse("image/jpeg", GENERATED_FINAL_URL),
        ):
            out = client._apply_media_preference(
                "image", result, {"watermark": False}, deadline=time.monotonic() + 60)

        self.assertEqual(out["status"], "succeeded")
        self.assertEqual(out["media_urls"], [GENERATED_SHORT_LINK])
        self.assertEqual(out["media_source"], "prose_link")

    def test_non_image_short_link_is_rejected(self) -> None:
        # 短链 resolve 出来不是图片（比如误贴的其它文件）时不交付。
        result = _result(urls=[GENERATED_SHORT_LINK], media_urls=[GENERATED_SHORT_LINK])
        client = _client(result)
        with patch.dict(os.environ, {"DOUBAO_IMAGE_PROSE_GRACE": "0"}), patch(
            "doubao_proxy.client.reference_media.urlopen",
            lambda *args, **kwargs: _ProbeResponse(
                "application/octet-stream", GENERATED_SHORT_LINK),
        ):
            out = client._apply_media_preference(
                "image", result, {"watermark": False}, deadline=time.monotonic() + 60)

        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["media_urls"], [])

    def test_canvas_identity_within_grace_wins(self) -> None:
        result = _result(urls=[GENERATED_SHORT_LINK], media_urls=[GENERATED_SHORT_LINK])
        client = _client(result)
        pulls: list[str] = []

        def pull(conversation_id: str) -> dict:
            pulls.append(conversation_id)
            if len(pulls) == 1:
                return {"messages": []}
            return {"creation": {"image": {
                "key": "generated-image",
                "image_ori_raw": {"url": "https://image.test/raw.png"},
            }}}

        client._pull_chain = pull  # type: ignore[method-assign]
        with patch.dict(os.environ, {
            "DOUBAO_IMAGE_PROSE_GRACE": "5",
            "DOUBAO_ORIGINAL_POLL_SECONDS": "0.05",
        }), patch(
            "doubao_proxy.client.reference_media.urlopen",
            lambda *args, **kwargs: _ProbeResponse("image/jpeg", GENERATED_FINAL_URL),
        ):
            out = client._apply_media_preference(
                "image", result, {"watermark": False}, deadline=time.monotonic() + 30)

        self.assertEqual(out["status"], "succeeded")
        self.assertEqual(out["media_source"], "canvas_original")
        self.assertEqual(out["media_urls"], ["https://image.test/raw.png"])
        self.assertGreaterEqual(len(pulls), 2)

    def test_video_without_identity_still_fails(self) -> None:
        # 图片的降级不能顺手放过视频：视频没有原始身份、也没有 prose_link 时照旧判失败。
        result = _result(
            kind="video",
            video_urls=["https://video.test/watermark.mp4"],
            media_urls=["https://video.test/watermark.mp4"],
            urls=["https://video.test/watermark.mp4"],
        )
        client = _client(result)
        with patch.dict(os.environ, {
            "DOUBAO_ORIGINAL_WAIT_SECONDS": "0.2",
            "DOUBAO_ORIGINAL_POLL_SECONDS": "0.05",
        }):
            out = client._apply_media_preference("video", result, {"watermark": False})

        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["video_urls"], [])
        self.assertEqual(out["errors"][0]["code"], "ORIGINAL_MEDIA_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
