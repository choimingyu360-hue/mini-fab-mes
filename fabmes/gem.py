"""SECS/GEM 통신 계층과 설비 모델.

실제 FAB에서는 MES(호스트)와 설비가 HSMS(TCP) 위에서 SECS-II 메시지를 주고받는다.
여기서는 같은 프로세스 안에서 돌지만 구조는 그대로 따른다.

- 호스트는 설비를 직접 조작하지 않고 S2F41(원격 명령)만 보낸다.
- 설비는 명령을 검사해서 HCACK로 수락/거절하고, 이후 상태 변화는 S6F11(이벤트 보고)로 알린다.
- 고장은 S5F1(알람)과 S6F11(TOOL_DOWN)로 알린다.
- 모든 요청과 응답은 system bytes로 짝을 맞추고, 짝이 안 맞으면 집계한다.
"""
from __future__ import annotations

import math
import random
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

from .config import ToolGroup
from .engine import Sim

HCACK_OK, HCACK_INVALID_CMD, HCACK_CANNOT_NOW, HCACK_BAD_PARAM = 0, 1, 2, 3

CEID = {
    "SETUP_START": 1001, "PROCESS_START": 1002, "PROCESS_END": 1003,
    "TOOL_DOWN": 1010, "TOOL_UP": 1011, "PM_START": 1020, "PM_END": 1021,
}
CEID_NAME = {v: k for k, v in CEID.items()}
ALID_TOOL_FAULT = 5001


@dataclass
class SecsMsg:
    s: int
    f: int
    body: dict = field(default_factory=dict)
    sysbytes: int = 0

    @property
    def name(self) -> str:
        return f"S{self.s}F{self.f}"

    def reply(self, body: dict) -> "SecsMsg":
        return SecsMsg(self.s, self.f + 1, body, self.sysbytes)


class GemLink:
    """호스트↔설비 세션. 요청마다 system bytes를 새로 발급하고 응답과 대조한다."""

    def __init__(self, clock: Callable[[], float], log: Callable | None = None):
        self._clock = clock
        self._log = log
        self._sb = 0
        self.equipment: dict[str, "Equipment"] = {}
        self.host_handler: Callable[[str, SecsMsg], dict] | None = None
        self.count: Counter = Counter()
        self.unmatched = 0

    def _next_sb(self) -> int:
        self._sb = (self._sb + 1) % 0xFFFFFFFF
        return self._sb

    def _record(self, tool_id: str, direction: str, msg: SecsMsg) -> None:
        self.count[msg.name] += 1
        if self._log:
            self._log(self._clock(), tool_id, direction, msg.name, msg.sysbytes, msg.body)

    def _check(self, req: SecsMsg, rep: SecsMsg) -> None:
        if rep.sysbytes != req.sysbytes or rep.s != req.s or rep.f != req.f + 1:
            self.unmatched += 1

    def host_send(self, tool_id: str, s: int, f: int, body: dict) -> SecsMsg:
        req = SecsMsg(s, f, body, self._next_sb())
        self._record(tool_id, "H>E", req)
        rep = self.equipment[tool_id].receive(req)
        self._record(tool_id, "E>H", rep)
        self._check(req, rep)
        return rep

    def eqp_send(self, tool_id: str, s: int, f: int, body: dict) -> SecsMsg:
        req = SecsMsg(s, f, body, self._next_sb())
        self._record(tool_id, "E>H", req)
        assert self.host_handler is not None, "호스트가 연결되지 않음"
        rep = req.reply(self.host_handler(tool_id, req))
        self._record(tool_id, "H>E", rep)
        self._check(req, rep)
        return rep


