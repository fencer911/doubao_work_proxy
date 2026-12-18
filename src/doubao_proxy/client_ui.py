"""client_ui 生成路径：CDP 驱动豆包桌面端页面完成一次生成。

生产默认走 `protocol`；只有 `DOUBAO_GENERATION_MODE=client_ui` 且
`DOUBAO_TRANSPORT=cdp` 时才会用到这里：adapter 在桌面端页面里点「新建任务
→ 选技能 → 填提示词 → 发送」，再从页面 DOM 和桌面端本地
`~/DoubaoWork/chats` 快照里收集产物。单飞锁由调用方（`generate`）持有。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .constants import SKILL_ROUTES, URL_RE
from .errors import DoubaoError
from .logutil import _log, _log_value
from .protocol import (
    _direct_media_prompt,
    _routed_media_prompt,
    _with_implicit_default_note,
)
from .util import _add_unique


_CLIENT_UI_SCRIPT = r"""(async () => {
  const kind = %s;
  const skillName = %s;
  const prompt = %s;
  const timeoutMs = %d;
  const deadline = Date.now() + timeoutMs;
  const prepareTimeoutMs = Math.min(timeoutMs, 30000);
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const waitFor = async (fn, label, limit = Math.max(0, deadline - Date.now())) => {
    const deadline = Date.now() + limit;
    while (Date.now() < deadline) {
      const value = fn();
      if (value) return value;
      await sleep(100);
    }
    throw new Error("Timed out waiting for " + label);
  };
  const editor = () => document.querySelector('[contenteditable="true"]');
  const buttonByText = text => [...document.querySelectorAll('button')]
    .find(item => (item.innerText || '').trim() === text);
  const sendEnter = target => {
    for (const type of ['keydown', 'keypress', 'keyup']) {
      target.dispatchEvent(new KeyboardEvent(type, {
        key: 'Enter', code: 'Enter', keyCode: 13, which: 13,
        bubbles: true, cancelable: true
      }));
    }
  };
  const newTask = document.querySelector('[data-testid="create_office_task_button"]');
  if (!newTask) throw new Error('New work task control not found');
  const newTaskRect = newTask.getBoundingClientRect();
  const newTaskTarget = document.elementFromPoint(
    newTaskRect.left + newTaskRect.width / 2,
    newTaskRect.top + newTaskRect.height / 2
  );
  if (!newTaskTarget || !newTask.contains(newTaskTarget)) {
    throw new Error('New work task control is not clickable');
  }
  newTaskTarget.click();
  await waitFor(
    () => editor()
      && buttonByText('更多技能')
      && (location.href.endsWith('/chat') || location.href.endsWith('/chat/'))
      && ![...document.querySelectorAll('button')]
        .some(item => /^消耗 .+ 点$/.test((item.innerText || '').trim())),
    'new task editor',
    prepareTimeoutMs
  );
  buttonByText('更多技能').click();
  await waitFor(
    () => [...document.querySelectorAll('[role="option"]')]
      .some(item => (item.innerText || '').trim().startsWith(skillName)),
    'skill menu',
    prepareTimeoutMs
  );
  let input = editor();
  input.focus();
  document.execCommand('insertText', false, skillName);
  await waitFor(
    () => [...document.querySelectorAll('[role="option"][aria-selected="true"]')]
      .some(item => (item.innerText || '').trim().startsWith(skillName)),
    'selected skill',
    prepareTimeoutMs
  );
  sendEnter(input);
  await waitFor(
    () => !document.querySelector('[role="option"]') && buttonByText(skillName),
    'skill chip',
    prepareTimeoutMs
  );
  input = editor();
  input.focus();
  document.execCommand('insertText', false, prompt);
  const initialCosts = [...document.querySelectorAll('button')]
    .filter(item => /^消耗 .+ 点$/.test((item.innerText || '').trim())).length;
  sendEnter(input);
  await waitFor(
    () => !location.href.endsWith('/chat') && !location.href.endsWith('/chat/'),
    'conversation creation',
    prepareTimeoutMs
  );
  const costCount = () => [...document.querySelectorAll('button')]
    .filter(item => /^消耗 .+ 点$/.test((item.innerText || '').trim())).length;
  const latestResponseRoot = () => {
    const costs = [...document.querySelectorAll('button')]
      .filter(item => /^消耗 .+ 点$/.test((item.innerText || '').trim()));
    let root = costs.at(-1) || document.body;
    for (let index = 0; index < 5 && root.parentElement; index += 1) {
      root = root.parentElement;
    }
    return root;
  };
  await waitFor(() => costCount() > initialCosts, 'first skill response');
  let confirmations = 0;
  if (kind === 'video') {
    const firstResponse = latestResponseRoot();
    const responseText = firstResponse.innerText || '';
    const hasVideo = firstResponse.querySelector('video, source[src*=".mp4"]');
    if (!hasVideo && (responseText.includes('按要求生成') || responseText.includes('确认'))) {
      input = await waitFor(
        () => editor(),
        'video confirmation editor',
        prepareTimeoutMs
      );
      input.focus();
      document.execCommand('insertText', false, '按要求生成');
      const previousCosts = costCount();
      sendEnter(input);
      confirmations = 1;
      await waitFor(() => costCount() > previousCosts, 'video generation response');
    }
  }
  await sleep(500);
  const responseRoot = latestResponseRoot();
  const mediaUrls = [...responseRoot.querySelectorAll('img, video, audio, source')]
    .filter(item => {
      const visual = item.tagName === 'SOURCE' ? item.parentElement : item;
      const rect = visual?.getBoundingClientRect();
      return item.tagName !== 'IMG' || ((rect?.width || 0) >= 120 && (rect?.height || 0) >= 80);
    })
    .map(item => item.currentSrc || item.src || '')
    .filter(value => /^(https?:|blob:)/.test(value));
  return {
    url: location.href,
    confirmations,
    mediaUrls: [...new Set(mediaUrls)],
    pageText: (responseRoot.innerText || '').slice(-4000)
  };
})()"""


class ClientUIMixin:
    """CDP 页面驱动的生成路径；由 `DoubaoClient` 混入。"""

    @staticmethod
    def _media_snapshot() -> dict[Path, tuple[int, int]]:
        root = Path.home() / "DoubaoWork/chats"
        extensions = {
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".mp4",
            ".mov",
            ".webm",
            ".mp3",
            ".wav",
            ".m4a",
            ".aac",
            ".ogg",
            ".flac",
            ".opus",
        }
        if not root.exists():
            return {}
        snapshot: dict[Path, tuple[int, int]] = {}
        try:
            for path in root.rglob("*"):
                if not path.is_file() or path.suffix.lower() not in extensions:
                    continue
                stat = path.stat()
                snapshot[path] = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            pass
        return snapshot

    def _generate_via_client_ui(
        self, kind: str, prompt: str, options: dict[str, Any]
    ) -> dict[str, Any]:
        if self.transport != "cdp":
            raise DoubaoError("client_ui generation requires CDP transport")
        route = SKILL_ROUTES[kind]
        if kind == "video":
            full_prompt = _routed_media_prompt(kind, prompt, options)
        else:
            details: list[str] = []
            for label, key in (
                ("画幅", "ratio"),
                ("分辨率", "resolution"),
                ("模型", "model"),
                ("镜头运动", "camera_movement"),
            ):
                if options.get(key) not in (None, ""):
                    details.append(f"{label} {options[key]}")
            if kind == "audio" and options.get("duration") is not None:
                details.append(f"时长 {int(options['duration'])} 秒")
            full_prompt = _direct_media_prompt(prompt + (f"（{', '.join(details)}）" if details else ""))
        if kind in ("image", "video"):
            full_prompt = _with_implicit_default_note(full_prompt)
        _log("info", f"routed_prompt kind={kind} transport=client_ui text={_log_value(full_prompt, 2000)}")
        before = self._media_snapshot()
        timeout_ms = int(self.config.timeout * 1000)
        expression = _CLIENT_UI_SCRIPT % (
            json.dumps(kind),
            json.dumps(route["display_name"], ensure_ascii=False),
            json.dumps(full_prompt, ensure_ascii=False),
            timeout_ms,
        )
        ui_result = self._cdp_eval(expression)
        after = self._media_snapshot()
        files = [
            path
            for path, metadata in after.items()
            if path not in before or before[path] != metadata
        ]
        files.sort(key=lambda path: after[path][0])
        file_urls = [path.resolve().as_uri() for path in files]
        remote_urls = []
        if isinstance(ui_result, dict):
            for value in ui_result.get("mediaUrls", []):
                if isinstance(value, str) and URL_RE.match(value):
                    _add_unique(remote_urls, value)
        media_urls = file_urls + [value for value in remote_urls if value not in file_urls]
        result: dict[str, Any] = {
            "events": {"CLIENT_UI": 1},
            "urls": media_urls,
            "media_urls": media_urls,
            "media_ids": [path.name for path in files],
            "texts": [],
            "errors": [],
            "last_event_id": "0",
            "finished": True,
            "kind": kind,
            "status": "succeeded" if media_urls else "completed_without_media",
            "local_files": [str(path.resolve()) for path in files],
        }
        if isinstance(ui_result, dict):
            result["conversation_url"] = ui_result.get("url", "")
            page_text = str(ui_result.get("pageText", "")).strip()
            if page_text:
                result["texts"] = [page_text]
            result["confirmations"] = int(ui_result.get("confirmations", 0))
        return result
