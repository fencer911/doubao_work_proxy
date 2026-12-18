#!/usr/bin/env python3
"""Offline checks for config, real account workers, authentication and shutdown."""
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("pool", HERE / "serve-accounts.py")
pool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pool)


def port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def request(port_number, path="/health", token=None, data=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(f"http://127.0.0.1:{port_number}" + path,
                                 data=None if data is None else json.dumps(data).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=2) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc)


def wait_ready(ports, process):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        assert process.poll() is None, "pool exited before listeners were ready"
        try:
            if all(request(number)[0] == 200 for number in ports):
                return
        except OSError:
            pass
        time.sleep(0.05)
    raise AssertionError("workers did not become ready")


def main():
    with tempfile.TemporaryDirectory(prefix="doubao-account-pool-test-") as directory:
        root = Path(directory).resolve()
        config = root / "accounts.json"
        rows = [{"name": "account-a", "port": port()}, {"name": "account-b", "port": port()}]
        assert rows[0]["port"] != rows[1]["port"]
        for index, row in enumerate(rows):
            account = root / row["name"]
            runtime = account / "runtime"
            runtime.mkdir(parents=True)
            for filename in pool.REQUIRED:
                value = "{}" if filename.endswith(".json") else "fixture-" + row["name"]
                if filename == "query.txt":
                    value = "scene=chatsse&device_id=" + str(index + 1)
                if filename == "bdms-profile.json":
                    value = json.dumps({"browser_name": "Chrome", "state_word": 0, "signal_word": 0,
                        "integrity": [], "tamper_byte": 0, "environment": {},
                        "permissions": {"own_granted": False, "own_readonly": False,
                                        "proto_granted": False, "proto_readonly": False}})
                (runtime / filename).write_text(value)
            (account / "adapter-token.txt").write_text(str(index) * 64)
        config.write_text(json.dumps({"accounts": rows}))
        parent = dict(os.environ, DOUBAO_COOKIE="wrong-cookie", DOUBAO_QUERY="wrong-query",
                      DOUBAO_MS_TOKEN="wrong-token", DOUBAO_SSE_TRACE_FILE="wrong-trace",
                      DOUBAO_CAPTURE_DIR="wrong-runtime", DOUBAO_TIMEOUT="1200")
        accounts = pool.account_environment(config, parent)
        assert accounts[0][2]["HOME"] != accounts[1][2]["HOME"]
        assert accounts[0][2]["DOUBAO_CAPTURE_DIR"] != accounts[1][2]["DOUBAO_CAPTURE_DIR"]
        assert all("DOUBAO_COOKIE" not in env and "DOUBAO_QUERY" not in env and "DOUBAO_MS_TOKEN" not in env
                   and "DOUBAO_SSE_TRACE_FILE" not in env and env["DOUBAO_SKIP_ENV_FILE"] == "1"
                   for _, _, env in accounts)
        for bad in ([rows[0], rows[0]], [{"name": "../account-a", "port": port()}],
                    [{"name": "account-a", "port": True}], None):
            config.write_text(json.dumps({"accounts": bad}))
            try:
                pool.account_environment(config)
                raise AssertionError("invalid configuration accepted")
            except ValueError:
                pass
        config.write_text(json.dumps({"accounts": rows}))
        token_b = root / "account-b/adapter-token.txt"
        token_b.write_text("0" * 64)
        try:
            pool.account_environment(config)
            raise AssertionError("duplicate token accepted")
        except ValueError:
            pass
        token_b.write_text("1" * 64)
        # Exercise real adapter startup and HTTP auth without any upstream requests.
        supervisor = root / "supervisor.py"
        supervisor.write_text("import sys\nsys.path.insert(0," + repr(str(HERE)) + ")\n"
                              "import importlib.util\ns=importlib.util.spec_from_file_location('pool'," + repr(str(HERE / "serve-accounts.py")) + ")\n"
                              "p=importlib.util.module_from_spec(s);s.loader.exec_module(p)\n"
                              "raise SystemExit(p.serve(p.account_environment(sys.argv[1]),config=sys.argv[1]))\n")
        with subprocess.Popen([sys.executable, str(supervisor), str(config)], env=parent,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            try:
                wait_ready([row["port"] for row in rows], process)
                assert pool.check_health(accounts) == 0
                for row in rows:
                    status, body = request(row["port"], "/v1/images/generations", "wrong", {"prompt": "offline"})
                    assert status == 401 and body["error"] == "unauthorized"
            finally:
                process.terminate()
                assert process.wait(timeout=15) == 0
        # Stub only generation, while retaining the adapter's real request routing/auth.
        worker = root / "worker.py"
        worker.write_text('''import os,sys,json
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from doubao_media_proxy import Config, make_handler, ThreadingHTTPServer
config=Config.from_env()
name=Path(os.environ['DOUBAO_RUNTIME_DIR']).parent.name
assert config.cookie=='fixture-'+name
assert config.tool_workspace_root==str(Path.home()/'DoubaoWork/chats')
def generate(kind,prompt,options):
    return {'status':'succeeded','kind':kind,'account':name,'worker_pid':os.getpid(),
            'media_urls':['https://fixture.invalid/'+name+'.png'],
            'video_urls':['https://fixture.invalid/'+name+'.mp4'] if kind=='video' else []}
client=SimpleNamespace(config=config,transport='http',generate=generate)
ThreadingHTTPServer(('127.0.0.1',int(os.environ['PORT'])),make_handler(client,os.environ['DOUBAO_PROXY_TOKEN'])).serve_forever()
''')
        supervisor.write_text(supervisor.read_text().replace("p.serve(p.account_environment(sys.argv[1]),config=sys.argv[1])",
            "p.serve(p.account_environment(sys.argv[1]),config=sys.argv[1],command=" + repr([sys.executable, str(worker), str(HERE.parent / "src")]) + ")"))
        pids = set()
        with subprocess.Popen([sys.executable, str(supervisor), str(config)], env=parent,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            try:
                wait_ready([row["port"] for row in rows], process)
                for index, row in enumerate(rows):
                    for kind in ("image", "video"):
                        status, body = request(row["port"], f"/v1/{kind}s/generations", str(index) * 64, {"prompt": "offline"})
                        assert status == 200 and body["account"] == row["name"] and body["kind"] == kind
                        pids.add(body["worker_pid"])
                    assert request(row["port"], "/v1/images/generations", str(1-index)*64, {"prompt": "offline"})[0] == 401
                assert len(pids) == 2
                before = {row['name']: request(row['port'], '/v1/images/generations', str(i)*64, {'prompt':'offline'})[1]['worker_pid']
                          for i, row in enumerate(rows)}
                # Add an account without replacing either original process.
                third = {"name": "account-c", "port": port()}
                import shutil
                shutil.copytree(root / 'account-b', root / 'account-c')
                (root / 'account-c/adapter-token.txt').write_text('2'*64)
                (root / 'account-c/runtime/cookie.txt').write_text('fixture-account-c')
                temp = root / '.manifest.tmp'
                temp.write_text(json.dumps({'accounts': rows+[third], 'revision': 'added'}))
                temp.replace(config)
                wait_ready([third['port']], process)
                status, body = request(third['port'], '/v1/videos/generations', '2'*64, {'prompt':'offline'})
                assert status == 200 and body['account'] == 'account-c'
                third_pid = body['worker_pid']
                assert request(third['port'], '/v1/images/generations', '0'*64, {'prompt':'offline'})[0] == 401
                for i, row in enumerate(rows):
                    assert request(row['port'], '/v1/images/generations', str(i)*64, {'prompt':'offline'})[1]['worker_pid'] == before[row['name']]
                # A malformed update leaves all working listeners in place.
                temp.write_text('{invalid-json'); temp.replace(config)
                time.sleep(1.2)
                assert request(rows[0]['port'])[0] == 200
                temp.write_text(json.dumps({'accounts': rows, 'revision':'removed'})); temp.replace(config)
                deadline = time.monotonic()+10
                while time.monotonic()<deadline:
                    try:
                        if json.loads((root/'.pool-state.json').read_text()).get('revision') == 'removed': break
                    except (OSError, ValueError): pass
                    time.sleep(.05)
                else: raise AssertionError('removal not acknowledged')
                try:
                    os.kill(third_pid,0)
                    raise AssertionError('removed worker survived')
                except ProcessLookupError: pass
                assert request(rows[0]['port'], '/v1/images/generations','0'*64,{'prompt':'offline'})[1]['worker_pid']==before['account-a']
                os.kill(next(iter(pids)), signal.SIGTERM)
                assert process.wait(timeout=15) == 1
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=15)
        for pid in pids:
            try:
                os.kill(pid, 0)
                raise AssertionError("worker survived supervisor shutdown")
            except ProcessLookupError:
                pass
    print("account_pool_selftest: ok (isolation, validation, real startup, auth, image/video fixture routing, hot add/remove, unchanged PIDs, invalid reload, shutdown, child failure)")


if __name__ == "__main__":
    main()
