#!/usr/bin/env python3
"""Offline transactional export checks; capture data is synthetic."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import zipfile

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("exporter", HERE / "export-account.py")
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)


def main():
    calls = []
    profile_value = {"browser_name": "Chrome", "state_word": 0, "signal_word": 0,
        "integrity": [], "tamper_byte": 0, "environment": {},
        "permissions": {"own_granted": False, "own_readonly": False,
                        "proto_granted": False, "proto_readonly": False}}
    marker = "SYNTHETIC_SESSION_VALUE_MUST_NOT_BE_PRINTED"
    def capture(runtime, args, profile):
        calls.append(args.account)
        if args.refresh:
            (runtime / "cookie.txt").write_text(marker + "_refreshed")
            (runtime / "ms-token.txt").write_text("SYNTHETIC_NEW_TOKEN")
        else:
            files = {"cookie.txt": marker, "headers.json": '{}', "query.txt": "device_id=123&scene=chatsse",
                     "request-body.json": '{"fixture":true}', "device-id.txt": "123",
                     "bdms-profile.json": json.dumps(profile_value), "ms-token.txt": "SYNTHETIC_TOKEN"}
            for name, value in files.items():
                (runtime / name).write_text(value)

    with tempfile.TemporaryDirectory(prefix="account-export-test-") as temporary:
        root = Path(temporary).resolve() / "accounts"
        # Exercise UTF-8 paths independently of the system's locale.
        root = root.parent / "中文账号目录 with spaces" / "accounts"
        profile = Path(temporary) / "profile.json"
        profile.write_text(json.dumps(profile_value), encoding="utf-8")
        def args(name="account-a", **overrides):
            values = dict(account=name, cdp_url="http://127.0.0.1:9222", accounts_dir=str(root),
                profile_file=str(profile), adapter_port=None, replace=False, refresh=False,
                archive=True, target_id="", timeout=1)
            values.update(overrides)
            return SimpleNamespace(**values)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            a = exporter.export_account(args(), capture=capture)
            b = exporter.export_account(args("account-b"), capture=capture)
        manifest = root / "accounts.json"
        assert json.loads(manifest.read_text()) == {"accounts": [
            {"name": "account-a", "port": 8765}, {"name": "account-b", "port": 8766}]}
        token = (a / "adapter-token.txt").read_bytes()
        assert token != (b / "adapter-token.txt").read_bytes()
        if os.name != "nt":
            for file in (manifest, a / "adapter-token.txt", a / "runtime/cookie.txt", root / "account-a.zip"):
                assert file.stat().st_mode & 0o777 == 0o600
            for directory in (root, a, a / "runtime", a / "home"):
                assert directory.stat().st_mode & 0o777 == 0o700
        with zipfile.ZipFile(root / "account-b.zip") as archive:
            assert archive.testzip() is None
            assert archive.read("account-b/runtime/cookie.txt").decode() == marker
            assert not any("accounts.json" in name or ".backups" in name for name in archive.namelist())
        old = {name: (a / "runtime" / name).read_bytes() for name in exporter.REQUIRED}
        # The server importer adds a revision for pool acknowledgements. CLI refresh
        # must keep accepting and preserving this metadata.
        registry = json.loads(manifest.read_text())
        registry["revision"] = "fixture-import-revision"
        manifest.write_text(json.dumps(registry))
        profile_manifest = a / "runtime/profile-capture-manifest.json"
        profile_manifest.write_text('{"source":"current_client","fixture":true}', encoding="utf-8")
        profile_manifest_before = profile_manifest.read_bytes()
        media = a / "home/keep.txt"
        media.write_text("KEEP_WORKSPACE")
        inode = media.stat().st_ino
        with contextlib.redirect_stdout(output):
            exporter.export_account(args(refresh=True), capture=capture)
        assert (a / "adapter-token.txt").read_bytes() == token
        assert json.loads(manifest.read_text())["revision"] == "fixture-import-revision"
        assert (a / "runtime/profile-capture-manifest.json").read_bytes() == profile_manifest_before
        assert media.read_text() == "KEEP_WORKSPACE" and media.stat().st_ino == inode
        for filename in exporter.REQUIRED:
            if filename != "cookie.txt":
                assert (a / "runtime" / filename).read_bytes() == old[filename]
        assert (a / "runtime/cookie.txt").read_text() == marker + "_refreshed"
        with zipfile.ZipFile(root / "account-a.zip") as archive:
            assert "account-a/home/keep.txt" not in archive.namelist()
        backups = sorted((root / ".backups").glob("account-a-*"))
        assert (backups[-1] / "account-a/runtime/cookie.txt").read_text() == marker
        for bad in (args("../invalid"), args("account-c", adapter_port=8765), args("account-c", adapter_port=0),
                    args("account-z", refresh=True), args("CON"), args("lpt9"), args("ACCOUNT-A"), args()):
            before_calls = len(calls)
            try:
                exporter.export_account(bad, capture=capture)
                raise AssertionError("invalid input accepted")
            except exporter.ExportError:
                pass
            assert len(calls) == before_calls
        before = (a / "runtime/cookie.txt").read_bytes(), manifest.read_bytes(), token, media.read_bytes()
        def failed(runtime, capture_args, profile):
            (runtime / "cookie.txt").write_text("PARTIAL")
            raise exporter.ExportError("synthetic capture failure")
        with contextlib.redirect_stdout(output):
            try:
                exporter.export_account(args(replace=True), capture=failed)
                raise AssertionError("failed capture accepted")
            except exporter.ExportError:
                pass
        assert ((a / "runtime/cookie.txt").read_bytes(), manifest.read_bytes(),
                (a / "adapter-token.txt").read_bytes(), media.read_bytes()) == before
        write = exporter.private_write
        def fail_manifest(path, data):
            if path == manifest:
                exporter.private_write = write
                raise OSError("synthetic manifest failure")
            return write(path, data)
        exporter.private_write = fail_manifest
        try:
            with contextlib.redirect_stdout(output):
                try:
                    exporter.export_account(args(replace=True), capture=capture)
                    raise AssertionError("failed commit accepted")
                except OSError:
                    pass
        finally:
            exporter.private_write = write
        assert ((a / "runtime/cookie.txt").read_bytes(), manifest.read_bytes(),
                (a / "adapter-token.txt").read_bytes(), media.read_bytes()) == before
        replace = exporter.os.replace
        archive_path = root / "account-a.zip"
        old_archive = archive_path.read_bytes()
        def fail_archive(source, target):
            if Path(target) == archive_path:
                raise OSError("synthetic archive failure")
            return replace(source, target)
        exporter.os.replace = fail_archive
        try:
            with contextlib.redirect_stdout(output):
                try:
                    exporter.export_account(args(replace=True), capture=capture)
                    raise AssertionError("archive failure accepted")
                except OSError:
                    pass
        finally:
            exporter.os.replace = replace
        assert archive_path.read_bytes() == old_archive
        assert ((a / "runtime/cookie.txt").read_bytes(), manifest.read_bytes(),
                (a / "adapter-token.txt").read_bytes(), media.read_bytes()) == before
        if os.name != "nt":
            ms_file = a / "runtime/ms-token.txt"
            ms_old = ms_file.read_bytes()
            ms_file.unlink()
            ms_file.symlink_to(a / "adapter-token.txt")
            before_calls = len(calls)
            try:
                with contextlib.redirect_stdout(output):
                    exporter.export_account(args(refresh=True), capture=capture)
                raise AssertionError("symlink token accepted")
            except exporter.ExportError:
                pass
            assert len(calls) == before_calls
            ms_file.unlink()
            ms_file.write_bytes(ms_old)
        assert not (root / ".export-lock").exists()
        assert not list(root.glob(".export-*"))
        assert marker not in output.getvalue() and token.decode().strip() not in output.getvalue()
        # The real Node backend fails cleanly on an unavailable loopback CDP port.
        result = subprocess.run([sys.executable, str(HERE / "export-account.py"),
            "--account", "account-c", "--accounts-dir", str(root), "--profile-file", str(profile),
            "--cdp-url", "http://127.0.0.1:1", "--timeout", "1"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20)
        assert result.returncode == 2
        assert "export_failed=true" in result.stderr
        assert not (root / "account-c").exists() and manifest.read_bytes() == before[1]
        assert marker not in result.stdout + result.stderr
        # PowerShell-edited UTF-8 BOM registry is accepted; mixed-case duplicates fail.
        bom_file = Path(temporary) / "bom-registry.json"
        bom_file.write_text(json.dumps({"accounts": [{"name": "account-a", "port": 8765}]}), encoding="utf-8-sig")
        assert exporter.load_accounts(bom_file)["accounts"][0]["name"] == "account-a"
        bom_file.write_text(json.dumps({"accounts": [{"name": "account-a", "port": 8765},
            {"name": "ACCOUNT-A", "port": 8766}]}), encoding="utf-8")
        try:
            exporter.load_accounts(bom_file)
            raise AssertionError("case-insensitive duplicate accepted")
        except exporter.ExportError:
            pass
        # Execute the real Node pipe reader on a synthetic UTF-8 event emitter.
        fake_scripts = Path(temporary) / "测试 scripts"
        fake_scripts.mkdir()
        emitter = fake_scripts / "capture-runtime.mjs"
        emitter.write_text('''import fs from 'node:fs'; import path from 'node:path';
const args=process.argv.slice(2); const dir=args[args.indexOf('--output-dir')+1];
fs.writeFileSync(path.join(dir,'unicode-marker.txt'),'中文 fixture','utf8');
console.log(JSON.stringify({ready:true}));
console.log(JSON.stringify({ok:true,complete:true,outputDir:dir}));
''', encoding="utf-8")
        original_file = exporter.__file__
        exporter.__file__ = str(fake_scripts / "export-account.py")
        pipe_output = io.StringIO()
        try:
            emitter_runtime = fake_scripts / "中文 runtime"
            emitter_runtime.mkdir()
            with contextlib.redirect_stdout(pipe_output):
                exporter.capture_runtime(emitter_runtime, args(), profile)
            assert "ready=true" in pipe_output.getvalue()
            assert (emitter_runtime / "unicode-marker.txt").read_text(encoding="utf-8") == "中文 fixture"
        finally:
            exporter.__file__ = original_file
        # The real two-stage Node pipeline measures a new profile when no
        # profile argument is supplied. A measurement failure must never
        # start the message capture or replace an initialized account.
        profile_emitter = fake_scripts / "capture-profile.mjs"
        profile_emitter.write_text('''import fs from 'node:fs'; import path from 'node:path';
const args=process.argv.slice(2); const dir=args[args.indexOf('--output-dir')+1];
fs.writeFileSync(path.join(dir,'profile-stage.txt'),'CURRENT_CLIENT_FIXTURE');
fs.writeFileSync(path.join(dir,'bdms-profile.json'),JSON.stringify({browser_name:'Chrome',source:'measured_fixture'}));
console.log(JSON.stringify({ok:true,complete:true,mode:'profile'}));
''', encoding="utf-8")
        emitter.write_text('''import fs from 'node:fs'; import path from 'node:path';
const args=process.argv.slice(2); const dir=args[args.indexOf('--output-dir')+1];
if (args[args.indexOf('--profile-file')+1] !== path.join(dir,'bdms-profile.json')) process.exit(9);
if (!fs.existsSync(path.join(dir,'profile-stage.txt'))) process.exit(10);
for (const [name,value] of Object.entries({'cookie.txt':'SYNTHETIC_AUTO_SESSION','headers.json':'{}',
  'query.txt':'device_id=123','request-body.json':'{}','device-id.txt':'123','ms-token.txt':'SYNTHETIC_AUTO_TOKEN'}))
  fs.writeFileSync(path.join(dir,name),value);
console.log(JSON.stringify({ready:true}));
console.log(JSON.stringify({ok:true,complete:true,mode:'full'}));
''', encoding="utf-8")
        exporter.__file__ = str(fake_scripts / "export-account.py")
        try:
            with contextlib.redirect_stdout(output):
                auto = exporter.export_account(args("account-auto", profile_file=None))
            assert json.loads((auto / "runtime/bdms-profile.json").read_text())["source"] == "measured_fixture"
            assert "profile_capture_ok=true source=current_client" in output.getvalue()
            saved = manifest.read_bytes(), (auto / "runtime/cookie.txt").read_bytes()
            profile_emitter.write_text("console.log(JSON.stringify({ok:false,error:'PROFILE_SDK_UNSUPPORTED'})); process.exitCode=2;", encoding="utf-8")
            with contextlib.redirect_stdout(output):
                try:
                    exporter.export_account(args("account-auto", profile_file=None, replace=True))
                    raise AssertionError("profile failure accepted")
                except exporter.ExportError as error:
                    assert "PROFILE_SDK_UNSUPPORTED" in str(error)
            assert (manifest.read_bytes(), (auto / "runtime/cookie.txt").read_bytes()) == saved
            assert not (root / ".export-lock").exists() and not list(root.glob(".export-*"))
            assert "SYNTHETIC_AUTO_SESSION" not in output.getvalue()
        finally:
            exporter.__file__ = original_file
        # Audit the Windows ACL branch without claiming a native Windows run.
        if os.name != "nt":
            windows_before, run_before = exporter.WINDOWS, exporter.subprocess.run
            acl_calls = []
            def acl_run(command, **kwargs):
                acl_calls.append((command, kwargs))
                return SimpleNamespace(returncode=0)
            try:
                exporter.WINDOWS = True
                exporter.subprocess.run = acl_run
                exporter.protect_directory(root)
                command, options = acl_calls[0]
                assert command[0] == "powershell.exe" and "SetAccessRuleProtection($true,$false)" in command[-1]
                assert options["env"]["DOUBAO_EXPORT_ACL_PATH"] == str(root)
                assert options["stdout"] == subprocess.DEVNULL and options["stderr"] == subprocess.DEVNULL
            finally:
                exporter.WINDOWS, exporter.subprocess.run = windows_before, run_before
    print("export_account_selftest: ok (capture fixture, registry, ports, private files, ZIP, refresh, stable token, workspace, backup, rollback, CDP failure)")
    print("windows_export_compatibility: ok (UTF-8 paths/pipe, BOM registry, reserved names, case collisions, ACL branch)")
    print("profile_export_pipeline: ok (automatic measurement, staged full capture, failure preservation)")


if __name__ == "__main__":
    main()
