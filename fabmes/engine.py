"""이산 사건 시뮬레이션(DES) 커널.

틱(tick)마다 모든 객체를 검사하는 방식 대신, '다음에 일어날 사건'만
우선순위 큐에 넣고 시간을 그 사건 시각으로 바로 건너뛴다.
같은 시각의 사건은 등록 순서(seq)로 처리해서 결과가 항상 재현된다.
"""
from __future__ import annotations

import heapq
from typing import Any, Callable


class Event:
    __slots__ = ("t", "fn", "args", "cancelled")

    def __init__(self, t: float, fn: Callable, args: tuple):
        self.t = t
        self.fn = fn
        self.args = args
        self.cancelled = False


class Sim:
    def __init__(self) -> None:
        self.now = 0.0
        self._q: list[tuple[float, int, Event]] = []
        self._seq = 0
        self.processed = 0

    def at(self, t: float, fn: Callable, *args: Any) -> Event:
        if t < self.now - 1e-9:
            raise ValueError(f"과거 시각({t:.2f} < {self.now:.2f})에 사건을 넣을 수 없음")
        ev = Event(t, fn, args)
        heapq.heappush(self._q, (t, self._seq, ev))
        self._seq += 1
        return ev

    def after(self, delay: float, fn: Callable, *args: Any) -> Event:
        return self.at(self.now + max(0.0, delay), fn, *args)

    @staticmethod
    def cancel(ev: Event | None) -> None:
        if ev is not None:
            ev.cancelled = True

    def next_time(self) -> float | None:
        while self._q and self._q[0][2].cancelled:
            heapq.heappop(self._q)
        return self._q[0][0] if self._q else None

    def run_until(self, t_end: float) -> None:
        while self._q and self._q[0][0] <= t_end:
            t, _, ev = heapq.heappop(self._q)
            if ev.cancelled:
                continue
            self.now = t
            self.processed += 1
            ev.fn(*ev.args)
        self.now = max(self.now, t_end)

    def pending(self) -> int:
        return sum(1 for _, _, ev in self._q if not ev.cancelled)
