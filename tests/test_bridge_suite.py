#!/usr/bin/env python3
"""端到端隔离自动化测试套件（v2.0）：
覆盖任务队列、租约回收、持久化已读游标防空窗漏收、连续回复聚合、多频道统一事件枢纽、
单频道 stop 不误杀全局、双挂防冲突（RC=4）、秒级认领确认与 PowerShell 参数防呆。
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def append_transcript(app_data: pathlib.Path, conv_id: str, rec: dict) -> pathlib.Path:
    logs_dir = app_data / "brain" / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    tp = logs_dir / "transcript.jsonl"
    with tp.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return tp


class BridgeSuiteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self.tmp.name)
        self.app_data = self.base / "antigravity"
        self.data_dir = self.base / "data"
        self.conv_main = "11111111-2222-3333-4444-555555555555"
        self.conv_sub = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.cfg_path = self.base / "config.json"
        self.cfg_path.write_text(
            json.dumps(
                {
                    "default_channel": "main",
                    "default_conversation_id": self.conv_main,
                    "allowed_conversations": [self.conv_main, self.conv_sub],
                    "channels": {
                        "main": {
                            "label": "Main Controller",
                            "conversation_id": self.conv_main,
                            "queue_dir": "muse_tasks",
                            "send_script": "send-to-dy.ps1",
                        },
                        "worker_b": {
                            "label": "Project B Worker",
                            "conversation_id": self.conv_sub,
                            "queue_dir": "worker_b_tasks",
                            "send_script": "send-to-dy.ps1",
                        },
                    },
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
        self.env["MUSE_DISABLE_TOAST"] = "1"
        self.env["PYTHONUTF8"] = "1"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_py(self, script: str, *args: str, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [PY, "-u", str(ROOT / script), *args],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )

    def test_01_muse_tasks_lifecycle_and_stop_signal(self) -> None:
        r_empty = self.run_py("wait_muse_task.py", "--timeout-sec", "0")
        self.assertEqual(r_empty.returncode, 2)
        self.assertEqual(json.loads(r_empty.stdout)["status"], "timeout")

        r_disp = self.run_py(
            "dispatch_muse_task.py",
            "--type", "browser_task",
            "--title", "打开测试页",
            "--url", "https://example.com",
            "--instructions", "检查页面标题并回传",
            "--payload-json", '{"step": 1}',
        )
        self.assertEqual(r_disp.returncode, 0, r_disp.stderr)
        disp_info = json.loads(r_disp.stdout)
        self.assertEqual(disp_info["status"], "dispatched")
        self.assertEqual(disp_info["delivery_state"], "queued_listener_offline")
        self.assertTrue(disp_info["offline_toast_triggered"])

        # Peek 模式不移出 pending
        r_peek = self.run_py("wait_muse_task.py", "--timeout-sec", "2", "--peek")
        self.assertEqual(r_peek.returncode, 0)
        self.assertTrue(pathlib.Path(disp_info["path"]).exists())

        # 正式认领 -> RC=0 且进入 in_progress
        r_claim = self.run_py("wait_muse_task.py", "--timeout-sec", "2")
        self.assertEqual(r_claim.returncode, 0)
        claimed = json.loads(r_claim.stdout)
        self.assertEqual(claimed["status"], "task")
        self.assertEqual(claimed["task"]["payload"], {"step": 1})
        self.assertFalse(pathlib.Path(disp_info["path"]).exists())
        self.assertTrue(pathlib.Path(claimed["claimed_path"]).exists())

        # 损坏任务单自动隔离至 failed，不阻塞后续 stop 信号
        pending_dir = self.data_dir / "muse_tasks" / "pending"
        (pending_dir / "0000_corrupt.json").write_text("{not valid json", encoding="utf-8")

        r_stop_disp = self.run_py("dispatch_muse_task.py", "--type", "stop")
        self.assertEqual(r_stop_disp.returncode, 0, r_stop_disp.stderr)

        r_stop_claim = self.run_py("wait_muse_task.py", "--timeout-sec", "2")
        self.assertEqual(r_stop_claim.returncode, 3)
        stop_obj = json.loads(r_stop_claim.stdout)
        self.assertEqual(stop_obj["status"], "stop")
        self.assertEqual(stop_obj["task"]["action"], "stop_waiting")
        self.assertFalse(stop_obj["task"]["reply_required"])
        self.assertTrue((self.data_dir / "muse_tasks" / "failed" / "0000_corrupt.json").exists())

    def test_02_wait_reply_baseline_truncated_and_persisted_cursor(self) -> None:
        logs_dir = self.app_data / "brain" / self.conv_main / ".system_generated" / "logs"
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

        r_base = self.run_py("wait_reply.py", "--print-baseline")
        self.assertEqual(r_base.returncode, 0)
        self.assertEqual(r_base.stdout.strip(), "12")

        r_hit = self.run_py("wait_reply.py", "--after-step", "11", "--timeout-sec", "2")
        self.assertEqual(r_hit.returncode, 0, r_hit.stderr)
        hit = json.loads(r_hit.stdout)
        self.assertEqual(hit["step_index"], 12)
        self.assertEqual(hit["content"], "完整无截断的最终回复正文")
        self.assertEqual(hit["cursor_advanced_to"], 12)

        # 空窗期落盘 step 14，不传 --after-step 也能靠持久化游标瞬间捞回！
        append_transcript(self.app_data, self.conv_main, {
            "step_index": 14, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
            "content": "空窗期落盘的新回复",
        })
        r_gap = self.run_py("wait_reply.py", "--timeout-sec", "2")
        self.assertEqual(r_gap.returncode, 0, r_gap.stderr)
        gap = json.loads(r_gap.stdout)
        self.assertEqual(gap["step_index"], 14)
        self.assertEqual(gap["baseline_mode"], "persisted_cursor")
        self.assertEqual(gap["content"], "空窗期落盘的新回复")

        # 显式 --after-step 14 超时返回 RC=2
        r_to = self.run_py("wait_reply.py", "--after-step", "14", "--timeout-sec", "0.2")
        self.assertEqual(r_to.returncode, 2)

    def test_03_settle_ms_aggregates_burst_replies(self) -> None:
        append_transcript(self.app_data, self.conv_main, {
            "step_index": 20, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
            "content": "正在处理，请稍等",
        })

        def delayed_write() -> None:
            time.sleep(0.25)
            append_transcript(self.app_data, self.conv_main, {
                "step_index": 21, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "content": "最终完整结果",
            })

        t = threading.Thread(target=delayed_write)
        t.start()
        r = self.run_py("wait_reply.py", "--after-step", "10", "--settle-ms", "700", "--poll-ms", "100", "--timeout-sec", "5")
        t.join()
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["step_index"], 21)
        self.assertEqual(d["reply_count"], 2)
        self.assertEqual(d["content"], "最终完整结果")

    def test_04_unified_hub_multichannel_and_stop_scope(self) -> None:
        append_transcript(self.app_data, self.conv_main, {
            "step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "历史回复",
        })
        self.assertEqual(self.run_py("muse_hub.py", "mark-read", "--channels", "all").returncode, 0)

        # 1) 向 worker_b 派单，Hub 监听 all 应立刻认领
        r_d = self.run_py("muse_hub.py", "dispatch", "--channel", "worker_b", "--title", "跨频道测试", "--instructions", "执行任务")
        self.assertEqual(r_d.returncode, 0, r_d.stderr)
        tid = json.loads(r_d.stdout)["task_id"]

        r_w = self.run_py("muse_hub.py", "wait", "--channels", "all", "--timeout-sec", "3", "--poll-ms", "150")
        self.assertEqual(r_w.returncode, 0, r_w.stderr)
        w = json.loads(r_w.stdout)
        self.assertEqual(w["status"], "task")
        self.assertEqual(w["channel"], "worker_b")

        # 结单
        self.assertEqual(self.run_py("muse_hub.py", "ack", "--task-id", tid, "--status", "done").returncode, 0)

        # 2) main 频道产生新回复，Hub 应秒收
        append_transcript(self.app_data, self.conv_main, {
            "step_index": 9, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "主控新消息",
        })
        r_wr = self.run_py("muse_hub.py", "wait", "--channels", "all", "--timeout-sec", "3", "--poll-ms", "150")
        self.assertEqual(r_wr.returncode, 0, r_wr.stderr)
        wr = json.loads(r_wr.stdout)
        self.assertEqual(wr["status"], "reply")
        self.assertEqual(wr["channel"], "main")
        self.assertEqual(wr["content"], "主控新消息")

        # 3) 单频道 stop 不误杀全局 -> RC=0 channel_stop
        self.run_py("muse_hub.py", "dispatch", "--channel", "main", "--type", "stop", "--scope", "channel")
        r_cs = self.run_py("muse_hub.py", "wait", "--channels", "all", "--timeout-sec", "3", "--poll-ms", "150")
        self.assertEqual(r_cs.returncode, 0, r_cs.stderr)
        cs = json.loads(r_cs.stdout)
        self.assertEqual(cs["status"], "channel_stop")
        self.assertEqual(cs["remaining_channels"], ["worker_b"])

        # 4) 全局 stop -> RC=3
        self.run_py("muse_hub.py", "dispatch", "--channel", "worker_b", "--type", "stop", "--scope", "all")
        r_gs = self.run_py("muse_hub.py", "wait", "--channels", "all", "--timeout-sec", "3", "--poll-ms", "150")
        self.assertEqual(r_gs.returncode, 3, r_gs.stderr)
        self.assertEqual(json.loads(r_gs.stdout)["status"], "stop")

    def test_05_hub_superseded_and_wait_claim(self) -> None:
        p1 = subprocess.Popen(
            [PY, "-u", str(ROOT / "muse_hub.py"), "wait", "--channels", "main", "--timeout-sec", "15", "--poll-ms", "150", "--no-watch-replies"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        time.sleep(0.5)
        p2 = subprocess.Popen(
            [PY, "-u", str(ROOT / "muse_hub.py"), "wait", "--channels", "main", "--timeout-sec", "15", "--poll-ms", "150", "--no-watch-replies"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        try:
            out1, _ = p1.communicate(timeout=5)
            self.assertEqual(p1.returncode, 4, f"old hub should exit RC=4, got {p1.returncode} {out1}")
            self.assertEqual(json.loads(out1)["status"], "superseded")

            r_disp = self.run_py(
                "dispatch_muse_task.py", "--title", "秒接测试", "--instructions", "执行", "--wait-claim-sec", "5"
            )
            self.assertEqual(r_disp.returncode, 0, r_disp.stderr)
            self.assertEqual(json.loads(r_disp.stdout)["delivery_state"], "claimed_by_muse")

            out2, _ = p2.communicate(timeout=5)
            self.assertEqual(p2.returncode, 0)
            self.assertEqual(json.loads(out2)["status"], "task")
        finally:
            for p in (p1, p2):
                if p.poll() is None:
                    p.kill()

    def test_06_lease_reclaim(self) -> None:
        r_d = self.run_py("dispatch_muse_task.py", "--title", "租约测试", "--instructions", "跑一遍")
        self.assertEqual(r_d.returncode, 0)
        r_c = self.run_py("wait_muse_task.py", "--timeout-sec", "2")
        self.assertEqual(r_c.returncode, 0)
        ip_path = pathlib.Path(json.loads(r_c.stdout)["in_progress_path"])
        # 人为把租约设为过期
        obj = json.loads(ip_path.read_text(encoding="utf-8"))
        obj["lease_expires_ts"] = time.time() - 10
        ip_path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

        r_st = self.run_py("muse_hub.py", "status")
        self.assertEqual(r_st.returncode, 0)
        st = json.loads(r_st.stdout)
        self.assertEqual(st["summary"]["channels"]["main"]["reclaimed"], 1)
        self.assertEqual(st["summary"]["channels"]["main"]["pending"], 1)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell guard test")
    def test_07_ps1_positional_guard(self) -> None:
        r = subprocess.run(
            [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(ROOT / "send-to-dy.ps1"),
                "正文消息", "wrong_positional_arg",
            ],
            env=self.env, capture_output=True, text=True, encoding="utf-8", timeout=10,
        )
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
