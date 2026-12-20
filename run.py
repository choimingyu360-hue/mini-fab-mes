"""명령행 진입점.

    python run.py simulate --rule QTA --days 35 --db fab.db   # 배치 실행 후 KPI 출력
    python run.py serve --rule QTA --speed 20                 # 실시간 대시보드 (http://127.0.0.1:5000)
    python run.py experiment [--quick]                        # 규칙 비교 등 실험 4종
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from fabmes.config import SimParams
from fabmes.kpi import summarize
from fabmes.mes import MES
from fabmes.store import Store


def cmd_simulate(a):
    params = replace(SimParams(), sim_h=a.days * 24, release_per_h=a.release, vehicles=a.vehicles)
    store = Store(a.db) if a.db else None
    t = time.time()
    mes = MES(a.rule, seed=a.seed, params=params, store=store).run()
    s = summarize(mes)
    mes.flush()
    elapsed = time.time() - t
    print(f"[{a.rule}] {a.days}일 시뮬레이션 {elapsed:.1f}초, 사건 {s['events']:,}건"
          + (f", DB 행 {store.rows_written:,}개" if store else ""))
    keys = ["lots_completed", "th_lots_per_day", "ct_mean_h", "ct_p90_h", "xf_mean", "otd", "otd_hot",
            "qtime_violations", "wip_avg", "little_wip", "setups", "tool_down", "aborted_lots",
            "batch_avg", "transport_wait_min", "vehicle_util", "secs_msgs", "secs_unmatched"]
    for k in keys:
        v = s[k]
        print(f"  {k:22s} {v:.3f}" if isinstance(v, float) else f"  {k:22s} {v}")
    print("  util(E10 PRODUCTIVE)  ", json.dumps({k: round(v, 3) for k, v in sorted(s["util"].items())}))


def cmd_serve(a):
    from web.app import create_app
    app = create_app(a.db or "fab_live.db", rule=a.rule, seed=a.seed, speed=a.speed,
                     warm_days=a.warm_days)
    print(f"http://127.0.0.1:{a.port}  (규칙 {a.rule}, 1초 = 시뮬레이션 {a.speed}분)")
    app.run(host="127.0.0.1", port=a.port, threaded=True)


def cmd_experiment(a):
    args = [sys.executable, str(Path(__file__).parent / "experiments" / "compare_rules.py")]
    if a.quick:
        args.append("--quick")
    raise SystemExit(subprocess.call(args))


def main():
    ap = argparse.ArgumentParser(description="Mini-FAB MES·MCS 2.0")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("simulate")
    s.add_argument("--rule", default="QTA", choices=["FIFO", "EDD", "CR", "SPT", "QTA"])
    s.add_argument("--days", type=float, default=35)
    s.add_argument("--seed", type=int, default=1)
    s.add_argument("--release", type=float, default=1.6)
    s.add_argument("--vehicles", type=int, default=4)
    s.add_argument("--db", default="fab.db")
    s.set_defaults(fn=cmd_simulate)
    v = sub.add_parser("serve")
    v.add_argument("--rule", default="QTA")
    v.add_argument("--seed", type=int, default=7)
    v.add_argument("--speed", type=float, default=20.0, help="벽시계 1초당 시뮬레이션 분")
    v.add_argument("--warm-days", type=float, default=10.0)
    v.add_argument("--port", type=int, default=5000)
    v.add_argument("--db", default="fab_live.db")
    v.set_defaults(fn=cmd_serve)
    e = sub.add_parser("experiment")
    e.add_argument("--quick", action="store_true")
    e.set_defaults(fn=cmd_experiment)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
