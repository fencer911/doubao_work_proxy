#!/usr/bin/env python3
"""Zero-dependency client for the local Doubao HTTP media adapter."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any


class DoubaoMediaError(RuntimeError):
    """HTTP, JSON, or adapter business-result error."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        payload: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class DoubaoMediaClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8765",
        token: str | None = None,
        timeout: float = 1200,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status_code = response.status
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            payload = self._decode(raw, exc.code)
            message = (
                str(payload.get("error", ""))
                if isinstance(payload, dict)
                else f"HTTP {exc.code}"
            )
            raise DoubaoMediaError(
                message or f"HTTP {exc.code}",
                status_code=exc.code,
                payload=payload,
            ) from exc
        except urllib.error.URLError as exc:
            raise DoubaoMediaError(f"request failed: {exc.reason}") from exc

        payload = self._decode(raw, status_code)
        if not isinstance(payload, dict):
            raise DoubaoMediaError(
                "adapter response must be a JSON object",
                status_code=status_code,
                payload=payload,
            )
        return payload

    @staticmethod
    def _decode(raw: bytes, status_code: int) -> Any:
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DoubaoMediaError(
                "adapter returned invalid JSON", status_code=status_code
            ) from exc

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health")

    def generate_image(
        self,
        prompt: str,
        *,
        model: str | None = None,
        style: str | None = None,
        ratio: str | None = None,
        resolution: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/images/generations",
            _without_none(
                {
                    "prompt": prompt,
                    "model": model,
                    "style": style,
                    "ratio": ratio,
                    "resolution": resolution,
                }
            ),
        )

    def generate_video(
        self,
        prompt: str,
        *,
        model: str | None = None,
        ratio: str | None = None,
        duration: int | None = None,
        resolution: str | None = None,
        camera_movement: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/videos/generations",
            _without_none(
                {
                    "prompt": prompt,
                    "model": model,
                    "ratio": ratio,
                    "duration": duration,
                    "resolution": resolution,
                    "camera_movement": camera_movement,
                }
            ),
        )

    def generate_audio(
        self,
        prompt: str,
        *,
        duration: int | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/audio/generations",
            _without_none(
                {
                    "prompt": prompt,
                    "duration": duration,
                }
            ),
        )

    def play_info(self, vid: str) -> dict[str, Any]:
        return self._request("POST", "/v1/videos/play-info", {"vid": vid})

    def probe(self) -> dict[str, Any]:
        return self._request("POST", "/v1/probe", {})

    @staticmethod
    def require_succeeded(result: dict[str, Any]) -> dict[str, Any]:
        status = result.get("status")
        if status != "succeeded":
            errors = result.get("errors") or []
            detail = "; ".join(
                str(item.get("message", item)) if isinstance(item, dict) else str(item)
                for item in errors
            )
            raise DoubaoMediaError(
                f"generation status is {status!r}" + (f": {detail}" if detail else ""),
                status_code=200,
                payload=result,
            )
        return result


def _without_none(value: dict[str, Any]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if item is not None}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.environ.get("DOUBAO_ADAPTER_URL", "http://127.0.0.1:8765"),
    )
    parser.add_argument("--token", default=os.environ.get("DOUBAO_PROXY_TOKEN"))
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("DOUBAO_CLIENT_TIMEOUT", "1200")),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("health")
    commands.add_parser("probe")

    image = commands.add_parser("image")
    image.add_argument("--prompt", required=True)
    image.add_argument("--model")
    image.add_argument("--style")
    image.add_argument("--ratio", default="1:1")
    image.add_argument("--resolution", default="2k")

    video = commands.add_parser("video")
    video.add_argument("--prompt", required=True)
    video.add_argument("--model", default="seedance_2.5")
    video.add_argument("--ratio", default="16:9")
    video.add_argument("--duration", type=int, default=5)
    video.add_argument("--resolution", default="720p")
    video.add_argument("--camera-movement")

    play_info = commands.add_parser("play-info")
    play_info.add_argument("--vid", required=True)

    audio = commands.add_parser("audio", help="generate audio from a text description")
    audio.add_argument("--prompt", required=True)
    audio.add_argument(
        "--duration",
        type=int,
        help="target duration in seconds (1-120); omit to let the model decide",
    )
    return parser


def main() -> int:
    args = _parser().parse_args()
    client = DoubaoMediaClient(args.base_url, args.token, args.timeout)
    try:
        if args.command == "health":
            result = client.health()
        elif args.command == "probe":
            result = client.probe()
        elif args.command == "image":
            result = client.generate_image(
                args.prompt,
                model=args.model,
                style=args.style,
                ratio=args.ratio,
                resolution=args.resolution,
            )
            client.require_succeeded(result)
        elif args.command == "video":
            result = client.generate_video(
                args.prompt,
                model=args.model,
                ratio=args.ratio,
                duration=args.duration,
                resolution=args.resolution,
                camera_movement=args.camera_movement,
            )
            client.require_succeeded(result)
        elif args.command == "audio":
            result = client.generate_audio(args.prompt, duration=args.duration)
            client.require_succeeded(result)
        else:
            result = client.play_info(args.vid)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except DoubaoMediaError as exc:
        if exc.payload is not None:
            print(json.dumps(exc.payload, ensure_ascii=False, indent=2), file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
