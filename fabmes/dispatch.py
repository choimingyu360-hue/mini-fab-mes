"""디스패칭 규칙: 설비가 비었을 때 대기 LOT 중 무엇을 넣을지 고른다.

비교용 기본 규칙 4개와, 이 프로젝트에서 설계한 QTA 규칙 1개가 있다.

- FIFO : 먼저 도착한 순서
- EDD  : 납기가 빠른 순서
- CR   : 임계비율(남은 납기 ÷ 남은 공정시간)이 작은 순서
- SPT  : 이번 스텝 공정시간이 짧은 순서
- QTA  : Q-time 인지 규칙 (Q-time-Aware)
    1) 상류 게이트: Q-time 구간 입구에서, 하류 설비가 제한 시간 안에 받아줄 수 있을 때만
       투입한다. 하류의 시작 가능 시각은 '구간 안에 먼저 들어간 LOT들을 하류 설비에
       순서대로 배정해 보는' 작은 모의 계산으로 추정한다. 설비가 언제 비는지는
       MES가 아는 정보(트랙인 시각 + 레시피 표준 시간)로만 계산한다.
    2) 하류 우선순위: Q-time 여유가 적은 LOT부터 처리한다.
    3) 배치 조기 시작: 배치 안 LOT 중 Q-time 여유가 guard 이하면 배치가 덜 차도 바로 시작한다.
    4) 셋업 회피: 납기가 급하지 않으면 설비의 현재 레시피와 같은 LOT을 먼저 넣는다.
       단, 오래 기다린 LOT이 계속 밀리는 기아(starvation)를 막으려고 대기 상한을 둔다.

긴급(hot) LOT은 모든 규칙에서 맨 앞이다.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .config import ROUTES, TOOLGROUPS, step_proc

if TYPE_CHECKING:
    from .mes import MES, Lot, ToolMirror


class Rule:
    name = "BASE"

    def key(self, lot: "Lot", mes: "MES", tool: "ToolMirror") -> tuple:
        raise NotImplementedError

    def gate(self, lot: "Lot", mes: "MES") -> tuple[bool, float | None]:
        """(투입 가능 여부, 다시 확인할 시각)."""
        return True, None

    def batch_ready(self, group: list["Lot"], mes: "MES") -> tuple[bool, float | None]:
        tg = TOOLGROUPS[ROUTES[group[0].product][group[0].step].toolgroup]
        oldest = min(l.q_since for l in group)
        if len(group) >= tg.batch_max:
            return True, None
        t_ok = oldest + mes.p.batch_max_wait_min
        return mes.sim.now >= t_ok - 1e-9, t_ok


class FIFO(Rule):
    name = "FIFO"

    def key(self, lot, mes, tool):
        return (-lot.priority, lot.q_since, lot.lot_id)


class EDD(Rule):
    name = "EDD"

    def key(self, lot, mes, tool):
        return (-lot.priority, lot.due, lot.q_since, lot.lot_id)


class CR(Rule):
    name = "CR"

    def key(self, lot, mes, tool):
        return (-lot.priority, mes.critical_ratio(lot), lot.q_since, lot.lot_id)


class SPT(Rule):
    name = "SPT"

    def key(self, lot, mes, tool):
        return (-lot.priority, step_proc(ROUTES[lot.product][lot.step]), lot.q_since, lot.lot_id)


class QTA(Rule):
    name = "QTA"

    def __init__(self, urgent_min: float = 60.0, guard_min: float = 60.0,
                 setup_wait_cap: float = 90.0):
        self.urgent, self.guard = urgent_min, guard_min
        self.setup_wait_cap = setup_wait_cap   # 이 시간 넘게 기다린 LOT은 셋업을 감수하고 넣음

    def key(self, lot, mes, tool):
        slack = mes.qtime_slack(lot)
        urgent = slack is not None and slack < self.urgent
        cr = mes.critical_ratio(lot)
        recipe = ROUTES[lot.product][lot.step].recipe
        waited = mes.sim.now - lot.q_since
        setup_penalty = int(tool.tg.setup_min > 0 and tool.recipe not in (None, recipe)
                            and cr >= 1.0 and waited < self.setup_wait_cap)
        return (-lot.priority, 0 if urgent else 1, slack if urgent else 0.0,
                setup_penalty, cr, lot.lot_id)

    def batch_ready(self, group, mes):
        slacks = [s for s in (mes.qtime_slack(l) for l in group) if s is not None]
        if slacks and min(slacks) <= self.guard:
            return True, None
        ready, t_ok = super().batch_ready(group, mes)
        if not ready and slacks:   # 여유가 guard에 닿는 순간 다시 확인
            t_ok = min(t_ok, mes.sim.now + min(slacks) - self.guard)
        return ready, t_ok

    def gate(self, lot, mes):
        route = ROUTES[lot.product]
        step = route[lot.step]
        if not step.qtime_next_min or lot.step + 1 >= len(route):
            return True, None
        nxt = route[lot.step + 1]
        down = TOOLGROUPS[nxt.toolgroup]
        now = mes.sim.now
        lead = step_proc(step) + mes.transport_estimate(step.toolgroup, nxt.toolgroup)
        allow = step.qtime_next_min - self.guard
        start = mes.downstream_start_estimate(nxt.toolgroup, nxt.recipe, step_proc(nxt))
        if start is None:
            return False, None                 # 하류가 전부 고장: 설비 상태가 바뀔 때 다시 확인
        if start <= now + lead + allow:
            return True, None
        return False, start - lead - allow


RULES = {r.name: r for r in (FIFO, EDD, CR, SPT, QTA)}


def make_rule(name: str) -> Rule:
    return RULES[name.upper()]()


def select(rule: Rule, mes: "MES", tool: "ToolMirror", queue: list["Lot"]) -> tuple[list["Lot"] | None, float | None]:
    """고른 LOT 목록과, 지금 못 고른 경우 다시 확인할 시각을 돌려준다."""
    recheck: list[float] = []
    cands = []
    for lot in queue:
        ok, t = rule.gate(lot, mes)
        if ok:
            cands.append(lot)
        elif t is not None:
            recheck.append(t)
    if not cands:
        return None, min(recheck) if recheck else None
    if tool.tg.batch_max == 1:
        return [min(cands, key=lambda l: rule.key(l, mes, tool))], None
    groups: dict[str, list] = {}
    for lot in cands:
        groups.setdefault(ROUTES[lot.product][lot.step].recipe, []).append(lot)
    best = None
    for recipe, g in groups.items():
        g.sort(key=lambda l: rule.key(l, mes, tool))
        ready, t_ok = rule.batch_ready(g, mes)
        if ready:
            head = rule.key(g[0], mes, tool)
            if best is None or head < best[0]:
                best = (head, g[:tool.tg.batch_max])
        elif t_ok is not None:
            recheck.append(t_ok)
    if best:
        return best[1], None
    return None, min(recheck) if recheck else None
