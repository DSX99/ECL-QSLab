
import asyncio
from dataclasses import dataclass
from typing import Any

@dataclass
class Event:
    topic: str
    payload: Any

class EventBus:
    def __init__(self, maxsize: int = 256):
        self._maxsize = maxsize
        self._subs: dict[str, list[asyncio.Queue]] = {}
        self._lock = asyncio.Lock()

    async def subscribe(self, *topics: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self._maxsize)
        async with self._lock:
            for t in topics:
                self._subs.setdefault(t, []).append(q)
        return q

    async def unsubscribe(self, q: asyncio.Queue) -> None:
        async with self._lock:
            for subs in self._subs.values():
                if q in subs:
                    subs.remove(q)

    def publish(self, topic: str, payload: Any) -> None:
        #should be called from main threads' loop to avoid race condition
        for q in self._subs.get(topic, ()):
            ev = Event(topic, payload)
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                try:                        # drop oldest, keep latest
                    q.get_nowait()
                    q.put_nowait(ev)
                except asyncio.QueueEmpty:
                    pass