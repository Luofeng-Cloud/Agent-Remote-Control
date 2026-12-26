"""Thread-safe in-memory per-session message queue for Agent Remote Control."""

from __future__ import annotations

import queue
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from shared.events import EVENT_BUS
from shared.checkpoints import CHECKPOINT_MANAGER

MAX_QUEUE_ITEMS = 20


@dataclass
class _SessionQueueState:
    items: list[dict[str, Any]] = field(default_factory=list)
    paused: bool = False
    pause_reason: str = ""
    last_error: str = ""
    last_sent: dict[str, Any] | None = None
    dispatching: bool = False
    sending_now: bool = False
    generation: int = 0
    interrupting_until: float = 0.0


class SessionQueueManager:
    """Gateway-level FIFO message queue shared across all agent adapters.

    Works completely outside the 10 individual CLI adapters: when a queued
    message is dispatched, it calls ``adapter.send_message(sid, payload)``
    just like a normal HTTP send.  Auto-advances to the next queued item when
    the session becomes idle; pauses on error or manual abort.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._states: dict[tuple[str, str], _SessionQueueState] = {}
        self._session_locks: dict[tuple[str, str], threading.RLock] = {}
        self._staged_sent: dict[tuple[str, str], dict[str, Any]] = {}
        self._observed_job_sids: dict[tuple[str, str], str] = {}
        self._started = False
        self._adapters_getter: Callable[[], dict[str, Any]] | None = None
        self._wake = threading.Event()

    def session_lock(self, agent: str, sid: str) -> threading.RLock:
        """Return a per-(agent, sid) lock coordinating send, rewind, and queue dispatch."""
        key = (agent, sid)
        with self._lock:
            lk = self._session_locks.get(key)
            if lk is None:
                if len(self._session_locks) > 512:
                    # Prune idle locks whose session has no active state
                    for old_k in list(self._session_locks.keys()):
                        if len(self._session_locks) <= 256:
                            break
                        if old_k not in self._states:
                            self._session_locks.pop(old_k, None)
                lk = threading.RLock()
                self._session_locks[key] = lk
            return lk

    def start(self, adapters_getter: Callable[[], dict[str, Any]]) -> None:
        with self._lock:
            if self._started:
                self._adapters_getter = adapters_getter
                return
            self._started = True
            self._adapters_getter = adapters_getter

        threading.Thread(
            target=self._event_listener_loop,
            name="arc-queue-events",
            daemon=True,
        ).start()
        threading.Thread(
            target=self._scheduler_loop,
            name="arc-queue-scheduler",
            daemon=True,
        ).start()

    def _state_unlocked(self, agent: str, sid: str) -> _SessionQueueState:
        key = (agent, sid)
        st = self._states.get(key)
        if st is None:
            st = _SessionQueueState()
            self._states[key] = st
        return st

    def _snapshot_unlocked(self, agent: str, sid: str) -> dict[str, Any]:
        st = self._states.get((agent, sid))
        if st is None:
            return {
                "agent": agent,
                "session_id": sid,
                "items": [],
                "paused": False,
                "pause_reason": "",
                "last_error": "",
                "last_sent": None,
            }
        return {
            "agent": agent,
            "session_id": sid,
            "items": [dict(it) for it in st.items],
            "paused": st.paused,
            "pause_reason": st.pause_reason,
            "last_error": st.last_error,
            "last_sent": dict(st.last_sent) if st.last_sent else None,
        }

    @staticmethod
    def _publish(agent: str, sid: str, snap: dict[str, Any]) -> None:
        EVENT_BUS.publish(f"session:{agent}:{sid}", "queue_updated", snap)

    def snapshot(self, agent: str, sid: str) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_unlocked(agent, sid)

    def _build_sent_record(self, body: dict[str, Any]) -> dict[str, Any]:
        return {
            "text": str(body.get("text") or "").strip(),
            "image": str(body.get("image") or "").strip(),
            "image_name": str(body.get("image_name") or "").strip(),
            "file": str(body.get("file") or "").strip(),
            "file_name": str(body.get("file_name") or "").strip(),
            "permission_mode": str(body.get("permission_mode") or "").strip(),
            "sent_at": time.time(),
        }

    def record_sent(self, agent: str, sid: str, body: dict[str, Any]) -> None:
        rec = self._build_sent_record(body)
        with self._lock:
            st = self._state_unlocked(agent, sid)
            st.last_sent = rec

    def stage_sent(self, agent: str, job_id: str, body: dict[str, Any]) -> None:
        if not agent or not job_id:
            return
        rec = self._build_sent_record(body)
        key = (agent, job_id)
        with self._lock:
            observed_sid = self._observed_job_sids.pop(key, None)
            if observed_sid:
                st = self._state_unlocked(agent, observed_sid)
                if st.last_sent is None:
                    st.last_sent = rec
                return
            self._staged_sent[key] = rec
            while len(self._staged_sent) > 100:
                self._staged_sent.pop(next(iter(self._staged_sent)))

    def bind_job_session(self, agent: str, job_id: str, sid: str) -> None:
        if not agent or not job_id or not sid or sid.startswith("pending_"):
            return
        key = (agent, job_id)
        with self._lock:
            rec = self._staged_sent.pop(key, None)
            if rec is not None:
                st = self._state_unlocked(agent, sid)
                if st.last_sent is None:
                    st.last_sent = rec
                return
            self._observed_job_sids[key] = sid
            while len(self._observed_job_sids) > 128:
                self._observed_job_sids.pop(next(iter(self._observed_job_sids)))

    def get_last_sent(self, agent: str, sid: str) -> dict[str, Any] | None:
        with self._lock:
            st = self._states.get((agent, sid))
            if not st or not st.last_sent:
                return None
            return dict(st.last_sent)

    def enqueue(self, agent: str, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        image = str(body.get("image") or "").strip()
        file_path = str(body.get("file") or "").strip()
        if not text and not image and not file_path:
            return 400, {"error": "消息不能为空"}

        item = {
            "id": secrets.token_hex(6),
            "text": text,
            "permission_mode": str(body.get("permission_mode") or "").strip(),
            "image": image,
            "image_name": str(body.get("image_name") or "").strip(),
            "file": file_path,
            "file_name": str(body.get("file_name") or "").strip(),
            "created_at": time.time(),
        }
        with self._lock:
            st = self._state_unlocked(agent, sid)
            if len(st.items) >= MAX_QUEUE_ITEMS:
                return 400, {"error": f"待发队列已达上限（{MAX_QUEUE_ITEMS} 条），请先清理或等待发送"}
            was_paused = st.paused
            st.items.append(item)
            snap = self._snapshot_unlocked(agent, sid)
        self._publish(agent, sid, snap)
        if not was_paused:
            self._wake.set()
        return 200, {"ok": True, "item": dict(item), "queue": snap}

    def remove(self, agent: str, sid: str, item_id: str) -> tuple[int, dict[str, Any]]:
        if not item_id:
            return 400, {"error": "缺少队列项 ID"}
        removed: dict[str, Any] | None = None
        with self._lock:
            st = self._states.get((agent, sid))
            if not st:
                return 404, {"error": "队列项不存在"}
            for i, it in enumerate(st.items):
                if it.get("id") == item_id:
                    removed = st.items.pop(i)
                    break
            if removed is None:
                return 404, {"error": "队列项不存在"}
            st.generation += 1
            if not st.items and st.pause_reason != "manual":
                st.paused = False
                st.pause_reason = ""
                st.last_error = ""
            snap = self._snapshot_unlocked(agent, sid)
        self._publish(agent, sid, snap)
        return 200, {"ok": True, "removed": dict(removed), "queue": snap}

    def prioritize(self, agent: str, sid: str, item_id: str) -> tuple[int, dict[str, Any]]:
        if not item_id:
            return 400, {"error": "缺少队列项 ID"}
        with self._lock:
            st = self._states.get((agent, sid))
            if not st:
                return 404, {"error": "队列项不存在"}
            idx = next((i for i, it in enumerate(st.items) if it.get("id") == item_id), -1)
            if idx < 0:
                return 404, {"error": "队列项不存在"}
            if idx > 0:
                item = st.items.pop(idx)
                st.items.insert(0, item)
            snap = self._snapshot_unlocked(agent, sid)
        self._publish(agent, sid, snap)
        return 200, {"ok": True, "queue": snap}

    def pause(self, agent: str, sid: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            st = self._state_unlocked(agent, sid)
            st.paused = True
            st.pause_reason = "manual"
            st.last_error = ""
            snap = self._snapshot_unlocked(agent, sid)
        self._publish(agent, sid, snap)
        return 200, {"ok": True, "queue": snap}

    def resume(self, agent: str, sid: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            st = self._state_unlocked(agent, sid)
            st.paused = False
            st.pause_reason = ""
            st.last_error = ""
            snap = self._snapshot_unlocked(agent, sid)
        self._publish(agent, sid, snap)
        self._wake.set()
        return 200, {"ok": True, "queue": snap}

    def clear(self, agent: str, sid: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            st = self._state_unlocked(agent, sid)
            st.items.clear()
            st.generation += 1
            st.paused = False
            st.pause_reason = ""
            st.last_error = ""
            snap = self._snapshot_unlocked(agent, sid)
        self._publish(agent, sid, snap)
        return 200, {"ok": True, "queue": snap}

    def send_now(self, agent: str, sid: str, item_id: str, adapter: Any) -> tuple[int, dict[str, Any]]:
        if not item_id:
            return 400, {"error": "缺少队列项 ID"}
        with self._lock:
            st = self._states.get((agent, sid))
            if not st:
                return 404, {"error": "队列项不存在"}
            idx = next((i for i, it in enumerate(st.items) if it.get("id") == item_id), -1)
            if idx < 0:
                return 404, {"error": "队列项不存在"}
            if idx > 0:
                item = st.items.pop(idx)
                st.items.insert(0, item)
            st.paused = False
            st.pause_reason = ""
            st.last_error = ""
            st.sending_now = True
            st.interrupting_until = time.monotonic() + 4.0
            snap = self._snapshot_unlocked(agent, sid)
        self._publish(agent, sid, snap)
        try:
            if sid in adapter.active_session_ids():
                adapter.abort_session(sid)
        except Exception:
            pass
        finally:
            with self._lock:
                st2 = self._states.get((agent, sid))
                if st2 is not None:
                    st2.sending_now = False
            self._wake.set()
        return 200, {"ok": True, "queue": snap}

    def on_manual_abort(self, agent: str, sid: str, force: bool = False) -> dict[str, Any]:
        should_publish = False
        with self._lock:
            st = self._states.get((agent, sid))
            if st is not None:
                if force:
                    st.generation += 1
                if st.items and (force or time.monotonic() > st.interrupting_until):
                    st.paused = True
                    st.pause_reason = "aborted"
                    st.last_error = ""
                    should_publish = True
            snap = self._snapshot_unlocked(agent, sid)
        if should_publish:
            self._publish(agent, sid, snap)
        return snap

    def _event_listener_loop(self) -> None:
        sub = EVENT_BUS.subscribe("global")
        while True:
            try:
                msg = sub.get(timeout=0.5)
            except queue.Empty:
                continue
            if not isinstance(msg, dict):
                continue
            ev = msg.get("event")
            data = msg.get("data")
            if ev != "session_status" or not isinstance(data, dict):
                continue
            agent = str(data.get("agent") or "")
            sid = str(data.get("session_id") or "")
            job_id = str(data.get("job_id") or "")
            status = str(data.get("status") or "")
            if not agent or not sid:
                continue
            if job_id and not sid.startswith("pending_"):
                self.bind_job_session(agent, job_id, sid)
                try:
                    CHECKPOINT_MANAGER.bind_job_session(agent, job_id, sid)
                except Exception:
                    pass
            if status == "error":
                snap = None
                with self._lock:
                    st = self._states.get((agent, sid))
                    if (
                        st is not None
                        and st.items
                        and time.monotonic() > st.interrupting_until
                    ):
                        st.paused = True
                        st.pause_reason = "error"
                        st.last_error = str(data.get("error") or "上一轮任务执行失败")
                        snap = self._snapshot_unlocked(agent, sid)
                if snap is not None:
                    self._publish(agent, sid, snap)
            elif status == "idle":
                self._wake.set()

    def _count_user_turns(self, ad: Any, sid: str) -> int | None:
        try:
            if hasattr(ad, "count_user_turns"):
                res = ad.count_user_turns(sid)
                if isinstance(res, int) and not isinstance(res, bool) and res >= 0:
                    return res
                return None
            code, res = ad.get_session(sid)
            if code == 200 and isinstance(res, dict):
                msgs = res.get("messages") or []
                return sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "user")
        except Exception:
            pass
        return None

    def _scheduler_loop(self) -> None:
        while True:
            self._wake.wait(timeout=1.0)
            self._wake.clear()

            getter = self._adapters_getter
            if getter is None:
                continue
            try:
                adapters = getter()
            except Exception:
                continue

            with self._lock:
                candidates = [
                    (agent, sid)
                    for (agent, sid), st in self._states.items()
                    if st.items and not st.paused and not st.dispatching and not st.sending_now
                ]

            for agent, sid in candidates:
                ad = adapters.get(agent)
                if ad is None:
                    continue
                with self.session_lock(agent, sid):
                    try:
                        if sid in ad.active_session_ids():
                            continue
                    except Exception:
                        pass
                    # Wait for external terminal runs (e.g. Antigravity desktop client) to finish
                    try:
                        c_s, s_res = ad.get_session(sid)
                        if c_s == 200 and isinstance(s_res, dict):
                            sess_info = s_res.get("session") or {}
                            if sess_info.get("external_running"):
                                continue
                    except Exception:
                        pass

                    item: dict[str, Any] | None = None
                    with self._lock:
                        st = self._states.get((agent, sid))
                        if not st or st.paused or st.dispatching or st.sending_now or not st.items:
                            continue
                        item = st.items.pop(0)
                        st.dispatching = True
                        item_gen = st.generation
                        st.last_error = ""
                        snap_mid = self._snapshot_unlocked(agent, sid)
                    self._publish(agent, sid, snap_mid)

                    payload = {
                        "text": item["text"],
                        "permission_mode": item.get("permission_mode", ""),
                        "image": item.get("image", ""),
                        "image_name": item.get("image_name", ""),
                        "file": item.get("file", ""),
                        "file_name": item.get("file_name", ""),
                    }
                    cp_snap = None
                    cp_turn_idx: int | None = None
                    try:
                        if ad.capabilities().get("file_checkpoint", True) is not False:
                            cp_turn_idx = self._count_user_turns(ad, sid)
                            cp_snap = CHECKPOINT_MANAGER.capture_snapshot(ad.get_session_cwd(sid))
                    except Exception:
                        cp_snap = None
                        cp_turn_idx = None

                    # Re-check queue state after potentially slow snapshot capture
                    with self._lock:
                        st_chk = self._states.get((agent, sid))
                        cancelled_mid = bool(
                            st_chk is not None and (st_chk.paused or st_chk.generation != item_gen)
                        )
                        if cancelled_mid and st_chk is not None:
                            st_chk.dispatching = False
                            if st_chk.paused:
                                st_chk.items.insert(0, item)
                            snap_abort = self._snapshot_unlocked(agent, sid)
                    if cancelled_mid:
                        self._publish(agent, sid, snap_abort)
                        continue

                    try:
                        code, res = ad.send_message(sid, payload)
                    except Exception as exc:
                        code, res = 500, {"error": f"发送异常：{exc}"}
                    if code == 200 and cp_snap is not None and cp_turn_idx is not None:
                        try:
                            CHECKPOINT_MANAGER.bind_turn(agent, sid, cp_turn_idx, cp_snap, str(item.get("text") or "")[:60])
                        except Exception:
                            pass

                    with self._lock:
                        st = self._state_unlocked(agent, sid)
                        st.dispatching = False
                        if code == 200:
                            st.last_sent = self._build_sent_record(payload)
                            st.interrupting_until = 0.0
                            st.last_error = ""
                        elif st.generation != item_gen:
                            pass
                        elif code == 409:
                            st.items.insert(0, item)
                        else:
                            st.items.insert(0, item)
                            st.paused = True
                            st.pause_reason = "error"
                            err_msg = ""
                            if isinstance(res, dict):
                                err_msg = str(res.get("error") or "")
                            st.last_error = err_msg or f"发送失败 (HTTP {code})"
                        snap_after = self._snapshot_unlocked(agent, sid)
                    self._publish(agent, sid, snap_after)


QUEUE_MANAGER = SessionQueueManager()
