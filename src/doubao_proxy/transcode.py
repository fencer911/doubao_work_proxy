"""成片后处理：元数据探测、480p 降档、去音轨、尾帧抽取与托管。

豆包 work 上游无视请求分辨率恒出 720p，且不会按 generate_audio /
return_last_frame 改变成片。adapter 在回传前按请求补齐：

- 始终探测成片宽高 / 时长并写入 ``video_meta``；上游文件探测不到时改为
  ffmpeg 重编码成浏览器可读的 mp4。
- ``resolution=480p``：缩放成短边 480；源片短边已 ≤480 时不处理，回原链。
- ``generate_audio=false``：去掉音轨；源片本身无音轨时不处理，回原链。
- ``output_format=mov``：把成片重封装为 MOV 容器。
- ``return_last_frame=true``：抽取最后一帧并托管为 ``last_frame_url``。

只有真正改变了成片的请求才会托管新文件并改写 ``video_urls``；请求参数被源片
原样满足时保留豆包原链，只补 ``video_meta``。

处理产物默认经 Ark CreateAsset 入素材库并返回素材 TOS URL（Ark 从 adapter
的 /files/ 公网地址回源取文件）；开关 ``DOUBAO_TRANSCODE_UPLOAD_ASSET=false``
时退回 adapter 自托管 /files 下载 URL。处理本身需
``DOUBAO_TRANSCODE_DOWNLOAD_DIR`` / ``DOUBAO_TRANSCODE_DOWNLOAD_BASE_URL``
两者齐备，缺一则保持原行为（如实回传上游 URL）。所有处理/托管失败均降级
保留上一步可用的 URL，不毁任务。
"""
from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from . import reference_media
from .config import Config
from .constants import REFERENCE_VIDEO_MAX_BYTES
from .errors import DoubaoError
from .logutil import _log, _log_value

import doubao_ark_assets

# 只对显式 480p 请求降档：上游恒出 720p，更高的请求分辨率原样已满足。
_TRANSCODE_TRIGGERS = {"480p"}
_DOWNLOAD_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_FFMPEG_TIMEOUT_SECONDS = 600
_PROBE_TIMEOUT_SECONDS = 120
# 收尾总预算的下限：不足这么多秒就没必要开始收尾（下载一张 30MB 的片子都不够），
# 直接保留上游原链比「下到一半被杀」更可靠。
_FINALIZE_MIN_SECONDS = 20.0
# 素材库托管（CreateAsset 排队 + 等 Active）需要的最小剩余预算；不够就跳过托管、
# 保留 adapter 自托管地址，别为「URL 更稳定」把整个响应拖到超时。
_ASSET_MIN_SECONDS = 30.0


class _FinalizeBudget:
    """出片后收尾（下载/转码/抽帧/上传）共用的截止时间。

    生成预算（DOUBAO_TIMEOUT）跑完之后，收尾只能在 DOUBAO_FINALIZE_TIMEOUT
    里做完：每一步都取 min(步骤默认超时, 剩余预算)，预算耗尽就抛
    _FinalizeBudgetExceeded 让 finalize_video 降级保留原链。否则最坏情况
    （600s ffmpeg + 120s 探测 + 素材上传）会让网关先超时，客户端拿不到已生成的片子。
    """

    def __init__(self, seconds: float) -> None:
        self.deadline = time.monotonic() + max(0.0, float(seconds))

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def step_timeout(self, default: float) -> float:
        remaining = self.remaining()
        if remaining < _FINALIZE_MIN_SECONDS:
            raise _FinalizeBudgetExceeded(
                f"finalize budget exhausted (remaining={remaining:.0f}s)"
            )
        return min(default, remaining)


class _FinalizeBudgetExceeded(Exception):
    """收尾预算用尽：不是错误，只是这一步降级不做。"""


def _timeout_left(budget: _FinalizeBudget | None, default: float) -> float:
    return default if budget is None else budget.step_timeout(default)


# CreateAsset 有 QPM 限制（约 3-4 次/分钟），进程内全局串行并保持最小间隔。
_ASSET_UPLOAD_INTERVAL_SECONDS = 20.0
_ASSET_ACTIVE_POLL_SECONDS = 2.0
_ASSET_ACTIVE_TIMEOUT_SECONDS = 90.0
# 转码产物统一入这个 AIGC 素材组；缺失时首次使用会自动创建。
_ASSET_GROUP_NAME = "adapter-transcode-480p"

