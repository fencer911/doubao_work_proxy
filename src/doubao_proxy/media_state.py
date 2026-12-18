"""媒体任务状态机。

替换「FINISH + 宽限到点 = 失败」的猜测式判死。实测（2026-11-20，5 秒视频）：
主 agent 宣告「已委派子智能体执行」之后，到成片到达之间 176 秒页面零事件；
24 秒视频只会更长。因此「链路多久没变化」不能作为判据，唯一可靠的时间上限
是总预算。

状态转移：

    INIT → DISPATCHING → AWAITING_CONFIRM / GENERATING
                              ↓                ↓
                         GENERATING → DELIVERED / FAILED / EXPIRED

**FINISH 不产生任何转移**：它只表示主 agent 这一轮说完了，状态由上一条消息
的语义决定。

见 openspec/changes/replace-finish-grace-with-media-state-machine/design.md D1。
"""
from __future__ import annotations

from enum import Enum
from typing import Any

from .logutil import _log


class MediaState(str, Enum):
    INIT = "init"
    DISPATCHING = "dispatching"
    AWAITING_CONFIRM = "awaiting_confirm"
    GENERATING = "generating"
    DELIVERED = "delivered"
    FAILED = "failed"
    EXPIRED = "expired"


TERMINAL = frozenset({MediaState.DELIVERED, MediaState.FAILED, MediaState.EXPIRED})

_ALLOWED: dict[MediaState, frozenset[MediaState]] = {
    MediaState.INIT: frozenset({MediaState.DISPATCHING}),
    MediaState.DISPATCHING: frozenset({
        MediaState.AWAITING_CONFIRM,
        MediaState.GENERATING,
        MediaState.FAILED,
        MediaState.EXPIRED,
    }),
    MediaState.AWAITING_CONFIRM: frozenset({
        MediaState.GENERATING,
        MediaState.FAILED,
        MediaState.EXPIRED,
    }),
    MediaState.GENERATING: frozenset({
        MediaState.AWAITING_CONFIRM,
        MediaState.DELIVERED,
        MediaState.FAILED,
        MediaState.EXPIRED,
    }),
}


class MediaStateMachine:
    """记录状态转移；拒绝非法转移与终态回退。"""

    def __init__(self) -> None:
        self.state = MediaState.INIT
        self.transitions: list[dict[str, Any]] = []

    def can(self, to: MediaState) -> bool:
        return to in _ALLOWED.get(self.state, frozenset())

    def transition(self, to: MediaState, source: str = "", reason: str = "") -> bool:
        """尝试转移；非法或已终态时返回 False 且状态不变。

        刻意不读时钟：状态机只记录转移顺序，时间由调用方的日志负责。否则
        会与测试里 patch 的 monotonic 序列抢值，打乱既有轮询逻辑。
        """
        if self.state in TERMINAL:
            _log("debug", "media_state_terminal state=%s to=%s ignored"
                 % (self.state.value, to.value))
            return False
        if not self.can(to):
            _log("warn", "media_state_invalid from=%s to=%s source=%s"
                 % (self.state.value, to.value, source))
            return False
        self.transitions.append({
            "seq": len(self.transitions),
            "from": self.state.value,
            "to": to.value,
            "source": source,
            "reason": str(reason or "")[:200],
        })
        _log("info", "media_state_transition from=%s to=%s source=%s reason=%s"
             % (self.state.value, to.value, source, str(reason or "")[:160]))
        self.state = to
        return True

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL

    def summary(self) -> dict[str, Any]:
        return {"state": self.state.value, "transitions": list(self.transitions)}
