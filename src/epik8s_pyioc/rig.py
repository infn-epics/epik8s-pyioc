"""A procedure on a rig: its IOC and a stand-in for the machine, on private ports of this computer.

The stand-in serves the linked PVs. Those named in ``simulate`` follow the others by their expression, so that a
readback follows its setpoint. Nothing here reaches a control system: every address points to 127.0.0.1.

``Rig(machine, folder)`` is used by the tests of a procedure and by the workshop; run as a program, this file is the
stand-in.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

STAND_IN = "STANDIN:"
STATES = ("IDLE", "RUNNING", "WAITING", "PAUSED", "RESTORING", "DONE", "FAILED", "ABORTED")
ENDS = ("DONE", "FAILED", "ABORTED")
BUTTONS = ("START", "ABORT", "CONTINUE")
SWITCHES = ("PAUSE", "STEP_BY_STEP", "REHEARSE")
SHOWN = ("STATUS", "STATE", "MESSAGE", "DETAIL", "STEP", "STEP_COUNT", "ROWS", "RESTORED", "CONNECTED", "REPORT",
         *BUTTONS, *SWITCHES)
CA_ARRAY = "1000000"


# --- the stand-in, a process of its own

def serve(machine: dict) -> None:
    from iocmng.core.safe_eval import safe_eval
    from softioc import asyncio_dispatcher, builder, softioc

    links, records, pinned, counted = machine["links"], {}, {}, [0]
    start = {n: x["start"] for n, x in links.items()}

    def written(_):
        counted[0] += 1
        records["#"].set(counted[0])

    def told(text):         # {"PV": value} holds PVs, {} frees all of them
        values = json.loads(text or "{}")
        if values:
            pinned.update(values)
        else:
            pinned.clear()
            for name, x in links.items():
                if not x["write"] and name not in machine["simulate"]:
                    records[name].set(start[name])

    for name, x in links.items():
        way = "Out" if x["write"] else "In"
        make = getattr(builder, {"float": "a", "int": "long", "bool": "bool", "enum": "mbb", "string": "string"}[x["type"]] + way)
        extra = {"on_update": written, "always_update": True} if x["write"] else {}
        records[name] = make(x["link"], *x["choices"], initial_value=x["start"], **extra)
    records["#"] = builder.longIn(STAND_IN + "WRITES", initial_value=0)
    builder.longStringOut(STAND_IN + "HOLD", initial_value="", length=20000, on_update=told, always_update=True)
    builder.LoadDatabase()
    softioc.iocInit(asyncio_dispatcher.AsyncioDispatcher())
    while True:
        now = {**machine["parameters"], **{n: records[n].get() for n in links}, **pinned}
        for name, value in pinned.items():
            if not links[name]["write"]:
                records[name].set(value)
        for name, text in machine["simulate"].items():
            if name not in pinned:
                try:
                    value = safe_eval(text, now) if isinstance(text, str) else text
                    now[name] = value
                    records[name].set(value if links[name]["type"] == "float" else int(value))
                except Exception as exc:
                    print(f"stand-in: {name}: {exc}", flush=True)
        time.sleep(0.05)


# --- the rig

def _free_port(kind=socket.SOCK_DGRAM) -> int:
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _server_env(port: int, seen: str) -> dict:
    return dict(os.environ, EPICS_CA_SERVER_PORT=str(port), EPICS_CAS_SERVER_PORT=str(port),
                EPICS_CAS_INTF_ADDR_LIST="127.0.0.1", EPICS_CAS_AUTO_BEACON_ADDR_LIST="NO",
                EPICS_CAS_BEACON_ADDR_LIST="127.0.0.1", EPICS_CA_AUTO_ADDR_LIST="NO", EPICS_CA_ADDR_LIST=seen,
                EPICS_PVAS_INTF_ADDR_LIST="127.0.0.1", EPICS_PVAS_SERVER_PORT=str(_free_port()),
                EPICS_PVAS_BROADCAST_PORT=str(_free_port()), EPICS_PVA_AUTO_ADDR_LIST="NO",
                EPICS_CA_MAX_ARRAY_BYTES=CA_ARRAY)


class Rig:
    def __init__(self, machine: dict, folder: Path, on_change=None, on_line=None, prefix: str = "BENCH:PROC"):
        self.m, self.folder, self.prefix = machine, Path(folder), prefix + ":"
        self.on_change, self.on_line = on_change or (lambda name, value, severity: None), on_line or (lambda line: print(line))
        self.links, self.procs, self.pvs, self.now = machine["links"], [], {}, {}
        self.over, self.step_seen, self.lock = threading.Event(), None, threading.Lock()

    def _spawn(self, args: list[str], env: dict) -> None:
        proc = subprocess.Popen([sys.executable, *args], cwd=self.folder, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        self.procs.append(proc)

        def relay():
            for line in proc.stdout:
                self.on_line(line.rstrip())
            self.over.set()
        threading.Thread(target=relay, daemon=True).start()

    def start(self) -> None:
        machine, ioc = _free_port(), _free_port()
        # libca starts a caRepeater when nothing holds its port: a rig needs none
        self.repeater = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.repeater.bind(("0.0.0.0", 0))
        os.environ.update(EPICS_CA_REPEATER_PORT=str(self.repeater.getsockname()[1]), EPICS_CA_AUTO_ADDR_LIST="NO",
                          EPICS_CA_ADDR_LIST=f"127.0.0.1:{machine} 127.0.0.1:{ioc}", EPICS_CA_MAX_ARRAY_BYTES=CA_ARRAY)
        self._spawn([str(Path(__file__).resolve()), json.dumps(self.m)], _server_env(machine, "127.0.0.1"))
        self._spawn(["-c", "import sys; sys.path.insert(0, '.'); from iocmng.runner import main; main()", "--module",
                     "procedure", "--class-name", "Procedure", "--config", "config.yaml", "--prefix", self.prefix[:-1],
                     "--name", "bench", "--pva", "false"], _server_env(ioc, f"127.0.0.1:{machine}"))
        import epics

        names = {n: self.prefix + n for n in (*SHOWN, *self.m["settings"], *self.m["results"])}
        names.update({n: x["link"] for n, x in self.links.items()}, **{"#": STAND_IN + "WRITES", "@": STAND_IN + "HOLD"})
        for name, full in names.items():
            self.pvs[name] = epics.PV(full, callback=self._changed(name), connection_callback=self._gone(name),
                                      auto_monitor=True)
        if not self.wait(lambda: self.now.get("STATUS") == 1 and self.now.get("CONNECTED") == 1
                         and all(pv.connected for pv in self.pvs.values()), 40):
            raise RuntimeError("The procedure did not start: see its messages")

    def _changed(self, name):
        def changed(value=None, char_value=None, severity=0, **_):
            if name == "REPORT":
                value = char_value if isinstance(char_value, str) else bytes(value).split(b"\0")[0].decode()
            elif name == "DETAIL" and not isinstance(value, str):
                value = char_value
            self.now[name] = value
            if name == "STEP" and self.step_seen:
                self.step_seen(value)
            self.on_change(name, value, severity)
        return changed

    def _gone(self, name):
        def changed(conn=None, **_):
            if not conn and not self.over.is_set():
                self.on_change(name, None, 3)
        return changed

    def stop(self) -> None:
        self.over.set()
        for proc in reversed(self.procs):       # the procedure first: it puts back what it changed
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()

    # --- values

    def wait(self, predicate, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self.over.is_set():
            if predicate():
                return True
            time.sleep(0.02)
        return bool(predicate())

    @property
    def state(self) -> str:
        return STATES[int(self.now.get("STATE") or 0)]

    def set(self, name: str, value) -> None:
        """A PV of the machine, a setting, a switch or a button."""
        if name in self.links and not self.links[name]["write"]:
            self._put("@", json.dumps({name: value}))
        elif name in self.links or name in self.m["settings"] or name in BUTTONS or name in SWITCHES:
            self._put(name, value)
        else:
            raise ValueError(f"{name} is set by the procedure")

    def _put(self, name: str, value) -> None:
        if self.pvs[name].put(value, wait=True, timeout=5) != 1:
            raise ValueError(f"{name} did not accept {value!r}")

    def reset(self) -> None:
        """The machine as described, the settings at their defaults, nothing running."""
        self.step_seen = None
        for name in SWITCHES:
            self._put(name, 0)
        if self.state not in ("IDLE", *ENDS):
            self._put("ABORT", 1)
            if not self.wait(lambda: self.state in ENDS, 40):
                raise ValueError("The last run does not end")
        self._put("@", "{}")
        for name, x in self.links.items():
            if x["write"]:
                self._put(name, x["start"])
        for name, value in self.m["settings"].items():
            self._put(name, value)
        time.sleep(0.4)

    def begin(self) -> bool:
        before = (self.report() or {}).get("started")
        self._put("START", 1)
        self.fresh = lambda: self.state in ENDS and (self.report() or {}).get("started") != before
        return self.wait(lambda: self.state in ("RUNNING", "WAITING", "PAUSED", "RESTORING") or self.fresh(), 5)

    def report(self) -> dict | None:
        try:
            return json.loads(self.now.get("REPORT") or "{}")
        except ValueError:
            return None

    def differs(self, expect: dict) -> str:
        wrong = []
        for name, value in expect.items():
            got = self.state if name == "STATE" else self.now.get(name)
            if name == "RESTORED":
                value = int(value in (1, True, "Yes"))
            if isinstance(value, str) or isinstance(got, str) or got is None:
                same = str(got) == str(value)
            else:
                same = math.isclose(got, value, rel_tol=1e-4, abs_tol=1e-6)
            if not same:
                wrong.append(f"{name} is {got}, expected {value}")
        return "; ".join(wrong)

    # --- the tests: each gives "", or what was wrong

    def tests(self) -> list:
        """What every procedure must do, then its scenarios: (name, test)."""
        return [("starts idle and writes nothing", self.stays_idle), ("a rehearsal writes nothing", self.rehearses),
                ("an abort puts everything back", self.aborts),
                *((case["name"], lambda case=case: self.scenario(case)) for case in self.m["tests"])]

    def _guarded(self, test) -> str:
        with self.lock:
            try:
                self.reset()
                return test()
            except ValueError as exc:
                return str(exc)
            finally:
                self.step_seen = None

    def stays_idle(self) -> str:
        def test():
            writes = self.now.get("#")
            time.sleep(2)
            if self.now.get("#") != writes:
                return "it wrote to the machine without START"
            return "" if self.state in ("IDLE", *ENDS) else f"it is {self.state} without START"
        return self._guarded(test)

    def rehearses(self) -> str:
        def test():
            self._put("REHEARSE", 1)
            writes = self.now.get("#")
            self.begin()
            if not self.wait(self.fresh, 60):
                return "the rehearsal does not end"
            time.sleep(0.3)
            if self.now.get("#") != writes:
                return f"the rehearsal wrote {self.now.get('#') - writes} times to the machine"
            return "" if self.state == "DONE" else f"the rehearsal ended {self.state}: {self.now.get('DETAIL')}"
        return self._guarded(test)

    def aborts(self) -> str:
        """Step by step up to the first write, then ABORT: safe values and old values must be there."""
        def test():
            self._put("STEP_BY_STEP", 1)
            writes = self.now.get("#")
            self.begin()
            end = time.monotonic() + 120
            while self.now.get("#") == writes and not self.fresh():
                if time.monotonic() > end:
                    return "it never wrote anything"
                if self.state == "WAITING":
                    self._put("CONTINUE", 1)
                    self.wait(lambda: self.state != "WAITING", 2)
                time.sleep(0.05)
            if self.now.get("#") == writes:
                return ""           # a procedure that only reads, or that stopped before its first write
            self._put("ABORT", 1)
            if not self.wait(self.fresh, 60):
                return "it does not end after ABORT"
            if self.state == "DONE":
                return ""           # its only write was its last act
            restored = {n: self.links[n]["start"] for n in self.m["restore"]}
            self.wait(lambda: not self.differs({**restored, **self.m["safe"]}), 2)
            return self.differs({"STATE": "ABORTED", "RESTORED": 1, **restored, **self.m["safe"]})
        return self._guarded(test)

    def scenario(self, case: dict) -> str:
        def test():
            for name, value in case["set"].items():
                self.set(name, value)
            time.sleep(0.3)
            self._put("REHEARSE", int(case["rehearse"]))
            reached = threading.Event()
            if case.get("during"):
                self.step_seen = lambda step: step == case["during"]["step"] and reached.set()
            pending = bool(case.get("during"))
            self.begin()
            end = time.monotonic() + case["within"]
            while not self.fresh():
                if time.monotonic() > end or self.over.is_set():
                    return f"after {case['within']:g} s it is {self.state} at step {self.now.get('STEP')}: {self.now.get('DETAIL')}"
                if pending and reached.is_set():
                    pending = False
                    for name, value in case["during"]["set"].items():
                        self.set(name, value)
                if self.state == "WAITING" and case["answer"]:
                    self._put("CONTINUE", 1)
                    self.wait(lambda: self.state != "WAITING", 2)
                time.sleep(0.02)
            if pending:
                return f"step {case['during']['step']} was never reached: {self.now.get('DETAIL')}"
            self.wait(lambda: not self.differs(case["expect"]), 2)
            wrong = self.differs(case["expect"])
            return f"{wrong} ({self.now.get('DETAIL')})" if wrong else ""
        return self._guarded(test)


if __name__ == "__main__":
    serve(json.loads(sys.argv[1]))
