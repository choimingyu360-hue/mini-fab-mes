"""웹 API와 단일 작성자 동시성."""
import threading

import pytest

from web.app import create_app


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    db = tmp_path_factory.mktemp("db") / "live.db"
    app = create_app(str(db), rule="QTA", seed=3, warm_days=2, paused=True)
    yield app.test_client(), app
    app.config["RUNNER"].stop()


def _waiting_lot(app):
    return next(l for l in app.config["RUNNER"].snapshot["lots"] if l["state"] == "WAITING")


@pytest.mark.parametrize("path", ["/", "/lots", "/tools", "/amhs", "/secs", "/experiments",
                                  "/lots?state=WAITING", "/?partial=1", "/tools?hours=6"])
def test_pages_render(client, path):
    c, _ = client
    r = c.get(path)
    assert r.status_code == 200 and "<" in r.get_data(as_text=True)


def test_lot_detail_and_404(client):
    c, app = client
    lot = _waiting_lot(app)
    assert c.get(f"/lots/{lot['lot_id']}").status_code == 200
    assert c.get("/lots/NOPE").status_code == 404
    r = c.get("/api/lots/NOPE")
    assert r.status_code == 404 and r.get_json()["error"]["status"] == 404


def test_validation_errors(client):
    c, app = client
    lot = _waiting_lot(app)
    assert c.post(f"/api/lots/{lot['lot_id']}/hold", json={"reason": "x"}).status_code == 400
    assert c.post(f"/api/lots/{lot['lot_id']}/hold", json={"version": lot["version"]}).status_code == 400


def test_concurrent_holds_exactly_one_wins(client):
    """같은 화면(version)을 본 운영자 20명이 동시에 홀드 → 정확히 1건만 성공."""
    c, app = client
    lot = _waiting_lot(app)
    results, barrier = [], threading.Barrier(20)

    def worker(i):
        cl = app.test_client()
        barrier.wait()
        r = cl.post(f"/api/lots/{lot['lot_id']}/hold",
                    json={"version": lot["version"], "reason": "dup test", "user": f"op{i}"})
        results.append(r.status_code)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(200) == 1 and results.count(409) == 19
    mes = app.config["MES"]
    assert mes.lots[lot["lot_id"]].state == "HOLD"


def test_fdc_event_api_is_idempotent(client):
    c, app = client
    lot = next(l for l in app.config["RUNNER"].snapshot["lots"] if l["state"] in ("WAITING", "RUNNING"))
    body = {"event_id": "fdc-api-1", "topic": "CHAMBER_INHIBIT",
            "payload": {"tool": "ETCH01", "chamber": "PM1", "lot_id": lot["lot_id"], "alarm_id": 1,
                        "suspect_sensors": ["VALVE_POS"]}}
    r1 = c.post("/api/v1/fdc-events", json=body).get_json()
    r2 = c.post("/api/v1/fdc-events", json=body).get_json()
    assert r1["duplicate"] is False and r2["duplicate"] is True and r1["lot"] == r2["lot"]
    assert c.post("/api/v1/fdc-events", json={"topic": "X"}).status_code == 400
    c.post("/api/v1/fdc-events", json={"event_id": "fdc-api-2", "topic": "CHAMBER_RELEASE",
                                       "payload": {"tool": "ETCH01"}})
