"""One IOC on a bench: the generated IOC and a stand-in for the PVs it is linked to, on private ports.

Started by the workshop server as a process of its own, in an empty folder.  Reads JSON lines on stdin and
writes JSON lines on stdout:

    in   {"do": "set", "name": "P1", "value": 4}      a linked PV, a simulated reading, a setting, ENABLE, CLEAR, RESET
         {"do": "test"}                               run the scenarios of the description
         {"do": "stop"}
    out  {"t": "ready", "prefix": ..., "pvs": [...]}
         {"t": "pv", "name": "P1", "v": 4.0, "text": "4", "sev": 0, "ok": true}
         {"t": "log", "line": ...}
         {"t": "test", "i": 0, "state": "running" | "passed" | "failed", "why": ...}   {"t": "tested", "passed": n, "of": m}
         {"t": "end", "why": ...}

Nothing here reaches a control system: every address points to 127.0.0.1.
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

from .. import procedures, simulate
from ..rig import SHOWN, STATES, Rig
from ..scaffold import _start_value, _upstream_type

STUB = """
import json, sys, threading
from softioc import asyncio_dispatcher, builder, softioc
for name, (kind, choices, value) in json.loads(sys.argv[1]).items():
    make = getattr(builder, kind)
    if kind == "mbbOut": make(name, *choices, initial_value=value)
    elif kind == "boolOut": make(name, *choices, initial_value=value)
    else: make(name, initial_value=value)
