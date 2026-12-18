"""Volcano Ark OpenAPI client used to resolve asset:// material references.

The Doubao Work chat pipeline cannot consume Ark material ids directly, so the
adapter resolves ``asset://<id>`` references into real https URLs by calling
the Ark OpenAPI ``GetAsset`` action with V4 request signing (same scheme as
``labs/list_assets.py``, ported onto ``urllib.request`` so the adapter keeps a
stdlib-only dependency set).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote
from urllib.request import Request, urlopen

ARK_HOST = "ark.cn-beijing.volcengineapi.com"
ARK_REGION = "cn-beijing"
ARK_SERVICE = "ark"
ARK_API_VERSION = "2024-01-01"

# Loose asset id shape: asset-YYYYMMDDHHMMSS-suffix (ids seen in practice).
_ASSET_ID_RE = re.compile(r"^asset-[0-9]{8,14}-[A-Za-z0-9_-]+$")


class ArkAssetError(ValueError):
    """Raised when an asset:// reference cannot be resolved (maps to HTTP 400)."""


def _clip_result(result) -> str:
    try:
        return json.dumps(result, ensure_ascii=False)[:200]
    except (TypeError, ValueError):
        return str(result)[:200]


def sha256_hex(data) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def canonical_query(params: dict) -> str:
    return "&".join(
        f"{quote(k, safe='-_.~')}={quote(str(v), safe='-_.~')}"
        for k, v in sorted(params.items())
    )


