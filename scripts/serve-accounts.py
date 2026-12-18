#!/usr/bin/env python3
"""Run isolated account adapters in one container; no account state is shared."""

import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
REQUIRED = ("cookie.txt", "headers.json", "query.txt", "request-body.json",
            "device-id.txt", "bdms-profile.json")
COMMON = ("DOUBAO_BASE_URL", "DOUBAO_TIMEOUT", "DOUBAO_AGENT_FINISH_GRACE",
          "DOUBAO_BDMS_PAGE_ID", "DOUBAO_BDMS_AID", "DOUBAO_BDMS_SDK_VERSION",
          "DOUBAO_MAX_CONCURRENCY", "DOUBAO_TRANSCODE_DOWNLOAD_DIR",
          "DOUBAO_TRANSCODE_DOWNLOAD_BASE_URL", "DOUBAO_TRANSCODE_UPLOAD_ASSET")


def account_environment(config, parent=None):
    parent = dict(os.environ if parent is None else parent)
    path = Path(config).resolve(strict=True)
    document = json.loads(path.read_text())
    accounts = document.get("accounts") if isinstance(document, dict) else None
    if not isinstance(accounts, list):
        raise ValueError("accounts must be a list")
    result, names, ports, tokens, directories = [], set(), set(), set(), set()
    for row in accounts:
        if not isinstance(row, dict) or set(row) != {"name", "port"}:
            raise ValueError("each account requires only name and port")
        name, port = row["name"], row["port"]
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name):
            raise ValueError("invalid account name")
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("account port must be an integer from 1024 to 65535")
        if name in names or port in ports:
            raise ValueError("duplicate account name or port")
        names.add(name)
        ports.add(port)
        account = (path.parent / name).resolve(strict=True)
        if not account.is_dir() or account.parent != path.parent:
            raise ValueError("account directory must be inside the config directory")
        runtime = (account / "runtime").resolve(strict=True)
        if not runtime.is_dir() or runtime.parent != account:
            raise ValueError("runtime directory must be inside its account directory")
        home = account / "home"
        home.mkdir(mode=0o700, exist_ok=True)
        home = home.resolve(strict=True)
        if home.parent != account:
            raise ValueError("home directory must be inside its account directory")
        for directory in (runtime, home):
            if directory in directories:
                raise ValueError("account directories must be unique")
            directories.add(directory)
        for filename in REQUIRED:
            file = runtime / filename
            if not file.is_file() or file.resolve().parent != runtime:
                raise ValueError(f"missing or misplaced runtime file: {name}/{filename}")
        token_file = account / "adapter-token.txt"
        if not token_file.is_file() or token_file.resolve().parent != account:
            raise ValueError(f"missing or misplaced adapter token file: {name}")
        token = token_file.read_text().strip()
        if len(token) < 32 or any(char.isspace() for char in token) or not token.isascii():
            raise ValueError(f"adapter token must contain at least 32 ASCII characters: {name}")
        if token in tokens:
            raise ValueError("each account requires a distinct adapter token")
        tokens.add(token)
        # Drop inherited single-account file paths, tokens, query and trace state.
        env = {key: value for key, value in parent.items() if not key.startswith("DOUBAO_")}
        env.update({key: parent[key] for key in COMMON if key in parent})
        env.update({
            "HOME": str(home), "HOST": "0.0.0.0", "PORT": str(port),
            "DOUBAO_RUNTIME_DIR": str(runtime), "DOUBAO_CAPTURE_DIR": str(runtime),
            "DOUBAO_TOOL_WORKSPACE_ROOT": str(home / "DoubaoWork/chats"),
            "DOUBAO_PROXY_TOKEN": token, "DOUBAO_SKIP_ENV_FILE": "1",
            "DOUBAO_TRANSPORT": "http", "DOUBAO_GENERATION_MODE": "protocol",
            "DOUBAO_TOOL_LOCAL": "1", "PYTHONDONTWRITEBYTECODE": "1",
        })
        env.update({key: str(runtime / filename) for key, filename in (
            ("DOUBAO_COOKIE_FILE", "cookie.txt"), ("DOUBAO_HEADERS_FILE", "headers.json"),
            ("DOUBAO_BODY_TEMPLATE", "request-body.json"),
            ("DOUBAO_BDMS_PROFILE_FILE", "bdms-profile.json"),
            ("DOUBAO_TOOL_DEVICE_ID_FILE", "device-id.txt"),
        )})
        result.append((name, port, env))
    return result


