"""엔진, 반송, SECS/GEM 계층 단위 테스트."""
import random

import pytest

from fabmes.amhs import MCS, RailGraph
from fabmes.config import RAIL_EDGES, TOOLGROUPS
from fabmes.engine import Sim
from fabmes.gem import HCACK_BAD_PARAM, HCACK_CANNOT_NOW, HCACK_INVALID_CMD, HCACK_OK, Equipment, GemLink


# ---------------- DES 엔진
def test_events_run_in_time_order_and_ties_by_insertion():
    sim, seen = Sim(), []
    sim.at(5, seen.append, "b")
    sim.at(1, seen.append, "a")
    sim.at(5, seen.append, "c")          # 같은 시각이면 먼저 넣은 것부터
    sim.run_until(10)
    assert seen == ["a", "b", "c"] and sim.now == 10


def test_cancelled_event_never_fires_and_past_scheduling_rejected():
    sim, seen = Sim(), []
    ev = sim.at(3, seen.append, "x")
    Sim.cancel(ev)
    sim.run_until(5)
    assert seen == []
    with pytest.raises(ValueError):
        sim.at(1, seen.append, "late")


# ---------------- 레일 그래프
def test_one_way_rail_makes_distance_asymmetric():
    g = RailGraph(RAIL_EDGES)
    # 순방향 1구간
    assert g.dist["BAY_C"]["BAY_D"] == 60
    # 역방향은 레일을 돌아야 함: D→E 크로스(70) → P(60) → C 지름길(80)
    assert g.dist["BAY_D"]["BAY_C"] == 210
    assert g.path("BAY_D", "BAY_C") == ["BAY_D", "BAY_E", "BAY_P", "BAY_C"]


def test_dijkstra_uses_cross_aisle_shortcut():
    g = RailGraph(RAIL_EDGES)
    # 순환 레일로만 가면 D→V→M→I→Q→E = 300m, 크로스 통로로 70m
    assert g.dist["BAY_D"]["BAY_E"] == 70


# ---------------- 배차
def test_nearest_idle_vehicle_is_assigned_and_hot_lot_first():
    sim = Sim()
    g = RailGraph(RAIL_EDGES)
    delivered = []
    mcs = MCS(sim, g, 1, 180, 0.35, "STK", delivered.append)
    mcs.request("busy", "STK", "BAY_Q")             # 유일한 비히클을 점유
    mcs.request("normal", "BAY_C", "BAY_D", 0)
    mcs.request("hot", "BAY_C", "BAY_D", 1)
    sim.run_until(100)
    order = [j.lot_id for j in delivered]
    assert order == ["busy", "hot", "normal"]


def test_vehicle_never_holds_two_jobs():
    sim = Sim()
    mcs = MCS(sim, RailGraph(RAIL_EDGES), 2, 180, 0.35, "STK", lambda j: None)
    for i in range(30):
        mcs.request(f"L{i}", "BAY_C", "BAY_E")
    seen_busy = []

    def probe():
        busy = [v.job.jid for v in mcs.vehicles if v.job]
        seen_busy.append(len(busy) == len(set(busy)) <= 2)
        if sim.now < 200:
            sim.after(0.5, probe)

    sim.after(0, probe)
    sim.run_until(300)
    assert all(seen_busy) and len(mcs.done) == 30


def test_intrabay_move_skips_vehicle():
    sim, done = Sim(), []
    mcs = MCS(sim, RailGraph(RAIL_EDGES), 1, 180, 0.35, "STK", done.append)
    job = mcs.request("L1", "BAY_C", "BAY_C")
    sim.run_until(5)
    assert done == [job] and job.vehicle is None


# ---------------- SECS/GEM
def _eqp(group="PHOTO"):
    sim = Sim()
    link = GemLink(lambda: sim.now)
    events = []
    link.host_handler = lambda tid, m: events.append(m) or {"ACKC6": 0}
    tg = TOOLGROUPS[group]
    e = Equipment("T1", tg, {"R1": 40, "R2": 40}, sim, random.Random(1), link)
    Sim.cancel(e._fail_ev)                     # 테스트 중 고장 없음
    return sim, link, e, events


def test_remote_command_rejected_before_communication_established():
    sim, link, e, _ = _eqp()
    rep = link.host_send("T1", 2, 41, {"RCMD": "START", "PPID": "R1", "LOTIDS": ["A"]})
    assert rep.body["HCACK"] == HCACK_CANNOT_NOW


def test_hcack_codes_for_bad_param_busy_and_unknown_command():
    sim, link, e, _ = _eqp()
    link.host_send("T1", 1, 13, {})
    assert link.host_send("T1", 2, 41, {"RCMD": "START", "PPID": "NOPE", "LOTIDS": ["A"]}).body["HCACK"] == HCACK_BAD_PARAM
    assert link.host_send("T1", 2, 41, {"RCMD": "START", "PPID": "R1", "LOTIDS": ["A", "B"]}).body["HCACK"] == HCACK_BAD_PARAM  # 배치 아님
    assert link.host_send("T1", 2, 41, {"RCMD": "START", "PPID": "R1", "LOTIDS": ["A"]}).body["HCACK"] == HCACK_OK
    assert link.host_send("T1", 2, 41, {"RCMD": "START", "PPID": "R1", "LOTIDS": ["B"]}).body["HCACK"] == HCACK_CANNOT_NOW
    assert link.host_send("T1", 2, 41, {"RCMD": "FLY"}).body["HCACK"] == HCACK_INVALID_CMD


def test_recipe_change_triggers_setup_event_then_process_events():
    sim, link, e, events = _eqp()
    link.host_send("T1", 1, 13, {})
    link.host_send("T1", 2, 41, {"RCMD": "START", "PPID": "R1", "LOTIDS": ["A"]})
    sim.run_until(100)
    link.host_send("T1", 2, 41, {"RCMD": "START", "PPID": "R2", "LOTIDS": ["B"]})
    sim.run_until(300)
    names = [m.body["CEID"] for m in events]
    # R1: 첫 레시피라 셋업 없음 / R2: 레시피 변경 → 셋업
    assert names == [1002, 1003, 1001, 1002, 1003]


def test_every_request_matched_by_system_bytes():
    sim, link, e, _ = _eqp()
    link.host_send("T1", 1, 13, {})
    for i in range(5):
        link.host_send("T1", 2, 41, {"RCMD": "START", "PPID": "R1", "LOTIDS": [f"L{i}"]})
        sim.run_until(sim.now + 60)
    assert link.unmatched == 0
    assert link.count["S2F41"] == link.count["S2F42"] == 5
    assert link.count["S6F11"] == link.count["S6F12"]


def test_failure_aborts_running_lots_and_raises_alarm():
    sim, link, e, events = _eqp()
    link.host_send("T1", 1, 13, {})
    link.host_send("T1", 2, 41, {"RCMD": "START", "PPID": "R1", "LOTIDS": ["A"]})
    sim.run_until(10)
    e._fail()
    alarm = [m for m in events if m.name == "S5F1"]
    down = [m for m in events if m.name == "S6F11" and m.body["CEID"] == 1010]
    assert alarm and alarm[0].body["ALCD"] & 0x80
    assert down[0].body["ABORTED"] == ["A"]
    assert e.state == "DOWN"
    sim.run_until(10_000)
    assert e.state == "IDLE"                      # 수리 후 복귀
