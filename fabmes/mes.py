"""MES 코어: LOT 상태 관리, 디스패치, 트랙인/트랙아웃, Q-time, 홀드, 정비 계획.

설계 원칙
1. MES는 설비 상태를 직접 읽지 않는다. S6F11 이벤트를 받아 '미러(ToolMirror)'를 갱신한다.
2. LOT 상태 변경은 전부 _set_state()를 거친다. 허용 표에 없는 전이는 예외로 막는다.
3. 시뮬레이터 스레드 하나만 상태를 바꾼다(단일 작성자). 운영자 명령은 큐로 들어와
   사건 사이에 순서대로 처리되고, 각 명령은 LOT version으로 낙관적 잠금을 검사한다.
"""
from __future__ import annotations

import heapq
import random
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .amhs import MCS, RailGraph, TransportJob
from .config import (PRODUCT_MIX, RAIL_EDGES, ROUTES, STOCKER, TOOLGROUPS, SimParams,
                     ToolGroup, raw_process_time, step_proc)
from .dispatch import Rule, make_rule, select
from .engine import Event, Sim
from .gem import CEID_NAME, HCACK_OK, Equipment, GemLink, SecsMsg

TRANSITIONS = {
    "CREATED": {"MOVING"},
    "MOVING": {"WAITING", "HOLD", "COMPLETED"},
    "WAITING": {"RESERVED", "HOLD", "MOVING"},
    "RESERVED": {"RUNNING", "HOLD"},
    "RUNNING": {"MOVING", "HOLD", "SCRAPPED"},
    "HOLD": {"WAITING", "MOVING"},
    "COMPLETED": set(),
    "SCRAPPED": set(),
}
ACTIVE = {"CREATED", "MOVING", "WAITING", "RESERVED", "RUNNING", "HOLD"}
E10 = {"RUN": "PRODUCTIVE", "IDLE": "STANDBY", "SETUP": "SCHEDULED_DOWN",
       "PM": "SCHEDULED_DOWN", "DOWN": "UNSCHEDULED_DOWN"}


class TransitionError(RuntimeError):
    pass


@dataclass
class Lot:
    lot_id: str
    product: str
    priority: int
    wafers: int
    released: float
    due: float
    wafers_start: int = 0
    step: int = 0
    state: str = "CREATED"
    node: str = STOCKER
    q_since: float = 0.0
    version: int = 0
    hold_reason: str | None = None
    future_hold: str | None = None
    tool: str | None = None
    reworks: int = 0
    completed: float | None = None
    qt_ev: Event | None = None
    qt_from: int | None = None
    qt_start: float | None = None
    qt_deadline: float | None = None

    def __post_init__(self):
        self.wafers_start = self.wafers_start or self.wafers


@dataclass
class ToolMirror:
    tool_id: str
    tg: ToolGroup
    state: str = "IDLE"
    since: float = 0.0
    recipe: str | None = None
    lots: list[str] = field(default_factory=list)
    t_start: float = 0.0
    planned_min: float = 0.0
    pm_pending: bool = False
    pm_due: float = 0.0
    alarm_id: int | None = None
    inhibited: str | None = None     # FDC 인터락 사유 (있으면 디스패치 제외)


