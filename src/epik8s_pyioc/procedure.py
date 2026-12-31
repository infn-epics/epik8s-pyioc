"""Runs a procedure: the steps of config.yaml, once for every START.

pyioc copies this file into each procedure, so that a tagged version of the procedure holds all it runs.
Do not change it there.  It needs only iocmng: ``iocmng-run --module procedure --class-name Procedure``.

The IOC is always on and starts idle: only START makes it act, never a restart.  While it runs

* it writes only the PVs marked ``write``, inside their limits, and checks that each one took the value;
* every wait has an end, and so has the whole run;
* it stops when ABORT is written, a guard no longer holds, a PV disconnects, or somebody else changes a PV it has set;
* however it ends, it puts back the PVs in ``restore``; after a failure or an abort it first sets those in ``safe``.

With REHEARSE on, it reads the real PVs, computes everything and lists what it would write, but writes nothing.
"""

from __future__ import annotations

import ast
import json
import math
import threading
import time

from iocmng import TaskBase
from iocmng.core import pv_client
from iocmng.core.safe_eval import safe_eval

STATES = ("IDLE", "RUNNING", "WAITING", "PAUSED", "RESTORING", "DONE", "FAILED", "ABORTED")
CONTROLS = ("START", "ABORT", "CONTINUE", "PAUSE", "STEP_BY_STEP", "REHEARSE")
TICK = 0.1            # seconds between two looks at abort, guards and conditions
PUT_TIMEOUT = 5.0     # seconds for a PV to take a value
PUT_BACK_TIME = 10.0  # seconds to go on trying to put everything back
MAX_TIMES = 1000      # turns of one repeat
MAX_ROWS = 2000
MAX_WRITES = 2000
REPORT_SIZE = 200_000


class Ended(Exception):
    def __init__(self, state: str, message: str):
        super().__init__(message)
        self.state, self.message = state, message


def _pairs(xs, ys):
    xs, ys = list(xs), list(ys)
    if not xs or len(xs) != len(ys):
        raise ValueError("needs two lists of the same length, not empty")
    return list(zip(xs, ys))


FUNCTIONS = {
    "at_min": lambda xs, ys: min(_pairs(xs, ys), key=lambda p: p[1])[0],
    "at_max": lambda xs, ys: max(_pairs(xs, ys), key=lambda p: p[1])[0],
}


def _names(text: str) -> set:
    return {n.id for n in ast.walk(ast.parse(text, mode="eval")) if isinstance(n, ast.Name)}


def _plain(value):
    """What a client library gives, as a plain number or string."""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    if isinstance(value, str):
        return str(value)
    if isinstance(value, bool) or (isinstance(value, int) and not isinstance(value, float)):
        return int(value)
    if hasattr(value, "item"):
        return value.item()
    return float(value)


def _same(a, b) -> bool:
    if isinstance(a, str) or isinstance(b, str):
        return str(a) == str(b)
    return abs(a - b) <= max(1e-9, 1e-5 * max(abs(a), abs(b)))


