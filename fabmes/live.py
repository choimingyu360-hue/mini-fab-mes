"""실시간 운영 모드: 시뮬레이터를 별도 스레드에서 벽시계에 맞춰 돌린다.

동시성 설계 (단일 작성자 + 명령 큐)
- MES 상태를 바꾸는 주체는 시뮬레이터 스레드 하나뿐이다.
- 웹 요청(홀드/해제)은 명령 큐에 넣고 결과를 기다린다. 시뮬레이터 스레드는
  사건 처리 사이사이에 명령을 꺼내 순서대로 실행한다. 그래서 잠금 없이도
  '조회 후 갱신' 경쟁 조건이 생기지 않는다.
- 명령에는 화면에서 본 LOT version이 함께 온다. 그 사이 상태가 바뀌었으면 409로 거절한다(낙관적 잠금).
- 웹 화면은 시뮬레이터가 주기적으로 만들어 두는 스냅샷(불변 dict)을 읽는다.
"""
from __future__ import annotations

import queue
import threading
import time
from concurrent.futures import Future

from .config import ROUTES
from .mes import MES


class LiveRunner(threading.Thread):
    def __init__(self, mes: MES, speed: float = 20.0, snapshot_every_s: float = 0.5,
                 flush_every_s: float = 0.5):
        super().__init__(daemon=True, name="sim-writer")
        self.mes = mes
        self.speed = speed                       # 벽시계 1초당 시뮬레이션 분
        self.commands: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self.snapshot_every_s = snapshot_every_s
        self.flush_every_s = flush_every_s
        self.snapshot = build_snapshot(mes)
        self.paused = False

    def stop(self):
        self._stop.set()

    def submit(self, name: str, *args, timeout: float = 5.0):
        fut: Future = Future()
        self.commands.put((name, args, fut))
        return fut.result(timeout=timeout)

    def _drain(self):
        while True:
            try:
                name, args, fut = self.commands.get_nowait()
            except queue.Empty:
                return
            try:
                fut.set_result(getattr(self.mes, f"cmd_{name}")(*args))
            except Exception as e:  # 명령 실패가 시뮬레이터를 멈추면 안 된다
                fut.set_exception(e)
            self.snapshot = build_snapshot(self.mes)

    def run(self):
        last = time.monotonic()
        last_snap = last_flush = last
        while not self._stop.is_set():
            self._drain()
            now = time.monotonic()
            if not self.paused:
                self.mes.sim.run_until(self.mes.sim.now + (now - last) * self.speed)
            last = now
            if now - last_snap >= self.snapshot_every_s:
                self.snapshot, last_snap = build_snapshot(self.mes), now
            if now - last_flush >= self.flush_every_s:
                self.mes.flush()
                last_flush = now
            time.sleep(0.02)
        self.mes.flush()


def build_snapshot(mes: MES) -> dict:
    now = mes.sim.now
    lots = []
    for lot in mes.active.values():
        route = ROUTES[lot.product]
        step = route[min(lot.step, len(route) - 1)]
        lots.append({
            "lot_id": lot.lot_id, "product": lot.product, "hot": bool(lot.priority),
            "state": lot.state, "step": lot.step, "steps": len(route),
            "toolgroup": step.toolgroup, "recipe": step.recipe, "wafers": lot.wafers,
            "tool": lot.tool, "version": lot.version,
            "hold": lot.hold_reason or lot.future_hold,
            "qt_slack": None if lot.qt_deadline is None else round(lot.qt_deadline - now, 1),
            "cr": round(mes.critical_ratio(lot), 2), "due_in_h": round((lot.due - now) / 60, 1),
            "age_h": round((now - lot.released) / 60, 1),
        })
    tools = [{
        "tool_id": t.tool_id, "group": t.tg.name, "state": t.state, "recipe": t.recipe,
        "lots": list(t.lots), "since_min": round(now - t.since, 1), "pm_pending": t.pm_pending,
        "inhibited": t.inhibited,
        "eta_min": round(mes.expected_free(t) - now, 1) if t.state not in ("IDLE", "DOWN") else None,
    } for t in mes.tools.values()]
    vehicles = [{"vid": v.vid, "node": v.node, "state": v.state,
                 "job": None if v.job is None else
                 {"lot": v.job.lot_id, "src": v.job.src, "dst": v.job.dst}}
                for v in mes.mcs.vehicles]
    recent = mes.completed[-200:]
    return {
        "t": now, "rule": mes.rule.name, "day": int(now // 1440), "clock": _clock(now),
        "wip": len(mes.active), "released": mes.stats["released"],
        "completed": len(mes.completed), "qtime_violations": mes.stats["qtime_violations_all"],
        "holds": sum(1 for l in mes.active.values() if l.state == "HOLD"),
        "ct_recent_h": round(sum(d["ct"] for d in recent) / len(recent) / 60, 1) if recent else None,
        "otd_recent": round(sum(d["on_time"] for d in recent) / len(recent), 3) if recent else None,
        "queues": {tg: len(q) for tg, q in mes.queues.items()},
        "lots": lots, "tools": tools, "vehicles": vehicles,
        "transport_queue": [{"jid": j.jid, "lot": j.lot_id, "src": j.src, "dst": j.dst,
                             "wait_min": round(now - j.t_request, 1), "hot": bool(j.priority)}
                            for j in mes.mcs.queue],
        "secs_count": dict(mes.link.count), "events": mes.sim.processed,
    }


def _clock(t: float) -> str:
    d, rem = divmod(int(t), 1440)
    return f"D+{d} {rem // 60:02d}:{rem % 60:02d}"
