#!/usr/bin/env python3
"""Capture or refresh isolated Doubao runtime directories from multiple CDP ports."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent.parent
CAPTURE_SCRIPT = ROOT / "scripts" / "capture-runtime.mjs"
sys.path.insert(0, str(ROOT / "src"))

from doubao_device_identity import (  # noqa: E402
    DeviceIdentityError,
    apply_identity,
    derive_device_id,
    init_secret,
    read_secret,
)


def package_path(raw: str) -> Path:
    value = Path(raw).expanduser()
    return value.resolve() if value.is_absolute() else (ROOT / value).resolve()


def load_config(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("batch config must be a JSON object")
    accounts = value.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        raise ValueError("batch config must contain a non-empty accounts array")
    names: set[str] = set()
    endpoints: set[str] = set()
    outputs: set[Path] = set()
    for index, account in enumerate(accounts):
        if not isinstance(account, dict):
            raise ValueError(f"accounts[{index}] must be an object")
        name = str(account.get("name", "")).strip()
        cdp_url = str(account.get("cdp_url", "")).strip()
        output_dir = package_path(str(account.get("output_dir", "")))
        if not name or not cdp_url or not str(account.get("output_dir", "")).strip():
            raise ValueError(f"accounts[{index}] requires name, cdp_url, and output_dir")
        resolved_output = output_dir.resolve()
        if name in names:
            raise ValueError(f"duplicate account name: {name}")
        if cdp_url in endpoints:
            raise ValueError(f"duplicate cdp_url: {cdp_url}")
        if resolved_output in outputs:
            raise ValueError(f"duplicate output_dir: {resolved_output}")
        names.add(name)
        endpoints.add(cdp_url)
        outputs.add(resolved_output)
        account["name"] = name
        account["cdp_url"] = cdp_url
        account["output_dir"] = str(resolved_output)
        if account.get("profile_file"):
            account["profile_file"] = str(package_path(str(account["profile_file"])))
    identity = value.get("device_identity")
    if identity is not None:
        if not isinstance(identity, dict):
            raise ValueError("device_identity must be an object")
        identity_mode = str(identity.get("mode", "")).strip()
        if identity_mode != "derived":
            raise ValueError("device_identity.mode must be derived")
        raw_secret = str(identity.get("secret_file", "")).strip()
        if not raw_secret:
            raise ValueError("device_identity.secret_file is required")
        secret_file = package_path(raw_secret)
        secret = read_secret(secret_file)
        derived = [derive_device_id(secret, str(account["name"])) for account in accounts]
        if len(derived) != len(set(derived)):
            raise ValueError("device identity collision detected; use a new namespace secret")
        identity["secret_file"] = str(secret_file)
    return value


def build_command(
    account: dict[str, Any],
    *,
    mode: str,
    timeout_ms: int,
    replace: bool,
) -> list[str]:
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node.js is required for runtime capture")
    command = [
        node,
        str(CAPTURE_SCRIPT),
        "--mode",
        mode,
        "--cdp-url",
        str(account["cdp_url"]),
        "--output-dir",
        str(account["output_dir"]),
        "--timeout-ms",
        str(timeout_ms),
        "--account-label",
        str(account["name"]),
    ]
    if account.get("target_id"):
        command.extend(["--target-id", str(account["target_id"])])
    if account.get("profile_file"):
        command.extend(
            [
                "--profile-file",
                str(account["profile_file"]),
            ]
        )
    if replace:
        command.append("--replace")
    return command


def run_account(
    account: dict[str, Any],
    *,
    mode: str,
    timeout_ms: int,
    replace: bool,
    device_identity: dict[str, Any] | None,
) -> dict[str, Any]:
    command = build_command(
        account,
        mode=mode,
        timeout_ms=timeout_ms,
        replace=replace,
    )
    completed = subprocess.run(
        command,
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=(timeout_ms / 1000) + 15,
    )
    events: list[dict[str, Any]] = []
    for line in completed.stdout.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    last = events[-1] if events else {}
    result = {
        "name": str(account["name"]),
        "ok": completed.returncode == 0 and bool(last.get("ok")),
        "exit_code": completed.returncode,
        "mode": mode,
        "ready": any(event.get("ready") for event in events),
        "file_count": len(last.get("files", [])) if isinstance(last.get("files"), list) else 0,
        "complete": last.get("complete"),
        "error": str(last.get("error", "")) or _last_error(completed.stderr),
    }
    if result["ok"] and device_identity is not None:
        try:
            apply_identity(
                Path(str(account["output_dir"])),
                str(account["name"]),
                Path(str(device_identity["secret_file"])),
            )
            result["device_identity"] = "derived"
        except (DeviceIdentityError, OSError) as exc:
            result["ok"] = False
            result["exit_code"] = 2
            result["device_identity"] = "failed"
            result["error"] = f"device identity: {exc}"
    return result


def _last_error(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if not lines:
        return ""
    try:
        value = json.loads(lines[-1])
    except json.JSONDecodeError:
        return lines[-1][:500]
    return str(value.get("error", ""))[:500] if isinstance(value, dict) else ""


def run_selftest() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as temporary:
        temporary_path = Path(temporary)
        secret_file = temporary_path / "device-namespace.key"
        init_secret(secret_file)
        sample = {
            "device_identity": {
                "mode": "derived",
                "secret_file": str(secret_file),
            },
            "accounts": [
                {
                    "name": "account-a",
                    "cdp_url": "http://127.0.0.1:9222",
                    "output_dir": str(temporary_path / "account-a"),
                },
                {
                    "name": "account-b",
                    "cdp_url": "http://127.0.0.1:9232",
                    "output_dir": str(temporary_path / "account-b"),
                    "target_id": "target-b",
                },
            ],
        }
        config_path = temporary_path / "accounts.json"
        config_path.write_text(json.dumps(sample), encoding="utf-8")
        loaded = load_config(config_path)
        assert len(loaded["accounts"]) == 2
        assert Path(loaded["device_identity"]["secret_file"]) == secret_file.resolve()
        command = build_command(
            loaded["accounts"][1],
            mode="token",
            timeout_ms=5000,
            replace=False,
        )
        assert "--target-id" in command
        assert "target-b" in command
    print("capture_accounts_selftest: ok")


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("--config", type=Path)
    value.add_argument("--mode", choices=("token", "full"))
    value.add_argument("--concurrency", type=int)
    value.add_argument("--timeout-ms", type=int)
    value.add_argument("--replace", action="store_true")
    value.add_argument("--selftest", action="store_true")
    return value


def main() -> int:
    args = parser().parse_args()
    if args.selftest:
        run_selftest()
        return 0
    if args.config is None:
        raise ValueError("--config is required")
    config = load_config(args.config)
    mode = args.mode or str(config.get("mode", "token"))
    if mode not in {"token", "full"}:
        raise ValueError("mode must be token or full")
    timeout_ms = args.timeout_ms or int(config.get("timeout_ms", 120000))
    if timeout_ms < 1000:
        raise ValueError("timeout_ms must be at least 1000")
    concurrency = args.concurrency or int(config.get("concurrency", 4))
    concurrency = max(1, min(concurrency, len(config["accounts"])))

    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = {
            executor.submit(
                run_account,
                account,
                mode=mode,
                timeout_ms=timeout_ms,
                replace=args.replace or bool(config.get("replace", False)),
                device_identity=config.get("device_identity"),
            ): str(account["name"])
            for account in config["accounts"]
        }
        for future in concurrent.futures.as_completed(futures):
            name = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                result = {
                    "name": name,
                    "ok": False,
                    "exit_code": 2,
                    "mode": mode,
                    "ready": False,
                    "file_count": 0,
                    "complete": None,
                    "error": str(exc),
                }
            results.append(result)
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))

    succeeded = sum(1 for result in results if result["ok"])
    summary = {
        "ok": succeeded == len(results),
        "mode": mode,
        "accounts": len(results),
        "succeeded": succeeded,
        "failed": len(results) - succeeded,
    }
    print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    return 0 if summary["ok"] else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(2)
