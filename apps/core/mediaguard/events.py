"""In-proces eventbus + persistente outbox. De UI volgt live via SSE (/api/v1/events/stream)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from mediaguard.db import Database, dumps, utcnow


def source_id(position: int, generation: bytes, birth: bytes | None) -> str:
    """Decimaal bron-ID uit de rijpositie, de generatie en het publicatiekenmerk."""
    # Vaste veldbreedtes houden de bron-ID's op volgorde van SQLite-positie.
    # Oudere installaties kunnen rijen van vóór het publicatiekenmerk bevatten.
    identity = position.to_bytes(8, "big") + generation + (birth or bytes(17))
    return str(int.from_bytes(identity, "big"))


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _put(queue: asyncio.Queue[dict[str, Any]], event: dict[str, Any]) -> None:
    with contextlib.suppress(asyncio.QueueFull):
        queue.put_nowait(event)


class EventBus:
    def __init__(self, db: Database) -> None:
        self.db = db
        # per abonnee de loop waarop hij leest (None: abonnee zonder loop, zoals in tests)
        self._subscribers: dict[asyncio.Queue[dict[str, Any]],
                                asyncio.AbstractEventLoop | None] = {}

    def publish(self, topic: str, payload: dict[str, Any], *, instance_id: str | None = None,
                persist: bool = True) -> None:
        event = {"topic": topic, "instance_id": instance_id, "payload": payload, "ts": utcnow()}
        if persist:
            event["id"] = self.db.execute_insert(
                "INSERT INTO outbox_events(ts,topic,instance_id,payload) VALUES (?,?,?,?)",
                (event["ts"], topic, instance_id, dumps(payload)),
            )
        here = _running_loop()
        for queue, loop in list(self._subscribers.items()):
            if loop is None or loop is here:
                _put(queue, event)
            else:  # vanuit een rondedraad (MG-140 §2.9): asyncio.Queue is niet draadveilig
                with contextlib.suppress(RuntimeError):  # loop van de abonnee is al dicht
                    loop.call_soon_threadsafe(_put, queue, event)

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=500)
        self._subscribers[queue] = _running_loop()
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.pop(queue, None)
