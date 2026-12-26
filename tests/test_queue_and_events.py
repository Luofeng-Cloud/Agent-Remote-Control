from __future__ import annotations

import queue
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ARC_ROOT = Path(__file__).resolve().parent.parent
if str(ARC_ROOT) not in sys.path:
    sys.path.insert(0, str(ARC_ROOT))

from shared.events import EVENT_BUS, EventBus, format_sse  # noqa: E402
from shared.queue import MAX_QUEUE_ITEMS, SessionQueueManager  # noqa: E402


class _FakeQueueAdapter:
    def __init__(self) -> None:
        self.active: set[str] = set()
        self.external_running = False
        self.send_result: tuple[int, dict] = (200, {"job_id": "j1"})
        self.sent: list[tuple[str, dict]] = []
        self.aborted: list[str] = []

    def active_session_ids(self) -> set[str]:
        return set(self.active)

    def get_session(self, sid: str) -> tuple[int, dict]:
        return 200, {
            "session": {"id": sid, "cwd": "", "external_running": self.external_running},
            "messages": [],
        }

    def capabilities(self) -> dict:
        return {"rewind": False}

    def send_message(self, sid: str, payload: dict) -> tuple[int, dict]:
        self.sent.append((sid, dict(payload)))
        return self.send_result

    def abort_session(self, sid: str) -> tuple[int, dict]:
        self.aborted.append(sid)
        self.active.discard(sid)
        return 200, {"ok": True, "aborted": True}


class TestEventsAndQueue(unittest.TestCase):
    def test_format_sse_and_event_bus_overflow(self) -> None:
        frame = format_sse("text_delta", {"a": "1\n2"}, event_id="7")
        text = frame.decode("utf-8")
        self.assertIn("id: 7\n", text)
        self.assertIn("event: text_delta\n", text)
        self.assertIn('data: {"a": "1\\n2"}', text)

        raw_multi = format_sse("log", "line1\nline2").decode("utf-8")
        self.assertIn("data: line1\ndata: line2\n", raw_multi)

        bus = EventBus(max_queue_size=3)
        sub = bus.subscribe("chan")
        for i in range(5):
            bus.publish("chan", "tick", {"i": i})
        got = []
        while not sub.empty():
            got.append(sub.get_nowait()["data"]["i"])
        self.assertEqual(got, [2, 3, 4])
        bus.unsubscribe("chan", sub)
        self.assertNotIn("chan", bus._channels)

    def test_queue_operations_limits_and_stage_binding(self) -> None:
        qm = SessionQueueManager()
        sub = EVENT_BUS.subscribe("session:claude:s_ops")
        try:
            self.assertEqual(qm.enqueue("claude", "s_ops", {"text": "   "})[0], 400)
            ids: list[str] = []
            for i in range(MAX_QUEUE_ITEMS):
                code, res = qm.enqueue("claude", "s_ops", {"text": f"msg-{i}"})
                self.assertEqual(code, 200)
                ids.append(res["item"]["id"])
            self.assertEqual(qm.enqueue("claude", "s_ops", {"text": "overflow"})[0], 400)

            # Prioritize last item to front
            code, res = qm.prioritize("claude", "s_ops", ids[-1])
            self.assertEqual(code, 200)
            self.assertEqual(res["queue"]["items"][0]["id"], ids[-1])

            # Remove one, pause, resume, clear
            code, res = qm.remove("claude", "s_ops", ids[0])
            self.assertEqual(code, 200)
            self.assertEqual(len(res["queue"]["items"]), MAX_QUEUE_ITEMS - 1)

            qm.pause("claude", "s_ops")
            self.assertTrue(qm.snapshot("claude", "s_ops")["paused"])
            qm.resume("claude", "s_ops")
            self.assertFalse(qm.snapshot("claude", "s_ops")["paused"])

            # on_manual_abort pauses non-empty queue
            snap = qm.on_manual_abort("claude", "s_ops")
            self.assertTrue(snap["paused"])
            self.assertEqual(snap["pause_reason"], "aborted")

            qm.clear("claude", "s_ops")
            self.assertEqual(qm.snapshot("claude", "s_ops")["items"], [])

            # Drain at least one published event
            ev = sub.get(timeout=1.0)
            self.assertEqual(ev["event"], "queue_updated")
        finally:
            EVENT_BUS.unsubscribe("session:claude:s_ops", sub)

        # Stage-then-bind and bind-then-stage
        qm.stage_sent("claude", "jobA", {"text": "first"})
        qm.bind_job_session("claude", "jobA", "sidA")
        self.assertEqual(qm.get_last_sent("claude", "sidA")["text"], "first")

        qm.bind_job_session("claude", "jobB", "sidB")
        qm.stage_sent("claude", "jobB", {"text": "second"})
        self.assertEqual(qm.get_last_sent("claude", "sidB")["text"], "second")

    def test_send_now_and_scheduler_dispatch_and_error_pause(self) -> None:
        qm = SessionQueueManager()
        ad = _FakeQueueAdapter()
        ad.active.add("s_sched")
        ad.external_running = True

        # Start scheduler loop only (avoid spawning global event listener if unnecessary, or mock wait)
        with mock.patch.object(qm, "_event_listener_loop", return_value=None):
            qm.start(lambda: {"fake": ad})

        # Enqueue while external_running=True -> should stay queued
        _, r1 = qm.enqueue("fake", "s_sched", {"text": "hold-me"})
        item_id = r1["item"]["id"]
        qm._wake.set()
        time.sleep(0.15)
        self.assertEqual(len(ad.sent), 0)
        self.assertEqual(len(qm.snapshot("fake", "s_sched")["items"]), 1)

        # send_now aborts active session and dispatches when external_running clears
        ad.external_running = False
        code, _ = qm.send_now("fake", "s_sched", item_id, ad)
        self.assertEqual(code, 200)
        self.assertIn("s_sched", ad.aborted)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and len(ad.sent) < 1:
            time.sleep(0.05)
        self.assertEqual(len(ad.sent), 1)
        self.assertEqual(ad.sent[0][1]["text"], "hold-me")
        self.assertEqual(qm.get_last_sent("fake", "s_sched")["text"], "hold-me")

        # Next item encounters 500 error -> re-inserted and paused with error reason
        ad.send_result = (500, {"error": "boom"})
        qm.enqueue("fake", "s_sched", {"text": "fail-me"})
        qm._wake.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            snap = qm.snapshot("fake", "s_sched")
            if snap["paused"]:
                break
            time.sleep(0.05)
        snap = qm.snapshot("fake", "s_sched")
        self.assertTrue(snap["paused"])
        self.assertEqual(snap["pause_reason"], "error")
        self.assertEqual(snap["last_error"], "boom")
        self.assertEqual(len(snap["items"]), 1)
        self.assertEqual(snap["items"][0]["text"], "fail-me")


if __name__ == "__main__":
    unittest.main()