def sign_headers(
    ak: str,
    sk: str,
    token: str,
    payload: bytes,
    action: str,
    now: datetime | None = None,
    host: str = ARK_HOST,
) -> dict:
    """Build V4-signed headers for an Ark OpenAPI action call."""
    now = now or datetime.now(timezone.utc)
    x_date = now.strftime("%Y%m%dT%H%M%SZ")
    short_date = x_date[:8]
    body_hash = sha256_hex(payload)

    headers = {
        "Content-Type": "application/json",
        "Host": host,
        "X-Date": x_date,
        "X-Content-Sha256": body_hash,
    }
    if token:
        headers["X-Security-Token"] = token

    signed_headers = ";".join(sorted(k.lower() for k in headers))
    canonical_headers = "".join(
        f"{k.lower()}:{v}\n" for k, v in sorted(headers.items(), key=lambda kv: kv[0].lower())
    )
    canonical_request = "\n".join(
        [
            "POST",
            "/",
            canonical_query({"Action": action, "Version": ARK_API_VERSION}),
            canonical_headers,
            signed_headers,
            body_hash,
        ]
    )

    scope = f"{short_date}/{ARK_REGION}/{ARK_SERVICE}/request"
    string_to_sign = "\n".join(
        ["HMAC-SHA256", x_date, scope, sha256_hex(canonical_request)]
    )
    k_date = hmac_sha256(sk.encode("utf-8"), short_date)
    k_region = hmac_sha256(k_date, ARK_REGION)
    k_service = hmac_sha256(k_region, ARK_SERVICE)
    k_signing = hmac_sha256(k_service, "request")
    signature = hmac.new(
        k_signing, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    headers["Authorization"] = (
        f"HMAC-SHA256 Credential={ak}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return headers


def parse_asset_id(url: str | None) -> str | None:
    """Return the asset id from ``asset://<id>`` or a bare id, else None."""
    value = (url or "").strip()
    if value.lower().startswith("asset://"):
        value = value[len("asset://"):].strip()
    if not value or "/" in value or any(ch.isspace() for ch in value):
        return None
    if not _ASSET_ID_RE.match(value):
        return None
    return value


class ArkAssetClient:
    """Resolves Ark material ids to https URLs via GetAsset, with a small cache."""

    def __init__(
        self,
        access_key: str | None = None,
        secret_key: str | None = None,
        session_token: str | None = None,
        project: str = "default",
        host: str = ARK_HOST,
        timeout: float = 30.0,
        positive_ttl: float = 600.0,
        negative_ttl: float = 60.0,
        urlopen_fn=None,
    ) -> None:
        self.access_key = (
            access_key
            or os.environ.get("VOLC_ACCESS_KEY")
            or os.environ.get("VOLC_AK", "")
        )
        self.secret_key = (
            secret_key
            or os.environ.get("VOLC_SECRET_KEY")
            or os.environ.get("VOLC_SK", "")
        )
        self.session_token = (
            session_token if session_token is not None else os.environ.get("VOLC_SESSION_TOKEN", "")
        )
        self.project = project
        self.host = host
        self.timeout = timeout
        self.positive_ttl = positive_ttl
        self.negative_ttl = negative_ttl
        self._urlopen = urlopen_fn or urlopen
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, dict]] = {}

    @property
    def configured(self) -> bool:
        return bool(self.access_key and self.secret_key)

    def resolve(self, asset_id: str) -> dict:
        """Return {"id","url","asset_type","status"} for an Active asset."""
        asset_id = (asset_id or "").strip()
        if not asset_id:
            raise ArkAssetError("asset id is empty")
        with self._lock:
            cached = self._cache.get(asset_id)
            if cached and cached[0] > time.monotonic():
                if isinstance(cached[1], Exception):
                    raise cached[1]
                return dict(cached[1])
        try:
            info = self._fetch(asset_id)
        except Exception as exc:
            with self._lock:
                self._cache[asset_id] = (
                    time.monotonic() + self.negative_ttl,
                    exc,
                )
            raise
        with self._lock:
            self._cache[asset_id] = (time.monotonic() + self.positive_ttl, info)
        return dict(info)

    def _fetch(self, asset_id: str) -> dict:
        if not self.configured:
            raise ArkAssetError(
                "asset:// references require VOLC_ACCESS_KEY / VOLC_SECRET_KEY"
            )
        result = self._call_action(
            "GetAsset", {"Id": asset_id, "ProjectName": self.project}
        )
        asset = result.get("Asset") if isinstance(result, dict) else None
        if not isinstance(asset, dict):
            asset = result if isinstance(result, dict) else {}
        status = (asset.get("Status") or "").strip()
        url = (asset.get("URL") or "").strip()
        if status != "Active":
            raise ArkAssetError(
                f"ark asset {asset_id} is not Active (status={status or 'unknown'})"
            )
        if not url.startswith(("http://", "https://")):
            raise ArkAssetError(f"ark asset {asset_id} has no usable URL")
        return {
            "id": asset_id,
            "url": url,
            "asset_type": (asset.get("AssetType") or "").strip(),
            "status": status,
        }

    def create_asset(
        self, group_id: str, url: str, asset_type: str, name: str = ""
    ) -> dict:
        """CreateAsset：Ark 会回源下载 url 并异步处理（Status=Processing → Active）。"""
        body = {
            "GroupId": group_id,
            "URL": url,
            "AssetType": asset_type,
            "ProjectName": self.project,
        }
        if name:
            body["Name"] = name[:64]
        return self._call_action("CreateAsset", body)

    def get_asset(self, asset_id: str) -> dict:
        result = self._call_action("GetAsset", {"Id": asset_id, "ProjectName": self.project})
        asset = result.get("Asset") if isinstance(result, dict) else None
        if not isinstance(asset, dict):
            asset = result if isinstance(result, dict) else {}
        return asset

    def find_group_by_name(self, name: str) -> str | None:
        result = self._call_action(
            "ListAssetGroups",
            {
                "Filter": {"GroupType": "AIGC", "Name": name},
                "PageNumber": 1,
                "PageSize": 100,
                "ProjectName": self.project,
            },
        )
        for item in result.get("Items") or []:
            group = item.get("AssetGroup") if isinstance(item.get("AssetGroup"), dict) else item
            if isinstance(group, dict) and group.get("Name") == name and group.get("Id"):
                return str(group["Id"])
        return None

    def create_group(self, name: str) -> str:
        result = self._call_action(
            "CreateAssetGroup",
            {"Name": name, "GroupType": "AIGC", "ProjectName": self.project},
        )
        group = result.get("AssetGroup") if isinstance(result.get("AssetGroup"), dict) else result
        group_id = str((group or {}).get("Id") or "").strip()
        if not group_id:
            raise ArkAssetError(
                f"CreateAssetGroup returned no Id: {_clip_result(result)}"
            )
        return group_id

    def _call_action(self, action: str, body: dict) -> dict:
        payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = sign_headers(
            self.access_key, self.secret_key, self.session_token, payload, action, host=self.host
        )
        request = Request(
            f"https://{self.host}/?{canonical_query({'Action': action, 'Version': ARK_API_VERSION})}",
            data=payload,
            headers=headers,
            method="POST",
        )
        try:
            with self._urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except Exception as exc:  # noqa: BLE001 - surfaced as ArkAssetError below
            raise ArkAssetError(f"ark openapi {action} request failed: {exc}") from exc
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ArkAssetError(f"ark openapi {action} returned non-JSON response") from exc
        meta = data.get("ResponseMetadata") or {}
        error = meta.get("Error") or {}
        if error:
            raise ArkAssetError(
                f"ark openapi {action} failed: {error.get('Code', '')}: {error.get('Message', '')}"
            )
        return data.get("Result") or {}
