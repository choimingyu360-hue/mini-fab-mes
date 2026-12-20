"""README용 화면 캡처. 서버를 띄우고 headless Chrome(Playwright)으로 각 화면을 찍는다.

    python scripts/capture_screens.py
"""
import sys
import threading
import time
from pathlib import Path

from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from web.app import create_app  # noqa: E402

OUT = ROOT / "docs" / "images"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    app = create_app("/tmp/capture.db", rule="QTA", seed=7, speed=6.0, warm_days=12)
    srv = make_server("127.0.0.1", 5077, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    mes, runner = app.config["MES"], app.config["RUNNER"]
    time.sleep(1.5)
    # 홀드 시연: 가공 중 LOT 하나에 퓨처 홀드를 건다
    run_lot = next(l for l in mes.active.values() if l.state == "RUNNING")
    runner.submit("hold", run_lot.lot_id, run_lot.version, "SPC OOC 의심", "demo")
    # Q-time 위반 후 재작업한 LOT (이력에 위반과 재작업이 보이는 것)
    q = app.config["READER"].execute(
        "SELECT lot_id FROM qtime_violations ORDER BY id DESC LIMIT 1").fetchone()
    viol_lot = q[0] if q else run_lot.lot_id
    from playwright.sync_api import sync_playwright
    shots = [("/", "screen_dashboard.png", 1500, 980), ("/lots", "screen_lots.png", 1500, 820),
             (f"/lots/{viol_lot}", "screen_lot_detail.png", 1500, 1100),
             ("/tools?hours=12", "screen_tools.png", 1500, 1000), ("/amhs", "screen_amhs.png", 1500, 900),
             ("/secs?tool=DIFF02", "screen_secs.png", 1500, 820), ("/experiments", "screen_experiments.png", 1500, 1300)]
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path="/usr/bin/google-chrome", args=["--no-sandbox"])
        for path, name, w, h in shots:
            pg = b.new_page(viewport={"width": w, "height": h}, device_scale_factor=1)
            pg.goto(f"http://127.0.0.1:5077{path}")
            pg.wait_for_timeout(900)
            pg.screenshot(path=str(OUT / name), full_page=False)
            pg.close()
            print("saved", name)
        b.close()
    runner.stop()
    srv.shutdown()


if __name__ == "__main__":
    main()
