"""FAB 구성 정보: 설비군, 반송 레이아웃, 제품 라우트, Q-time 구간.

시간 단위는 모두 '분'이다. 숫자는 실제 FAB 값이 아니라, 병목(포토)과
배치 설비(확산로), 재진입 흐름이 드러나도록 맞춘 학습용 값이다.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolGroup:
    name: str
    count: int
    bay: str
    proc_min: float            # 1회 공정 시간. 배치 설비는 배치 1회 기준
    batch_max: int = 1         # 한 번에 넣을 수 있는 최대 LOT 수
    setup_min: float = 0.0     # 레시피(레이어)가 바뀔 때 셋업 시간
    mtbf_h: float = 80.0       # 평균 고장 간격(시간)
    mttr_h: float = 2.5        # 평균 수리 시간(시간)
    pm_every_h: float = 168.0  # 예방정비 주기
    pm_h: float = 4.0          # 예방정비 소요


TOOLGROUPS: dict[str, ToolGroup] = {tg.name: tg for tg in [
    ToolGroup("CLEAN", 4, "BAY_C", 30, mtbf_h=120, mttr_h=1.5),
    ToolGroup("DIFF", 4, "BAY_D", 180, batch_max=6, mtbf_h=150, mttr_h=4, pm_h=6),
    ToolGroup("PHOTO", 4, "BAY_P", 40, setup_min=15, mtbf_h=70, mttr_h=3, pm_h=6),
    ToolGroup("ETCH", 4, "BAY_E", 40, mtbf_h=60, mttr_h=2.5),
    ToolGroup("DEP", 3, "BAY_V", 60, mtbf_h=90, mttr_h=3),
    ToolGroup("CMP", 2, "BAY_M", 40, mtbf_h=80, mttr_h=2),
    ToolGroup("IMP", 2, "BAY_I", 35, mtbf_h=100, mttr_h=3),
    ToolGroup("METRO", 2, "BAY_Q", 20, mtbf_h=200, mttr_h=1),
]}


@dataclass(frozen=True)
class Step:
    toolgroup: str
    recipe: str
    qtime_next_min: float | None = None  # 이 스텝 트랙아웃 → 다음 스텝 시작까지 허용 시간
    proc_min: float | None = None        # 설비군 기본값과 다를 때만 지정


# 같은 설비군을 여러 번 다시 방문하는 재진입(re-entrant) 흐름이 반도체 공정의 특징.
ROUTES: dict[str, list[Step]] = {
    "DRAM": [
        Step("CLEAN", "CLN-PRE", qtime_next_min=120),
        Step("DIFF", "OX-GATE"),
        Step("PHOTO", "L1-ACTIVE", qtime_next_min=240),
        Step("ETCH", "ET-STI"),
        Step("CLEAN", "CLN-POST"),
        Step("IMP", "IMP-WELL"),
        Step("DEP", "DEP-POLY"),
        Step("CMP", "CMP-POLY"),
        Step("PHOTO", "L2-GATE", qtime_next_min=240),
        Step("ETCH", "ET-GATE"),
        Step("CLEAN", "CLN-PRE", qtime_next_min=120),
        Step("DIFF", "ANNEAL", proc_min=150),
        Step("PHOTO", "L3-CONT", qtime_next_min=240),
        Step("ETCH", "ET-CONT"),
        Step("METRO", "INSP-FINAL"),
    ],
    "NAND": [
        Step("CLEAN", "CLN-PRE", qtime_next_min=120),
        Step("DIFF", "OX-TUNNEL"),
        Step("DEP", "DEP-ONO"),
        Step("PHOTO", "N1-WL", qtime_next_min=240),
        Step("ETCH", "ET-WL"),
        Step("CLEAN", "CLN-POST"),
        Step("CMP", "CMP-ONO"),
        Step("PHOTO", "N2-BL", qtime_next_min=240),
        Step("ETCH", "ET-BL"),
        Step("METRO", "INSP-FINAL"),
    ],
}

PRODUCT_MIX = {"DRAM": 0.6, "NAND": 0.4}

# 반송(AMHS) 레이아웃. 인터베이 OHT 레일은 한 방향 순환이고,
# 가로지르는 통로 2개만 지름길로 둔다. (출발, 도착, 거리 m)
STOCKER = "STK"
RAIL_EDGES = [
    ("STK", "BAY_C", 60), ("BAY_C", "BAY_D", 60), ("BAY_D", "BAY_V", 60),
    ("BAY_V", "BAY_M", 60), ("BAY_M", "BAY_I", 60), ("BAY_I", "BAY_Q", 60),
    ("BAY_Q", "BAY_E", 60), ("BAY_E", "BAY_P", 60), ("BAY_P", "STK", 60),
    ("BAY_D", "BAY_E", 70), ("BAY_E", "BAY_D", 70),   # 양방향 크로스 통로
    ("BAY_P", "BAY_C", 80),                            # 단방향 지름길
]
# 화면에 그릴 좌표 (SVG용)
BAY_XY = {
    "STK": (60, 150), "BAY_C": (170, 60), "BAY_D": (300, 60), "BAY_V": (430, 60),
    "BAY_M": (560, 60), "BAY_I": (640, 150), "BAY_Q": (560, 240), "BAY_E": (300, 240),
    "BAY_P": (170, 240),
}


@dataclass(frozen=True)
class SimParams:
    release_per_h: float = 1.6     # 평균 투입 LOT 수/시간
    wafers_per_lot: int = 25
    hot_lot_ratio: float = 0.10    # 긴급 LOT 비율
    xf_target: float = 3.0         # 납기 = 투입 + xf_target × 순수 공정시간
    xf_target_hot: float = 2.0
    vehicles: int = 4
    vehicle_speed_mpm: float = 180.0  # 3 m/s
    handling_min: float = 0.35        # 적재·하역 각 21초
    batch_max_wait_min: float = 60.0  # 배치를 채우려고 기다리는 최대 시간
    disposition_min: float = 30.0     # 설비 고장으로 중단된 LOT 엔지니어 판정 시간
    scrap_prob_per_wafer: float = 0.004
    warmup_h: float = 24 * 7
    sim_h: float = 24 * 35


def step_proc(step: Step) -> float:
    return step.proc_min if step.proc_min is not None else TOOLGROUPS[step.toolgroup].proc_min


def raw_process_time(product: str) -> float:
    """순수 공정시간(RPT): 대기·반송 없이 공정만 했을 때 걸리는 시간."""
    return sum(step_proc(s) for s in ROUTES[product])


def recipes_by_group() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {g: set() for g in TOOLGROUPS}
    for route in ROUTES.values():
        for s in route:
            out[s.toolgroup].add(s.recipe)
    return out