_asset_slot_lock = threading.Lock()
_asset_next_slot = 0.0
_asset_group_id = ""


def safe_download_name(name: str) -> str | None:
    """/files 路由的文件名白名单，从源头排除路径穿越。"""
    return name if _DOWNLOAD_NAME_RE.fullmatch(name) else None


def _ffmpeg_exe() -> str | None:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        return shutil.which("ffmpeg")


def _probe_media(
    source: str | Path, budget: _FinalizeBudget | None = None
) -> dict[str, Any] | None:
    """用 ffmpeg -i 的 stderr 读宽高 / 时长 / 是否含音轨；读不到返回 None。

    镜像只带 imageio-ffmpeg（无 ffprobe），所以不复用 ffprobe。source 可以是
    本地路径，也可以是 https URL（读取 moov 即可，通常不必整段下载）。
    """
    exe = _ffmpeg_exe()
    if not exe:
        return None
    try:
        completed = subprocess.run(
            [exe, "-hide_banner", "-i", str(source)],
            capture_output=True,
            timeout=_timeout_left(budget, _PROBE_TIMEOUT_SECONDS),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    stderr = completed.stderr.decode("utf-8", "replace")
    video = re.search(
        r"Stream #\d+:\d+.*?: Video: .*?(\d{2,5})x(\d{2,5})", stderr
    )
    if not video:
        return None
    duration = None
    match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    if match:
        duration = round(
            int(match.group(1)) * 3600
            + int(match.group(2)) * 60
            + float(match.group(3)),
            3,
        )
    return {
        "width": int(video.group(1)),
        "height": int(video.group(2)),
        "duration": duration,
        "has_audio": bool(re.search(r"Stream #\d+:\d+.*?: Audio:", stderr)),
    }


def _video_meta(probe: dict[str, Any]) -> dict[str, Any]:
    return {
        "width": probe["width"],
        "height": probe["height"],
        "duration": probe.get("duration"),
    }


def _short_side(probe: dict[str, Any] | None) -> int | None:
    if probe is None:
        return None
    return min(int(probe["width"]), int(probe["height"]))


def _needs_scale_480(requested: bool, probe: dict[str, Any] | None) -> bool:
    """源片短边已 ≤480 时再降档只会放大或空转，保留原链即可。"""
    if not requested:
        return False
    short_side = _short_side(probe)
    return short_side is None or short_side > 480


def _needs_strip_audio(requested: bool, probe: dict[str, Any] | None) -> bool:
    """源片无音轨时去音轨是空操作，保留原链即可。"""
    if not requested:
        return False
    return probe is None or bool(probe.get("has_audio"))


def _transcode_bytes(
    raw: bytes,
    output_path: Path,
    *,
    scale_480: bool,
    strip_audio: bool,
    force_encode: bool = False,
    budget: _FinalizeBudget | None = None,
) -> None:
    exe = _ffmpeg_exe()
    if not exe:
        raise DoubaoError("no ffmpeg binary available in adapter image")
    # libx264 需要可 seek 的输入，下载内容先落临时文件。
    temp_input = output_path.parent / f".tmp-{uuid.uuid4().hex}.mp4"
    temp_input.write_bytes(raw)
    try:
        command = [exe, "-y", "-loglevel", "error", "-i", str(temp_input)]
        if scale_480:
            # 短边 480：横屏 854x480、竖屏 480x854，-2 保证偶数尺寸。
            command += [
                "-vf",
                "scale='if(gt(iw,ih),-2,480)':'if(gt(iw,ih),480,-2)'",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-pix_fmt", "yuv420p",
            ]
        elif force_encode:
            command += [
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-pix_fmt", "yuv420p",
            ]
        else:
            # 只去音轨时视频流原样拷贝，避免二次有损编码。
            command += ["-c:v", "copy"]
        if strip_audio:
            command += ["-an"]
        else:
            # 无音轨时该参数会被忽略；有音轨时避免 copy 到不兼容的 mp4 容器。
            command += ["-c:a", "aac", "-b:a", "128k"]
        command += ["-movflags", "+faststart", str(output_path)]
        completed = subprocess.run(
            command,
            capture_output=True,
            timeout=_timeout_left(budget, _FFMPEG_TIMEOUT_SECONDS),
        )
        if completed.returncode != 0:
            tail = completed.stderr.decode("utf-8", "replace").strip()[-400:]
            raise DoubaoError(f"ffmpeg failed ({completed.returncode}): {tail}")
    finally:
        temp_input.unlink(missing_ok=True)


def _extract_last_frame(
    source: Path, output_path: Path, budget: _FinalizeBudget | None = None
) -> None:
    exe = _ffmpeg_exe()
    if not exe:
        raise DoubaoError("no ffmpeg binary available in adapter image")
    completed = subprocess.run(
        [
            exe, "-y", "-loglevel", "error",
            "-sseof", "-1", "-i", str(source),
            "-update", "1", "-frames:v", "1", "-q:v", "2",
            str(output_path),
        ],
        capture_output=True,
        timeout=_timeout_left(budget, _FFMPEG_TIMEOUT_SECONDS),
    )
    if completed.returncode != 0:
        tail = completed.stderr.decode("utf-8", "replace").strip()[-400:]
        raise DoubaoError(f"ffmpeg last-frame failed ({completed.returncode}): {tail}")


def _output_name(result: dict[str, Any], suffixes: list[str], extension: str) -> str:
    raw = str(result.get("conversation_id") or uuid.uuid4().hex[:12])
    stem = re.sub(r"[^A-Za-z0-9._-]", "-", raw)[:60]
    return f"{stem}{''.join(suffixes)}.{extension}"


def _replace_url(result: dict[str, Any], old: str, new: str) -> None:
    for key in ("video_urls", "urls", "media_urls"):
        value = result.get(key)
        if isinstance(value, list):
            result[key] = [new if item == old else item for item in value]


def _reserve_asset_slot() -> None:
    global _asset_next_slot
    with _asset_slot_lock:
        delay = _asset_next_slot - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        _asset_next_slot = time.monotonic() + _ASSET_UPLOAD_INTERVAL_SECONDS


def _resolve_group_id(client: ArkAssetClient) -> str:
    global _asset_group_id
    if _asset_group_id:
        return _asset_group_id
    found = client.find_group_by_name(_ASSET_GROUP_NAME)
    _asset_group_id = found or client.create_group(_ASSET_GROUP_NAME)
    return _asset_group_id


def _wait_asset_active(
    client: ArkAssetClient, asset_id: str, budget: _FinalizeBudget | None = None
) -> str:
    timeout = _ASSET_ACTIVE_TIMEOUT_SECONDS
    if budget is not None:
        timeout = min(timeout, max(0.0, budget.remaining() - 5))
        if timeout <= 0:
            raise _FinalizeBudgetExceeded("finalize budget exhausted before asset became active")
    deadline = time.monotonic() + timeout
    status = ""
    while time.monotonic() < deadline:
        asset = client.get_asset(asset_id)
        status = (asset.get("Status") or status).strip()
        url = (asset.get("URL") or "").strip()
        if status == "Active" and url.startswith(("http://", "https://")):
            return url
        if status in {"Failed", "Deleted"}:
            raise DoubaoError(f"ark asset {asset_id} status={status}")
        time.sleep(_ASSET_ACTIVE_POLL_SECONDS)
    raise DoubaoError(
        f"ark asset {asset_id} not Active within {_ASSET_ACTIVE_TIMEOUT_SECONDS}s "
        f"(status={status or 'unknown'})"
    )


def _upload_asset(
    config: Config,
    download_url: str,
    name: str,
    asset_type: str,
    budget: _FinalizeBudget | None = None,
) -> str:
    """把 /files 公网地址登记进素材库，返回素材 TOS URL；失败返回空串。"""
    # CreateAsset 有 QPM 限速，排队 + 等 Active 最坏能吃掉两分钟：预算不够就
    # 直接放弃素材库、保留 adapter 自托管地址（片子已经能播，别为托管拖垮响应）。
    if budget is not None and budget.remaining() < _ASSET_MIN_SECONDS:
        _log(
            "warn",
            f"transcode asset upload skipped: finalize budget left "
            f"{budget.remaining():.0f}s",
        )
        return ""
    client = doubao_ark_assets.ArkAssetClient(
        access_key=config.ark_access_key,
        secret_key=config.ark_secret_key,
        session_token=config.ark_session_token,
    )
    if not client.configured:
        _log("warn", "transcode asset upload skipped: VOLC credentials not configured")
        return ""
    try:
        group_id = _resolve_group_id(client)
        _reserve_asset_slot()
        created = client.create_asset(group_id, download_url, asset_type, name)
        asset_id = str((created or {}).get("Id") or "").strip()
        if not asset_id:
            raise DoubaoError(f"CreateAsset returned no Id: {_log_value(created, 200)}")
        asset_url = _wait_asset_active(client, asset_id, budget)
        _log(
            "info",
            f"transcode asset uploaded id={asset_id} url={_log_value(asset_url, 120)}",
        )
        return asset_url
    except Exception as exc:
        _log(
            "warn",
            f"transcode asset upload failed, keep adapter url: {_log_value(exc, 200)}",
        )
        return ""


def _upload_asset_url(
    config: Config,
    result: dict[str, Any],
    download_url: str,
    name: str,
    budget: _FinalizeBudget | None = None,
) -> None:
    """转码产物经 CreateAsset 入素材库，回填素材 TOS URL；失败保留 adapter URL。"""
    asset_url = _upload_asset(config, download_url, name, "Video", budget)
    if asset_url:
        _replace_url(result, download_url, asset_url)


def _first_http_url(result: dict[str, Any]) -> str | None:
    video_urls = result.get("video_urls")
    if not isinstance(video_urls, list):
        return None
    return next(
        (
            url
            for url in video_urls
            if isinstance(url, str)
            and url.lower().startswith(("http://", "https://"))
        ),
        None,
    )


def _download_to(
    source: str, target: Path, budget: _FinalizeBudget | None = None
) -> bytes:
    raw, _ = reference_media._download_reference_media(
        source,
        REFERENCE_VIDEO_MAX_BYTES,
        timeout=_timeout_left(budget, 300),
    )
    target.write_bytes(raw)
    return raw


def _host_last_frame(
    config: Config, source: Path, name: str, budget: _FinalizeBudget | None = None
) -> str:
    download_url = f"{config.transcode_download_base_url}/{name}"
    if config.transcode_upload_asset:
        asset_url = _upload_asset(config, download_url, name, "Image", budget)
        if asset_url:
            return asset_url
    return download_url


def _mark_finalize_degraded(
    result: dict[str, Any], reason: str, budget: _FinalizeBudget | None
) -> None:
    """在成功体里留降级说明：网关与管理端据此看出「这片子没做后处理」的原因。

    只在确实发生降级时写；正常收尾不会出现这个字段。
    """
    marker = result.get("doubao_work_compatibility")
    if not isinstance(marker, dict):
        marker = {}
    marker["finalize_degraded"] = reason
    if budget is not None:
        marker["finalize_remaining_seconds"] = round(budget.remaining(), 1)
    result["doubao_work_compatibility"] = marker


def finalize_video(
    config: Config,
    request: dict[str, Any],
    result: dict[str, Any],
    budget: _FinalizeBudget | None = None,
) -> None:
    """按请求补齐成片：元数据 / 480p / 去音轨 / 尾帧；尽力而为，失败保留原 URL。

    收尾跑在生成预算之外，所以整段收尾受 DOUBAO_FINALIZE_TIMEOUT 约束：预算
    不足时逐步降级（跳过转码 / 跳过素材托管），而不是让 HTTP 响应挂到网关超时、
    把已经生成好的片子丢掉。
    """
    if result.get("status") not in (None, "succeeded"):
        return
    if not config.transcode_download_dir or not config.transcode_download_base_url:
        return
    source_url = _first_http_url(result)
    if not source_url:
        return
    if budget is None:
        budget = _FinalizeBudget(getattr(config, "finalize_timeout", 180.0))

    resolution = str(request.get("resolution") or "").strip().lower()
    scale_requested = resolution in _TRANSCODE_TRIGGERS
    strip_requested = request.get("generate_audio") is False
    want_last_frame = request.get("return_last_frame") is True
    # 上游恒出 mp4；mov 只是换容器，交给 ffmpeg 重封装（视频流不重编码）。
    output_format = str(request.get("output_format") or "").strip().lower()
    want_mov = output_format == "mov"
    container = "mov" if want_mov else "mp4"

    # 换容器 / 抽尾帧必须下载；其余场景先远程探测：源片已满足请求时直接回原链，
    # 不下载也不产出 /files 托管文件。探测失败（含预算不足）按「需要处理」继续。
    remote_probe = None
    if not (want_mov or want_last_frame):
        try:
            remote_probe = _probe_media(source_url, budget)
        except _FinalizeBudgetExceeded as exc:
            _mark_finalize_degraded(result, str(exc), budget)
            _log("warn", f"video finalize degraded (probe): {_log_value(exc, 200)}")
            return
    if remote_probe is not None:
        result["video_meta"] = _video_meta(remote_probe)
        if not _needs_scale_480(scale_requested, remote_probe) and not _needs_strip_audio(
            strip_requested, remote_probe
        ):
            return

    download_dir = Path(config.transcode_download_dir)
    download_dir.mkdir(parents=True, exist_ok=True)
    temp_source = download_dir / f".tmp-{uuid.uuid4().hex}.mp4"
    try:
        raw = _download_to(source_url, temp_source, budget)
        probe = _probe_media(temp_source, budget)
        scale_480 = _needs_scale_480(scale_requested, probe)
        strip_audio = _needs_strip_audio(strip_requested, probe)
        needs_rewrite = scale_480 or strip_audio or want_mov or probe is None
        if needs_rewrite:
            suffixes: list[str] = []
            if scale_480:
                suffixes.append("-480p")
            if strip_audio:
                suffixes.append("-noaudio")
            if want_mov:
                suffixes.append("-mov")
            name = _output_name(result, suffixes, container)
            if not safe_download_name(name):
                name = f"{uuid.uuid4().hex[:12]}-final.{container}"
            output_path = download_dir / name
            _transcode_bytes(
                raw,
                output_path,
                scale_480=scale_480,
                strip_audio=strip_audio,
                force_encode=probe is None,
                budget=budget,
            )
            output_probe = _probe_media(output_path, budget)
            video_url = f"{config.transcode_download_base_url}/{name}"
            _replace_url(result, source_url, video_url)
            _log(
                "info",
                f"transcode done resolution={resolution or '-'} "
                f"format={container} "
                f"audio={'off' if strip_audio else 'keep'} bytes_in={len(raw)} "
                f"file={name} url={_log_value(video_url, 120)}",
            )
            if config.transcode_upload_asset:
                _upload_asset_url(config, result, video_url, name, budget)
            frame_source = output_path
            final_probe = output_probe
        else:
            frame_source = temp_source
            final_probe = probe
        if final_probe:
            result["video_meta"] = _video_meta(final_probe)
        if want_last_frame:
            frame_name = _output_name(result, ["-last"], "jpg")
            if not safe_download_name(frame_name):
                frame_name = f"{uuid.uuid4().hex[:12]}-last.jpg"
            frame_path = download_dir / frame_name
            _extract_last_frame(frame_source, frame_path, budget)
            result["last_frame_url"] = _host_last_frame(
                config, frame_path, frame_name, budget
            )
            _log(
                "info",
                f"last frame extracted file={frame_name} "
                f"url={_log_value(result['last_frame_url'], 120)}",
            )
    except _FinalizeBudgetExceeded as exc:
        # 预算用尽：已完成的步骤保留（成片 URL 已被 _replace_url 换过），
        # 剩余步骤跳过并标记降级——绝不让整个响应超时。
        _mark_finalize_degraded(result, str(exc), budget)
        _log("warn", f"video finalize degraded: {_log_value(exc, 200)}")
    except Exception as exc:
        _log(
            "warn",
            f"video finalize skipped resolution={resolution or '-'}: "
            f"{_log_value(exc, 200)}",
        )
    finally:
        temp_source.unlink(missing_ok=True)
