"""发送队列：同一会话里的回复按先后顺序发出，不同会话之间互不等待。"""
from __future__ import annotations

import threading
from collections import defaultdict


class SendQueue:
    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._guard = threading.Lock()

    def lock_for(self, conversation_id: str) -> threading.Lock:
        with self._guard:
            return self._locks[conversation_id]
