"""운영 지표(KPI) 계산. 모든 지표는 워밍업 이후 구간만 쓴다.

- 처리량(TH)        : 하루 완료 LOT 수
- 사이클타임(CT)     : 투입 → 완료 시간 (평균, P50, P90)
- X-factor          : CT ÷ 순수 공정시간(RPT). 1이면 대기 없이 흐른 것
- 납기 준수율(OTD)   : 납기 안에 끝난 LOT 비율
- 평균 WIP          : 시간 가중 평균 재공
- 리틀의 법칙 검증    : WIP ≈ TH × CT 가 맞는지로 측정 로직 자체를 검산
- 설비 상태          : SEMI E10 분류(생산/대기/계획정지/비계획정지) 비율
"""
from __future__ import annotations

import statistics as st

from .mes import E10, MES


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return float("nan")
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def summarize(mes: MES) -> dict:
    mes.close_accounting()
    span_min = mes.sim.now - mes.p.warmup_h * 60
    days = span_min / 1440
    done = mes.completed
    cts = [d["ct"] for d in done]
    xfs = [d["xf"] for d in done]
    out: dict = {
        "rule": mes.rule.name, "seed": mes.seed,
        "release_per_h": mes.p.release_per_h, "vehicles": mes.p.vehicles,
        "lots_completed": len(done),
        "th_lots_per_day": len(done) / days if days else 0.0,
        "wafer_outs_per_day": sum(d["wafers"] for d in done) / days if days else 0.0,
        "ct_mean_h": st.mean(cts) / 60 if cts else float("nan"),
        "ct_p50_h": _pct(cts, .5) / 60, "ct_p90_h": _pct(cts, .9) / 60,
        "xf_mean": st.mean(xfs) if xfs else float("nan"),
        "otd": sum(d["on_time"] for d in done) / len(done) if done else float("nan"),
        "otd_hot": _ratio([d["on_time"] for d in done if d["hot"]]),
        "qtime_violations": mes.stats["qtime_violations"],
        "qtime_viol_per_100_lots": 100 * mes.stats["qtime_violations"] / max(1, len(done)),
        "wip_avg": mes._wip_area / span_min if span_min > 0 else 0.0,
        "setups": mes.stats["setups"], "tool_down": mes.stats["tool_down"],
        "aborted_lots": mes.stats["aborted_lots"],
        "wafers_scrapped": mes.stats["wafers_scrapped"],
        "batch_avg": st.mean(mes.batch_sizes) if mes.batch_sizes else float("nan"),
        "events": mes.sim.processed,
        "secs_msgs": sum(mes.link.count.values()), "secs_unmatched": mes.link.unmatched,
    }
    # 리틀의 법칙: 측정 구간 경계 효과 때문에 완전히 같지는 않다(오차 몇 % 이내면 정상).
    out["little_wip"] = out["th_lots_per_day"] / 1440 * (st.mean(cts) if cts else 0)
    jobs = [j for j in mes.mcs.done if j.t_request >= mes.p.warmup_h * 60 and j.vehicle]
    out["transport_wait_min"] = st.mean(j.t_assign - j.t_request for j in jobs) if jobs else 0.0
    out["transport_total_min"] = st.mean(j.t_deliver - j.t_request for j in jobs) if jobs else 0.0
    out["vehicle_util"] = (sum(v.busy_min for v in mes.mcs.vehicles)
                           / (len(mes.mcs.vehicles) * mes.sim.now)) if mes.sim.now else 0.0
    e10: dict[str, dict[str, float]] = {}
    for tg, c in mes.state_time.items():
        total = sum(c.values()) or 1.0
        agg: dict[str, float] = {}
        for state, t in c.items():
            agg[E10[state]] = agg.get(E10[state], 0) + t / total
        e10[tg] = agg
    out["e10"] = e10
    out["util"] = {tg: v.get("PRODUCTIVE", 0.0) for tg, v in e10.items()}
    return out


def _ratio(xs: list[bool]) -> float:
    return sum(xs) / len(xs) if xs else float("nan")
