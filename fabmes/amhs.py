"""MCS(자재 반송 제어): OHT 레일 그래프, 최단 경로, 비히클 배차.

- 레일은 방향 그래프다. 한 방향 순환 레일이라 A→B와 B→A 거리가 다르다.
- 노드가 적고 레일이 고정이므로 시작할 때 모든 노드 쌍의 최단 경로를 다익스트라로 미리 계산한다.
- 반송 요청이 들어오면 '빈 비히클 중 출발지까지 가장 가까운 것'을 배차한다.
  빈 비히클이 없으면 요청은 큐에서 기다리고(긴급 LOT 우선), 비히클이 비는 순간 다시 배차한다.
"""
from __future__ import annotations

import heapq
from dataclasses import dataclass
from typing import Callable

from .engine import Sim


class RailGraph:
    def __init__(self, edges: list[tuple[str, str, float]]):
        self.adj: dict[str, list[tuple[str, float]]] = {}
        for u, v, d in edges:
            self.adj.setdefault(u, []).append((v, d))
            self.adj.setdefault(v, [])
        self.nodes = sorted(self.adj)
        self.dist: dict[str, dict[str, float]] = {}
        self.prev: dict[str, dict[str, str]] = {}
        for n in self.nodes:
            self.dist[n], self.prev[n] = self._dijkstra(n)

    def _dijkstra(self, src: str) -> tuple[dict[str, float], dict[str, str]]:
        dist = {src: 0.0}
        prev: dict[str, str] = {}
        pq = [(0.0, src)]
        while pq:
            d, u = heapq.heappop(pq)
            if d > dist.get(u, float("inf")):
                continue
            for v, w in self.adj[u]:
                nd = d + w
                if nd < dist.get(v, float("inf")):
                    dist[v], prev[v] = nd, u
                    heapq.heappush(pq, (nd, v))
        return dist, prev

    def path(self, src: str, dst: str) -> list[str]:
        if dst not in self.dist[src]:
            raise ValueError(f"{src}→{dst} 경로 없음")
        out = [dst]
        while out[-1] != src:
            out.append(self.prev[src][out[-1]])
        return out[::-1]


@dataclass
class Vehicle:
    vid: str
    node: str
    state: str = "IDLE"            # IDLE, TO_PICKUP, TO_DROP
    job: "TransportJob | None" = None
    busy_min: float = 0.0


@dataclass
class TransportJob:
    jid: int
    lot_id: str
    src: str
    dst: str
    priority: int
    t_request: float
    t_assign: float | None = None
    t_pickup: float | None = None
    t_deliver: float | None = None
    vehicle: str | None = None
    empty_m: float = 0.0           # 빈 차로 출발지까지 간 거리
    loaded_m: float = 0.0          # 실어서 목적지까지 간 거리


class MCS:
    INTRABAY_MIN = 1.0             # 같은 베이 안 이동은 비히클 없이 1분

    def __init__(self, sim: Sim, graph: RailGraph, n_vehicles: int, speed_mpm: float,
                 handling_min: float, home: str,
                 on_delivered: Callable[[TransportJob], None],
                 on_record: Callable[[TransportJob], None] | None = None):
        self.sim, self.g = sim, graph
        self.speed, self.handling = speed_mpm, handling_min
        self.on_delivered, self.on_record = on_delivered, on_record
        self.vehicles = [Vehicle(f"OHT{i + 1:02d}", home) for i in range(n_vehicles)]
        self.queue: list[TransportJob] = []
        self.active: dict[int, TransportJob] = {}
        self._jid = 0
        self.done: list[TransportJob] = []

    def travel_min(self, src: str, dst: str) -> float:
        return self.g.dist[src][dst] / self.speed

    def request(self, lot_id: str, src: str, dst: str, priority: int = 0) -> TransportJob:
        self._jid += 1
        job = TransportJob(self._jid, lot_id, src, dst, priority, self.sim.now)
        if src == dst:
            job.t_assign = job.t_pickup = self.sim.now
            self.sim.after(self.INTRABAY_MIN, self._deliver, job, None)
            return job
        self.queue.append(job)
        self._dispatch()
        return job

    def _dispatch(self) -> None:
        idle = [v for v in self.vehicles if v.state == "IDLE"]
        while idle and self.queue:
            self.queue.sort(key=lambda j: (-j.priority, j.t_request, j.jid))
            job = self.queue.pop(0)
            v = min(idle, key=lambda v: (self.g.dist[v.node][job.src], v.vid))
            idle.remove(v)
            self._assign(v, job)

    def _assign(self, v: Vehicle, job: TransportJob) -> None:
        job.t_assign, job.vehicle = self.sim.now, v.vid
        job.empty_m = self.g.dist[v.node][job.src]
        v.state, v.job = "TO_PICKUP", job
        self.active[job.jid] = job
        self.sim.after(self.travel_min(v.node, job.src) + self.handling, self._picked, v, job)

    def _picked(self, v: Vehicle, job: TransportJob) -> None:
        job.t_pickup = self.sim.now
        job.loaded_m = self.g.dist[job.src][job.dst]
        v.node, v.state = job.src, "TO_DROP"
        self.sim.after(self.travel_min(job.src, job.dst) + self.handling, self._deliver, job, v)

    def _deliver(self, job: TransportJob, v: Vehicle | None) -> None:
        job.t_deliver = self.sim.now
        if v is not None:
            v.busy_min += job.t_deliver - job.t_assign
            v.node, v.state, v.job = job.dst, "IDLE", None
            self.active.pop(job.jid, None)
        self.done.append(job)
        if self.on_record:
            self.on_record(job)
        self.on_delivered(job)
        self._dispatch()
