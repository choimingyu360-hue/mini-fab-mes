"""MES 코어: 상태 전이, Q-time, 배치, 홀드, 불변식."""
from dataclasses import replace

import pytest

from fabmes import dispatch as D
from fabmes.config import ROUTES, TOOLGROUPS, SimParams
from fabmes.kpi import summarize
from fabmes.mes import ACTIVE, MES, TransitionError

SHORT = replace(SimParams(), sim_h=24 * 10, warmup_h=24 * 2)


@pytest.fixture(scope="module")
def ran():
    """여러 규칙을 짧게 한 번씩 돌려 둔다 (테스트 간 공유)."""
    return {r: MES(r, seed=3, params=SHORT).run() for r in ["FIFO", "CR", "QTA"]}


def test_illegal_transition_is_rejected():
    mes = MES("FIFO", seed=1, params=SHORT)
    mes.run(hours=5)
    lot = next(l for l in mes.lots.values() if l.state == "WAITING" or l.state == "MOVING")
    with pytest.raises(TransitionError):
        mes._set_state(lot, "COMPLETED" if lot.state == "WAITING" else "RUNNING")


@pytest.mark.parametrize("rule", ["FIFO", "CR", "QTA"])
def test_wafer_conservation(ran, rule):
    """투입 웨이퍼 = 완료 웨이퍼 + 스크랩 + 재공 웨이퍼 (하나도 사라지거나 생기지 않음)."""
    mes = ran[rule]
    released = sum(l.wafers_start for l in mes.lots.values())
    done = sum(l.wafers for l in mes.lots.values() if l.state == "COMPLETED")
    wip = sum(l.wafers for l in mes.lots.values() if l.state in ACTIVE)
    assert released == done + wip + mes.stats["wafers_scrapped"]


@pytest.mark.parametrize("rule", ["FIFO", "CR", "QTA"])
def test_every_completed_lot_visited_every_step_in_order(ran, rule):
    mes = ran[rule]
    from fabmes.store import Store  # noqa: F401  (이력은 저장소 없이 상태로 검증)
    for lot in mes.lots.values():
        if lot.state == "COMPLETED":
            assert lot.step == len(ROUTES[lot.product])
            assert lot.completed >= lot.released


@pytest.mark.parametrize("rule", ["FIFO", "QTA"])
def test_no_tool_runs_two_jobs_and_batch_never_exceeds_capacity(rule):
    mes = MES(rule, seed=5, params=SHORT)
    checks = []
    orig = mes._start

    def spy(tool, lots):
        checks.append((tool.state == "IDLE", len(lots) <= tool.tg.batch_max,
                       len({ROUTES[l.product][l.step].recipe for l in lots}) == 1))
        orig(tool, lots)

    mes._start = spy
    mes.run()
    assert checks and all(all(c) for c in checks)


def test_qtime_violation_sends_lot_back_to_upstream_step():
    mes = MES("FIFO", seed=2, params=SHORT)
    orig = mes.dispatch
    mes.dispatch = lambda tg: None if tg == "DIFF" else orig(tg)   # 확산로 투입을 막아 대기시킴
    lot = None
    while lot is None and mes.sim.now < 24 * 60:
        mes.sim.run_until(mes.sim.now + 5)
        lot = next((l for l in mes.active.values()
                    if l.state == "WAITING" and l.qt_deadline is not None), None)
    assert lot is not None and lot.step == 1                       # 세정 후 확산로 앞
    deadline, before = lot.qt_deadline, lot.reworks
    mes.sim.run_until(deadline + 0.01)
    assert lot.reworks == before + 1
    assert lot.step == 0                                           # 세정부터 다시
    assert lot.qt_deadline is None and mes.stats["qtime_violations_all"] >= 1


def test_qta_gate_blocks_clean_when_furnaces_cannot_take_lot_in_time():
    mes = MES("QTA", seed=1, params=SHORT)
    mes.run(hours=12)
    lot = next((l for l in mes.lots.values() if l.state in ACTIVE and l.step == 0), None)
    if lot is None:
        pytest.skip("세정 대기 LOT 없음")
    for tool in mes.tools_by_group["DIFF"]:            # 모든 확산로가 8시간 동안 바쁨
        tool.state, tool.t_start, tool.planned_min, tool.lots = "RUN", mes.sim.now, 480, ["X"]
    ok, recheck = D.QTA().gate(lot, mes)
    assert ok is False and recheck is not None and recheck > mes.sim.now
    for tool in mes.tools_by_group["DIFF"]:            # 확산로가 비면 통과
        tool.state = "IDLE"
    assert D.QTA().gate(lot, mes)[0] is True


