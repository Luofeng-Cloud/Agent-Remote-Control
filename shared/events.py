"""Thread-safe SSE EventBus for global status updates and per-session streaming."""

from __future__ import annotations

import itertools
import json
import queue
import threading
import time
from typing import Any


class EventBus:
    """In-memory pub/sub bus with bounded per-subscriber queues."""

    def __init__(self, max_queue_size: int = 200) -> None:
        self._lock = threading.Lock()
        self._channels: dict[str, set[queue.Queue[dict[str, Any]]]] = {}
        self._max_queue_size = max_queue_size
        self._seq = itertools.count(1)

    def subscribe(self, channel: str) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=self._max_queue_size)
        with self._lock:
            self._channels.setdefault(channel, set()).add(q)
        return q

    def unsubscribe(self, channel: str, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            subs = self._channels.get(channel)
            if subs is not None:
                subs.discard(q)
                if not subs:
                    self._channels.pop(channel, None)

    def publish(self, channel: str, event: str, data: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._channels.get(channel) or ())
        if not subs:
            return
        payload = {
            "id": str(next(self._seq)),
            "event": event,
            "data": data,
            "ts": time.time(),
        }
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    pass


def format_sse(event: str, data: Any, event_id: str | None = None) -> bytes:
    """Encode an SSE frame as UTF-8 bytes."""
    lines: list[str] = []
    if event_id:
        lines.append(f"id: {event_id}")
    if event:
        lines.append(f"event: {event}")
    encoded = json.dumps(data, ensure_ascii=False) if not isinstance(data, str) else data
    for part in encoded.splitlines() or [""]:
        lines.append(f"data: {part}")
    lines.append("")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


EVENT_BUS = EventBus()