class Procedure(TaskBase):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.p = self.plugin_spec.raw_config["procedure"]
        self.links = self.p["pvs"]
        self.live, self.connected = {}, dict.fromkeys(self.links, False)
        self.recorded = sorted({n for s in self._all(self.p["steps"]) if s["do"] == "record" for n in s["values"]})
        self._begin, self._abort, self._go = threading.Event(), threading.Event(), threading.Event()
        self._busy, self.shown = False, "IDLE"
        self._clear()

    def _all(self, steps):
        for s in steps:
            yield s
            yield from self._all(s.get("steps") or [])

    def _clear(self) -> None:
        self.settings, self.results, self.loops, self.overlay = {}, {}, {}, {}
        self.lists = {n: [] for n in self.recorded}
        self.before, self.touched, self.held, self.taken = {}, [], {}, set()
        self.table, self.writes, self.notes = [], [], []
        self.count, self.paused_for, self.began = 0, 0.0, time.monotonic()
        self.step, self.rehearsal = "", False

    # --- PVs of this IOC

    def build_pvs(self):
        from softioc import builder as b

        b.SetDeviceName(self.pv_prefix)
        pv = self.pvs
        pv["STATUS"] = b.mbbIn("STATUS", "INIT", "RUN", "PAUSED", "END", ("ERROR", "MAJOR"), initial_value=0)
        pv["STATE"] = b.mbbIn("STATE", *[(s, "MAJOR") if s == "FAILED" else (s, "MINOR") if s == "ABORTED" else s
                                         for s in STATES], initial_value=0)
        pv["MESSAGE"] = b.stringIn("MESSAGE", initial_value="Ready")
        pv["DETAIL"] = b.longStringIn("DETAIL", initial_value="Ready", length=400)
        pv["VERSION"] = b.stringIn("VERSION", initial_value=str(self.p.get("version", ""))[:39])
        for name, act in (("START", self._on_start), ("ABORT", self._abort.set), ("CONTINUE", self._go.set)):
            pv[name] = b.boolOut(name, "Idle", name.capitalize(), initial_value=0, on_update=self._button(name, act))
        for name in ("PAUSE", "STEP_BY_STEP", "REHEARSE"):
            pv[name] = b.boolOut(name, "Off", "On", initial_value=0)
        pv["STEP"] = b.stringIn("STEP", initial_value="")
        pv["STEP_COUNT"] = b.longIn("STEP_COUNT", initial_value=0)
        pv["ROWS"] = b.longIn("ROWS", initial_value=0)
        pv["RESTORED"] = b.boolIn("RESTORED", "No", "Yes", initial_value=1, ZSV="MAJOR")
        pv["CONNECTED"] = b.boolIn("CONNECTED", "No", "Yes", initial_value=0, ZSV="MINOR")
        pv["REPORT"] = b.longStringIn("REPORT", initial_value="{}", length=REPORT_SIZE)
        for name in self.recorded:
            pv[name + "_LIST"] = b.WaveformIn(name + "_LIST", initial_value=[0.0], length=MAX_ROWS)
        for name, s in self.p["settings"].items():
            pv[name] = self._record(b, name, s, "Out")
        for name, s in self.p["results"].items():
            pv[name] = self._record(b, name, s, "In")

    @staticmethod
    def _record(b, name, s, way):
        kind, value, extra = s["type"], s["value"], {"DESC": str(s.get("description") or "")[:40]}
        if kind in ("float", "int"):
            extra.update(EGU=str(s.get("unit") or "")[:15])
            if s.get("low") is not None:
                extra.update(LOPR=s["low"], HOPR=s["high"])
            if kind == "float":
                extra.update(PREC=int(s.get("prec", 3)))
            return getattr(b, ("a" if kind == "float" else "long") + way)(name, initial_value=value, **extra)
        if kind == "string":
            return getattr(b, "string" + way)(name, initial_value=value, **extra)
        return getattr(b, ("bool" if kind == "bool" else "mbb") + way)(name, *s["choices"], initial_value=value, **extra)

    def _button(self, name, act):
        def pressed(value):
            if value:
                act()
                self.pvs[name].set(0)
        return pressed

    def _on_start(self) -> None:
        if not self._busy:      # an ABORT written after this START counts, one written before does not
            self._busy = True
            self._abort.clear()
            self._go.clear()
            self._begin.set()

    def _say(self, message: str) -> None:
        self.pvs["MESSAGE"].set(message[:39])
        self.pvs["DETAIL"].set(message[:390])
        self.logger.info("%s", message)

    def _state(self, state: str) -> None:
        self.shown = state
        self.pvs["STATE"].set(STATES.index(state))

    # --- life of the IOC

    def initialize(self):
        pass

    def execute(self):
        pass

    def cleanup(self):
        pass

    def start(self):
        self.running = True
        for name, link in self.links.items():
            pv_client.monitor(link["link"], self._follow(name), name=name, conn_callback=self._link_state(name))
        self._thread = threading.Thread(target=self._work, name="procedure", daemon=True)
        self._thread.start()
        self.set_status("RUN")

    def stop(self):
        """An IOC told to stop ends its run like an ABORT: what it changed is put back first."""
        self._stop_requested.set()
        self.running = False
        if self._thread:
            self._thread.join(timeout=25)
        self.set_status("END")

    def _follow(self, name):
        def changed(value):
            self.live[name] = _plain(value)
            self._link_state(name)(True)
        return changed

    def _link_state(self, name):
        def changed(up):
            self.connected[name] = bool(up)
            if not up:
                self.live.pop(name, None)
            self.pvs["CONNECTED"].set(int(all(self.connected.values())))
        return changed

    def _work(self) -> None:
        if pv_client.get_provider() == "ca":
            import epics
            epics.ca.use_initial_context()
        while not self._stop_requested.is_set():
            if self._begin.wait(0.2):
                self._begin.clear()
                try:
                    self._run()
                except Exception:       # the IOC must stay able to start again
                    self.logger.exception("the run could not be closed")
                    self._busy = False
                    self._state("FAILED")

    # --- values

    def _get(self, name: str):
        if name in self.loops:
            return self.loops[name]
        if name in self.links:
            if name in self.overlay:
                return self.overlay[name]
            if not self.connected[name] or name not in self.live:
                raise Ended("FAILED", f"{name} ({self.links[name]['link']}) is not connected")
            return self.live[name]
        for store in (self.settings, self.results, self.parameters):
            if name in store:
                return store[name]
        if name.endswith("_list") and name[:-5] in self.lists:
            return list(self.lists[name[:-5]])
        raise Ended("FAILED", f"{name} is not known here")

    def _eval(self, text):
        if not isinstance(text, str):
            return text
        scope = {n: self._get(n) for n in _names(text) if n not in FUNCTIONS and not self._is_function(n)}
        try:
            return safe_eval(text, scope, FUNCTIONS)
        except Exception as exc:
            raise Ended("FAILED", f"{text}: {exc}") from exc

    @staticmethod
    def _is_function(name: str) -> bool:
        from iocmng.core.functions import get_registry
        return name in get_registry()

    def _number(self, text) -> float:
        value = self._eval(text)
        if isinstance(value, str) or not math.isfinite(value):
            raise Ended("FAILED", f"{text} is {value!r}, not a number")
        return float(value)

    def _fit(self, name: str, spec: dict, value):
        """The value as the PV takes it, or the end of the run."""
        if spec["type"] == "string":
            return str(value)[:39]
        if isinstance(value, str) or not math.isfinite(value):
            raise Ended("FAILED", f"{name} would become {value!r}")
        if spec["type"] == "float":
            value = float(value)
        else:
            if abs(value - round(value)) > 1e-6:
                raise Ended("FAILED", f"{name} would become {value:g}, not a whole number")
            value = int(round(value))
        low, high = (0, len(spec["choices"]) - 1) if spec.get("choices") else (spec.get("low"), spec.get("high"))
        if low is not None and not low <= value <= high:
            raise Ended("FAILED", f"{name} would become {value:g}: allowed {low:g} to {high:g}")
        return value

    # --- what may end the run

    def _look(self) -> None:
        if self._stop_requested.is_set():
            raise Ended("ABORTED", "The IOC was stopped")
        if self._abort.is_set():
            raise Ended("ABORTED", "Aborted by the operator")
        if time.monotonic() - self.began - self.paused_for > self.p["max_minutes"] * 60:
            raise Ended("FAILED", f"The run took longer than {self.p['max_minutes']:g} minutes")
        for name, value in self.held.items():
            now = self._get(name)
            if not _same(now, value):
                self.taken.add(name)
                raise Ended("FAILED", f"{name} was changed by somebody else to {now}: it is left as it is")
        if not self.rehearsal:
            for guard in self.p["requires"]:
                if not self._eval(guard["condition"]):
                    raise Ended("FAILED", guard["message"])

    def _breathe(self) -> None:
        """One tick, and as long as PAUSE is on."""
        self._look()
        if self.pvs["PAUSE"].get():
            since, shown = time.monotonic(), self.shown
            self._state("PAUSED")
            try:
                while self.pvs["PAUSE"].get():
                    self._look_paused(since)
                    time.sleep(TICK)
            finally:
                self.paused_for += time.monotonic() - since
            self._state(shown)
        time.sleep(TICK / 10 if self.rehearsal else TICK)

    def _look_paused(self, since: float) -> None:
        kept, self.paused_for = self.paused_for, self.paused_for + time.monotonic() - since
        try:
            self._look()
        finally:
            self.paused_for = kept

    def _wait(self, done, seconds: float) -> bool:
        """Until ``done()``, at most ``seconds`` without the pauses."""
        end = time.monotonic() - self.paused_for + seconds
        while not done():
            if time.monotonic() - self.paused_for >= end:
                return False
            self._breathe()
        return True

    def _operator(self, message: str, seconds: float) -> None:
        self._go.clear()
        self._say(message)
        self._state("WAITING")
        if not self._wait(self._go.is_set, seconds):
            raise Ended("FAILED", f"No answer within {seconds:g} s: {message}")
        self._go.clear()
        self._state("RUNNING")

    # --- one run

    def _run(self) -> None:
        self._clear()
        self.rehearsal = bool(self.pvs["REHEARSE"].get())
        started = time.time()
        self.pvs["RESTORED"].set(1)
        for name, s in self.p["results"].items():
            self.results[name] = s["value"]
            self.pvs[name].set(s["value"])
        for name in self.recorded:
            self.pvs[name + "_LIST"].set([])
        self.pvs["ROWS"].set(0)
        self._state("RUNNING")
        self._say("Rehearsing: nothing is written" if self.rehearsal else "Running")
        try:
            self._prepare()
            self._steps(self.p["steps"])
            state, message = "DONE", "Done"
        except Ended as end:
            state, message = end.state, end.message
        except Exception as exc:
            self.logger.exception("step %s", self.step)
            state, message = "FAILED", f"{type(exc).__name__}: {exc}"
        if state != "DONE" and self.step:
            message = f"{message} (step {self.step})"
        lost = self._put_back(state)
        if lost:
            state, message = "FAILED", f"NOT put back: {', '.join(lost)}. {message}"
        if self.rehearsal and state == "DONE":
            message = f"Rehearsed: {len(self.writes)} writes, {len(self.notes)} remarks"
        self._report(state, message, started, lost)
        self.pvs["RESTORED"].set(int(not lost))
        self._say(message)
        self._busy = False          # a START right after the end counts
        self._state(state)          # last: who sees the end finds the rest in place

    def _prepare(self) -> None:
        for name, s in self.p["settings"].items():
            self.settings[name] = self._fit(name, s, self.pvs[name].get())
        for name, link in self.links.items():
            value = self._get(name)
            if link["write"]:
                self.before[name] = value
        for guard in self.p["requires"]:
            if not self._eval(guard["condition"]):
                if not self.rehearsal:
                    raise Ended("FAILED", guard["message"])
                self.notes.append(f"It would not start now: {guard['message']}")
        self._look()

    def _steps(self, steps: list) -> None:
        for s in steps:
            self._look()
            if s.get("when") and not self._eval(s["when"]):
                continue
            self.step, self.count = s["id"], self.count + 1
            self.pvs["STEP"].set(s["id"][:39])
            self.pvs["STEP_COUNT"].set(self.count)
            self._breathe()
            if s["do"] != "repeat" and not self.rehearsal and self.pvs["STEP_BY_STEP"].get():
                self._operator(f"Next: {s['id']} ({s['do']}). CONTINUE or ABORT", 3600)
            getattr(self, "_do_" + s["do"])(s)

    def _do_check(self, s: dict) -> None:
        if not self._eval(s["that"]):
            if not self.rehearsal:
                raise Ended("FAILED", s["message"])
            self.notes.append(f"{s['id']} does not hold now: {s['message']}")

    def _do_set(self, s: dict) -> None:
        name = s["pv"]
        self._write(name, self._fit(name, self.links[name], self._eval(s["to"])), s["verify"])
        if s.get("until"):
            self._until(s)

    def _do_wait(self, s: dict) -> None:
        if s.get("until"):
            self._until(s)
        elif not self.rehearsal:
            self._wait(lambda: False, self._number(s["seconds"]))

    def _until(self, s: dict) -> None:
        if self.rehearsal:
            self._eval(s["until"])      # it can be computed
            return
        seconds = self._number(s["within"])
        if not self._wait(lambda: self._eval(s["until"]), seconds):
            raise Ended("FAILED", f"Not within {seconds:g} s: {s['until']}")

    def _do_ask(self, s: dict) -> None:
        if not self.rehearsal:
            self._operator(s["message"], self._number(s["within"]))

    def _do_measure(self, s: dict) -> None:
        samples = 1 if self.rehearsal else max(1, min(MAX_ROWS, int(self._number(s["samples"]))))
        every, values = self._number(s["every"]), []
        for i in range(samples):
            if i:
                self._wait(lambda: False, every)
            values.append(self._number(s["pv"]))
        mean = sum(values) / len(values)
        self._result(s["into"], mean)
        if s.get("spread"):
            self._result(s["spread"], math.sqrt(sum((v - mean) ** 2 for v in values) / max(1, len(values) - 1)))

    def _do_compute(self, s: dict) -> None:
        self._result(s["into"], self._eval(s["value"]))

    def _result(self, name: str, value) -> None:
        self.results[name] = self._fit(name, self.p["results"][name], value)
        self.pvs[name].set(self.results[name])

    def _do_record(self, s: dict) -> None:
        if len(self.table) >= MAX_ROWS:
            raise Ended("FAILED", f"More than {MAX_ROWS} rows")
        row = {n: self._get(n) for n in s["values"]}
        self.table.append(row)
        for name, value in row.items():
            self.lists[name].append(value)
            self.pvs[name + "_LIST"].set([float(v) for v in self.lists[name]])
        self.pvs["ROWS"].set(len(self.table))

    def _do_repeat(self, s: dict) -> None:
        times = int(self._number(s["times"]))
        if times > MAX_TIMES:
            raise Ended("FAILED", f"{s['id']} would repeat {times} times: at most {MAX_TIMES}")
        for i in range(times):
            self.loops[s["as"]] = i
            self._steps(s["steps"])
        self.loops.pop(s["as"], None)

    # --- writing

    def _write(self, name: str, value, verify: bool = True) -> None:
        if len(self.writes) >= MAX_WRITES:
            raise Ended("FAILED", f"More than {MAX_WRITES} writes")
        self.writes.append({"step": self.step, "pv": self.links[name]["link"], "name": name, "from": self._get(name),
                            "to": value, "at": round(time.time(), 1)})
        if self.rehearsal:
            self.overlay[name] = value
            return
        self.held.pop(name, None)
        if name not in self.touched:
            self.touched.append(name)       # before the write: one that fails half way is put back too
        self._put(name, value)
        if verify:
            if not self._wait(lambda: _same(self._get(name), value), PUT_TIMEOUT):
                raise Ended("FAILED", f"{name} did not take {value}: it shows {self._get(name)}")
            self.held[name] = value

    def _put(self, name: str, value) -> None:
        try:
            pv_client.put(self.links[name]["link"], value, timeout=PUT_TIMEOUT)
        except Exception as exc:
            raise Ended("FAILED", f"{name} cannot be written: {exc}") from exc

    def _put_back(self, state: str) -> list[str]:
        """Safe values after a failure, then the values from before. The names that did not take theirs."""
        todo = list(self.p["safe"].items()) if state != "DONE" and self.touched else []
        done = {n for n, _ in todo}
        touched = list(dict.fromkeys(w["name"] for w in self.writes)) if self.rehearsal else self.touched
        todo += [(n, self.before[n]) for n in reversed(touched)
                 if n in self.p["restore"] and n not in self.taken and n not in done]
        if not todo:
            return []
        self.step = "put back"
        self.pvs["STEP"].set(self.step)
        self._state("RESTORING")
        for name, value in todo:
            self.writes.append({"step": self.step, "pv": self.links[name]["link"], "name": name, "to": value,
                                "from": self.overlay.get(name, self.live.get(name)), "at": round(time.time(), 1)})
        if self.rehearsal:
            self.overlay.update(todo)
            return []
        # one that does not answer must not keep the others waiting: a pod has 5 seconds to end
        end = time.monotonic() + PUT_BACK_TIME
        while True:
            todo = [(name, value) for name, value in todo if not self._put_one_back(name, value)]
            if not todo or time.monotonic() > end:
                return [name for name, _ in todo]
            time.sleep(TICK)

    def _put_one_back(self, name: str, value) -> bool:
        if not self.connected[name]:
            return False
        try:
            self._put(name, value)
        except Ended as end:
            self.logger.error("%s", end.message)
            return False
        end = time.monotonic() + 1
        while time.monotonic() < end:
            if name in self.live and _same(self.live[name], value):
                return True
            time.sleep(TICK / 2)
        return False

    def _report(self, state: str, message: str, started: float, lost: list[str]) -> None:
        report = {"procedure": self.name, "version": str(self.p.get("version", "")), "rehearsal": self.rehearsal,
                  "started": round(started, 1), "ended": round(time.time(), 1), "state": state, "message": message,
                  "settings": self.settings, "results": self.results, "notes": self.notes, "not_restored": lost,
                  "writes": self.writes, "table": self.table}
        text = json.dumps(report, default=str).replace("NaN", "null")
        while len(text) >= REPORT_SIZE and (report["writes"] or report["table"]):   # the newest rows are kept
            report["shortened"] = True
            for key in ("writes", "table"):
                report[key] = report[key][len(report[key]) // 2 + 1:]
            text = json.dumps(report, default=str).replace("NaN", "null")
        self.pvs["REPORT"].set(text)
        self.logger.info("run ended: %s", {k: report[k] for k in ("state", "message", "settings", "results", "not_restored")})
