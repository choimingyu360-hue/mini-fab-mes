"""실험 4종을 돌려 docs/results.json, docs/results.md, docs/images/*.png 를 만든다.

1. 디스패칭 규칙 비교   : 5개 규칙 × 10개 시드 (규칙만 다르고 투입·고장 난수는 동일)
2. QTA 구성 요소 제거 실험: 구성 요소를 하나씩 끄고 기여도를 본다
3. 운영 곡선            : 투입량을 늘리면서 병목 가동률과 X-factor의 관계를 본다
4. 비히클 수            : OHT 대수에 따른 반송 대기와 사이클타임

    python experiments/compare_rules.py            # 전체 (2코어 기준 약 2~3분)
    python experiments/compare_rules.py --quick    # 시드 수를 줄인 빠른 확인
"""
from __future__ import annotations

import argparse
import json
import statistics as st
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fabmes import dispatch as D  # noqa: E402
from fabmes.config import SimParams  # noqa: E402
from fabmes.kpi import summarize  # noqa: E402
from fabmes.mes import MES  # noqa: E402


class QTA_NoGate(D.QTA):
    name = "QTA - 상류 게이트"

    def gate(self, lot, mes):
        return True, None


class QTA_NoSetup(D.QTA):
    name = "QTA - 셋업 회피"

    def __init__(self):
        super().__init__(setup_wait_cap=0.0)


class QTA_NoEarlyBatch(D.QTA):
    name = "QTA - 배치 조기 시작"

    def batch_ready(self, group, mes):
        return D.Rule.batch_ready(self, group, mes)


class QTA_NoUrgent(D.QTA):
    name = "QTA - Q-time 우선순위"

    def __init__(self):
        super().__init__(urgent_min=-1.0)


VARIANTS = {c.name: c for c in (QTA_NoGate, QTA_NoSetup, QTA_NoEarlyBatch, QTA_NoUrgent)}


def run_one(job: tuple) -> dict:
    rule, seed, params = job
    r = VARIANTS[rule]() if rule in VARIANTS else rule
    s = summarize(MES(r, seed=seed, params=params).run())
    s["rule"] = rule
    busy = s["e10"]["PHOTO"]
    s["photo_busy"] = busy.get("PRODUCTIVE", 0) + busy.get("SCHEDULED_DOWN", 0)
    s["setups_per_day"] = s["setups"] / (params.sim_h / 24)
    s.pop("e10")
    return s


def agg(rows: list[dict], key: str) -> tuple[float, float]:
    xs = [r[key] for r in rows]
    return st.mean(xs), (st.stdev(xs) if len(xs) > 1 else 0.0)


def fmt(m: float, s: float, nd: int = 1, pct: bool = False) -> str:
    if pct:
        return f"{m * 100:.{nd}f}% ± {s * 100:.{nd}f}"
    return f"{m:.{nd}f} ± {s:.{nd}f}"