def check_health(accounts, quiet=False):
    # Ignore inherited HTTP_PROXY settings when checking local child listeners.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for name, port, _ in accounts:
        try:
            with opener.open(f"http://127.0.0.1:{port}/health", timeout=3) as response:
                result = json.load(response)
            if result.get("ok") is not True or result.get("transport") != "http" or result.get("generation_mode") != "protocol":
                raise ValueError("unexpected health response")
        except Exception:
            if not quiet:
                print(f"account_unhealthy={name}", file=sys.stderr, flush=True)
            return 1
    if not quiet:
        print(f"account_pool_healthy={len(accounts)}", flush=True)
    return 0


def pool_snapshot(config):
    path = Path(config).resolve(strict=True)
    before = path.read_bytes()
    accounts = account_environment(path)
    if path.read_bytes() != before:
        raise ValueError("account manifest changed during reload")
    return accounts, json.loads(before).get("revision", "")


def write_pool_state(config, revision, accounts):
    root = Path(config).resolve().parent
    with tempfile.NamedTemporaryFile(mode="w", dir=root, prefix=".pool-state-", delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump({"revision": revision, "pid": os.getpid(),
                       "accounts": [{"name": name, "port": port} for name, port, _ in accounts]}, file)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            temporary.replace(root / ".pool-state.json")
        finally:
            temporary.unlink(missing_ok=True)


def serve(accounts, command=None, stop_timeout=10, config=None):
    children = []
    stopping = False
    active = {}
    revision = None
    next_reload = 0

    def terminate(process):
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=stop_timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()

    def start(row):
        name, port, env = row
        process = subprocess.Popen(command or ["/bin/sh", str(ROOT / "scripts/start.sh"), "--allow-remote"],
                                   env=env, start_new_session=True)
        children.append((name, process))
        active[name] = row
        print(f"account_started={name} port={port}", flush=True)

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        for row in accounts:
            if stopping:
                break
            start(row)
        while not stopping:
            if config and time.monotonic() >= next_reload:
                next_reload = time.monotonic() + 1
                try:
                    candidate, candidate_revision = pool_snapshot(config)
                    desired = {row[0]: row for row in candidate}
                    if any(active[name] != desired[name] for name in active.keys() & desired.keys()):
                        raise ValueError("existing account changes require a restart")
                    for name, process in list(children):
                        if name not in desired:
                            terminate(process)
                            children.remove((name, process))
                            del active[name]
                            print(f"account_removed={name}", flush=True)
                    for row in candidate:
                        if row[0] not in active:
                            start(row)
                    # Acknowledge only a healthy, fully applied snapshot. The admin
                    # importer waits for this revision before creating the DB account.
                    if all(process.poll() is None for _, process in children) and check_health(candidate, quiet=True) == 0:
                        revision = candidate_revision
                        write_pool_state(config, revision, candidate)
                except (OSError, ValueError, TypeError, KeyError):
                    print("account_pool_reload_rejected", file=sys.stderr, flush=True)
            for name, process in children:
                if process.poll() is not None:
                    print(f"account_exited={name} status={process.returncode}", file=sys.stderr, flush=True)
                    return 1
            time.sleep(0.1)
        return 0
    finally:
        # Fail together: Docker restarts the pool if any account process exits.
        for _, process in children:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + stop_timeout
        for _, process in children:
            try:
                process.wait(timeout=max(0.01, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if config:
            (Path(config).resolve().parent / ".pool-state.json").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=os.environ.get("DOUBAO_ACCOUNTS_FILE", "/data/accounts/accounts.json"))
    parser.add_argument("--check", action="store_true", help="check every account's local health endpoint")
    args = parser.parse_args()
    try:
        accounts = account_environment(args.config)
        return check_health(accounts) if args.check else serve(accounts, config=args.config)
    except (OSError, ValueError, TypeError):
        # Errors never print config/runtime contents or credential values.
        print("account_pool_configuration_or_startup_error", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
