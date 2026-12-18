"""共享常量：任务/技能类型、事件号、媒体识别正则与路径锚点。"""
from __future__ import annotations

import re
from pathlib import Path

# doubao_proxy/ 的上级是 src/，再上级是适配器根目录
ADAPTER_ROOT = Path(__file__).resolve().parents[2]

IMAGE_GENERATE = 1
VIDEO_GENERATE = 50
IMAGE_SKILL_TYPE = 3
VIDEO_SKILL_TYPE = 17
SKILL_ROUTES = {
    "image": {
        "display_name": "Seedream 5.0 Pro",
        "name": "seedream-50",
        "external_skill_id": "360075272194",
    },
    "video": {
        "display_name": "Seedance 2.5",
        "name": "seedance-25",
        "external_skill_id": "353376777986",
    },
    "audio": {
        "display_name": "Seed Audio 1.0",
        "name": "seed-audio",
        "external_skill_id": "352734720258",
    },
}
EVENT_CMPL = 2001
EVENT_ACK = 2002
EVENT_FIN = 2003
EVENT_ERR = 2005
GENERAL_TASK_CANCEL = 1
GENERAL_TASK_FINISH = 2
GENERAL_TASK_FAIL = 3
GENERAL_TASK_PROCESSING = 4
GENERAL_TASK_PAUSE = 5
URL_RE = re.compile(r"^https?://", re.I)
UNSAFE_FORWARDED_HEADERS = {
    "accept-encoding",
    "agw-js-conv",
    "connection",
    "content-length",
    "content-type",
    "host",
    "last-event-id",
    "transfer-encoding",
    "x-flow-trace",
}
MEDIA_KEY_RE = re.compile(
    r"(?:image|video|media|play|download|source|origin|cover|poster|main|backup|url)",
    re.I,
)
VIDEO_MEDIA_KEY_RE = re.compile(r"(?:video|play|download|source|origin)", re.I)
VIDEO_PREVIEW_KEY_RE = re.compile(r"(?:image|cover|poster|thumbnail|thumb)", re.I)
VIDEO_PATH_RE = re.compile(r"\.(?:mp4|mov|m4v|webm|m3u8)(?:$|[?#])", re.I)
AUDIO_PATH_RE = re.compile(r"\.(?:mp3|wav|m4a|aac|ogg|flac|opus)(?:$|[?#])", re.I)
DECORATIVE_MEDIA_KEY_RE = re.compile(r"(?:icon|avatar|logo|emoji|favicon)", re.I)
REFERENCE_IMAGE_MAX_BYTES = 20 * 1024 * 1024
REFERENCE_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
REFERENCE_VIDEO_MAX_BYTES = 200 * 1024 * 1024
# Seed Audio 参考音频（references）对齐火山音频生成文档的上限。
REFERENCE_AUDIO_MAX_BYTES = 10 * 1024 * 1024
REFERENCE_AUDIO_MAX_ITEMS = 3
REFERENCE_AUDIO_MAX_SECONDS = 30
AUDIO_TEXT_PROMPT_MAX_CHARS = 3000
DEFAULT_CAPTURE_DIR = ADAPTER_ROOT / "work" / "doubao-capture"
DEFAULT_LOG_DIR = Path.home() / "Library/Application Support/DoubaoWork/sdk_storage/log"

CHAT_QUERY_RE = re.compile(r"https://www\.doubao\.com/chat/completion\?([^\s\"]+)")
PUBLIC_QUERY_KEYS = {
    "aid",
    "channel",
    "chromium_version",
    "client_platform",
    "device_id",
    "device_platform",
    "doubao_device_platform",
    "doubao_pc_version",
    "fp",
    "language",
    "pc_version",
    "pkg_type",
    "real_aid",
    "region",
    "runtime",
    "runtime_version",
    "samantha_web",
    "sys_region",
    "tea_uuid",
    "tz_name",
    "use-olympus-account",
    "version_code",
    "web_id",
    "web_platform",
    "web_tab_id",
}
