#!/usr/bin/env python3
"""Derive and apply a stable per-account Doubao device identity."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, unquote_plus


DEVICE_ID_RE = re.compile(r"^[0-9]{16}$")
QUERY_DEVICE_FIELDS = ("device_id", "tea_uuid")
DERIVATION_CONTEXT = b"doubao-device-identity-v1\x00"


class DeviceIdentityError(ValueError):
    """Raised when a runtime cannot hold one coherent device identity."""


def _private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        os.chmod(path, 0o700)


def _write_private_file(path: Path, payload: bytes, *, replace: bool) -> None:
    _private_directory(path.parent)
    flags = os.O_WRONLY | os.O_CREAT
    flags |= os.O_TRUNC if replace else os.O_EXCL
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    if os.name != "nt":
        os.chmod(path, 0o600)


def init_secret(path: Path, *, replace: bool = False) -> None:
    _write_private_file(path, secrets.token_bytes(32), replace=replace)


def read_secret(path: Path) -> bytes:
    try:
        value = path.read_bytes()
    except FileNotFoundError as exc:
        raise DeviceIdentityError(f"device namespace secret does not exist: {path}") from exc
    if len(value) < 32:
        raise DeviceIdentityError("device namespace secret must contain at least 32 bytes")
    if os.name != "nt":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            raise DeviceIdentityError(
                f"device namespace secret is not private (mode {mode:04o}): {path}"
            )
    return value


def derive_device_id(secret: bytes, account: str) -> str:
    label = account.strip()
    if not label:
        raise DeviceIdentityError("account label must not be empty")
    digest = hmac.new(secret, DERIVATION_CONTEXT + label.encode("utf-8"), hashlib.sha256)
    number = int.from_bytes(digest.digest(), "big") % 9_000_000_000_000_000
    return str(number + 1_000_000_000_000_000)


def _query_values(query: str) -> tuple[dict[str, str], dict[str, int]]:
    values: dict[str, str] = {}
    counts = {name: 0 for name in QUERY_DEVICE_FIELDS}
    for segment in query.strip().split("&"):
        raw_key, separator, raw_value = segment.partition("=")
        if not separator:
            raw_value = ""
        key = unquote_plus(raw_key)
        if key in counts:
            counts[key] += 1
            values[key] = unquote_plus(raw_value)
    return values, counts


def _replace_query_identity(query: str, device_id: str) -> str:
    _, counts = _query_values(query)
    for name, count in counts.items():
        if count != 1:
            raise DeviceIdentityError(
                f"query.txt must contain exactly one {name}; found {count}"
            )
    output: list[str] = []
    for segment in query.strip().split("&"):
        raw_key, separator, _ = segment.partition("=")
        key = unquote_plus(raw_key)
        if key in QUERY_DEVICE_FIELDS:
            output.append(f"{raw_key}={quote_plus(device_id)}")
        else:
            output.append(segment if separator else raw_key)
    return "&".join(output) + "\n"


def _rewrite_local_device_ids(value: Any, device_id: str) -> tuple[Any, int]:
    if isinstance(value, dict):
        changed = 0
        output: dict[str, Any] = {}
        for key, item in value.items():
            if key == "local_device_id":
                output[key] = device_id
                changed += 1
            else:
                output[key], count = _rewrite_local_device_ids(item, device_id)
                changed += count
        return output, changed
    if isinstance(value, list):
        changed = 0
        output_list: list[Any] = []
        for item in value:
            rewritten, count = _rewrite_local_device_ids(item, device_id)
            output_list.append(rewritten)
            changed += count
        return output_list, changed
    if isinstance(value, str) and "local_device_id" in value:
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError:
                return value, 0
            rewritten, changed = _rewrite_local_device_ids(decoded, device_id)
            if changed:
                return json.dumps(
                    rewritten,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ), changed
    return value, 0


def _render_request_body(path: Path, device_id: str) -> tuple[bytes, int]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise DeviceIdentityError(f"required runtime file does not exist: {path}") from exc
    except json.JSONDecodeError as exc:
        raise DeviceIdentityError(f"request-body.json is invalid JSON: {exc}") from exc
    rewritten, count = _rewrite_local_device_ids(body, device_id)
    if count == 0:
        raise DeviceIdentityError("request-body.json contains no local_device_id field")
    return (json.dumps(rewritten, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), count


def _read_required(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise DeviceIdentityError(f"required runtime file does not exist: {path}") from exc


def _stage_private(path: Path, payload: bytes) -> Path:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        if os.name != "nt":
            os.chmod(temporary_path, 0o600)
        return temporary_path
    except Exception:
        try:
            temporary_path.unlink()
        except OSError:
            pass
        raise


def apply_identity(runtime_dir: Path, account: str, secret_file: Path) -> dict[str, Any]:
    runtime = runtime_dir.expanduser().resolve()
    if not runtime.is_dir():
        raise DeviceIdentityError(f"runtime directory does not exist: {runtime}")
    secret = read_secret(secret_file.expanduser().resolve())
    device_id = derive_device_id(secret, account)
    query_path = runtime / "query.txt"
    body_path = runtime / "request-body.json"
    device_path = runtime / "device-id.txt"

    query_payload = _replace_query_identity(_read_required(query_path), device_id).encode(
        "utf-8"
    )
    body_payload, local_device_fields = _render_request_body(body_path, device_id)
    payloads = {
        query_path: query_payload,
        body_path: body_payload,
        device_path: (device_id + "\n").encode("ascii"),
    }

    _private_directory(runtime)
    staged: dict[Path, Path] = {}
    try:
        for path, payload in payloads.items():
            staged[path] = _stage_private(path, payload)
        for path, temporary in staged.items():
            os.replace(temporary, path)
            if os.name != "nt":
                os.chmod(path, 0o600)
    finally:
        for temporary in staged.values():
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    result = validate_identity(runtime, account=account, secret_file=secret_file)
    result["changed_files"] = ["device-id.txt", "query.txt", "request-body.json"]
    result["local_device_id_fields"] = local_device_fields
    return result


def _collect_local_device_ids(value: Any) -> list[str]:
    values: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "local_device_id":
                values.append(str(item))
            else:
                values.extend(_collect_local_device_ids(item))
    elif isinstance(value, list):
        for item in value:
            values.extend(_collect_local_device_ids(item))
    elif isinstance(value, str) and "local_device_id" in value:
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                values.extend(_collect_local_device_ids(json.loads(value)))
            except json.JSONDecodeError:
                pass
    return values


def validate_identity(
    runtime_dir: Path,
    *,
    account: str = "",
    secret_file: Path | None = None,
) -> dict[str, Any]:
    runtime = runtime_dir.expanduser().resolve()
    query_path = runtime / "query.txt"
    body_path = runtime / "request-body.json"
    device_path = runtime / "device-id.txt"
    device_id = _read_required(device_path).strip()
    if not DEVICE_ID_RE.fullmatch(device_id):
        raise DeviceIdentityError("device-id.txt must contain exactly 16 decimal digits")

    query_values, query_counts = _query_values(_read_required(query_path))
    for name, count in query_counts.items():
        if count != 1:
            raise DeviceIdentityError(
                f"query.txt must contain exactly one {name}; found {count}"
            )
        if query_values[name] != device_id:
            raise DeviceIdentityError(f"query {name} does not match device-id.txt")

    try:
        body = json.loads(_read_required(body_path))
    except json.JSONDecodeError as exc:
        raise DeviceIdentityError(f"request-body.json is invalid JSON: {exc}") from exc
    local_values = _collect_local_device_ids(body)
    if not local_values:
        raise DeviceIdentityError("request-body.json contains no local_device_id field")
    if any(value != device_id for value in local_values):
        raise DeviceIdentityError("request-body.json contains inconsistent local_device_id values")

    derived_match: bool | None = None
    if account or secret_file is not None:
        if not account or secret_file is None:
            raise DeviceIdentityError("--account and --secret-file must be used together")
        expected = derive_device_id(read_secret(secret_file.expanduser().resolve()), account)
        if device_id != expected:
            raise DeviceIdentityError("runtime device identity does not match the account label")
        derived_match = True

    if os.name != "nt":
        for path in (query_path, body_path, device_path):
            mode = stat.S_IMODE(path.stat().st_mode)
            if mode & 0o077:
                raise DeviceIdentityError(f"runtime file is not private (mode {mode:04o}): {path}")

    return {
        "ok": True,
        "runtime_dir": str(runtime),
        "format": "16-digit-decimal",
        "query_fields": list(QUERY_DEVICE_FIELDS),
        "local_device_id_fields": len(local_values),
        "derived_match": derived_match,
    }


def run_selftest() -> None:
    def write_runtime(root: Path, *, duplicate: bool = False) -> None:
        _private_directory(root)
        suffix = "&device_id=9999999999999999" if duplicate else ""
        _write_private_file(
            root / "query.txt",
            (
                "aid=1044603&device_id=1111111111111111&keep=a%2Fb"
                "&tea_uuid=1111111111111111" + suffix + "\n"
            ).encode("ascii"),
            replace=False,
        )
        body = {
            "unchanged": {"value": 7},
            "option": {
                "conversation_init_ext": {
                    "agent_task_param": json.dumps(
                        {"local_device_id": "1111111111111111", "device_name": "test"}
                    )
                },
                "general_task_param": {
                    "agent_task_param": {
                        "local_device_id": "1111111111111111",
                        "device_name": "test",
                    }
                },
            },
            "ext": {
                "general_task_param": json.dumps(
                    {
                        "agent_task_param": {
                            "local_device_id": "1111111111111111",
                            "keep": True,
                        },
                        "agent_task_param_change": {"device_changed": False},
                    }
                )
            },
        }
        _write_private_file(
            root / "request-body.json",
            (json.dumps(body, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            replace=False,
        )

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        secret_file = root / "namespace.key"
        init_secret(secret_file)
        first = root / "account-a"
        second = root / "account-b"
        write_runtime(first)
        write_runtime(second)
        original_query = (first / "query.txt").read_text(encoding="utf-8")
        original_body = json.loads((first / "request-body.json").read_text(encoding="utf-8"))

        apply_identity(first, "account-a", secret_file)
        first_id = (first / "device-id.txt").read_text(encoding="ascii").strip()
        assert DEVICE_ID_RE.fullmatch(first_id)
        first_once = {path.name: path.read_bytes() for path in first.iterdir()}
        apply_identity(first, "account-a", secret_file)
        assert first_once == {path.name: path.read_bytes() for path in first.iterdir()}

        apply_identity(second, "account-b", secret_file)
        second_id = (second / "device-id.txt").read_text(encoding="ascii").strip()
        assert first_id != second_id
        assert validate_identity(
            first, account="account-a", secret_file=secret_file
        )["local_device_id_fields"] == 3
        assert "keep=a%2Fb" in (first / "query.txt").read_text(encoding="utf-8")
        assert "keep=a%2Fb" in original_query
        rewritten_body = json.loads((first / "request-body.json").read_text(encoding="utf-8"))
        assert rewritten_body["unchanged"] == original_body["unchanged"]
        assert json.loads(rewritten_body["ext"]["general_task_param"])[
            "agent_task_param_change"
        ]["device_changed"] is False

        missing = root / "missing"
        _private_directory(missing)
        _write_private_file(
            missing / "query.txt",
            b"device_id=1111111111111111&tea_uuid=1111111111111111\n",
            replace=False,
        )
        try:
            apply_identity(missing, "missing", secret_file)
        except DeviceIdentityError as exc:
            assert "request-body.json" in str(exc)
        else:
            raise AssertionError("missing request body was accepted")

        duplicate = root / "duplicate"
        write_runtime(duplicate, duplicate=True)
        try:
            apply_identity(duplicate, "duplicate", secret_file)
        except DeviceIdentityError as exc:
            assert "exactly one device_id" in str(exc)
        else:
            raise AssertionError("duplicate query device_id was accepted")

        _write_private_file(first / "device-id.txt", b"invalid\n", replace=True)
        try:
            validate_identity(first)
        except DeviceIdentityError as exc:
            assert "16 decimal digits" in str(exc)
        else:
            raise AssertionError("invalid device ID was accepted")
    print("device_identity_selftest: ok")


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    initialize = commands.add_parser("init-secret", help="create a private namespace secret")
    initialize.add_argument("--secret-file", type=Path, required=True)
    initialize.add_argument("--replace", action="store_true")

    apply = commands.add_parser("apply", help="derive and apply one account identity")
    apply.add_argument("--runtime-dir", type=Path, required=True)
    apply.add_argument("--account", required=True)
    apply.add_argument("--secret-file", type=Path, required=True)

    validate = commands.add_parser("labs", help="labs runtime identity consistency")
    validate.add_argument("--runtime-dir", type=Path, required=True)
    validate.add_argument("--account", default="")
    validate.add_argument("--secret-file", type=Path)

    commands.add_parser("selftest", help="run offline identity checks")
    return parser


def main() -> int:
    args = make_parser().parse_args()
    if args.command == "init-secret":
        init_secret(args.secret_file.expanduser().resolve(), replace=args.replace)
        result = {"ok": True, "secret_file": str(args.secret_file.expanduser().resolve())}
    elif args.command == "apply":
        result = apply_identity(args.runtime_dir, args.account, args.secret_file)
    elif args.command == "labs":
        result = validate_identity(
            args.runtime_dir,
            account=args.account,
            secret_file=args.secret_file,
        )
    elif args.command == "selftest":
        run_selftest()
        return 0
    else:
        raise DeviceIdentityError("unknown command")
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


def cli() -> int:
    try:
        return main()
    except (DeviceIdentityError, FileExistsError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=os.sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(cli())