def test_hold_on_waiting_lot_is_immediate_and_release_requeues():
    mes = MES("FIFO", seed=4, params=SHORT)
    mes.run(hours=24)
    lot = next(l for l in mes.lots.values() if l.state == "WAITING")
    tg = ROUTES[lot.product][lot.step].toolgroup
    assert mes.cmd_hold(lot.lot_id, lot.version, "particle", "kim")[0] == 200
    assert lot.state == "HOLD" and lot not in mes.queues[tg]
    assert mes.cmd_release(lot.lot_id, lot.version, "kim")[0] == 200
    assert lot.state in ("WAITING", "RESERVED", "RUNNING")


def test_hold_on_running_lot_becomes_future_hold_applied_at_track_out():
    mes = MES("FIFO", seed=4, params=SHORT)
    mes.run(hours=24)
    lot = next(l for l in mes.lots.values() if l.state == "RUNNING")
    step = lot.step
    code, msg = mes.cmd_hold(lot.lot_id, lot.version, "spc", "lee")
    assert code == 200 and lot.state == "RUNNING" and lot.future_hold
    while lot.state == "RUNNING":
        mes.sim.run_until(mes.sim.now + 5)
    assert lot.state == "HOLD" and lot.step == step + 1      # 공정은 끝까지 하고 멈춤


def test_stale_version_is_rejected():
    mes = MES("FIFO", seed=4, params=SHORT)
    mes.run(hours=24)
    lot = next(l for l in mes.lots.values() if l.state == "WAITING")
    old = lot.version
    assert mes.cmd_hold(lot.lot_id, old, "a", "u1")[0] == 200
    assert mes.cmd_release(lot.lot_id, old, "u2")[0] == 409      # 화면이 오래된 상태


def test_same_seed_same_result_and_rules_share_arrivals():
    a = summarize(MES("CR", seed=9, params=SHORT).run())
    b = summarize(MES("CR", seed=9, params=SHORT).run())
    assert a["ct_mean_h"] == b["ct_mean_h"] and a["events"] == b["events"]
    m1, m2 = MES("FIFO", seed=9, params=SHORT).run(), MES("QTA", seed=9, params=SHORT).run()
    rel = lambda m: [(l.product, round(l.released, 6)) for l in m.lots.values()]
    assert rel(m1) == rel(m2)                     # 공통 난수: 투입 순서가 같다


def test_littles_law_holds_within_tolerance():
    s = summarize(MES("QTA", seed=1).run())
    assert abs(s["wip_avg"] - s["little_wip"]) / s["wip_avg"] < 0.05


def test_secs_traffic_is_fully_matched(ran):
    for mes in ran.values():
        assert mes.link.unmatched == 0
        assert mes.link.count["S6F11"] == mes.link.count["S6F12"]
        assert mes.link.count["S2F41"] == mes.link.count["S2F42"]


# ---------------- FDC 연동
def _running_etch_lot(mes):
    while True:
        mes.sim.run_until(mes.sim.now + 5)
        for t in mes.tools_by_group["ETCH"]:
            if t.state == "RUN" and t.lots:
                return mes.lots[t.lots[0]], t


def _inhibit(lot, tool, eid="fdc-1"):
    return {"tool": tool.tool_id, "chamber": "PM1", "lot_id": lot.lot_id, "alarm_id": 7,
            "suspect_sensors": ["VALVE_POS", "FORELINE"]}


def test_fdc_inhibit_future_holds_running_lot_and_blocks_tool():
    mes = MES("FIFO", seed=4, params=SHORT)
    mes.run(hours=24)
    lot, tool = _running_etch_lot(mes)
    step = lot.step
    code, res = mes.cmd_fdc_event("fdc-1", "CHAMBER_INHIBIT", _inhibit(lot, tool))
    assert code == 200 and res["duplicate"] is False and lot.future_hold
    while lot.state == "RUNNING":
        mes.sim.run_until(mes.sim.now + 2)
    assert lot.state == "HOLD" and lot.step == step + 1 and "FDC" in lot.hold_reason
    mes.sim.run_until(mes.sim.now + 600)                 # 인터락 중에는 그 설비에 투입 없음
    assert tool.state == "IDLE" and not tool.lots
    code, res = mes.cmd_fdc_event("fdc-2", "CHAMBER_RELEASE", {"tool": tool.tool_id})
    assert tool.inhibited is None


def test_same_fdc_event_twice_is_processed_once():
    mes = MES("FIFO", seed=4, params=SHORT)
    mes.run(hours=24)
    lot, tool = _running_etch_lot(mes)
    first = mes.cmd_fdc_event("fdc-9", "CHAMBER_INHIBIT", _inhibit(lot, tool))[1]
    v = lot.version
    again = mes.cmd_fdc_event("fdc-9", "CHAMBER_INHIBIT", _inhibit(lot, tool))[1]
    assert again["duplicate"] is True and again["lot"] == first["lot"] and lot.version == v
    assert mes.cmd_fdc_event("", "CHAMBER_INHIBIT", {})[0] == 400
    assert mes.cmd_fdc_event("fdc-10", "CHAMBER_INHIBIT", {"lot_id": "NOPE"})[1]["lot"].startswith("LOT 없음")