COLUMNS = [
    ("ct_mean_h", "평균 CT(h)", 1, False), ("ct_p90_h", "P90 CT(h)", 1, False),
    ("xf_mean", "X-factor", 2, False), ("otd", "납기 준수율", 1, True),
    ("qtime_viol_per_100_lots", "Q-time 위반/100 LOT", 1, False),
    ("wip_avg", "평균 WIP", 1, False), ("setups_per_day", "셋업/일", 1, False),
    ("th_lots_per_day", "처리량(LOT/일)", 1, False),
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    args = ap.parse_args()
    seeds = list(range(1, 4 if args.quick else 11))
    curve_seeds = seeds[:3] if args.quick else seeds[:5]
    base = SimParams()
    t0 = time.time()
    out_dir = ROOT / "docs"
    img_dir = out_dir / "images"
    img_dir.mkdir(parents=True, exist_ok=True)

    jobs = [(r, s, base) for r in ["FIFO", "EDD", "CR", "SPT", "QTA"] for s in seeds]
    jobs += [(v, s, base) for v in VARIANTS for s in seeds]
    rates = [1.2, 1.35, 1.5, 1.6, 1.7, 1.8]
    jobs += [(r, s, replace(base, release_per_h=x)) for r in ["FIFO", "CR", "QTA"]
             for x in rates for s in curve_seeds]
    veh = [1, 2, 3, 4, 6]
    jobs += [("QTA", s, replace(base, vehicles=n)) for n in veh for s in curve_seeds]
    with ProcessPoolExecutor() as ex:
        res = list(ex.map(run_one, jobs, chunksize=4))
    print(f"{len(jobs)}회 시뮬레이션, {time.time() - t0:.0f}초")

    def pick(rule, **kw):
        return [r for r in res if r["rule"] == rule and all(r[k] == v for k, v in kw.items())]

    rule_rows = []
    for rule in ["FIFO", "EDD", "CR", "SPT", "QTA"]:
        rows = pick(rule, release_per_h=base.release_per_h, vehicles=base.vehicles)
        rule_rows.append({"rule": rule, **{k: fmt(*agg(rows, k), nd, pct) for k, _, nd, pct in COLUMNS},
                          "_raw": {k: agg(rows, k)[0] for k, *_ in COLUMNS}})
    # 같은 시드끼리 짝지어 비교 (공통 난수라서 가능)
    qta = {r["seed"]: r for r in pick("QTA", release_per_h=base.release_per_h, vehicles=base.vehicles)}
    paired = {}
    for rule in ["FIFO", "EDD", "CR", "SPT"]:
        other = {r["seed"]: r for r in pick(rule, release_per_h=base.release_per_h, vehicles=base.vehicles)}
        wins_ct = sum(qta[s]["ct_mean_h"] < other[s]["ct_mean_h"] for s in seeds)
        wins_qt = sum(qta[s]["qtime_violations"] < other[s]["qtime_violations"] for s in seeds)
        paired[rule] = {"ct_wins": wins_ct, "qt_wins": wins_qt, "n": len(seeds)}

    abl_rows = []
    for name in ["QTA", *VARIANTS]:
        rows = pick(name, release_per_h=base.release_per_h, vehicles=base.vehicles)
        abl_rows.append({"variant": "QTA (전체)" if name == "QTA" else name,
                         **{k: fmt(*agg(rows, k), nd, pct) for k, _, nd, pct in COLUMNS}})

    curve = {}
    for rule in ["FIFO", "CR", "QTA"]:
        pts = []
        for x in rates:
            rows = pick(rule, release_per_h=x, vehicles=base.vehicles)
            pts.append({"rate": x, "photo_busy": agg(rows, "photo_busy")[0],
                        "xf": agg(rows, "xf_mean")[0], "qt": agg(rows, "qtime_viol_per_100_lots")[0],
                        "th": agg(rows, "th_lots_per_day")[0]})
        curve[rule] = pts
    veh_rows = []
    for n in veh:
        rows = pick("QTA", release_per_h=base.release_per_h, vehicles=n)
        veh_rows.append({"vehicles": n, "wait": agg(rows, "transport_wait_min")[0],
                         "total": agg(rows, "transport_total_min")[0],
                         "util": agg(rows, "vehicle_util")[0], "ct": agg(rows, "ct_mean_h")[0]})

    images = make_charts(img_dir, rule_rows, curve, veh_rows)
    data = {"meta": {"seeds": len(seeds), "release_per_h": base.release_per_h,
                     "days": (base.sim_h - base.warmup_h) / 24, "runs": len(jobs),
                     "seconds": round(time.time() - t0)},
            "columns": [{"key": k, "label": lab} for k, lab, *_ in COLUMNS],
            "rules": [{k: v for k, v in r.items() if k != "_raw"} for r in rule_rows],
            "paired": paired, "ablation": abl_rows, "curve": curve, "vehicles": veh_rows,
            "images": images}
    (out_dir / "results.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "results.md").write_text(to_markdown(data), encoding="utf-8")
    print((out_dir / "results.md").read_text(encoding="utf-8"))


def make_charts(img_dir: Path, rule_rows, curve, veh_rows) -> list[dict]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    for f in ("NanumGothic", "Noto Sans CJK KR", "Noto Sans KR", "AppleGothic", "Malgun Gothic"):
        if any(f in x.name for x in matplotlib.font_manager.fontManager.ttflist):
            plt.rcParams["font.family"] = f
            break
    plt.rcParams.update({"axes.spines.top": False, "axes.spines.right": False, "figure.dpi": 110})
    color = {"FIFO": "#868e96", "EDD": "#adb5bd", "CR": "#74c0fc", "SPT": "#ced4da", "QTA": "#1f6feb"}
    imgs = []

    fig, axes = plt.subplots(1, 3, figsize=(11, 3.4))
    for ax, (k, title) in zip(axes, [("ct_mean_h", "평균 사이클타임 (h)"),
                                     ("qtime_viol_per_100_lots", "Q-time 위반 / 100 LOT"),
                                     ("setups_per_day", "포토 셋업 / 일")]):
        names = [r["rule"] for r in rule_rows]
        vals = [r["_raw"][k] for r in rule_rows]
        ax.bar(names, vals, color=[color[n] for n in names])
        for i, v in enumerate(vals):
            ax.text(i, v, f"{v:.1f}", ha="center", va="bottom", fontsize=9)
        ax.set_title(title, fontsize=11)
    fig.tight_layout()
    fig.savefig(img_dir / "rules.png")
    plt.close(fig)
    imgs.append({"file": "rules.png", "title": "규칙별 핵심 지표"})

    fig, ax = plt.subplots(figsize=(5.4, 3.6))
    for rule, pts in curve.items():
        ax.plot([p["photo_busy"] * 100 for p in pts], [p["xf"] for p in pts], "o-",
                label=rule, color=color[rule], lw=2 if rule == "QTA" else 1.4)
    ax.set_xlabel("포토(병목) 점유율 % (가공+셋업)")
    ax.set_ylabel("X-factor (CT ÷ 순수 공정시간)")
    ax.set_title("운영 곡선: 가동률이 오르면 대기가 급증", fontsize=11)
    ax.legend(frameon=False)
    fig.tight_layout()
    fig.savefig(img_dir / "operating_curve.png")
    plt.close(fig)
    imgs.append({"file": "operating_curve.png", "title": "운영 곡선 (투입량 1.2→1.8 LOT/h)"})

    fig, ax = plt.subplots(figsize=(5.4, 3.6))
    ax.plot([v["vehicles"] for v in veh_rows], [v["wait"] for v in veh_rows], "o-", color="#1f6feb")
    ax.set_xlabel("OHT 비히클 수")
    ax.set_ylabel("평균 배차 대기 (분)")
    ax2 = ax.twinx()
    ax2.plot([v["vehicles"] for v in veh_rows], [v["util"] * 100 for v in veh_rows], "s--", color="#f59f00")
    ax2.set_ylabel("비히클 가동률 %", color="#f59f00")
    ax.set_title("비히클 수에 따른 반송 대기", fontsize=11)
    fig.tight_layout()
    fig.savefig(img_dir / "vehicles.png")
    plt.close(fig)
    imgs.append({"file": "vehicles.png", "title": "OHT 대수 민감도"})
    return imgs


def to_markdown(d: dict) -> str:
    m = d["meta"]
    lines = [f"# 실험 결과 (자동 생성)\n",
             f"- 시드 {m['seeds']}개, 투입 {m['release_per_h']} LOT/h, 워밍업 7일 뒤 {m['days']:.0f}일 측정",
             f"- 총 {m['runs']}회 시뮬레이션, {m['seconds']}초\n",
             "## 1. 디스패칭 규칙 비교 (평균 ± 표준편차)\n",
             "| 규칙 | " + " | ".join(c["label"] for c in d["columns"]) + " |",
             "|---|" + "---|" * len(d["columns"])]
    for r in d["rules"]:
        lines.append(f"| **{r['rule']}** | " + " | ".join(r[c["key"]] for c in d["columns"]) + " |")
    lines += ["", "같은 시드끼리 짝지은 비교 (QTA가 더 나은 시드 수):", ""]
    for rule, p in d["paired"].items():
        lines.append(f"- vs {rule}: 평균 CT {p['ct_wins']}/{p['n']}, Q-time 위반 {p['qt_wins']}/{p['n']}")
    lines += ["", "## 2. QTA 구성 요소 제거 실험\n",
              "| 변형 | " + " | ".join(c["label"] for c in d["columns"]) + " |",
              "|---|" + "---|" * len(d["columns"])]
    for r in d["ablation"]:
        lines.append(f"| {r['variant']} | " + " | ".join(r[c["key"]] for c in d["columns"]) + " |")
    lines += ["", "## 3. 운영 곡선\n", "| 투입(LOT/h) | " + " | ".join(
        f"{rule} 포토 점유율 | {rule} X-factor | {rule} Q-time/100" for rule in d["curve"]) + " |",
        "|---|" + "---|" * (3 * len(d["curve"]))]
    for i, rate in enumerate(p["rate"] for p in d["curve"]["QTA"]):
        cells = []
        for rule, pts in d["curve"].items():
            cells += [f"{pts[i]['photo_busy'] * 100:.0f}%", f"{pts[i]['xf']:.2f}", f"{pts[i]['qt']:.1f}"]
        lines.append(f"| {rate} | " + " | ".join(cells) + " |")
    lines += ["", "## 4. OHT 비히클 수 (QTA)\n", "| 비히클 | 평균 배차 대기(분) | 평균 반송 소요(분) | 비히클 가동률 | 평균 CT(h) |",
              "|---|---|---|---|---|"]
    for v in d["vehicles"]:
        lines.append(f"| {v['vehicles']} | {v['wait']:.2f} | {v['total']:.2f} | {v['util'] * 100:.0f}% | {v['ct']:.1f} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
