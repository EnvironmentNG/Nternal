"""Fan-out of state updates to Server-Sent Events clients."""

from __future__ import annotations

import queue
import threading
from typing import Any


class Hub:
    def __init__(self, max_clients: int = 24, queue_size: int = 8) -> None:
        self.max_clients = max_clients
        self.queue_size = queue_size
        self._lock = threading.Lock()
        self._clients: list[queue.Queue] = []
        self._closed = False

    def subscribe(self) -> queue.Queue | None:
        with self._lock:
            if self._closed or len(self._clients) >= self.max_clients:
                return None
            client: queue.Queue = queue.Queue(maxsize=self.queue_size)
            self._clients.append(client)
            return client

    def unsubscribe(self, client: queue.Queue) -> None:
        with self._lock:
            try:
                self._clients.remove(client)
            except ValueError:
                pass

    def publish(self, event: str, data: Any) -> None:
        with self._lock:
            clients = list(self._clients)
        for client in clients:
            try:
                client.put_nowait((event, data))
            except queue.Full:
                # Drop the oldest backlog entry; state is a full snapshot anyway.
                try:
                    client.get_nowait()
                    client.put_nowait((event, data))
                except (queue.Empty, queue.Full):
                    pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            try:
                client.put_nowait(("close", None))
            except queue.Full:
                pass

    @property
    def clients(self) -> int:
        with self._lock:
            return len(self._clients)