class MES:
    def __init__(self, rule: str | Rule = "QTA", seed: int = 1, params: SimParams | None = None,
                 store=None):
        self.p = params or SimParams()
        self.rule = make_rule(rule) if isinstance(rule, str) else rule
        self.seed = seed
        self.sim = Sim()
        # 난수 흐름을 용도별로 나눈다(공통 난수). 규칙만 바꿔 비교할 때 투입 순서와
        # 설비 고장 시각이 똑같아야 차이가 규칙 때문이라고 말할 수 있다.
        self.arr_rng = random.Random(seed * 1_000_003 + 11)
        self.rng = random.Random(seed * 1_000_003 + 23)      # 스크랩 판정
        self.store = store
        self.lots: dict[str, Lot] = {}
        self.active: dict[str, Lot] = {}
        self._mut = 0
        self._zone_cache: dict[str, tuple[int, int]] = {}
        self.queues: dict[str, list[Lot]] = defaultdict(list)
        self.link = GemLink(lambda: self.sim.now, store.secs if store else None)
        self.link.host_handler = self._on_message
        self.tools: dict[str, ToolMirror] = {}
        self.tools_by_group: dict[str, list[ToolMirror]] = defaultdict(list)
        recipe_time: dict[str, dict[str, float]] = defaultdict(dict)
        for route in ROUTES.values():
            for s in route:
                recipe_time[s.toolgroup][s.recipe] = step_proc(s)
        self.recipe_time = recipe_time
        for tg in TOOLGROUPS.values():
            for i in range(tg.count):
                tid = f"{tg.name}{i + 1:02d}"
                tool_seed = seed * 1_000_003 + 1000 + len(self.tools)
                Equipment(tid, tg, recipe_time[tg.name], self.sim, random.Random(tool_seed),
                          self.link, proc_rng=random.Random(tool_seed + 500))
                m = ToolMirror(tid, tg)
                m.pm_due = random.Random(tool_seed + 900).uniform(0.2, 1.0) * tg.pm_every_h * 60
                self.tools[tid] = m
                self.tools_by_group[tg.name].append(m)
                self.sim.at(m.pm_due, self._pm_due, m)
        self.graph = RailGraph(RAIL_EDGES)
        self.mcs = MCS(self.sim, self.graph, self.p.vehicles, self.p.vehicle_speed_mpm,
                       self.p.handling_min, STOCKER, self._on_delivered,
                       store.job if store else None)
        self._timers: dict[str, Event] = {}
        self.inbound: dict[str, dict] = {}        # 처리한 FDC 이벤트 (event_id → 결과), 중복 수신 판별용
        self._lot_seq = 0
        self.stats = Counter()
        self.completed: list[dict] = []
        self.batch_sizes: list[int] = []
        self.state_time: dict[str, Counter] = defaultdict(Counter)
        self._wip_area = 0.0
        self._wip_t = 0.0
        self._wip_n = 0
        for tid in self.tools:
            rep = self.link.host_send(tid, 1, 13, {})
            assert rep.body["COMMACK"] == 0
        if store:
            store.flush(tools=[(t.tool_id, t.tg.name, t.tg.bay) for t in self.tools.values()])
        self.sim.after(0, self._release)

    # ------------------------------------------------------------ 공통
    @property
    def warm(self) -> bool:
        return self.sim.now >= self.p.warmup_h * 60

    def _hist(self, lot: Lot, event: str, detail: str | None = None, tool: str | None = None):
        if self.store:
            self.store.hist(self.sim.now, lot.lot_id, event, lot.step, tool, detail)

    def _wip_update(self, delta: int):
        t0 = self.p.warmup_h * 60
        now = self.sim.now
        if now > t0:
            self._wip_area += self._wip_n * (now - max(self._wip_t, t0))
        self._wip_t, self._wip_n = now, self._wip_n + delta

    def _set_state(self, lot: Lot, new: str, why: str = ""):
        if new not in TRANSITIONS[lot.state]:
            raise TransitionError(f"{lot.lot_id}: {lot.state} → {new} 은 허용되지 않음 ({why})")
        was_active = lot.state in ACTIVE
        lot.state = new
        lot.version += 1
        self._mut += 1
        if was_active and new not in ACTIVE:
            self._wip_update(-1)
            self.active.pop(lot.lot_id, None)

    def bay_of(self, lot: Lot) -> str:
        return TOOLGROUPS[ROUTES[lot.product][lot.step].toolgroup].bay

    # ------------------------------------------------------------ 투입
    def _release(self):
        self._lot_seq += 1
        product = self.arr_rng.choices(list(PRODUCT_MIX), weights=list(PRODUCT_MIX.values()))[0]
        hot = self.arr_rng.random() < self.p.hot_lot_ratio
        rpt = raw_process_time(product)
        xf = self.p.xf_target_hot if hot else self.p.xf_target
        lot = Lot(f"{product[0]}{self._lot_seq:05d}", product, int(hot), self.p.wafers_per_lot,
                  self.sim.now, self.sim.now + xf * rpt)
        self.lots[lot.lot_id] = lot
        self.active[lot.lot_id] = lot
        self._wip_update(+1)
        self.stats["released"] += 1
        self._hist(lot, "RELEASE", f"{product} hot={hot}")
        self._move(lot)
        self.sim.after(self.arr_rng.expovariate(self.p.release_per_h / 60), self._release)

    # ------------------------------------------------------------ 반송
    def _move(self, lot: Lot):
        dst = STOCKER if lot.step >= len(ROUTES[lot.product]) else self.bay_of(lot)
        self._set_state(lot, "MOVING", "move")
        self.mcs.request(lot.lot_id, lot.node, dst, lot.priority)

    def _on_delivered(self, job: TransportJob):
        lot = self.lots[job.lot_id]
        lot.node = job.dst
        if lot.future_hold:
            self._apply_hold(lot, lot.future_hold)
        elif lot.step >= len(ROUTES[lot.product]):
            self._complete(lot)
        elif self.bay_of(lot) != lot.node:        # 반송 중 Q-time 재작업이 정해진 경우
            self._set_state(lot, "WAITING", "reroute")
            self._move(lot)
        else:
            self._enqueue(lot)

    def transport_estimate(self, tg_from: str, tg_to: str) -> float:
        a, b = TOOLGROUPS[tg_from].bay, TOOLGROUPS[tg_to].bay
        if a == b:
            return MCS.INTRABAY_MIN
        return self.mcs.travel_min(a, b) + 2 * self.p.handling_min + 3.0

    def _complete(self, lot: Lot):
        self._set_state(lot, "COMPLETED")
        lot.completed = self.sim.now
        self._hist(lot, "COMPLETE", f"wafers={lot.wafers}")
        if self.warm:
            ct = lot.completed - lot.released
            self.completed.append({
                "lot": lot.lot_id, "product": lot.product, "hot": lot.priority, "ct": ct,
                "xf": ct / raw_process_time(lot.product), "on_time": lot.completed <= lot.due,
                "wafers": lot.wafers, "wafers_start": lot.wafers_start, "reworks": lot.reworks})

    # ------------------------------------------------------------ 대기열과 디스패치
    def _enqueue(self, lot: Lot):
        self._set_state(lot, "WAITING", "arrive")
        lot.q_since = self.sim.now
        tg = ROUTES[lot.product][lot.step].toolgroup
        self.queues[tg].append(lot)
        self._hist(lot, "ARRIVE", tg)
        self.dispatch(tg)

    def dispatch(self, tg: str):
        queue = self.queues[tg]
        recheck = None
        for tool in self.tools_by_group[tg]:
            if tool.state != "IDLE" or not queue or tool.inhibited:
                continue
            if tool.pm_pending:
                self._start_pm(tool)
                continue
            lots, t = select(self.rule, self, tool, queue)
            if not lots:
                if t is not None:
                    recheck = t if recheck is None else min(recheck, t)
                continue
            self._start(tool, lots)
        if recheck is not None:
            self._arm_timer(tg, recheck)

    def _arm_timer(self, tg: str, t: float):
        t = max(t, self.sim.now + 0.01)
        old = self._timers.get(tg)
        if old and not old.cancelled and old.t <= t:
            return
        Sim.cancel(old)
        self._timers[tg] = self.sim.at(t, self._timer_fire, tg)

    def _timer_fire(self, tg: str):
        self._timers.pop(tg, None)
        self.dispatch(tg)

    def _start(self, tool: ToolMirror, lots: list[Lot]):
        recipe = ROUTES[lots[0].product][lots[0].step].recipe
        rep = self.link.host_send(tool.tool_id, 2, 41, {
            "RCMD": "START", "PPID": recipe, "LOTIDS": [l.lot_id for l in lots]})
        if rep.body["HCACK"] != HCACK_OK:
            self.stats[f"hcack_{rep.body['HCACK']}"] += 1
            return
        self._tool_state(tool, "RUN")
        tool.lots = [l.lot_id for l in lots]
        tool.t_start = self.sim.now
        tool.planned_min = self.recipe_time[tool.tg.name][recipe]
        if tool.tg.setup_min and tool.recipe not in (None, recipe):
            tool.planned_min += tool.tg.setup_min
        for lot in lots:
            self.queues[tool.tg.name].remove(lot)
            self._qtime_stop(lot)
            self._set_state(lot, "RESERVED", "start")
            lot.tool = tool.tool_id
        if tool.tg.batch_max > 1:
            self.batch_sizes.append(len(lots))

    # ------------------------------------------------------------ 설비 이벤트 (S6F11, S5F1)
    def _on_message(self, tool_id: str, msg: SecsMsg) -> dict:
        tool = self.tools[tool_id]
        if msg.name == "S5F1":
            if msg.body["ALCD"] & 0x80:
                if self.store:
                    tool.alarm_id = self.store.alarm_set(self.sim.now, "TOOL_FAULT", tool_id, msg.body["ALTX"])
            elif tool.alarm_id and self.store:
                self.store.alarm_clear(tool.alarm_id, self.sim.now)
                tool.alarm_id = None
            return {"ACKC5": 0}
        if msg.name != "S6F11":
            return {}
        ev = CEID_NAME[msg.body["CEID"]]
        b = msg.body
        if ev == "SETUP_START":
            self._tool_state(tool, "SETUP")
            self.stats["setups"] += 1
        elif ev == "PROCESS_START":
            self._tool_state(tool, "RUN")
            tool.recipe = b["PPID"]
            for lid in b["LOTIDS"]:
                lot = self.lots[lid]
                self._set_state(lot, "RUNNING", "track-in")
                self._hist(lot, "TRACK_IN", b["PPID"], tool_id)
        elif ev == "PROCESS_END":
            self._tool_state(tool, "IDLE")
            tool.lots = []
            for lid in b["LOTIDS"]:
                self._track_out(self.lots[lid], tool)
            self._after_tool_free(tool)
        elif ev == "TOOL_DOWN":
            self._tool_state(tool, "DOWN")
            tool.lots, tool.recipe = [], None
            self.stats["tool_down"] += 1
            for lid in b["ABORTED"]:
                lot = self.lots[lid]
                self.stats["aborted_lots"] += 1
                self._apply_hold(lot, "ABORT")
                lot.reworks += 1
                self.sim.after(self.p.disposition_min, self._auto_disposition, lot)
            self._wake_upstream(tool.tg.name)
        elif ev == "TOOL_UP":
            self._tool_state(tool, "IDLE")
            self._after_tool_free(tool)
        elif ev == "PM_START":
            self._tool_state(tool, "PM")
        elif ev == "PM_END":
            self._tool_state(tool, "IDLE")
            tool.recipe = None
            tool.pm_due = self.sim.now + tool.tg.pm_every_h * 60
            self.sim.at(tool.pm_due, self._pm_due, tool)
            self._after_tool_free(tool)
        return {"ACKC6": 0}

    def _tool_state(self, tool: ToolMirror, state: str):
        now, t0 = self.sim.now, self.p.warmup_h * 60
        if self.store:
            self.store.tool_state(tool.tool_id, tool.state, tool.since, now)
        if now > t0:
            self.state_time[tool.tg.name][tool.state] += now - max(tool.since, t0)
        tool.state, tool.since = state, now
        if state in ("RUN", "SETUP", "PM"):
            tool.t_start = now if state != "RUN" or not tool.lots else tool.t_start

    def _after_tool_free(self, tool: ToolMirror):
        if tool.pm_pending:
            self._start_pm(tool)
        self.dispatch(tool.tg.name)
        self._wake_upstream(tool.tg.name)

    def _wake_upstream(self, tg: str):
        """하류 설비 상태가 바뀌면, 그 설비를 Q-time 하류로 둔 상류 설비군을 다시 디스패치."""
        for up in UPSTREAM_OF.get(tg, ()):
            self.dispatch(up)

    def _track_out(self, lot: Lot, tool: ToolMirror):
        route = ROUTES[lot.product]
        step = route[lot.step]
        self._hist(lot, "TRACK_OUT", step.recipe, tool.tool_id)
        lot.tool = None
        if step.toolgroup == "METRO":
            scrapped = sum(self.rng.random() < self.p.scrap_prob_per_wafer for _ in range(lot.wafers))
            if scrapped:
                lot.wafers -= scrapped
                self.stats["wafers_scrapped"] += scrapped
                self._hist(lot, "SCRAP", f"{scrapped} wafers", tool.tool_id)
            if lot.wafers == 0:
                self._set_state(lot, "SCRAPPED")
                return
        done = lot.step
        lot.step += 1
        if step.qtime_next_min and lot.step < len(route):
            lot.qt_from, lot.qt_start = done, self.sim.now
            lot.qt_deadline = self.sim.now + step.qtime_next_min
            lot.qt_ev = self.sim.at(lot.qt_deadline, self._qtime_expired, lot)
            self._mut += 1
        lot.node = tool.tg.bay
        if lot.future_hold:
            self._apply_hold(lot, lot.future_hold)
        else:
            self._move(lot)

    # ------------------------------------------------------------ Q-time
    def qtime_slack(self, lot: Lot) -> float | None:
        return None if lot.qt_deadline is None else lot.qt_deadline - self.sim.now

    def _qtime_stop(self, lot: Lot):
        Sim.cancel(lot.qt_ev)
        lot.qt_ev = lot.qt_deadline = None
        self._mut += 1

    def _qtime_expired(self, lot: Lot):
        lot.qt_ev = None
        if self.warm:
            self.stats["qtime_violations"] += 1
        self.stats["qtime_violations_all"] += 1
        if self.store:
            self.store.qtime(lot.lot_id, lot.qt_from, lot.qt_deadline - lot.qt_start,
                             lot.qt_start, self.sim.now)
        limit = lot.qt_deadline - lot.qt_start
        self._hist(lot, "QTIME_VIOLATION",
                   f"스텝 {lot.qt_from + 1} 트랙아웃 후 {limit:.0f}분 초과 → 스텝 {lot.qt_from + 1}부터 재작업")
        lot.qt_deadline = None
        self._mut += 1
        lot.step = lot.qt_from          # 상류 스텝(세정)부터 다시
        lot.reworks += 1
        if lot.state == "WAITING":
            self.queues[ROUTES[lot.product][lot.step + 1].toolgroup].remove(lot)
            self._move(lot)
        # MOVING은 도착 시 경로를 다시 잡고, HOLD는 해제 시 새 스텝으로 간다.

    def zone_counts(self, tg_down: str) -> Counter:
        """Q-time 구간 안에서 tg_down을 향해 가는(아직 시작 전) LOT 수를 하류 레시피별로 센다."""
        hit = self._zone_cache.get(tg_down)
        if hit and hit[0] == self._mut:
            return hit[1]
        n: Counter = Counter()
        for lot in self.active.values():
            route = ROUTES[lot.product]
            if lot.qt_deadline is not None and route[lot.step].toolgroup == tg_down:
                n[route[lot.step].recipe] += 1
            elif (lot.state in ("RESERVED", "RUNNING") and route[lot.step].qtime_next_min
                  and lot.step + 1 < len(route) and route[lot.step + 1].toolgroup == tg_down):
                n[route[lot.step + 1].recipe] += 1
        self._zone_cache[tg_down] = (self._mut, n)
        return n

    def expected_free(self, tool: ToolMirror) -> float:
        now = self.sim.now
        if tool.state == "IDLE":
            t = now
        elif tool.state == "PM":
            t = tool.since + tool.tg.pm_h * 60
        else:
            t = max(now, tool.t_start + tool.planned_min)
        if tool.pm_pending and tool.state != "PM":
            t += tool.tg.pm_h * 60
        return t

    def downstream_start_estimate(self, tg_down: str, recipe: str, proc_min: float) -> float | None:
        """Q-time 구간에 먼저 들어간 LOT들을 하류 설비에 순서대로 배정했을 때,
        새 LOT이 시작할 수 있는 가장 이른 시각.

        작업 단위는 배치 1회다. 레시피가 다르면 같은 배치에 못 넣으므로 레시피별로
        배치 수를 올림해서 센다. 같은 레시피의 덜 찬 배치가 있으면 새 LOT은 거기에 합류한다.
        다른 레시피 배치는 모두 앞선다고 보고(보수적) 계산한다."""
        frees = [self.expected_free(t) for t in self.tools_by_group[tg_down] if t.state != "DOWN"]
        if not frees:
            return None
        heapq.heapify(frees)
        b = TOOLGROUPS[tg_down].batch_max
        jobs_ahead = sum(-(-n // b) if r != recipe else n // b
                         for r, n in self.zone_counts(tg_down).items())
        for _ in range(jobs_ahead):
            heapq.heappush(frees, heapq.heappop(frees) + proc_min)
        return frees[0]

    def critical_ratio(self, lot: Lot) -> float:
        route = ROUTES[lot.product]
        remaining = sum(step_proc(s) for s in route[lot.step:]) or 1.0
        return (lot.due - self.sim.now) / remaining

    # ------------------------------------------------------------ 정비
    def _pm_due(self, tool: ToolMirror):
        tool.pm_pending = True
        if tool.state == "IDLE":
            self._start_pm(tool)

    def _start_pm(self, tool: ToolMirror):
        rep = self.link.host_send(tool.tool_id, 2, 41, {"RCMD": "PM_START"})
        if rep.body["HCACK"] == HCACK_OK:
            tool.pm_pending = False
            self._tool_state(tool, "PM")
            self._wake_upstream(tool.tg.name)

    # ------------------------------------------------------------ 홀드
    def _apply_hold(self, lot: Lot, reason: str):
        if lot.state == "WAITING":
            self.queues[ROUTES[lot.product][lot.step].toolgroup].remove(lot)
        self._set_state(lot, "HOLD", reason)
        lot.hold_reason, lot.future_hold = reason, None
        self._hist(lot, "HOLD", reason)

    def _release_hold(self, lot: Lot, by: str):
        self._hist(lot, "RELEASE_HOLD", by)
        lot.hold_reason = None
        if lot.step >= len(ROUTES[lot.product]) or self.bay_of(lot) != lot.node:
            self._move(lot)
        else:
            self._enqueue(lot)

    def _auto_disposition(self, lot: Lot):
        if lot.state == "HOLD" and lot.hold_reason == "ABORT":
            self._release_hold(lot, "ENG:auto-disposition")

    # ------------------------------------------------------------ 운영자 명령 (단일 작성자 스레드에서 실행)
    def cmd_hold(self, lot_id: str, version: int, reason: str, user: str) -> tuple[int, str]:
        lot = self.lots.get(lot_id)
        if lot is None:
            return 404, "LOT 없음"
        if lot.version != version:
            return 409, f"다른 변경이 먼저 반영됨 (현재 version {lot.version})"
        if lot.state not in ACTIVE:
            return 409, f"{lot.state} 상태라 홀드할 수 없음"
        if lot.state == "HOLD" or lot.future_hold:
            return 409, "이미 홀드됨"
        tag = f"{reason} by {user}"
        if lot.state == "WAITING":
            self._apply_hold(lot, tag)
            return 200, "즉시 홀드"
        lot.future_hold = tag          # 이동·가공 중이면 공정을 끊지 않고 다음 정지 지점에서 적용
        lot.version += 1
        self._hist(lot, "FUTURE_HOLD", tag)
        return 200, "퓨처 홀드 등록 (트랙아웃/도착 시 적용)"

    def cmd_release(self, lot_id: str, version: int, user: str) -> tuple[int, str]:
        lot = self.lots.get(lot_id)
        if lot is None:
            return 404, "LOT 없음"
        if lot.version != version:
            return 409, f"다른 변경이 먼저 반영됨 (현재 version {lot.version})"
        if lot.future_hold and lot.state != "HOLD":
            lot.future_hold = None
            lot.version += 1
            self._hist(lot, "FUTURE_HOLD_CANCEL", user)
            return 200, "퓨처 홀드 취소"
        if lot.state != "HOLD":
            return 409, "홀드 상태가 아님"
        self._release_hold(lot, user)
        return 200, "홀드 해제"

    # ------------------------------------------------------------ FDC 연동 (단일 작성자 스레드에서 실행)
    def cmd_fdc_event(self, event_id: str, topic: str, payload: dict) -> tuple[int, dict]:
        """FDC 아웃박스 이벤트 수신. 같은 event_id는 한 번만 처리한다(최소 1회 전송 → 정확히 1회 처리).

        FDC가 응답을 못 받고 다시 보내도, 이미 처리한 id면 처음 결과를 그대로 돌려준다.
        LOT이 없거나 이미 끝난 경우도 '처리함'으로 기록해서 FDC 쪽 큐가 막히지 않게 한다."""
        if not event_id:
            return 400, {"message": "event_id 필요"}
        if event_id in self.inbound:
            return 200, {"duplicate": True, **self.inbound[event_id]}
        result: dict = {"event_id": event_id, "topic": topic}
        tool = self.tools.get(payload.get("tool", ""))
        if topic == "CHAMBER_INHIBIT":
            reason = (f"FDC 인터락 #{payload.get('alarm_id')} "
                      f"{payload.get('chamber', '')} {','.join(payload.get('suspect_sensors', []))}").strip()
            if tool:
                tool.inhibited = reason
                result["tool"] = f"{tool.tool_id} 투입 금지"
            lot = self.lots.get(payload.get("lot_id", ""))
            if lot is None:
                result["lot"] = "LOT 없음 (기록만)"
            elif lot.state not in ACTIVE:
                result["lot"] = f"{lot.state} 상태라 홀드 생략"
            elif lot.state == "HOLD" or lot.future_hold:
                result["lot"] = "이미 홀드됨"
            elif lot.state == "WAITING":
                self._apply_hold(lot, reason)
                result["lot"] = "즉시 홀드"
            else:
                lot.future_hold = reason
                lot.version += 1
                self._hist(lot, "FUTURE_HOLD", reason)
                result["lot"] = "퓨처 홀드 (트랙아웃 시 적용)"
            result["lot_id"] = payload.get("lot_id")
        elif topic == "CHAMBER_RELEASE":
            if tool:
                tool.inhibited = None
                result["tool"] = f"{tool.tool_id} 투입 재개"
                self.dispatch(tool.tg.name)
        else:
            result["note"] = "알 수 없는 주제 (기록만)"
        result["t"] = self.sim.now
        self.inbound[event_id] = result
        if self.store:
            self.store.inbound(event_id, self.sim.now, topic, payload, result)
        return 200, {"duplicate": False, **result}

    # ------------------------------------------------------------ 실행과 결과
    def run(self, hours: float | None = None, flush_every_h: float = 24.0) -> "MES":
        end = (hours if hours is not None else self.p.sim_h) * 60
        t = self.sim.now
        while t < end:
            t = min(end, t + flush_every_h * 60)
            self.sim.run_until(t)
            self.flush()
        return self

    def flush(self):
        if self.store:
            self.store.flush(lots=self.lots.values())

    def close_accounting(self):
        """측정 종료 시점까지의 설비 상태 시간과 WIP 면적을 마감."""
        for tool in self.tools.values():
            self._tool_state(tool, tool.state)
        self._wip_update(0)


def _upstream_map() -> dict[str, set[str]]:
    out: dict[str, set[str]] = defaultdict(set)
    for route in ROUTES.values():
        for i, s in enumerate(route[:-1]):
            if s.qtime_next_min:
                out[route[i + 1].toolgroup].add(s.toolgroup)
    return out


UPSTREAM_OF = _upstream_map()
