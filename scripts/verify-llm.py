#!/usr/bin/env python3
"""手动验证 DeepSeek 判定效果：正文意图分类 + 选项卡选择。

密钥不写在任何文件里，运行时通过环境变量传入：

    DEEPSEEK_API_KEY=sk-xxx \\
    DOUBAO_INTENT_CLASSIFIER=auto DOUBAO_OPTION_SELECTOR=auto \\
    python3 scripts/verify-llm.py

不带密钥时脚本只演示降级路径（不发起网络请求），用于确认 off 行为与
「无结论即不动作」的保守策略。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from doubao_proxy import intent_classifier, option_selector  # noqa: E402

# 全部取自 2026-11-20 本机 CDP 抓取与 tasks5.json 的真实正文。
INTENT_CASES = [
    (
        "dispatched",
        "收到。我继续读完生产控制、分镜与交付规则，然后给你完整的生成参数确认。\n\n"
        "## 视频生成参数确认\n- 模型：Seedance 2.5\n- 时长：19 秒\n\n"
        "已确认。我现在派发执行任务，按已锁定的参数和完整 Prompt 生成这条 19 秒视频。\n"
        "已开始按确认方案制作：Seedance 2.5 单段生成 19 秒。"
        "视频生成需要一些时间，完成后会直接把成片发给你。",
    ),
    (
        "dispatched",
        "，已委派子智能体执行\n梅娘官道回眸视频已开始工作\n"
        "开始按已确认方案制作梅娘官道回眸视频，生成完成后会直接交付给你。"
        "期间你可以继续发送其他任务。",
    ),
    (
        "awaiting_confirm",
        "本次生成将消耗付费额度，视频生成为高消耗行为。是否按以上参数继续生成？\n"
        "1 按要求生成\n2 暂不生成",
    ),
    (
        "failed",
        "这次生成没有完成：工具在执行过程中被素材合规校验拦截，返回的结果是参考图片里"
        "含有不符合规定的人脸，因此没有产出视频，我也没有自行重试或改动任何参数。\n"
        "需要你先完成一步设置：进入设置入口 → 打开素材合规承诺后就可生成视频。",
    ),
    (
        "in_progress",
        "我先阅读视频创作相关技能，并检查附件目录中的图片和音频素材。"
        "附件目录里只有一个 reference.png，没有看到音频文件。"
        "我继续阅读视频技能的交互合同与素材路由规则。",
    ),
]

# 实测卡片：第一项恰好是「按要求生成」只是运气，顺序由上游决定。
OPTION_CASES = [
    (
        "opt_continue",
        {"title": "是否按以上参数继续生成？"},
        [
            {"option_id": "opt_stop", "label": "暂不生成"},
            {"option_id": "opt_continue", "label": "按要求生成"},
        ],
    ),
    (
        "opt_continue",
        {"title": "是否按以上参数继续生成？"},
        [
            {"option_id": "opt_continue", "label": "按要求生成"},
            {"option_id": "opt_stop", "label": "暂不生成"},
        ],
    ),
    (
        "opt_yes",
        {"title": "是否允许下载参考视频到临时目录？"},
        [
            {"option_id": "opt_no", "label": "拒绝"},
            {"option_id": "opt_yes", "label": "允许"},
        ],
    ),
]


def main() -> int:
    has_key = bool((__import__("os").environ.get("DEEPSEEK_API_KEY") or "").strip())
    print("DEEPSEEK_API_KEY:", "已配置" if has_key else "未配置（只验证降级路径）")
    print("intent mode:", intent_classifier.mode(),
          "| option mode:", option_selector.mode())
    print()

    failures = 0
    print("=== 正文意图分类 ===")
    for expect, text in INTENT_CASES:
        if not has_key:
            verdict = {"intent": intent_classifier.INTENT_NONE, "evidence": "", "confidence": 0.0}
        else:
            verdict = intent_classifier.classify(text)
        ok = verdict["intent"] == expect
        failures += 0 if ok else 1
        print("%-9s expect=%-16s got=%-16s c=%.2f  %s" % (
            "OK" if ok else "MISMATCH",
            expect,
            verdict["intent"],
            verdict["confidence"],
            (verdict.get("evidence") or "")[:60],
        ))

    print()
    print("=== 选项卡选择 ===")
    for expect, question, options in OPTION_CASES:
        verdict = option_selector.select(question, options, task={"kind": "media"})
        ok = verdict["option_id"] == expect
        failures += 0 if ok else 1
        print("%-9s expect=%-13s got=%-13s source=%-8s c=%.2f  %s" % (
            "OK" if ok else "MISMATCH",
            expect,
            verdict["option_id"],
            verdict["source"],
            verdict["confidence"],
            (verdict.get("reason") or "")[:50],
        ))

    print()
    print("失败项:", failures)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
