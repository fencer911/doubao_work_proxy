"""媒体产物收割：就绪判定、无水印原始资源、短链探测与链上媒体合并。

`MediaMixin` 依赖宿主（`DoubaoClient`）提供：`config`、`_pull_chain`、
`_post_json`、`_answer_chain_interactions`、`_raise_on_media_refusal`、
`_stream_confirmation_reply`、`_stop_chat_watchers`、`play_info`、
`_active_tool_runtime`、`_reference_ids`。
"""
from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlsplit
from urllib.request import Request

from . import reference_media
from .constants import AUDIO_PATH_RE, URL_RE, VIDEO_PATH_RE
from .errors import (
    DoubaoError,
    DoubaoMediaNoDeliveryError,
    DoubaoTimeoutError,
    OriginalMediaPending,
)
from .interaction import (
    EXECUTION_ENVIRONMENT_LOCAL,
    _media_interaction_key,
    _media_interaction_reply,
)
from .logutil import _log, _log_value
from .sse import _canvas_dimension, _original_video_url, _scan_result
from .util import _add_unique

# 工具只把成片写成无扩展名短链塞进助手正文时，链路里没有任何媒体字段，
# 只能按已知 CDN 域名探测；范围收紧到 Doubao CDN，避免把参考素材/外链当产物。
# 视频与图片共用这一套短链（`aka.doubaocdn.com/s/...`），只有协议不同。
_SHORT_LINK_HOST_RE = re.compile(r"(?:^|\.)doubaocdn\.com$", re.I)
_PROSE_URL_RE = re.compile(r"https?://[^\s<>\"'`）)】」]+", re.I)
_PROSE_PROBE_LIMIT = 3
_PROSE_PROBE_RETRY_SECONDS = 60.0
# 短链 302 之后的落点：AI 出图在 `.../rc_gen_image/<uuid>.jpeg` 下，用户上传的
# 参考图是 `.../<uuid>.jpg`（2026-11-23 实测）。只在甄别「执行 agent 正文里的
# 短链」时用：产物还是参考图回显，靠这个路径区分。
_GENERATED_IMAGE_PATH_RE = re.compile(r"/rc_gen_image/", re.I)
# 原始资源身份（creation/vid）晚于首个媒体 URL 出现时，等多久再判失败。
# 只有在 _apply_media_preference 这一层兜底等待时生效；正常轮询由生成总时限控制。
_ORIGINAL_MEDIA_POLL_SECONDS = 2.0
# general task 已 FINISH（心跳 status=2）但链路还没产物：链路落库比心跳滞后，
# 留一点余量；但不能再按剩余预算空转到 DOUBAO_TIMEOUT（线上实测 FINISH 之后
# 又轮询 593 次、白等 1186s 才报 504）。
_DEFAULT_AGENT_FINISH_GRACE_SECONDS = 90.0
# 图片没有 canvas 原始身份（沙箱直接出图，只回执行 agent 短链）时，等原始身份
# 的宽限期。视频那套 120s 对图片没意义：2026-11-23 两个任务各空转 120s，最后
# 仍判 ORIGINAL_MEDIA_UNAVAILABLE，把网关每跳预算白白吃掉。
_DEFAULT_PROSE_IMAGE_GRACE_SECONDS = 15.0


def _agent_finish_grace_seconds() -> float:
    raw = os.environ.get("DOUBAO_AGENT_FINISH_GRACE", "").strip()
    if raw:
        try:
            value = float(raw)
            if value >= 0:
                return value
        except ValueError:
            pass
    return _DEFAULT_AGENT_FINISH_GRACE_SECONDS


def _no_delivery_text_tail(result: dict[str, Any], tail: int = 240) -> tuple[int, str]:
    """FINISH 无产物时把端侧最后说的话带进日志。

    否则线上只看到 `media_not_delivered`，没法判断是「端侧明确拒绝」还是
    「任务结束了但链路没落库」，也就无法反推拒绝特征要不要补。
    """
    text = str(result.get("stream_text") or "")
    if not text:
        text = "".join(
            str(item).strip() for item in (result.get("texts") or []) if str(item).strip()
        )
    return len(text), _log_value(text[-tail:], tail + 20)


def _original_media_wait_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("DOUBAO_ORIGINAL_WAIT_SECONDS", "120") or 0))
    except ValueError:
        return 120.0


def _original_media_poll_seconds() -> float:
    try:
        return max(0.05, float(os.environ.get("DOUBAO_ORIGINAL_POLL_SECONDS", "2") or 2))
    except ValueError:
        return _ORIGINAL_MEDIA_POLL_SECONDS