class Equipment:
    """설비 컨트롤러(GEM 상태 모델)와 물리 동작(공정 시간, 고장, 정비)."""

    def __init__(self, tool_id: str, tg: ToolGroup, recipe_time: dict[str, float],
                 sim: Sim, rng: random.Random, link: GemLink, cv: float = 0.08,
                 proc_rng: random.Random | None = None):
        self.tool_id = tool_id
        self.tg = tg
        self.recipe_time = recipe_time
        self.sim = sim
        self.rng = rng                       # 고장·수리 시각
        self.proc_rng = proc_rng or rng      # 공정 시간 변동
        self.link = link
        self.cv = cv
        self.comm = "NOT_COMMUNICATING"
        self.control = "ONLINE_REMOTE"
        self.state = "IDLE"          # IDLE, SETUP, EXECUTING, DOWN, PM
        self.recipe: str | None = None
        self.lots: list[str] = []
        self._ppid: str | None = None
        self._ev = None
        self._fail_ev = None
        link.equipment[tool_id] = self
        self._schedule_failure()

    # ---------- 호스트에서 온 메시지 ----------
    def receive(self, msg: SecsMsg) -> SecsMsg:
        if msg.name == "S1F13":                       # 통신 수립 요청
            self.comm = "COMMUNICATING"
            return msg.reply({"COMMACK": 0, "MDLN": self.tg.name, "SOFTREV": "2.0"})
        if msg.name == "S1F3":                        # 상태 변수 조회
            return msg.reply({"STATE": self.state, "RECIPE": self.recipe, "LOTIDS": list(self.lots)})
        if msg.name == "S2F41":                       # 원격 명령
            return msg.reply({"HCACK": self._remote(msg.body)})
        return SecsMsg(9, 5, {"MHEAD": msg.name}, msg.sysbytes)  # 알 수 없는 기능

    def _remote(self, body: dict) -> int:
        if self.comm != "COMMUNICATING" or self.control != "ONLINE_REMOTE":
            return HCACK_CANNOT_NOW
        rcmd = body.get("RCMD")
        if rcmd == "START":
            ppid, lots = body.get("PPID"), body.get("LOTIDS") or []
            if ppid not in self.recipe_time or not lots or len(lots) > self.tg.batch_max:
                return HCACK_BAD_PARAM
            if self.state != "IDLE":
                return HCACK_CANNOT_NOW
            self.lots, self._ppid = list(lots), ppid
            if self.tg.setup_min > 0 and self.recipe is not None and self.recipe != ppid:
                self.state = "SETUP"
                self.sim.after(0, self._event, "SETUP_START", {"PPID": ppid, "FROM": self.recipe})
                self._ev = self.sim.after(self.tg.setup_min, self._execute)
            else:
                self.state = "EXECUTING"
                self._ev = self.sim.after(0, self._execute)
            return HCACK_OK
        if rcmd == "PM_START":
            if self.state != "IDLE":
                return HCACK_CANNOT_NOW
            self.state = "PM"
            self.sim.after(0, self._event, "PM_START", {})
            self._ev = self.sim.after(self.tg.pm_h * 60, self._pm_end)
            return HCACK_OK
        return HCACK_INVALID_CMD

    # ---------- 설비 내부 동작 ----------
    def _proc_time(self, ppid: str) -> float:
        mean = self.recipe_time[ppid]
        sigma = math.sqrt(math.log(1 + self.cv ** 2))       # 로그정규: 평균 유지, 변동계수 cv
        return mean * math.exp(self.proc_rng.gauss(-sigma ** 2 / 2, sigma))

    def _execute(self) -> None:
        self.state = "EXECUTING"
        self.recipe = self._ppid
        self._event("PROCESS_START", {"LOTIDS": list(self.lots), "PPID": self._ppid})
        self._ev = self.sim.after(self._proc_time(self._ppid), self._finish)

    def _finish(self) -> None:
        lots, self.lots = self.lots, []
        self.state = "IDLE"
        self._event("PROCESS_END", {"LOTIDS": lots, "PPID": self._ppid})

    def _pm_end(self) -> None:
        self.state = "IDLE"
        self.recipe = None            # 정비 후에는 첫 LOT에서 다시 셋업
        self._event("PM_END", {})

    def _schedule_failure(self) -> None:
        self._fail_ev = self.sim.after(self.rng.expovariate(1 / (self.tg.mtbf_h * 60)), self._fail)

    def _fail(self) -> None:
        if self.state in ("PM", "DOWN"):
            self._schedule_failure()
            return
        aborted = list(self.lots) if self.state in ("SETUP", "EXECUTING") else []
        Sim.cancel(self._ev)
        self.state, self.lots = "DOWN", []
        self.link.eqp_send(self.tool_id, 5, 1, {"ALCD": 0x80, "ALID": ALID_TOOL_FAULT,
                                                "ALTX": f"{self.tool_id} fault"})
        self._event("TOOL_DOWN", {"ABORTED": aborted})
        self.sim.after(self.rng.expovariate(1 / (self.tg.mttr_h * 60)), self._repair)

    def _repair(self) -> None:
        self.state = "IDLE"
        self.recipe = None
        self.link.eqp_send(self.tool_id, 5, 1, {"ALCD": 0x00, "ALID": ALID_TOOL_FAULT,
                                                "ALTX": f"{self.tool_id} recovered"})
        self._event("TOOL_UP", {})
        self._schedule_failure()

    def _event(self, name: str, data: dict) -> None:
        self.link.eqp_send(self.tool_id, 6, 11, {"CEID": CEID[name], **data})
