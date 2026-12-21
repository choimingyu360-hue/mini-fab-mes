"""웹 대시보드와 REST API.

화면은 시뮬레이터 스레드가 만든 스냅샷(현재 상태)과 SQLite(이력)를 읽기만 한다.
상태를 바꾸는 API(홀드/해제)는 명령 큐로 시뮬레이터 스레드에 넘긴다.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request, send_from_directory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fabmes.config import BAY_XY, RAIL_EDGES, ROUTES, TOOLGROUPS, SimParams  # noqa: E402
from fabmes.live import LiveRunner  # noqa: E402
from fabmes.mes import MES  # noqa: E402
from fabmes.store import Store, connect  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATE_COLOR = {"RUN": "#2f9e44", "IDLE": "#adb5bd", "SETUP": "#f59f00", "PM": "#4dabf7",
               "DOWN": "#e03131"}


def create_app(db_path: str = "fab_live.db", rule: str = "QTA", seed: int = 7,
               speed: float = 20.0, warm_days: float = 10.0, paused: bool = False) -> Flask:
    app = Flask(__name__)
    store = Store(db_path)
    mes = MES(rule, seed=seed, params=SimParams(sim_h=10 ** 6, warmup_h=min(48.0, warm_days * 12)), store=store)
    mes.run(hours=warm_days * 24)                 # 화면에 보여줄 이력을 먼저 쌓는다
    runner = LiveRunner(mes, speed=speed)
    runner.paused = paused
    runner.start()
    reader = connect(db_path)
    app.config.update(MES=mes, RUNNER=runner, READER=reader)

    def snap() -> dict:
        return runner.snapshot

    def q(sql: str, *args) -> list[dict]:
        with store.lock:                           # 쓰기 트랜잭션과 겹치지 않게
            return [dict(r) for r in reader.execute(sql, args)]

    def page(name: str, **ctx):
        tpl = f"{name}_live.html" if request.args.get("partial") else f"{name}.html"
        return render_template(tpl, s=snap(), colors=STATE_COLOR, **ctx)

    @app.template_filter("hm")
    def hm(minutes):
        if minutes is None:
            return "-"
        d, rem = divmod(int(minutes), 1440)
        return f"D+{d} {rem // 60:02d}:{rem % 60:02d}"

    # ------------------------------------------------------------ 화면
    @app.get("/")
    def dashboard():
        alarms = q("SELECT * FROM alarms WHERE cleared_at IS NULL ORDER BY t DESC LIMIT 20")
        groups = {g: [t for t in snap()["tools"] if t["group"] == g] for g in TOOLGROUPS}
        return page("dashboard", alarms=alarms, groups=groups,
                    qmax=max([1, *snap()["queues"].values()]))

    @app.get("/lots")
    def lots():
        state = request.args.get("state", "")
        rows = [l for l in snap()["lots"] if not state or l["state"] == state]
        rows.sort(key=lambda l: (not l["hot"], l["qt_slack"] is None,
                                 l["qt_slack"] or 0, l["cr"]))
        return page("lots", rows=rows, state=state)

    @app.get("/lots/<lot_id>")
    def lot_detail(lot_id):
        meta = q("SELECT * FROM lots WHERE lot_id=?", lot_id)
        live = next((l for l in snap()["lots"] if l["lot_id"] == lot_id), None)
        if not meta and not live:
            abort(404)
        hist = q("SELECT * FROM lot_history WHERE lot_id=? ORDER BY id", lot_id)
        lot = mes.lots.get(lot_id)
        route = ROUTES[lot.product] if lot else ROUTES[meta[0]["product"]]
        return render_template("lot_detail.html", s=snap(), lot_id=lot_id, live=live,
                               meta=meta[0] if meta else None, hist=hist, route=route)

    @app.get("/tools")
    def tools():
        hours = float(request.args.get("hours", 12))
        return page("tools", gantt=gantt_svg(q, snap(), hours), hours=hours)

    @app.get("/amhs")
    def amhs():
        jobs = q("SELECT * FROM transport_jobs ORDER BY job_id DESC LIMIT 25")
        return page("amhs", layout=layout_svg(snap()), jobs=jobs)

    @app.get("/secs")
    def secs():
        tool = request.args.get("tool", "")
        sf = request.args.get("sf", "")
        sql = "SELECT * FROM secs_log WHERE 1=1"
        args: list = []
        if tool:
            sql += " AND tool_id=?"
            args.append(tool)
        if sf:
            sql += " AND sf=?"
            args.append(sf)
        rows = q(sql + " ORDER BY id DESC LIMIT 200", *args)
        return render_template("secs.html", s=snap(), rows=rows, tool=tool, sf=sf,
                               tools=sorted(mes.tools))

    @app.get("/experiments")
    def experiments():
        path = ROOT / "docs" / "results.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        return render_template("experiments.html", s=snap(), data=data)

    @app.get("/docs/images/<path:name>")
    def doc_image(name):
        return send_from_directory(ROOT / "docs" / "images", name)

    # ------------------------------------------------------------ API
    def err(status: int, message: str):
        return jsonify({"error": {"status": status, "message": message}}), status

    @app.get("/api/snapshot")
    def api_snapshot():
        return jsonify(snap())

    @app.get("/api/lots/<lot_id>")
    def api_lot(lot_id):
        live = next((l for l in snap()["lots"] if l["lot_id"] == lot_id), None)
        meta = q("SELECT * FROM lots WHERE lot_id=?", lot_id)
        if not live and not meta:
            return err(404, "LOT 없음")
        return jsonify({"live": live, "db": meta[0] if meta else None})

    def _cmd_args():
        body = request.get_json(silent=True) or {}
        try:
            version = int(body["version"])
        except (KeyError, TypeError, ValueError):
            return None, err(400, "version(정수)이 필요함")
        user = str(body.get("user") or "operator")[:32]
        return (version, body, user), None

    @app.post("/api/lots/<lot_id>/hold")
    def api_hold(lot_id):
        parsed, e = _cmd_args()
        if e:
            return e
        version, body, user = parsed
        reason = str(body.get("reason") or "").strip()[:64]
        if not reason:
            return err(400, "홀드 사유가 필요함")
        status, msg = runner.submit("hold", lot_id, version, reason, user)
        return (jsonify({"ok": True, "message": msg}), 200) if status == 200 else err(status, msg)

    @app.post("/api/lots/<lot_id>/release")
    def api_release(lot_id):
        parsed, e = _cmd_args()
        if e:
            return e
        version, _, user = parsed
        status, msg = runner.submit("release", lot_id, version, user)
        return (jsonify({"ok": True, "message": msg}), 200) if status == 200 else err(status, msg)

    @app.post("/api/v1/fdc-events")
    def api_fdc_event():
        """FDC 아웃박스 이벤트 수신 (CHAMBER_INHIBIT / CHAMBER_RELEASE). event_id로 중복을 거른다."""
        body = request.get_json(silent=True) or {}
        event_id = str(body.get("event_id") or request.headers.get("Idempotency-Key") or "")[:64]
        topic = str(body.get("topic") or "")
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        status, res = runner.submit("fdc_event", event_id, topic, payload)
        return (jsonify(res), 200) if status == 200 else err(status, res["message"])

    @app.get("/api/v1/fdc-events")
    def api_fdc_events():
        return jsonify(list(mes.inbound.values())[-100:])

    @app.errorhandler(404)
    def not_found(_):
        if request.path.startswith("/api/"):
            return err(404, "없는 경로")
        return render_template("error.html", s=snap(), message="페이지를 찾을 수 없음"), 404

    return app


# ---------------------------------------------------------------- SVG 생성
def gantt_svg(q, s: dict, hours: float) -> str:
    now, t0 = s["t"], s["t"] - hours * 60
    tools = s["tools"]
    rows = q("SELECT tool_id, state, t_start, t_end FROM tool_state_log WHERE t_end > ?", t0)
    w, lh, left = 900, 18, 80
    h = lh * len(tools) + 30
    x = lambda t: left + (max(t, t0) - t0) / (now - t0) * (w - left - 10)
    idx = {t["tool_id"]: i for i, t in enumerate(tools)}
    parts = [f'<svg viewBox="0 0 {w} {h}" class="gantt" role="img" aria-label="설비 상태 간트 차트">']
    for t in tools:
        y = idx[t["tool_id"]] * lh + 4
        parts.append(f'<text x="4" y="{y + 12}" class="lbl">{t["tool_id"]}</text>')
    for r in rows:
        if r["tool_id"] in idx:
            y = idx[r["tool_id"]] * lh + 4
            x1, x2 = x(r["t_start"]), x(r["t_end"])
            if x2 - x1 >= 0.3:
                parts.append(f'<rect x="{x1:.1f}" y="{y}" width="{x2 - x1:.1f}" height="{lh - 4}" '
                             f'fill="{STATE_COLOR[r["state"]]}"><title>{r["tool_id"]} {r["state"]}</title></rect>')
    for t in tools:                                 # 현재 진행 중인 상태
        y = idx[t["tool_id"]] * lh + 4
        x1 = x(now - t["since_min"])
        parts.append(f'<rect x="{x1:.1f}" y="{y}" width="{max(0.5, x(now) - x1):.1f}" height="{lh - 4}" '
                     f'fill="{STATE_COLOR[t["state"]]}" opacity=".85"/>')
    for k in range(int(hours) + 1):
        tx = x(t0 + k * 60)
        parts.append(f'<line x1="{tx:.1f}" x2="{tx:.1f}" y1="0" y2="{h - 22}" class="grid"/>')
        if k % 2 == 0:
            parts.append(f'<text x="{tx:.1f}" y="{h - 8}" class="tick">-{int(hours) - k}h</text>')
    parts.append("</svg>")
    return "".join(parts)


def layout_svg(s: dict) -> str:
    parts = ['<svg viewBox="0 0 700 300" class="layout" role="img" aria-label="OHT 레일 배치도">',
             '<defs><marker id="ar" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" '
             'markerHeight="6" orient="auto"><path d="M0,0L10,5L0,10z" fill="#868e96"/></marker></defs>']
    for u, v, d in RAIL_EDGES:
        (x1, y1), (x2, y2) = BAY_XY[u], BAY_XY[v]
        dx, dy = x2 - x1, y2 - y1
        n = (dx * dx + dy * dy) ** .5
        ox, oy = -dy / n * 5, dx / n * 5             # 양방향 레일이 겹치지 않게 살짝 띄움
        parts.append(f'<line x1="{x1 + ox + dx / n * 24:.0f}" y1="{y1 + oy + dy / n * 24:.0f}" '
                     f'x2="{x2 + ox - dx / n * 26:.0f}" y2="{y2 + oy - dy / n * 26:.0f}" '
                     f'class="rail" marker-end="url(#ar)"/>')
    groups = {tg.bay: tg.name for tg in TOOLGROUPS.values()}
    for node, (x, y) in BAY_XY.items():
        qn = s["queues"].get(groups.get(node, ""), 0)
        parts.append(f'<circle cx="{x}" cy="{y}" r="22" class="bay"/>'
                     f'<text x="{x}" y="{y - 2}" class="bayname">{groups.get(node, node)}</text>'
                     f'<text x="{x}" y="{y + 11}" class="bayq">Q {qn}</text>')
    slots: dict[str, int] = {}
    for v in s["vehicles"]:
        x, y = BAY_XY[v["node"]]
        k = slots[v["node"]] = slots.get(v["node"], 0) + 1
        cls = "veh idle" if v["state"] == "IDLE" else "veh busy"
        tip = v["vid"] + (f' {v["job"]["lot"]} {v["job"]["src"]}→{v["job"]["dst"]}' if v["job"] else " IDLE")
        parts.append(f'<rect x="{x + 18 + (k - 1) * 13}" y="{y - 30}" width="11" height="11" rx="2" '
                     f'class="{cls}"><title>{tip}</title></rect>')
    parts.append("</svg>")
    return "".join(parts)


if __name__ == "__main__":
    app = create_app(os.environ.get("FAB_DB", "fab_live.db"))
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)), threaded=True)