def _prose_image_grace_seconds() -> float:
    """图片短链交付前，留给 canvas 原始身份（`creation.image.key`）的宽限期。

    图片产物常常是沙箱/mediakit 直接出图，链路只回一条 `aka.doubaocdn.com`
    短链、永远没有 creation key；等满视频那套 120s 只会白烧网关预算。
    """
    raw = os.environ.get("DOUBAO_IMAGE_PROSE_GRACE", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return _DEFAULT_PROSE_IMAGE_GRACE_SECONDS


def _agent_link_grace_seconds() -> float:
    """执行子 agent 交出成片短链后，再等多久让原始身份（vid）补上。

    云端跑没有本地 sandbox 时，工具只把成片写成 `aka.doubaocdn.com/s/...`
    短链放进执行 agent 的正文/轨迹，链路里始终没有 creation/vid；这时短链
    就是唯一产物。留一段宽限只为让宿主链路偶尔先到一步的 vid 覆盖掉短链。
    """
    try:
        return max(0.0, float(os.environ.get("DOUBAO_AGENT_LINK_GRACE_SECONDS", "30") or 0))
    except ValueError:
        return 30.0


def _media_baseline(result: dict[str, Any]) -> dict[str, set[str]]:
    """本轮已交付媒体的身份快照（原始 key/vid、媒体 id、URL、本地文件）。

    超分重建在同一个会话里再生成一次，链路会把上一轮的 720p 基片一并回放；
    用这份快照把旧媒体排除在「重建完成」判定之外。
    """
    identities: set[str] = set()
    for item in result.get("_video_assets") or []:
        if isinstance(item, dict):
            identities.add(str(item.get("vid") or ""))
    for item in result.get("_original_assets") or []:
        if isinstance(item, dict):
            identities.add(str(item.get("key") or ""))
    identities.update(str(item) for item in result.get("media_ids") or [])
    identities.discard("")
    return {
        "identities": identities,
        "urls": {str(item) for item in result.get("video_urls") or []},
        "finished": {str(item) for item in result.get("_finished_video_urls") or []},
        "files": {str(item) for item in result.get("local_files") or []},
    }


def _drop_baseline_media(result: dict[str, Any], baseline: dict[str, set[str]]) -> None:
    """只保留基线之后的新媒体，避免基片和重建片一起回给网关。"""
    identities = baseline.get("identities") or set()
    urls = baseline.get("urls") or set()
    files = baseline.get("files") or set()
    result["_original_assets"] = [
        item for item in result.get("_original_assets") or []
        if str(item.get("key") or "") not in identities
    ]
    result["_video_assets"] = [
        item for item in result.get("_video_assets") or []
        if str(item.get("vid") or "") not in identities
    ]
    result["media_ids"] = [
        item for item in result.get("media_ids") or []
        if str(item) not in identities
    ]
    for key in ("urls", "media_urls", "video_urls"):
        result[key] = [
            item for item in result.get(key) or [] if str(item) not in urls
        ]
    result["local_files"] = [
        item for item in result.get("local_files") or [] if str(item) not in files
    ]
    finished = baseline.get("finished") or set()
    result["_finished_video_urls"] = [
        item for item in result.get("_finished_video_urls") or []
        if str(item) not in finished
    ]
    result.pop("play_info", None)


def _prose_video_candidates(
    result: dict[str, Any], extra_texts: list[str] | None = None
) -> list[str]:
    """从助手正文（链路 texts / 实时流 / 调用方追加的文本）里挑出可探测的短片短链。"""
    texts = [str(result.get("stream_text") or "")]
    texts.extend(str(item) for item in (result.get("texts") or []) if isinstance(item, str))
    texts.extend(str(item) for item in (extra_texts or []) if isinstance(item, str))
    found: list[str] = []
    for text in texts:
        for match in _PROSE_URL_RE.finditer(text):
            url = match.group(0).rstrip(".,;:!?，。；：！？、")
            if url in found:
                continue
            host = (urlsplit(url).hostname or "").lower()
            if _SHORT_LINK_HOST_RE.search(host):
                found.append(url)
    return found


def _short_link_candidates(urls: Iterable[Any]) -> list[str]:
    """把一批 URL 里属于 Doubao CDN 的短链按出现顺序挑出来。"""
    found: list[str] = []
    for url in urls or []:
        text = str(url or "").strip()
        if not text or text in found:
            continue
        host = (urlsplit(text).hostname or "").lower()
        if _SHORT_LINK_HOST_RE.search(host):
            found.append(text)
    return found


def _prose_image_candidates(result: dict[str, Any]) -> list[str]:
    """本轮可能是产物的图片短链。

    优先用链路结构化字段扫出来的 `media_urls`（已经过 media 键路径过滤，
    参考图回显不会进来）；其次才是执行 agent 正文/轨迹里的短链——那里面混着
    参考图回显，探测时要再甄别一次。
    """
    candidates = _short_link_candidates(result.get("media_urls") or [])
    for url in _prose_video_candidates(result, result.get("_agent_outputs") or []):
        if url not in candidates:
            candidates.append(url)
    return candidates


class MediaMixin:
    """媒体产物判定与原始资源收割；由 `DoubaoClient` 混入。"""

    @staticmethod
    def _collect_reference_ids(registrations: Iterable[dict[str, Any]]) -> set[str]:
        """本轮参考素材的身份集合，用于把链上回显的参考视频排除在产物之外。"""
        ids: set[str] = set()
        for reg in registrations or []:
            if not isinstance(reg, dict):
                continue
            for key in ("uri", "identifier", "md5", "file_name"):
                value = str(reg.get(key) or "").strip().lower()
                if value:
                    ids.add(value)
            uri = str(reg.get("uri") or "").strip()
            if uri:
                # vod://space/vid 里的 vid 本身也会在链上出现。
                ids.add(uri.rsplit("/", 1)[-1].strip().lower())
        return ids

    def _is_reference_id(self, value: Any) -> bool:
        text = str(value or "").strip().lower()
        if not text:
            return False
        return text in (getattr(self, "_reference_ids", None) or set())

    def _video_identity(
        self, result: dict[str, Any], baseline: dict[str, set[str]] | None = None
    ) -> str:
        """本轮产物可用的原始身份（creation vid 或结构化视频节点的 vid）。"""
        excluded = (baseline or {}).get("identities") or set()
        for asset in result.get("_original_assets", []):
            if asset.get("kind") != "video":
                continue
            key = str(asset.get("key") or "")
            if key and key not in excluded and not self._is_reference_id(key):
                return key
        for item in result.get("_video_assets", []):
            vid = str(item.get("vid") or "")
            if (re.fullmatch(r"v[0-9a-z]{20,80}", vid) and vid not in excluded
                    and not self._is_reference_id(vid)):
                return vid
        return ""

    def _video_ready(
        self,
        result: dict[str, Any],
        require_original: bool,
        baseline: dict[str, set[str]] | None = None,
    ) -> bool:
        """视频是否已可交付。无水印交付优先拿本轮产物的原始身份。

        链上出现任意 video URL（参考素材回显、工具输出里的文本链接）都不代表
        本次生成完成；只有 creation/vid 身份到了才算。例外是执行子 agent 自己
        交出的成片短链（`_agent_outputs`）：云端跑没有本地 sandbox 时链路永远
        不给身份，短链就是唯一产物；宽限期后探测通过即交付，避免整轮超时。

        `baseline` 用于超分重建：上一轮基片的身份 / URL 已视为交付，只有
        基线之后出现的新视频才算重建完成。
        """
        excluded_urls = (baseline or {}).get("urls") or set()
        excluded_files = (baseline or {}).get("files") or set()
        if not require_original:
            return self._resolve_video_media(result, baseline)
        new_files = [
            item for item in result.get("local_files") or []
            if str(item) not in excluded_files
        ]
        if new_files or result.get("media_source") == "prose_link":
            if baseline is None or new_files:
                return self._resolve_video_media(result, baseline)
        identity = self._video_identity(result, baseline)
        if identity:
            return True
        # 只认 agent 输出里的候选，不使用链路里散落的 URL。
        candidates = [
            url for url in _prose_video_candidates(
                {}, result.get("_agent_outputs") or [])
            if url not in excluded_urls
        ]
        if not candidates:
            _log("debug", "media_identity_pending video_urls=%d media_ids=%d video_assets=%d" % (
                len(result.get("video_urls") or []), len(result.get("media_ids") or []),
                len(result.get("_video_assets") or [])))
            return False
        since = result.get("_agent_link_seen_at")
        if not isinstance(since, (int, float)):
            result["_agent_link_seen_at"] = time.monotonic()
            _log("info", "media_agent_link_seen candidates=%d first=%s" % (
                len(candidates), _log_value(candidates[0], 160)))
            return False
        if time.monotonic() - since < _agent_link_grace_seconds():
            return False
        if self._probe_prose_video_links(result, candidates, baseline):
            _log("info", "media_agent_link_delivery waited=%.0fs candidates=%d" % (
                time.monotonic() - since, len(candidates)))
            return True
        return False

    def _resolve_video_media(
        self,
        result: dict[str, Any],
        baseline: dict[str, set[str]] | None = None,
    ) -> bool:
        excluded_urls = (baseline or {}).get("urls") or set()
        excluded_ids = (baseline or {}).get("identities") or set()
        if any(str(url) not in excluded_urls for url in result.get("video_urls") or []):
            return True
        for media_id in result.get("media_ids", []):
            if URL_RE.match(media_id) or str(media_id) in excluded_ids:
                continue
            try:
                play_info = self.play_info(media_id)
            except DoubaoError:
                continue
            _scan_result(play_info, result, "play_info")
            if any(
                str(url) not in excluded_urls for url in result.get("video_urls") or []
            ):
                result["play_info"] = play_info
                return True
        return self._probe_prose_video_links(result, baseline=baseline)

    def _probe_prose_video_links(
        self,
        result: dict[str, Any],
        candidates: list[str] | None = None,
        baseline: dict[str, set[str]] | None = None,
    ) -> bool:
        # 无扩展名短链走不进 video_urls，跟随一次重定向按 Content-Type 归类，
        # 与 _resolve_audio_media 对称。探测结果带时间戳缓存：同一链接失败后
        # 60 秒内不再重试，避免每 2 秒轮询都打一次 CDN。
        excluded_urls = (baseline or {}).get("urls") or set()
        candidates = _prose_video_candidates(result) if candidates is None else candidates
        candidates = [url for url in candidates if url not in excluded_urls]
        if not candidates:
            return False
        cache = result.setdefault("_video_link_probe", {})
        now = time.monotonic()
        probed = 0
        for url in candidates:
            checked = cache.get(url)
            if isinstance(checked, (int, float)) and now - checked < _PROSE_PROBE_RETRY_SECONDS:
                continue
            if probed >= _PROSE_PROBE_LIMIT:
                break
            probed += 1
            cache[url] = now
            if not self._probe_video_url(url):
                continue
            _add_unique(result.setdefault("media_urls", []), url)
            _add_unique(result.setdefault("video_urls", []), url)
            # 短链交付没有任何原始身份可校验，标记出来让就绪判定豁免。
            result["media_source"] = "prose_link"
            _log("info", "media_prose_link video=%s" % _log_value(url, 160))
            return True
        return False

    def _probe_video_url(self, url: str) -> bool:
        request = Request(
            url, headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=0-0"})
        try:
            with reference_media.urlopen(request, timeout=30) as response:
                content_type = (
                    response.headers.get("Content-Type") or ""
                ).split(";", 1)[0].strip().lower()
        except (HTTPError, URLError, OSError, ValueError) as exc:
            _log("debug", "media_prose_probe_unavailable url=%s error=%s" % (
                _log_value(url, 160), _log_value(str(exc), 120)))
            return False
        if not content_type.startswith("video/"):
            _log("debug", "media_prose_probe_rejected url=%s content_type=%s" % (
                _log_value(url, 160), content_type or "unknown"))
            return False
        return True

    def _probe_image_url(self, url: str) -> str:
        """跟随 302 确认是图片，返回最终落点（探测失败返回空串）。

        豆包 CDN 的成片短链没有扩展名，302 的响应本身还是 `application/json`，
        只有跟到落点才看得到 `image/jpeg`。
        """
        request = Request(
            url, headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=0-0"})
        try:
            with reference_media.urlopen(request, timeout=30) as response:
                content_type = (
                    response.headers.get("Content-Type") or ""
                ).split(";", 1)[0].strip().lower()
                getter = getattr(response, "geturl", None)
                final = str(getter() or "") if callable(getter) else ""
        except (HTTPError, URLError, OSError, ValueError) as exc:
            _log("debug", "media_image_probe_unavailable url=%s error=%s" % (
                _log_value(url, 160), _log_value(str(exc), 120)))
            return ""
        if not content_type.startswith("image/"):
            _log("debug", "media_image_probe_rejected url=%s content_type=%s" % (
                _log_value(url, 160), content_type or "unknown"))
            return ""
        return final or url

    def _probe_prose_image_links(self, result: dict[str, Any]) -> bool:
        """图片短链交付：探测通过就把短链当作本轮产物（`media_source=prose_link`）。

        沙箱/mediakit 直接出图时链路没有 `creation.image.key`，短链是唯一产物；
        和视频那套对称，标 prose_link 让 `_apply_media_preference` 豁免原始身份。
        """
        candidates = _prose_image_candidates(result)
        if not candidates:
            return False
        # 链路结构化字段里的短链已经是产物；执行 agent 正文里的还要甄别，
        # 因为同一段文本里混着参考图回显（上传图落在 `tos-cn-i-.../<uuid>.jpg`，
        # 产物落在 `.../rc_gen_image/<uuid>.jpeg`）。
        trusted = set(_short_link_candidates(result.get("media_urls") or []))
        cache = result.setdefault("_image_link_probe", {})
        now = time.monotonic()
        probed = 0
        delivered: list[str] = []
        for url in candidates:
            checked = cache.get(url)
            if isinstance(checked, (int, float)) and now - checked < _PROSE_PROBE_RETRY_SECONDS:
                continue
            if probed >= _PROSE_PROBE_LIMIT:
                break
            probed += 1
            cache[url] = now
            final = self._probe_image_url(url)
            if not final:
                continue
            if url not in trusted and not _GENERATED_IMAGE_PATH_RE.search(
                    urlsplit(final).path):
                _log("debug", "media_image_probe_reference url=%s" % _log_value(url, 160))
                continue
            delivered.append(url)
        if not delivered:
            return False
        result.update(urls=list(delivered), media_urls=list(delivered), local_files=[])
        # 短链交付没有原始身份可校验，标记出来让就绪判定与偏好层豁免。
        result["media_source"] = "prose_link"
        _log("info", "media_prose_link kind=image count=%d first=%s" % (
            len(delivered), _log_value(delivered[0], 160)))
        return True

    def _accept_finished_rebuild_video(
        self, result: dict[str, Any], baseline: dict[str, set[str]] | None
    ) -> bool:
        """超分重建就绪判定：只认基线之后 `is_finish` 富媒体块里的新视频。

        豆包可能不在本轮重新生成，而是在 sandbox 里直接转码：产物只是
        rich_media 的 super_tool 资产（没有 creation/vid），同一条链上还混着
        源片和中间转码文件的 URL。这里只取已落定块里的链接，探测通过后单独
        作为成片交付，避免把中间文件当结果。
        """
        excluded = set((baseline or {}).get("urls") or set())
        excluded |= set((baseline or {}).get("finished") or set())
        candidates = [
            str(url) for url in result.get("_finished_video_urls") or []
            if str(url) not in excluded
        ]
        if not candidates:
            return False
        cache = result.setdefault("_video_link_probe", {})
        now = time.monotonic()
        probed = 0
        for url in candidates:
            checked = cache.get(url)
            if isinstance(checked, (int, float)) and now - checked < _PROSE_PROBE_RETRY_SECONDS:
                continue
            if probed >= _PROSE_PROBE_LIMIT:
                break
            probed += 1
            cache[url] = now
            if not self._probe_video_url(url):
                continue
            result.update(urls=[url], media_urls=[url], video_urls=[url], local_files=[])
            result["media_source"] = "prose_link"
            _log("info", "media_finished_video link=%s" % _log_value(url, 160))
            return True
        return False

    def _resolve_audio_media(self, result: dict[str, Any]) -> bool:
        # Seed Audio delivers short links without a file extension; follow the
        # redirect once and classify by response Content-Type.
        if result.get("audio_urls"):
            return True
        for url in result.get("media_urls", []):
            if not URL_RE.match(url):
                continue
            try:
                with reference_media.urlopen(
                    Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30
                ) as response:
                    content_type = (
                        response.headers.get("Content-Type") or ""
                    ).split(";", 1)[0].strip().lower()
            except (HTTPError, URLError, OSError, ValueError):
                continue
            if content_type.startswith("audio/") or AUDIO_PATH_RE.search(url):
                _add_unique(result.setdefault("audio_urls", []), url)
        return bool(result.get("audio_urls"))

    def _merge_chain_media(
        self,
        conversation_id: str,
        result: dict[str, Any],
        kind: str,
        *,
        answered_interactions: set[str] | None = None,
        deadline: float | None = None,
        require_original: bool = False,
        media_baseline: dict[str, set[str]] | None = None,
        agent_finished_at: float | None = None,
    ) -> dict[str, Any]:
        deadline = deadline if deadline is not None else time.monotonic() + self.config.timeout
        answered = set() if answered_interactions is None else answered_interactions
        latest: dict[str, Any] = {}
        polls = 0
        while time.monotonic() < deadline:
            if self._active_tool_runtime is not None:
                self._active_tool_runtime.raise_if_failed()
            latest = self._pull_chain(conversation_id)
            polls += 1
            # 失败现场复用这份快照（见 failure_info 的 light 采集），
            # 否则 media_not_delivered 失败体里没有任何链路结构。
            self._last_chain = latest
            _scan_result(latest, result, "chain")
            self._raise_on_media_refusal(result, latest)
            self._answer_chain_interactions(latest, answered)
            runtime = self._active_tool_runtime
            if runtime is not None:
                local_files = runtime.downloads_for(conversation_id)
                if local_files:
                    # 工具链已把成片落到本地：这是另一种交付形态，不要求 canvas 身份。
                    result["local_files"] = local_files
                for path in local_files:
                    file_url = Path(path).resolve().as_uri()
                    _add_unique(result["urls"], file_url)
                    _add_unique(result["media_urls"], file_url)
                    if VIDEO_PATH_RE.search(file_url):
                        _add_unique(result.setdefault("video_urls", []), file_url)
                    if AUDIO_PATH_RE.search(file_url):
                        _add_unique(result.setdefault("audio_urls", []), file_url)
            if kind == "video":
                media_ready = self._video_ready(
                    result, require_original, media_baseline)
                # 超分重建的产物可能只是 is_finish 富媒体块里的转码件，没有
                # creation/vid，严格判定认不出；重建期间轮询也要接受它。
                if not media_ready and media_baseline is not None:
                    media_ready = self._accept_finished_rebuild_video(
                        result, media_baseline)
            else:
                media_ready = bool(result["media_urls"])
            if media_ready or result["errors"]:
                result["chain_polls"] = polls
                return latest
            # agent_finished_at 不再参与判死：实测派发后 176 秒零事件，FINISH
            # 只表示主 agent 这一轮说完了，不代表子 agent 不会出片。失败只由
            # 明确的语义判定（_semantic_verdict → FAILED）或总预算耗尽（EXPIRED）
            # 产生，见 design.md D4。
            if (_media_interaction_reply(latest)
                    and _media_interaction_key(latest) not in answered):
                return latest
            if self._stream_confirmation_reply(result, latest, answered)[0]:
                return latest
            time.sleep(2)
        raise DoubaoTimeoutError(
            f"Media delivery timed out after {polls} chain polls"
        )

    def _canvas_original_asset(self, conversation_id: str, asset: dict[str, Any]) -> dict[str, Any]:
        def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
            response = self._post_json("/creativity/canvas_workspace/doc/" + path, body)
            if response.get("code", 0) not in (0, "0"):
                raise DoubaoError("Canvas original resource request failed: " + path)
            return response.get("data", {})

        key, kind, info = asset["key"], asset["kind"], asset["info"]
        lookup = post("get_by_asset", {"conversation_id": conversation_id, "asset_key": key})
        canvas_id = lookup.get("canvas_workspace_id")
        if not canvas_id:
            raise DoubaoError("Canvas original resource returned no workspace")
        request = {"req": {"conversation_id": conversation_id, "canvas_workspace_id": canvas_id, "need_idgen_session": False}}
        for attempt in range(3):
            snapshot = post("get", request).get("snapshot", {})
            items = snapshot.get("doc", {}).get("items", {})
            current = next((item.get("asset", {}) for item in items.values()
                            if isinstance(item, dict) and item.get("asset", {}).get("asset_key") == key), None)
            if current is not None:
                current_info = current.get(kind + "_info", {})
                ready = _original_video_url(current_info.get("video_model")) if kind == "video" else current_info.get("image_ori_raw", {}).get("url")
                if ready:
                    return current
                time.sleep(0.5)
                continue
            if attempt == 2:
                break
            # Creation metadata can encode pixel sizes as strings; canvas
            # actions require JSON numbers for both transform and asset meta.
            width, height = (_canvas_dimension(info.get(name)) for name in ("width", "height"))
            wire = {"asset_key": key, "asset_short_url": "", "type": 2 if kind == "video" else 1,
                    "generated_by": 2, "status": 2, "meta": {"natural_width": width, "natural_height": height},
                    kind + "_info": {"vid": key} if kind == "video" else {"key": key}}
            item = {"id": str(uuid.uuid4()), "type": wire["type"], "frame_id": "",
                    "transform": {"x": 0, "y": 0, "width": width, "height": height, "rotation": 0, "z_index": 0,
                                  "flip_horizontal": False, "flip_vertical": False},
                    "status": 1, "version": 1, "created_by": 1, "ext": {}, "asset": wire}
            response = self._post_json("/creativity/canvas_workspace/doc/actions", {"req": {
                "canvas_workspace_id": canvas_id, "workspace_version": snapshot.get("version", "0"),
                "actions": [{"type": 101, "base_version": "0", "target_item": item}]}})
            if response.get("code", 0) not in (0, "0") and attempt == 1:
                raise DoubaoError("Canvas original resource initialization failed")
        raise DoubaoError("Canvas original resource was not populated")

    def _conversation_id(self, result: dict[str, Any]) -> str:
        conversation_id = str(result.get("conversation_id") or "")
        if not conversation_id:
            match = re.search(r"/chat/(\d+)", str(result.get("conversation_url", "")))
            conversation_id = match.group(1) if match else ""
        return conversation_id

    def _find_original_assets(
        self, kind: str, result: dict[str, Any], *, pull_chain: bool = True,
    ) -> list[dict[str, Any]]:
        conversation_id = self._conversation_id(result)
        assets = [a for a in result.get("_original_assets", []) if a["kind"] == kind]
        if not assets and conversation_id and pull_chain:
            _scan_result(self._pull_chain(conversation_id), result, "chain")
            assets = [a for a in result.get("_original_assets", []) if a["kind"] == kind]
        if not assets and kind == "video":
            ids = list(result.get("media_ids", []))
            ids.extend(str(item.get("vid") or "") for item in result.get("_video_assets", []))
            for url in result.get("video_urls", []):
                ids.extend(value for key, value in parse_qsl(urlsplit(url).query) if key.lower() in ("videoid", "video_id", "vid"))
            assets = [{"kind": kind, "key": key, "info": {}} for key in dict.fromkeys(ids) if re.fullmatch(r"v[0-9a-z]{20,80}", key)]
        # A stream can repeat the same creation while its metadata is being filled.
        assets = list({asset["key"]: asset for asset in assets}.values())
        # 链上回显的参考素材不是本次产物。
        return [asset for asset in assets if not self._is_reference_id(asset["key"])]

    def _select_original_media(
        self, kind: str, result: dict[str, Any], *, pull_chain: bool = True,
    ) -> None:
        conversation_id = self._conversation_id(result)
        assets = self._find_original_assets(kind, result, pull_chain=pull_chain)
        selected: list[str] = []
        for asset in assets:
            if kind == "image":
                raw = asset["info"].get("image_ori_raw", {})
                url = raw.get("url", "") if isinstance(raw, dict) else ""
            else:
                url = _original_video_url(asset["info"].get("video_model"))
            if not url and conversation_id:
                original = self._canvas_original_asset(conversation_id, asset)
                info = original.get(kind + "_info", {})
                url = _original_video_url(info.get("video_model")) if kind == "video" else info.get("image_ori_raw", {}).get("url", "")
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                raise DoubaoError("Original " + kind + " resource is unavailable")
            _add_unique(selected, url)
        if not selected:
            raise OriginalMediaPending("Generated media has no original resource identity")
        # Normalize after tool-local downloads so watermarked alternatives cannot reappear.
        result.update(urls=selected, media_urls=selected, video_urls=selected if kind == "video" else [],
                      local_files=[], watermark=False, media_source="canvas_original")
        result.pop("play_info", None)

    def _wait_for_original_media(
        self, kind: str, result: dict[str, Any], deadline: float | None,
    ) -> bool:
        """身份未就绪时在生成总时限内再拉一会儿链路，而不是立刻判失败。"""
        conversation_id = self._conversation_id(result)
        wait_seconds = _original_media_wait_seconds()
        if not conversation_id or wait_seconds <= 0:
            return False
        stop = time.monotonic() + wait_seconds
        if deadline is not None:
            stop = min(stop, deadline)
        polls = 0
        while time.monotonic() < stop:
            time.sleep(_original_media_poll_seconds())
            try:
                _scan_result(self._pull_chain(conversation_id), result, "chain")
                self._select_original_media(kind, result, pull_chain=False)
                _log("info", "media_original_ready kind=%s polls=%d" % (kind, polls + 1))
                return True
            except OriginalMediaPending:
                polls += 1
                continue
            except (DoubaoError, HTTPError, URLError, TimeoutError) as exc:
                _log("warn", "media_original_wait_failed kind=%s error=%s" % (
                    kind, _log_value(str(exc), 200)))
                return False
        _log("warn", "media_original_wait_timeout kind=%s polls=%d" % (kind, polls))
        return False

    def _fail_original_media(self, result: dict[str, Any], message: str) -> None:
        # 先停常驻流：否则 watcher 收尾时的合并会把刚清掉的 urls 又并回来，
        # 记录就会变成 status=failed 却带着可用 URL 的矛盾形态。
        try:
            self._stop_chat_watchers()
        except Exception:
            pass
        _log("warn", "media_original_unavailable message=%s media_ids=%d video_urls=%d video_assets=%d" % (
            _log_value(message, 200), len(result.get("media_ids") or []),
            len(result.get("video_urls") or []), len(result.get("_video_assets") or [])))
        result.update(status="failed", urls=[], media_urls=[], video_urls=[], local_files=[])
        _add_unique(result.setdefault("errors", []), {
            "code": "ORIGINAL_MEDIA_UNAVAILABLE",
            "message": message or "Generated media has no original resource identity",
        })

    def _fail_or_keep_prose_link(
        self, kind: str, result: dict[str, Any], message: str
    ) -> None:
        """原始资源拿不到时，若已有探测通过的成片短链就保留它（降级交付）。

        云端跑的链路常常只有执行 agent 的 `aka.doubaocdn.com/s/...`，canvas
        原始资源可能永远不可用；把已验证的成片丢掉只会让整轮白跑。
        """
        if result.get("media_source") == "prose_link" and (
            result.get("video_urls") if kind == "video" else result.get("media_urls")
        ):
            _log("warn", "media_prose_fallback kind=%s reason=%s video_urls=%d" % (
                kind, _log_value(message, 200), len(result.get("video_urls") or [])))
            return
        self._fail_original_media(result, message)

    def _resolve_image_original(
        self, result: dict[str, Any], message: str, deadline: float | None
    ) -> bool:
        """图片缺少 canvas 原始身份时的兜底：等身份，或交付已验证的短链。

        沙箱/mediakit 直接出图时链路永远没有 `creation.image.key`，只有执行
        agent 的 `aka.doubaocdn.com` 短链。有短链可降级时只给身份一个短宽限期
        （`DOUBAO_IMAGE_PROSE_GRACE`，默认 15s），等不到就交付短链；没有短链时
        沿用视频那套长等待，避免误杀刚出图、canvas 还没落库的请求。
        """
        if not _prose_image_candidates(result):
            return self._wait_for_original_media("image", result, deadline)
        grace = _prose_image_grace_seconds()
        if grace > 0:
            cutoff = time.monotonic() + grace
            if deadline is not None:
                cutoff = min(cutoff, deadline)
            if self._wait_for_original_media("image", result, cutoff):
                return True
        if self._probe_prose_image_links(result):
            _log("warn", "media_prose_fallback kind=image reason=%s" % _log_value(message, 200))
            return True
        return False

    def _apply_media_preference(
        self,
        kind: str,
        result: dict[str, Any],
        options: dict[str, Any],
        deadline: float | None = None,
    ) -> dict[str, Any]:
        # Audio delivery has no canvas-original equivalent; returned URLs are final.
        if kind == "audio":
            result.pop("_original_assets", None)
            result.pop("_video_assets", None)
            result.pop("_agent_outputs", None)
            result.pop("_finished_video_urls", None)
            return result
        if not options.get("watermark", False) and result.get("status") == "succeeded" and not result.get("errors"):
            if result.get("media_source") == "prose_link" and not self._video_identity(result):
                # 执行子 agent 只给了成片短链、链路始终没有原始身份：短链就是
                # 本轮产物，再按无原始身份判失败会把已经拿到的成片丢掉。
                _log("warn", "media_original_skipped source=prose_link kind=%s media_urls=%d" % (
                    kind, len(result.get("video_urls") or result.get("media_urls") or [])))
            else:
                try:
                    self._select_original_media(kind, result)
                except OriginalMediaPending as exc:
                    if kind == "image":
                        if not self._resolve_image_original(result, str(exc), deadline):
                            self._fail_or_keep_prose_link(kind, result, str(exc))
                    elif not self._wait_for_original_media(kind, result, deadline):
                        self._fail_or_keep_prose_link(kind, result, str(exc))
                except (DoubaoError, HTTPError, URLError, TimeoutError) as exc:
                    self._fail_or_keep_prose_link(kind, result, str(exc))
        result.pop("_original_assets", None)
        result.pop("_video_assets", None)
        result.pop("_agent_outputs", None)
        result.pop("_finished_video_urls", None)
        return result