builder.LoadDatabase()
softioc.iocInit(asyncio_dispatcher.AsyncioDispatcher())
threading.Event().wait()
"""
STATUS = ("INIT", "RUN", "PAUSED", "END", "ERROR")
TASK_PVS = {"STATUS": "ro", "MESSAGE": "ro", "CYCLE_COUNT": "ro", "ENABLE": "rw", "CLEAR": "cmd", "RESET": "cmd"}
EPICS_BANNER = ("####", "## EPICS", "## Rev", "## Copyright", "iocRun", "Starting iocInit")
MAX_LOG = 400
SETTLE = 1.0  # seconds a result must hold to count


def _free_port(kind=socket.SOCK_DGRAM) -> int:
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _server_env(port: int, **extra) -> dict:
    return dict(os.environ, EPICS_CA_SERVER_PORT=str(port), EPICS_CAS_SERVER_PORT=str(port),
                EPICS_CAS_INTF_ADDR_LIST="127.0.0.1", EPICS_CAS_AUTO_BEACON_ADDR_LIST="NO",
                EPICS_CAS_BEACON_ADDR_LIST="127.0.0.1", EPICS_CA_AUTO_ADDR_LIST="NO",
                EPICS_PVAS_INTF_ADDR_LIST="127.0.0.1", EPICS_PVAS_SERVER_PORT=str(_free_port()),
                EPICS_PVAS_BROADCAST_PORT=str(_free_port()), EPICS_PVA_AUTO_ADDR_LIST="NO", **extra)


class Bench:
    def __init__(self, folder: Path, d: dict):
        self.folder, self.d = folder, d
        self.procs: list[subprocess.Popen] = []
        self.lock, self.latest, self.pvs, self.values = threading.Lock(), {}, {}, {}
        self.log_lines, self.testing, self.over = 0, False, threading.Event()
        self.by_name = {p["name"]: p for p in d["pvs"]}
        # PVs of other IOCs, served by the stand-in: followed (link) or only written (target)
        self.links = {p["name"]: p["source"]["link"].split(".")[0] for p in d["pvs"]
                      if p["source"]["kind"] in ("link", "target")}
        self.targets = {p["name"] for p in d["pvs"] if p["source"]["kind"] == "target"}
        self.readings = {p["name"] for p in d["pvs"]
                         if p["source"]["kind"] == "driver" and p["access"] == "ro" and p["type"] != "waveform"}

    def say(self, **message) -> None:
        with self.lock:
            sys.stdout.write(json.dumps(message, allow_nan=False, default=str) + "\n")
            sys.stdout.flush()

    # --- processes

    def _spawn(self, args: list[str], env: dict) -> subprocess.Popen:
        proc = subprocess.Popen(args, cwd=self.folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors="replace")
        self.procs.append(proc)
        threading.Thread(target=self._relay, args=(proc,), daemon=True).start()
        return proc

    def _relay(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            line = line.rstrip()
            if not line or line.startswith(EPICS_BANNER):
                continue
            self.log_lines += 1
            if self.log_lines <= MAX_LOG:
                self.say(t="log", line=line[:400])
            elif self.log_lines == MAX_LOG + 1:
                self.say(t="log", line="(further messages are not shown)")
        if not self.over.is_set():
            self.say(t="end", why="The IOC stopped by itself: see its messages")
            self.over.set()

    def start(self) -> None:
        d, upstream, ioc = self.d, _free_port(), _free_port()
        # libca starts a caRepeater when nothing holds its port: a bench needs none
        self.repeater = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.repeater.bind(("0.0.0.0", 0))
        os.environ["EPICS_CA_REPEATER_PORT"] = str(self.repeater.getsockname()[1])
        os.environ.update(EPICS_CA_ADDR_LIST=f"127.0.0.1:{upstream} 127.0.0.1:{ioc}", EPICS_CA_AUTO_ADDR_LIST="NO")
        if self.links:
            stub = {self.links[p["name"]]: [_upstream_type(p), p["choices"], _start_value(p)]
                    for p in d["pvs"] if p["name"] in self.links}
            self._spawn([sys.executable, "-c", STUB, json.dumps(stub)], _server_env(upstream))
        seen_by_ioc = {"EPICS_CA_ADDR_LIST": f"127.0.0.1:{upstream}"}
        if d["kind"] == "box":
            self.prefix = "BENCH:BOX:"
            self._spawn([sys.executable, "-c", "from iocmng.runner import main; main()", "--module", "iocmng.declarative",
                         "--class-name", "DeclarativeTask", "--config", "config.yaml", "--prefix", self.prefix[:-1],
                         "--name", d["name"], "--pva", "false"], _server_env(ioc, **seen_by_ioc))
        else:
            self.prefix = f"BENCH:{'DEV01:' if d['multiple'] else ''}"
            entry = {"devtype": d["name"], "iocname": f"{d['name']}-bench", "iocprefix": "BENCH", "simulate": True,
                     "poll_period": 0.2, **({"devices": [{"name": "DEV01"}]} if d["multiple"] else {})}
            (self.folder / "bench.yaml").write_text(json.dumps(entry))   # JSON is YAML
            self.sim = self.folder / "values.json"
            self.values = {n: _start_value(self.by_name[n]) for n in self.readings if self.by_name[n]["default"] is not None}
            simulate.write(self.sim, self.values)
            env = _server_env(ioc, **seen_by_ioc, PYIOC_SIM_VALUES=str(self.sim), PYTHONPATH=os.pathsep.join(
                [str(self.folder / "src"), *filter(None, [os.environ.get("PYTHONPATH")])]))
            self._spawn([sys.executable, "-m", "epik8s_pyioc.simulate", "bench.yaml", "--spec",
                         f"src/{d['package']}/pyioc.yaml"], env)

        import epics
        self.epics = epics
        names = [*self.by_name, *TASK_PVS, *(["Connected", "LastError"] if d["kind"] == "device" else [])]
        self.name_of = {(self.links[n] if n in self.targets else self.prefix + n): n for n in names}
        for full, name in self.name_of.items():
            self.pvs[name] = epics.PV(full, callback=self._changed, connection_callback=self._connected,
                                      form="ctrl" if name in self.by_name else "time", auto_monitor=True)
        for name, link in self.links.items():
            self.pvs["@" + name] = epics.PV(link)
        if not self._wait(lambda: self.latest.get("STATUS", {}).get("text") == "RUN", 40):
            raise RuntimeError("The IOC did not start: see its messages")
        self.say(t="ready", prefix=self.prefix, pvs=names)

    def stop(self) -> None:
        self.over.set()
        for proc in self.procs:
            proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    # --- values

    def _tell(self, name: str, **value) -> None:
        if self.latest.get(name) != value:
            self.latest[name] = value
            self.say(t="pv", name=name, **value)

    def _connected(self, pvname=None, conn=None, **_) -> None:
        if not conn and not self.over.is_set():
            self._tell(self.name_of[pvname], v=None, text="", sev=3, ok=False)

    def _changed(self, pvname=None, value=None, char_value=None, severity=0, **_) -> None:
        name = self.name_of[pvname]
        p = self.by_name.get(name)
        if hasattr(value, "tolist"):
            value = [None if isinstance(x, float) and not math.isfinite(x) else x for x in value.tolist()[:2000]]
            char_value = f"{len(value)} values"
        elif isinstance(value, float) and not math.isfinite(value):
            value, char_value = None, str(value)
        if p and p["choices"] and isinstance(value, int) and value < len(p["choices"]):
            char_value = p["choices"][value]
        elif name == "STATUS" and isinstance(value, int) and value < len(STATUS):
            char_value = STATUS[value]
        self._tell(name, v=value, text=str(char_value if char_value is not None else value), sev=int(severity or 0), ok=True)

    def _wait(self, predicate, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self.over.is_set():
            if predicate():
                return True
            time.sleep(0.05)
        return bool(predicate())

    def set(self, name: str, value) -> None:
        p = self.by_name.get(name)
        if not isinstance(value, (int, float, str, bool)) or (p is None and TASK_PVS.get(name) not in ("rw", "cmd")):
            raise ValueError(f"{name} cannot be set to {value!r}")
        if isinstance(value, bool):
            value = int(value)
        if p and isinstance(value, str) and p["choices"]:
            if value not in p["choices"]:
                raise ValueError(f"{name}: {value!r} is not one of {', '.join(p['choices'])}")
            value = p["choices"].index(value)
        if p and p["type"] in ("float", "int"):
            try:
                value = (float if p["type"] == "float" else int)(value)
            except ValueError:
                raise ValueError(f"{name}: {value!r} is not a number") from None
        if name in self.readings:
            self.values[name] = value
            simulate.write(self.sim, self.values)
            return
        if p and name not in self.links and p["access"] not in ("rw", "cmd"):
            raise ValueError(f"{name} is computed by the IOC")
        pv = self.pvs[("@" if name in self.links else "") + name]
        if not pv.wait_for_connection(5) or pv.put(value, wait=True, timeout=5) != 1:
            raise ValueError(f"{name} did not accept {value!r}")

    # --- scenarios

    def _holds(self, name: str, value) -> bool:
        now = self.latest.get(name) or {}
        if isinstance(value, str):
            return now.get("text") == value or now.get("v") == value
        v = now.get("v")
        return isinstance(v, (int, float)) and abs(v - value) <= 1e-6 * max(1, abs(value))

    def _settles(self, holds, end: float) -> bool:
        """It holds, and still does SETTLE seconds later. A rule sets its outputs one after the other: for a moment
        the PVs can show a mix of before and after that is never the result."""
        while self._wait(holds, end - time.monotonic()):
            still = time.monotonic() + SETTLE
            while holds() and not self.over.is_set():
                if time.monotonic() >= still:
                    return True
                time.sleep(0.05)
            if self.over.is_set():
                return False
        return False

    def _is(self, name: str) -> str:
        return (self.latest.get(name) or {}).get("text") or "not connected"

    def _start_values(self) -> None:
        for p in self.d["pvs"]:
            if p["name"] in self.links or p["name"] in self.readings:
                self.set(p["name"], _start_value(p))
        time.sleep(0.7)
        self.set("RESET", 1)
        time.sleep(0.8)

    def test(self) -> None:
        passed = 0
        for i, case in enumerate(self.d["tests"]):
            self.say(t="test", i=i, state="running")
            why = self._scenario(case)
            if self.over.is_set():
                return
            passed += not why
            self.say(t="test", i=i, state="failed" if why else "passed", why=why)
        self._start_values()
        self.say(t="tested", passed=passed, of=len(self.d["tests"]))

    def _scenario(self, case: dict) -> str:
        try:
            self._start_values()
            for name, value in case["set"].items():
                self.set(name, value)
        except ValueError as exc:
            return str(exc)
        end = time.monotonic() + case["within"]
        if not self._settles(lambda: all(self._holds(n, v) for n, v in case["expect"].items()), end):
            return "; ".join(f"{n} is {self._is(n)}, expected {v}" for n, v in case["expect"].items()
                             if not self._holds(n, v)) + f" (after {case['within']:g} s)"
        end = time.monotonic() + case["hold"]
        while time.monotonic() < end and not self.over.is_set():
            for n, v in case["expect"].items():
                if not self._holds(n, v):
                    return f"{n} did not stay {v}: it became {self._is(n)}"
            time.sleep(0.05)
        return ""

    def do(self, message: dict) -> None:
        what = message.get("do")
        if what == "stop":
            self.over.set()
        elif what == "set":
            try:
                self.set(str(message.get("name")), message.get("value"))
            except ValueError as exc:
                self.say(t="refused", name=str(message.get("name")), why=str(exc))
        elif what == "test" and not self.testing:
            self.testing = True

            def run():
                try:
                    self.test()
                except Exception as exc:   # the bench goes on: its user can still try values
                    self.say(t="tested", passed=0, of=len(self.d["tests"]), why=repr(exc))
                finally:
                    self.testing = False
            threading.Thread(target=run, daemon=True).start()


class ProcedureBench(Bench):
    """A procedure on its rig: the same messages, with START, ABORT and the other controls to set."""

    def start(self) -> None:
        d = self.d
        self.rig = Rig(procedures.machine(d), self.folder, on_change=self._told, on_line=self._line)
        self.prefix, self.links = self.rig.prefix, {}
        try:
            self.rig.start()
        finally:
            self.procs = self.rig.procs
        threading.Thread(target=self._until_it_stops, daemon=True).start()
        self.say(t="ready", prefix=self.prefix, pvs=[*self.by_name, *SHOWN])

    def _line(self, line: str) -> None:
        self.log_lines += 1
        if line and not line.startswith(EPICS_BANNER) and self.log_lines <= MAX_LOG:
            self.say(t="log", line=line[:400])

    def _until_it_stops(self) -> None:
        self.rig.over.wait()
        if not self.over.is_set():
            self.say(t="end", why="The procedure stopped by itself: see its messages")
            self.over.set()

    def stop(self) -> None:
        self.over.set()
        self.rig.stop()

    def _told(self, name: str, value, severity) -> None:
        if name in ("#", "@"):
            return
        if value is None:
            return self._tell(name, v=None, text="", sev=3, ok=False)
        p, text = self.by_name.get(name), str(value)
        if p and p["choices"] and 0 <= value < len(p["choices"]):
            text = p["choices"][int(value)]
        elif name in ("STATE", "STATUS"):
            text = (STATES if name == "STATE" else STATUS)[int(value)]
        elif isinstance(value, float):
            text = f"{value:g}"
            value = value if math.isfinite(value) else None
        self._tell(name, v=value, text=text, sev=int(severity or 0), ok=True)

    def set(self, name: str, value) -> None:
        p = self.by_name.get(name)
        if self.testing:
            raise ValueError("The tests are running")
        if isinstance(value, bool):
            value = int(value)
        if not isinstance(value, (int, float, str)):
            raise ValueError(f"{name} cannot be set to {value!r}")
        if p and p["choices"] and isinstance(value, str):
            if value not in p["choices"]:
                raise ValueError(f"{name}: {value!r} is not one of {', '.join(p['choices'])}")
            value = p["choices"].index(value)
        elif p is None or p["type"] in ("float", "int"):
            try:
                value = float(value) if p and p["type"] == "float" else int(value)
            except ValueError:
                raise ValueError(f"{name}: {value!r} is not a number") from None
        self.rig.set(name, value)

    def test(self) -> None:
        tests, passed = self.rig.tests(), 0
        for i, (_, run) in enumerate(tests):
            self.say(t="test", i=i, state="running")
            why = run()
            if self.over.is_set():
                return
            passed += not why
            self.say(t="test", i=i, state="failed" if why else "passed", why=why)
        self.rig.reset()
        self.say(t="tested", passed=passed, of=len(tests))


def main() -> int:
    folder = Path.cwd()
    d = json.loads((folder / "bench.json").read_text())
    bench = (ProcedureBench if d["kind"] == "procedure" else Bench)(folder, d)
    try:
        bench.start()
    except Exception as exc:
        if not bench.over.is_set():
            bench.say(t="end", why=str(exc))
        bench.stop()
        return 1

    def commands():
        for line in sys.stdin:
            try:
                bench.do(json.loads(line))
            except ValueError:
                pass
        bench.over.set()   # the server went away
    threading.Thread(target=commands, daemon=True).start()
    bench.over.wait()
    bench.stop()
    # pyepics threads would keep the process: everything is written
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
