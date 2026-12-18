"""本地工具执行：Read / Glob / Bash / workspace.apply 与路径沙箱。

这些方法挂在 ``ToolLocalRuntime`` 上，依赖宿主提供的 ``workspace_root``、
``device_id``、``_downloads``、``client`` 与 ``_claim_download`` 钩子；
``_workspace_roots`` 由运行时类实现（配置根 + 桌面端 chats 根）。
"""
from __future__ import annotations

import glob as globlib
import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import reference_media


def _unquote_arg(value: str) -> str:
    """Windows 下 shlex(posix=False) 会保留成对引号，这里剥掉一层。"""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _js_integer(value: Any) -> int:
    return int(float(value))


class LocalToolMixin:
    def _within_workspace(self, path: Path) -> bool:
        for root in self._workspace_roots():
            try:
                path.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def _checked_path(self, root: Path, raw_path: str) -> Path:
        if "\x00" in raw_path:
            raise ValueError("path contains NUL")
        source = Path(raw_path).expanduser()
        candidate = source if source.is_absolute() else root / source
        resolved = candidate.resolve()
        if not self._within_workspace(resolved):
            raise ValueError("path escapes workspace root")
        return resolved

    def _apply_workspace(self, request: dict[str, Any]) -> dict[str, Any]:
        request_id = str(request.get("request_id", ""))
        raw_root = str(request.get("workspace", {}).get("root", ""))
        request_root = Path(raw_root).expanduser().resolve()
        if not self._within_workspace(request_root):
            raise ValueError("workspace root does not match configured root")
        operations = request.get("operations")
        if not isinstance(operations, list):
            raise ValueError("workspace operations must be an array")

        results: list[dict[str, Any]] = []
        failures = 0
        for index, operation in enumerate(operations):
            raw_path = str(operation.get("path", ""))
            item: dict[str, Any] = {
                "operation_index": index,
                "path": raw_path,
            }
            try:
                target = self._checked_path(request_root, raw_path)
                operation_type = operation.get("type")
                if operation_type == "ensure_dir":
                    target.mkdir(parents=True, exist_ok=True)
                elif operation_type == "ensure_file":
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.touch(exist_ok=True)
                elif operation_type == "write_file":
                    target.parent.mkdir(parents=True, exist_ok=True)
                    mode = str(operation.get("mode", "replace"))
                    content = str(operation.get("content", ""))
                    if mode == "replace":
                        target.write_text(content, encoding="utf-8")
                    elif mode == "append":
                        with target.open("a", encoding="utf-8") as stream:
                            stream.write(content)
                    elif mode in {"create_only", "keep"}:
                        try:
                            with target.open("x", encoding="utf-8") as stream:
                                stream.write(content)
                        except FileExistsError:
                            if mode != "keep":
                                raise
                    else:
                        raise ValueError(f"unsupported write mode: {mode}")
                else:
                    raise ValueError(f"unsupported operation type: {operation_type}")
                item["status"] = "success"
                if operation.get("sequence") is not None:
                    item["sequence"] = _js_integer(operation["sequence"])
            except Exception as exc:
                failures += 1
                item.update(
                    {
                        "status": "failed",
                        "error_code": "WORKSPACE_APPLY_FAILED",
                        "error_message": str(exc),
                    }
                )
            results.append(item)

        if failures == 0:
            status = "success"
        elif failures == len(results):
            status = "failed"
        else:
            status = "partial_success"
        result: dict[str, Any] = {
            "request_id": request_id,
            "status": status,
            "operation_results": results,
            "workspace_ready": failures == 0,
        }
        if failures:
            result["error_code"] = (
                "PARTIAL_FAILURE" if failures < len(results) else "WORKSPACE_APPLY_FAILED"
            )
            result["error_message"] = f"{failures} of {len(results)} operations failed"
        return result

    def _read_result(
        self,
        tool_call: dict[str, Any],
        sandbox_id: str,
    ) -> dict[str, Any]:
        tool_id = str(tool_call.get("id", ""))
        tool_name = str(tool_call.get("name", "Read"))
        try:
            request = json.loads(str(tool_call.get("input") or "{}"))
            if not isinstance(request, dict):
                raise ValueError("Read input must be an object")
            raw_path = str(request["file_path"])
            target = self._checked_path(self.workspace_root, raw_path)
            text = target.read_text(encoding="utf-8")
            lines = text.splitlines()
            offset = max(1, int(request.get("offset", 1)))
            limit_value = request.get("limit")
            limit = max(0, int(limit_value)) if limit_value is not None else 100
            selected = lines[offset - 1 : offset - 1 + limit]
            option = tool_call.get("option")
            read_config: dict[str, Any] = {}
            if isinstance(option, dict) and option.get("read_config"):
                parsed = json.loads(str(option["read_config"]))
                if isinstance(parsed, dict):
                    read_config = parsed
            numbered = bool(
                read_config.get("includeLineNumbers")
                or read_config.get("include_line_numbers")
                or read_config.get("read_protocol_v2") == "1"
            )
            if numbered:
                body = "\n".join(
                    f"{offset + index}\t{line}"
                    for index, line in enumerate(selected)
                )
            else:
                body = "\n".join(selected)
            data = {
                "read_success_text": {
                    "body": body,
                    "file_path": raw_path,
                    "line_numbers_included": numbered,
                    "offset": offset,
                    "returned_line_count": len(selected),
                    "total_lines": len(lines),
                    "truncated": offset - 1 + len(selected) < len(lines),
                }
            }
            success = True
            scene = "read.success.text"
        except Exception as exc:
            raw_path = ""
            try:
                parsed_input = json.loads(str(tool_call.get("input") or "{}"))
                raw_path = str(parsed_input.get("file_path", ""))
            except Exception:
                pass
            data = {
                "read_failure_file_tool": {
                    "code": "FILE_TOOL_ERROR",
                    "details": {
                        "cwd": str(self.workspace_root),
                        "file_path": raw_path,
                    },
                    "message": str(exc),
                }
            }
            success = False
            scene = "read.failure.file_tool"
        return {
            "sandbox_id": sandbox_id,
            "device_id": self.device_id,
            "tool_result": {
                "content": [],
                "id": tool_id,
                "isError": not success,
                "name": tool_name,
                "structured_result": {
                    "data": data,
                    "is_success": success,
                    "scene": scene,
                    "tool_call": {"id": tool_id, "name": tool_name},
                },
            },
        }

    def _glob_result(
        self,
        tool_call: dict[str, Any],
        sandbox_id: str,
    ) -> dict[str, Any]:
        tool_id = str(tool_call.get("id", ""))
        tool_name = str(tool_call.get("name", "Glob"))
        config: dict[str, Any] = {}
        try:
            request = json.loads(str(tool_call.get("input") or "{}"))
            if not isinstance(request, dict):
                raise ValueError("Glob input must be an object")
            raw_pattern = str(request["pattern"])
            pattern_path = Path(raw_pattern).expanduser()
            if ".." in pattern_path.parts:
                raise ValueError("glob pattern may not contain '..'")
            if not pattern_path.is_absolute():
                pattern_path = self.workspace_root / pattern_path
            pattern = str(pattern_path)
            static_parts: list[str] = []
            for part in pattern_path.parts:
                if globlib.has_magic(part):
                    break
                static_parts.append(part)
            static_prefix = Path(*static_parts).resolve()
            if not self._within_workspace(static_prefix):
                raise ValueError("glob path escapes workspace root")
            option = tool_call.get("option")
            if isinstance(option, dict) and option.get("glob_config"):
                parsed = json.loads(str(option["glob_config"]))
                if isinstance(parsed, dict):
                    config = parsed
            max_results = max(1, min(5000, int(config.get("max_results", 1000))))
            include_directories = bool(config.get("include_directories", False))
            include_symlinks = bool(config.get("include_symlinks", False))
            matches: list[Path] = []
            for value in globlib.glob(
                pattern,
                recursive=bool(config.get("follow_directory_symlinks", False)),
            ):
                candidate = Path(value)
                self._checked_path(self.workspace_root, str(candidate))
                if candidate.is_symlink() and not include_symlinks:
                    continue
                if candidate.is_dir() and not include_directories:
                    continue
                matches.append(candidate)
            reverse = str(config.get("sort_order", "asc")).lower() == "desc"
            if config.get("sort_by") == "modified":
                matches.sort(key=lambda item: item.stat().st_mtime, reverse=reverse)
            else:
                matches.sort(key=lambda item: str(item), reverse=reverse)
            matched_count = len(matches)
            paths = [str(item) for item in matches[:max_results]]
            common = {
                "max_results": max_results,
                "timeout_ms": int(config.get("timeout_ms", 60_000)),
            }
            if matched_count > len(paths):
                member = "glob_success_truncated"
                payload = {
                    "limit_unit": 1,
                    "matched_count": matched_count,
                    "omitted_count": matched_count - len(paths),
                    "paths": paths,
                    "returned_count": len(paths),
                    "truncation_limit": max_results,
                }
                scene = "glob.success.truncated"
            elif paths:
                member = "glob_success_matched"
                payload = {**common, "matched_count": matched_count, "paths": paths}
                scene = "glob.success.matched"
            else:
                member = "glob_success_empty"
                payload = {**common, "matched_count": 0}
                scene = "glob.success.empty"
            data = {member: payload}
            success = True
        except Exception as exc:
            data = {
                "glob_failure_file_tool": {
                    "code": "FILE_TOOL_ERROR",
                    "message": str(exc),
                    "details": {"invalid_field": "pattern"},
                }
            }
            scene = "glob.failure.file_tool"
            success = False
        return {
            "sandbox_id": sandbox_id,
            "device_id": self.device_id,
            "tool_result": {
                "content": [],
                "id": tool_id,
                "isError": not success,
                "name": tool_name,
                "structured_result": {
                    "data": data,
                    "is_success": success,
                    "scene": scene,
                    "tool_call": {"id": tool_id, "name": tool_name},
                },
            },
        }

    def _bash_result(
        self,
        tool_call: dict[str, Any],
        sandbox_id: str,
    ) -> dict[str, Any]:
        tool_id = str(tool_call.get("id", ""))
        tool_name = str(tool_call.get("name", "Bash"))
        try:
            request = json.loads(str(tool_call.get("input") or "{}"))
            if not isinstance(request, dict):
                raise ValueError("Bash input must be an object")
            # Windows 上必须用 posix=False：POSIX 模式会把反斜杠当转义符，
            # `-o C:\Users\...\a.png` 会被切成 `C:Users...a.png`（盘符相对路径），
            # 文件被写到 chats 根目录下的怪名字上，下载等于丢失。Linux 容器与
            # macOS 保持 POSIX 解析。
            posix = os.name != "nt"
            argv = shlex.split(str(request["command"]), posix=posix)
            if not posix:
                argv = [_unquote_arg(item) for item in argv]
            if not argv:
                raise ValueError("Bash command must not be empty")
            stdout = ""
            stderr = ""
            exit_code = 0
            if argv[0] in {"ls", "cat"}:
                for value in argv[1:]:
                    if not value.startswith("-"):
                        self._checked_path(self.workspace_root, value)
                completed = subprocess.run(
                    argv,
                    cwd=self.workspace_root,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                exit_code = completed.returncode
                stdout = completed.stdout
                stderr = completed.stderr
            elif argv[0] == "curl":
                allowed_flags = {"-L", "--location", "-s", "--silent", "-S", "--show-error"}
                output_path = ""
                source_url = ""
                index = 1
                while index < len(argv):
                    value = argv[index]
                    if value in {"-o", "--output"}:
                        index += 1
                        if index >= len(argv):
                            raise ValueError("curl output path is missing")
                        output_path = argv[index]
                    elif value in allowed_flags:
                        pass
                    elif value.startswith("-"):
                        raise ValueError(f"unsupported curl flag: {value}")
                    elif not source_url:
                        source_url = value
                    else:
                        raise ValueError("curl accepts one source URL")
                    index += 1
                if not output_path or not source_url:
                    raise ValueError("curl requires -o OUTPUT and one URL")
                parsed_url = urlsplit(source_url)
                hostname = (parsed_url.hostname or "").lower()
                if parsed_url.scheme != "https" or not (
                    hostname == "aka.doubaocdn.com"
                    or hostname.endswith(".doubaocdn.com")
                    or hostname.endswith(".byteimg.com")
                ):
                    raise ValueError("curl source must be an HTTPS Doubao media URL")
                chats_root = (Path.home() / "DoubaoWork/chats").resolve()
                destination = self._checked_path(chats_root, output_path)
                self._claim_download(destination)
                destination.parent.mkdir(parents=True, exist_ok=True)
                downloaded = 0
                with reference_media.urlopen(source_url, timeout=120) as source, destination.open(
                    "wb"
                ) as target:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > 100 * 1024 * 1024:
                            raise ValueError("download exceeds 100 MiB limit")
                        target.write(chunk)
                option = tool_call.get("option")
                conversation_id = (
                    str(option.get("conversation_id", ""))
                    if isinstance(option, dict)
                    else ""
                )
                if not conversation_id:
                    conversation_id = self.client._active_conversation_id
                if conversation_id:
                    downloads = self._downloads.setdefault(conversation_id, [])
                    resolved_destination = str(destination)
                    if resolved_destination not in downloads:
                        downloads.append(resolved_destination)
            else:
                raise ValueError(f"unsupported Bash command: {argv[0]}")
            payload: dict[str, Any] = {"exit_code": exit_code, "truncated": False}
            if stdout:
                payload["stdout"] = stdout[:131_072]
            if stderr:
                payload["stderr"] = stderr[:131_072]
            data = {"bash_success_exited": payload}
            scene = "bash.success.exited"
            success = True
        except subprocess.TimeoutExpired as exc:
            data = {
                "bash_failure_command_timeout": {
                    "timeout_ms": 30_000,
                    "stdout": str(exc.stdout or ""),
                    "stderr": str(exc.stderr or ""),
                }
            }
            scene = "bash.failure.command_timeout"
            success = False
        except Exception as exc:
            data = {
                "bash_failure_native_error": {
                    "code": "NATIVE_ERROR",
                    "message": str(exc),
                }
            }
            scene = "bash.failure.native_error"
            success = False
        return {
            "sandbox_id": sandbox_id,
            "device_id": self.device_id,
            "tool_result": {
                "content": [],
                "id": tool_id,
                "isError": not success,
                "name": tool_name,
                "structured_result": {
                    "data": data,
                    "is_success": success,
                    "scene": scene,
                    "tool_call": {"id": tool_id, "name": tool_name},
                },
            },
        }

    def _claim_download(self, destination: Path) -> None:
        """默认不认领；任务队列里由 dispatcher 接管同路径互斥。"""
