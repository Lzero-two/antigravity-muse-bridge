#!/usr/bin/env python3
"""端到端隔离测试：覆盖 config_loader、muse_tasks 队列认领/结束信号/异常隔离与 wait_reply 增量读取。"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


class BridgeSuiteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self.tmp.name)
        self.app_data = self.base / "antigravity"
        self.data_dir = self.base / "data"
        self.conv_id = "11111111-2222-3333-4444-555555555555"
        self.cfg_path = self.base / "config.json"
        self.cfg_path.write_text(
            json.dumps(
                {
                    "default_conversation_id": self.conv_id,
                    "allowed_conversations": [self.conv_id],
                    "python_executable": PY,
                    "data_dir": str(self.data_dir),
                    "poll_interval_ms": 100,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.env = os.environ.copy()
        self.env["MUSE_BRIDGE_CONFIG"] = str(self.cfg_path)
        self.env["ANTIGRAVITY_APP_DATA_DIR"] = str(self.app_data)
        self.env["PYTHONUTF8"] = "1"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_muse_tasks_lifecycle_and_stop_signal(self) -> None:
        # 1. 空队列瞬间轮询 -> RC=2 timeout
        r_empty = subprocess.run(
            [PY, str(ROOT / "wait_muse_task.py"), "--timeout-sec", "0"],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_empty.returncode, 2)
        self.assertEqual(json.loads(r_empty.stdout)["status"], "timeout")

        # 2. 派发普通浏览器任务 -> RC=0 并原子移入 claimed
        r_disp = subprocess.run(
            [
                PY,
                str(ROOT / "dispatch_muse_task.py"),
                "--type",
                "browser_task",
                "--title",
                "打开测试页",
                "--url",
                "https://example.com",
                "--instructions",
                "检查页面标题并回传",
                "--payload-json",
                '{"step": 1}',
            ],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_disp.returncode, 0, r_disp.stderr)
        disp_info = json.loads(r_disp.stdout)
        self.assertEqual(disp_info["status"], "dispatched")

        # Peek 模式不移出 pending
        r_peek = subprocess.run(
            [PY, str(ROOT / "wait_muse_task.py"), "--timeout-sec", "2", "--peek"],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_peek.returncode, 0)
        self.assertTrue(pathlib.Path(disp_info["path"]).exists())

        # 正式认领 -> RC=0 且 pending 清空、claimed 落盘
        r_claim = subprocess.run(
            [PY, str(ROOT / "wait_muse_task.py"), "--timeout-sec", "2"],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_claim.returncode, 0)
        claimed = json.loads(r_claim.stdout)
        self.assertEqual(claimed["status"], "task")
        self.assertEqual(claimed["task"]["payload"], {"step": 1})
        self.assertFalse(pathlib.Path(disp_info["path"]).exists())
        self.assertTrue(pathlib.Path(claimed["claimed_path"]).exists())

        # 3. 损坏任务单自动隔离至 failed，不阻塞后续任务
        pending_dir = self.data_dir / "muse_tasks" / "pending"
        (pending_dir / "0000_corrupt.json").write_text("{not valid json", encoding="utf-8")

        # 4. 派发结束待命信号 -> 跳过损坏单并命中 RC=3 stop
        r_stop_disp = subprocess.run(
            [PY, str(ROOT / "dispatch_muse_task.py"), "--type", "stop"],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_stop_disp.returncode, 0, r_stop_disp.stderr)

        r_stop_claim = subprocess.run(
            [PY, str(ROOT / "wait_muse_task.py"), "--timeout-sec", "2"],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_stop_claim.returncode, 3)
        stop_obj = json.loads(r_stop_claim.stdout)
        self.assertEqual(stop_obj["status"], "stop")
        self.assertEqual(stop_obj["task"]["action"], "stop_waiting")
        self.assertFalse(stop_obj["task"]["reply_required"])
        self.assertTrue((self.data_dir / "muse_tasks" / "failed" / "0000_corrupt.json").exists())

    def test_wait_reply_baseline_and_truncated_full_lookup(self) -> None:
        logs_dir = self.app_data / "brain" / self.conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        tpath = logs_dir / "transcript.jsonl"
        full_path = logs_dir / "transcript_full.jsonl"

        lines = [
            {"step_index": 10, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "中间步骤", "tool_calls": [{"name": "read_file"}]},
            {"step_index": 11, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "旧回复"},
            {"step_index": 12, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "截断内容...", "truncated_fields": ["content"]},
        ]
        tpath.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
        full_path.write_text(
            json.dumps({"step_index": 12, "content": "完整无截断的最终回复正文"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        # 基线步号检查
        r_base = subprocess.run(
            [PY, str(ROOT / "wait_reply.py"), "--print-baseline"],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_base.returncode, 0)
        self.assertEqual(r_base.stdout.strip(), "12")

        # after-step=11 应命中 step 12 并自动回查 transcript_full.jsonl
        r_hit = subprocess.run(
            [PY, str(ROOT / "wait_reply.py"), "--after-step", "11", "--timeout-sec", "2"],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_hit.returncode, 0, r_hit.stderr)
        hit = json.loads(r_hit.stdout)
        self.assertEqual(hit["step_index"], 12)
        self.assertEqual(hit["content"], "完整无截断的最终回复正文")

        # after-step=12 超时返回 RC=2
        r_to = subprocess.run(
            [PY, str(ROOT / "wait_reply.py"), "--after-step", "12", "--timeout-sec", "0.2"],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(r_to.returncode, 2)


if __name__ == "__main__":
    unittest.main()
