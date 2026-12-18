"""workspace .skills 预置（公共 skill 目录复制）的回归测试。

线上反例：adapter 创建的 workspace 没有 .skills，执行 agent 本地反复搜索
skill 文件耗掉 2~3 分钟，参数确认卡片因此迟于超时预算下发，无人应答。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from doubao_proxy.protocol import provision_workspace_skills  # noqa: E402


def make_source(root: Path) -> Path:
    source = root / "skills"
    for name in ("doubao-creative-video", "seedance-25"):
        skill = source / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")
    (source / "stray.txt").write_text("not a skill", encoding="utf-8")
    return source


class Provision(unittest.TestCase):
    def test_copies_skill_dirs_into_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_source(root)
            workspace = root / "chats" / "api-abc"
            provision_workspace_skills(str(workspace), str(source))
            self.assertEqual(
                (workspace / ".skills" / "seedance-25" / "SKILL.md").read_text(
                    encoding="utf-8"),
                "# seedance-25\n",
            )
            self.assertTrue(
                (workspace / ".skills" / "doubao-creative-video" / "SKILL.md").exists())
            # 只复制 skill 目录，散文件不进 workspace。
            self.assertFalse((workspace / ".skills" / "stray.txt").exists())

    def test_rerun_refreshes_changed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_source(root)
            workspace = root / "api-abc"
            provision_workspace_skills(str(workspace), str(source))
            (source / "seedance-25" / "SKILL.md").write_text("v2", encoding="utf-8")
            provision_workspace_skills(str(workspace), str(source))
            self.assertEqual(
                (workspace / ".skills" / "seedance-25" / "SKILL.md").read_text(
                    encoding="utf-8"),
                "v2",
            )

    def test_empty_or_missing_source_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "api-abc"
            provision_workspace_skills(str(workspace), "")
            provision_workspace_skills(str(workspace), str(Path(tmp) / "absent"))
            self.assertFalse(workspace.exists())

    def test_provision_failure_does_not_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_source(root)
            workspace = root / "api-abc"
            workspace.mkdir()
            # .skills 位置被普通文件占住：mkdir 抛 OSError，只能告警不能阻断生成。
            (workspace / ".skills").write_text("blocker", encoding="utf-8")
            provision_workspace_skills(str(workspace), str(source))
            self.assertEqual(
                (workspace / ".skills").read_text(encoding="utf-8"), "blocker")


if __name__ == "__main__":
    unittest.main()