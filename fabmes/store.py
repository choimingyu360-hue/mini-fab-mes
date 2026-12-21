"""SQLite 저장소. 시뮬레이터는 행을 메모리에 모았다가 한 트랜잭션으로 묶어 쓴다.

사건이 초당 수천 건 생기므로 행마다 커밋하면 디스크 동기화 비용이 대부분을 차지한다.
버퍼에 모았다가 executemany + 한 번의 커밋으로 쓰면 같은 데이터를 수십 배 빠르게 저장한다.
웹 서버는 별도 연결로 읽고, WAL 모드라 쓰는 동안에도 읽기가 막히지 않는다.
"""
from __future__ import annotations

import json
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS run_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lots (
    lot_id TEXT PRIMARY KEY, product TEXT NOT NULL, priority INTEGER NOT NULL,
    wafers_start INTEGER NOT NULL, wafers INTEGER NOT NULL, state TEXT NOT NULL,
    step INTEGER NOT NULL, released_at REAL NOT NULL, due_at REAL NOT NULL,
    completed_at REAL, reworks INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 0,
    hold_reason TEXT);
CREATE TABLE IF NOT EXISTS lot_history (
    id INTEGER PRIMARY KEY, t REAL NOT NULL, lot_id TEXT NOT NULL, event TEXT NOT NULL,
    step INTEGER, tool_id TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS ix_hist_lot ON lot_history(lot_id, t);
CREATE TABLE IF NOT EXISTS tools (
    tool_id TEXT PRIMARY KEY, toolgroup TEXT NOT NULL, bay TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tool_state_log (
    tool_id TEXT NOT NULL, state TEXT NOT NULL, t_start REAL NOT NULL, t_end REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_tsl ON tool_state_log(tool_id, t_end);
CREATE TABLE IF NOT EXISTS transport_jobs (
    job_id INTEGER PRIMARY KEY, lot_id TEXT NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL,
    priority INTEGER NOT NULL, vehicle TEXT, t_request REAL NOT NULL, t_assign REAL,
    t_pickup REAL, t_deliver REAL, empty_m REAL, loaded_m REAL);
CREATE TABLE IF NOT EXISTS secs_log (
    id INTEGER PRIMARY KEY, t REAL NOT NULL, tool_id TEXT NOT NULL, direction TEXT NOT NULL,
    sf TEXT NOT NULL, sysbytes INTEGER NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_secs_tool ON secs_log(tool_id, id);
CREATE TABLE IF NOT EXISTS alarms (
    id INTEGER PRIMARY KEY, t REAL NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
    message TEXT NOT NULL, cleared_at REAL);
CREATE TABLE IF NOT EXISTS inbound_events (
    event_id TEXT PRIMARY KEY, t REAL NOT NULL, topic TEXT NOT NULL, payload TEXT NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS qtime_violations (
    id INTEGER PRIMARY KEY, lot_id TEXT NOT NULL, from_step INTEGER NOT NULL,
    limit_min REAL NOT NULL, t_start REAL NOT NULL, t_violate REAL NOT NULL);
"""

TABLES = ["lots", "lot_history", "tools", "tool_state_log", "transport_jobs",
          "secs_log", "alarms", "qtime_violations", "inbound_events", "run_meta"]


def connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, check_same_thread=False, timeout=10)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.row_factory = sqlite3.Row
    return con


class Store:
    def __init__(self, path: str, log_secs: bool = True):
        self.path = path
        self.con = connect(path)
        self.con.executescript(SCHEMA)
        for t in TABLES:
            self.con.execute(f"DELETE FROM {t}")
        self.con.commit()
        self.log_secs = log_secs
        self.lock = threading.Lock()
        self._buf: dict[str, list[tuple]] = {k: [] for k in
                                             ("hist", "tsl", "job", "secs", "qt")}
        self._alarm_seq = 0
        self.rows_written = 0

    # ---- 버퍼에 쌓기 ----
    def hist(self, t, lot_id, event, step, tool_id=None, detail=None):
        self._buf["hist"].append((t, lot_id, event, step, tool_id, detail))

    def tool_state(self, tool_id, state, t0, t1):
        if t1 > t0:
            self._buf["tsl"].append((tool_id, state, t0, t1))

    def job(self, j):
        self._buf["job"].append((j.jid, j.lot_id, j.src, j.dst, j.priority, j.vehicle, j.t_request,
                                 j.t_assign, j.t_pickup, j.t_deliver, j.empty_m, j.loaded_m))

    def secs(self, t, tool_id, direction, sf, sysbytes, body):
        if self.log_secs:
            self._buf["secs"].append((t, tool_id, direction, sf, sysbytes,
                                      json.dumps(body, ensure_ascii=False)))

    def qtime(self, lot_id, from_step, limit, t_start, t_violate):
        self._buf["qt"].append((lot_id, from_step, limit, t_start, t_violate))

    def inbound(self, event_id, t, topic, payload, result):
        with self.lock:
            self.con.execute("INSERT OR IGNORE INTO inbound_events VALUES (?,?,?,?,?)",
                             (event_id, t, topic, json.dumps(payload, ensure_ascii=False),
                              json.dumps(result, ensure_ascii=False)))
            self.con.commit()

    def alarm_set(self, t, kind, target, message) -> int:
        with self.lock:
            cur = self.con.execute("INSERT INTO alarms(t,kind,target,message) VALUES (?,?,?,?)",
                                   (t, kind, target, message))
            return cur.lastrowid

    def alarm_clear(self, alarm_id, t):
        with self.lock:
            self.con.execute("UPDATE alarms SET cleared_at=? WHERE id=?", (t, alarm_id))

    # ---- 한 번에 쓰기 ----
    def flush(self, lots=None, tools=None, meta: dict | None = None):
        sql = {
            "hist": "INSERT INTO lot_history(t,lot_id,event,step,tool_id,detail) VALUES (?,?,?,?,?,?)",
            "tsl": "INSERT INTO tool_state_log VALUES (?,?,?,?)",
            "job": "INSERT OR REPLACE INTO transport_jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            "secs": "INSERT INTO secs_log(t,tool_id,direction,sf,sysbytes,body) VALUES (?,?,?,?,?,?)",
            "qt": "INSERT INTO qtime_violations(lot_id,from_step,limit_min,t_start,t_violate) VALUES (?,?,?,?,?)",
        }
        with self.lock:
            with self.con:                      # 하나의 트랜잭션
                for k, rows in self._buf.items():
                    if rows:
                        self.con.executemany(sql[k], rows)
                        self.rows_written += len(rows)
                        rows.clear()
                if lots is not None:
                    self.con.executemany(
                        "INSERT OR REPLACE INTO lots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        [(l.lot_id, l.product, l.priority, l.wafers_start, l.wafers, l.state,
                          l.step, l.released, l.due, l.completed, l.reworks, l.version,
                          l.hold_reason or l.future_hold) for l in lots])
                if tools is not None:
                    self.con.executemany("INSERT OR REPLACE INTO tools VALUES (?,?,?)", tools)
                if meta:
                    self.con.executemany("INSERT OR REPLACE INTO run_meta VALUES (?,?)",
                                         [(k, json.dumps(v)) for k, v in meta.items()])
