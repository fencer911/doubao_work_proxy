#!/usr/bin/env python3
"""Export a logged-in DoubaoWork account into the single-container account layout."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import zipfile

ROOT = Path(__file__).resolve().parent.parent
REQUIRED = ("cookie.txt", "headers.json", "query.txt", "request-body.json", "device-id.txt", "bdms-profile.json")
WINDOWS = os.name == "nt"


class ExportError(ValueError):
    """A diagnostic that contains no captured data or credential values."""


def valid_account_name(name):
    return (isinstance(name, str) and bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name))
            and not re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", name, re.IGNORECASE))


def is_link(path):
    if path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)()):
        return True
    if WINDOWS:
        try:
            return bool(getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except FileNotFoundError:
            pass
    return False


def protect_directory(path):
    if not WINDOWS:
        os.chmod(path, 0o700)
        return
    # chmod does not set a Windows DACL. New files inherit this private root ACL.
    script = """$ErrorActionPreference='Stop'
$user=[System.Security.Principal.WindowsIdentity]::GetCurrent().User
$acl=New-Object System.Security.AccessControl.DirectorySecurity
$acl.SetAccessRuleProtection($true,$false)
$acl.SetOwner($user)
foreach($sid in @($user,(New-Object System.Security.Principal.SecurityIdentifier('S-1-5-18')))) {
  $rule=New-Object System.Security.AccessControl.FileSystemAccessRule($sid,'FullControl','ContainerInherit,ObjectInherit','None','Allow')
  $acl.AddAccessRule($rule)
}
Set-Acl -LiteralPath $env:DOUBAO_EXPORT_ACL_PATH -AclObject $acl
"""
    env = dict(os.environ, DOUBAO_EXPORT_ACL_PATH=str(path))
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode:
        raise ExportError("Windows account directory ACL setup failed")


def private_write(path, data):
    fd, temporary = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def load_accounts(path):
    value = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {"accounts": []}
    if (not isinstance(value, dict) or set(value) - {"accounts", "revision"}
            or not isinstance(value.get("accounts"), list)
            or ("revision" in value and not isinstance(value["revision"], str))):
        raise ExportError("invalid accounts.json")
    names, ports = set(), set()
    for row in value["accounts"]:
        if not isinstance(row, dict) or set(row) != {"name", "port"}:
            raise ExportError("invalid account record")
        name, port = row["name"], row["port"]
        if not valid_account_name(name):
            raise ExportError("invalid account name")
        if type(port) is not int or not 1024 <= port <= 65535 or name.casefold() in names or port in ports:
            raise ExportError("invalid or duplicate account port/name")
        names.add(name.casefold())
        ports.add(port)
    return value


def validate_runtime(runtime):
    if is_link(runtime):
        raise ExportError("runtime directory must not be a symlink")
    for filename in REQUIRED:
        file = runtime / filename
        if is_link(file) or not file.is_file() or file.resolve().parent != runtime.resolve() or not file.read_bytes().strip():
            raise ExportError("incomplete runtime")
    for filename in ("headers.json", "request-body.json", "bdms-profile.json"):
        if not isinstance(json.loads((runtime / filename).read_text(encoding="utf-8-sig")), dict):
            raise ExportError("invalid runtime JSON")


def validate_tree_without_symlinks(directory):
    if is_link(directory):
        raise ExportError("account workspace must not be a symlink")
    for file in directory.rglob("*"):
        if is_link(file):
            raise ExportError("account workspace contains a symlink")


def run_capture_command(command, args, *, profile_capture=False):
    events = queue.Queue()
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8", errors="replace") as process:
        def read_output():
            for line in process.stdout:
                events.put(line)
            events.put(None)
        threading.Thread(target=read_output, daemon=True).start()
        deadline, result = time.monotonic() + args.timeout + 15, {}
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ExportError("capture timed out")
                try:
                    line = events.get(timeout=remaining)
                except queue.Empty:
                    raise ExportError("capture timed out")
                if line is None:
                    break
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("ready"):
                    print("ready=true：请在该豆包工作账号中发送一条普通消息。" if not args.refresh
                          else "ready=true：正在刷新登录态。", flush=True)
                if "ok" in event:
                    result = event
            status = process.wait(timeout=max(1, deadline - time.monotonic()))
            if status != 0 or result.get("ok") is not True or (not args.refresh and result.get("complete") is not True):
                if profile_capture:
                    code = result.get("error", "PROFILE_CAPTURE_FAILED")
                    if not isinstance(code, str) or not re.fullmatch(r"PROFILE_[A-Z_]+", code):
                        code = "PROFILE_CAPTURE_FAILED"
                    raise ExportError("profile capture failed: " + code)
                raise ExportError("capture failed; check login, CDP port and matching BDMS profile")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def capture_runtime(runtime, args, profile):
    node = shutil.which("node")
    if not node:
        raise ExportError("Node.js 22+ is required")
    if not args.refresh and profile is None:
        print("profile_capture_started=true：正在读取当前客户端签名环境。", flush=True)
        command = [node, str(Path(__file__).with_name("capture-profile.mjs")),
            "--cdp-url", args.cdp_url, "--output-dir", str(runtime),
            "--timeout-ms", str(min(args.timeout * 1000, 30000))]
        if args.target_id:
            command += ["--target-id", args.target_id]
        run_capture_command(command, args, profile_capture=True)
        profile = runtime / "bdms-profile.json"
        if is_link(profile) or not profile.is_file():
            raise ExportError("profile capture failed: PROFILE_OUTPUT_MISSING")
        print("profile_capture_ok=true source=current_client", flush=True)
    command = [node, str(Path(__file__).with_name("capture-runtime.mjs")),
        "--mode", "token" if args.refresh else "full", "--cdp-url", args.cdp_url,
        "--output-dir", str(runtime), "--account-label", args.account,
        "--timeout-ms", str(args.timeout * 1000)]
    if profile:
        command += ["--profile-file", str(profile)]
    if args.target_id:
        command += ["--target-id", args.target_id]
    run_capture_command(command, args)


def export_account(args, capture=capture_runtime):
    if not valid_account_name(args.account):
        raise ExportError("invalid account name")
    endpoint = urlsplit(args.cdp_url)
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname or endpoint.username or endpoint.password:
        raise ExportError("invalid CDP URL")
    root = Path(args.accounts_dir).resolve()
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock = root / ".export-lock"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise ExportError("another export is running; inspect .export-lock before removing a stale lock")
    try:
        protect_directory(root)
        manifest = root / "accounts.json"
        if is_link(manifest):
            raise ExportError("accounts.json must not be a symlink")
        original = manifest.read_bytes() if manifest.exists() else None
        config = load_accounts(manifest)
        if any(row["name"].casefold() == args.account.casefold() and row["name"] != args.account for row in config["accounts"]):
            raise ExportError("account name differs only by letter case; use the original name")
        current = next((row for row in config["accounts"] if row["name"] == args.account), None)
        used_ports = {row["port"] for row in config["accounts"] if row["name"] != args.account}
        port = args.adapter_port if args.adapter_port is not None else (current["port"] if current else next((p for p in range(8765, 65536) if p not in used_ports), None))
        if type(port) is not int or not 1024 <= port <= 65535 or port in used_ports:
            raise ExportError("invalid or duplicate adapter port")
        final = root / args.account
        if is_link(final) or (final.exists() and not final.is_dir()):
            raise ExportError("account path must be an ordinary directory")
        if final.exists() and not (args.replace or args.refresh):
            raise ExportError("account already exists; use --replace or --refresh")
        if args.refresh and not final.is_dir():
            raise ExportError("--refresh requires an existing complete account")
        if is_link(final / "home") or is_link(final / "adapter-token.txt"):
            raise ExportError("account home/token must not be a symlink")
        if is_link(final / "runtime"):
            raise ExportError("account runtime must not be a symlink")
        if (final / "home").is_dir():
            validate_tree_without_symlinks(final / "home")
        archive = root / (args.account + ".zip")
        if args.archive and (is_link(archive) or (archive.exists() and not archive.is_file())):
            raise ExportError("archive path must be an ordinary file")
        profile = Path(args.profile_file).expanduser().resolve() if args.profile_file else None
        if profile is not None and not profile.is_file():
            raise ExportError("explicit --profile-file does not exist")
        if profile:
            print("profile_file=" + str(profile), flush=True)
        with tempfile.TemporaryDirectory(prefix=".export-", dir=root) as temporary:
            stage = Path(temporary) / args.account
            stage.mkdir(mode=0o700)
            runtime = stage / "runtime"
            runtime.mkdir(mode=0o700)
            (stage / "home").mkdir(mode=0o700)
            if args.refresh:
                validate_runtime(final / "runtime")
                for file in REQUIRED + ("ms-token.txt", "profile-capture-manifest.json"):
                    source = final / "runtime" / file
                    if is_link(source):
                        raise ExportError("runtime file must not be a symlink")
                    if source.is_file():
                        shutil.copy2(source, runtime / file)
            capture(runtime, args, profile)
            validate_runtime(runtime)
            token_file = final / "adapter-token.txt"
            token = token_file.read_text(encoding="utf-8-sig").strip() if token_file.exists() else secrets.token_hex(32)
            if len(token) < 32 or not token.isascii() or any(c.isspace() for c in token):
                raise ExportError("invalid existing adapter token")
            for row in config["accounts"]:
                if row["name"] != args.account:
                    other = root / row["name"] / "adapter-token.txt"
                    if other.is_file() and other.read_text(encoding="utf-8-sig").strip() == token:
                        raise ExportError("duplicate adapter token")
            private_write(stage / "adapter-token.txt", (token + "\n").encode())
            for file in runtime.iterdir():
                if file.is_file():
                    os.chmod(file, 0o600)
            if current:
                current["port"] = port
            else:
                config["accounts"].append({"name": args.account, "port": port})
            staged_archive = Path(temporary) / "account.zip"
            if args.archive:
                with zipfile.ZipFile(staged_archive, "w", zipfile.ZIP_DEFLATED) as bundle:
                    for file in stage.rglob("*"):
                        bundle.write(file, arcname=str(file.relative_to(stage.parent)))
                os.chmod(staged_archive, 0o600)
            backups = root / ".backups"
            if is_link(backups):
                raise ExportError("backup directory must not be a symlink")
            backups.mkdir(mode=0o700, exist_ok=True)
            backup = backups / (args.account + "-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
            backup.mkdir(mode=0o700)
            if original is not None:
                private_write(backup / "accounts.json", original)
            moved = installed = home_moved = archive_replaced = False
            try:
                if final.exists():
                    os.replace(final, backup / args.account)
                    moved = True
                    # Keep this account's accumulated tool/media workspace.
                    if (backup / args.account / "home").exists():
                        shutil.rmtree(stage / "home")
                        os.replace(backup / args.account / "home", stage / "home")
                        home_moved = True
                os.replace(stage, final)
                installed = True
                private_write(manifest, (json.dumps(config, indent=2) + "\n").encode())
                if args.archive:
                    if archive.exists():
                        shutil.copy2(archive, backup / "account.zip")
                    os.replace(staged_archive, archive)
                    archive_replaced = True
            except BaseException:
                if archive_replaced:
                    archive.unlink(missing_ok=True)
                    if (backup / "account.zip").exists():
                        os.replace(backup / "account.zip", archive)
                if home_moved:
                    os.replace((final if installed else stage) / "home", backup / args.account / "home")
                if installed:
                    shutil.rmtree(final)
                if moved:
                    os.replace(backup / args.account, final)
                if original is None:
                    manifest.unlink(missing_ok=True)
                else:
                    private_write(manifest, original)
                raise
        print(f"export_ok=true account={args.account} adapter_port={port}")
        print("account_dir=" + str(final))
        print("accounts_file=" + str(manifest))
        print("backup_dir=" + str(backup))
        if args.archive:
            print("archive_file=" + str(root / (args.account + ".zip")))
        return final
    finally:
        lock.rmdir()


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", help="local label, e.g. account-b")
    parser.add_argument("--cdp-url", default="http://127.0.0.1:9222")
    parser.add_argument("--adapter-port", type=int, help="default: existing port or next free port from 8765")
    parser.add_argument("--accounts-dir", default=str(ROOT / "runtime/account-pool"))
    parser.add_argument("--profile-file", help="optional matching BDMS profile; full export measures the current client when omitted")
    parser.add_argument("--target-id", default="")
    parser.add_argument("--timeout", type=int, default=180, help="capture timeout in seconds")
    parser.add_argument("--replace", action="store_true", help="recapture existing account with backup")
    parser.add_argument("--refresh", action="store_true", help="refresh only cookie/token of an initialized account")
    parser.add_argument("--archive", action="store_true", help="also create a private ZIP for upload")
    args = parser.parse_args()
    if not args.account:
        if not sys.stdin.isatty():
            parser.error("--account is required for non-interactive execution")
        args.account = input("账号名称，例如 account-b：").strip()
        args.cdp_url = input("CDP 地址 [http://127.0.0.1:9222]：").strip() or args.cdp_url
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    # Windows has no process umask; private ACL setup is handled by
    # protect_directory() after the account root is created.
    if hasattr(os, "umask"):
        os.umask(0o077)
    try:
        export_account(args)
        return 0
    except KeyboardInterrupt:
        print("export_cancelled=true", file=sys.stderr)
        return 130
    except ExportError as exc:
        print("export_failed=true reason=" + str(exc), file=sys.stderr)
        return 2
    except (OSError, ValueError, subprocess.SubprocessError):
        print("export_failed=true：检查登录态、CDP 端口、Node.js 22+、profile 和目录权限。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
