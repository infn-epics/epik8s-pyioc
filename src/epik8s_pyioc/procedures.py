"""Procedures: a description with ``steps``, checked and turned into a project.

A procedure is a soft IOC with a start and an end: always on, idle until START.  Its description is data, like that
of a box; the program that runs it is ``procedure.py``, copied into the project with its tests' stand-in machine
(``rig.py``), so that a tagged version holds everything it runs.  docs/procedure.md explains the format.
"""

from __future__ import annotations

import ast
import math
from pathlib import Path
import re
from typing import Any, Mapping

from . import scaffold as s

HERE = Path(__file__).parent
KNOWN = {"name", "description", "devgroup", "version", "parameters", "pvs", "requires", "steps", "restore", "safe",
         "leave", "max_minutes", "simulate", "tests"}
STEPS = {   # field -> required
    "check": {"that": True, "message": True},
    "set": {"pv": True, "to": True, "until": False, "within": False, "verify": False},
    "wait": {"seconds": False, "until": False, "within": False},
    "measure": {"pv": True, "into": True, "samples": False, "every": False, "spread": False},
    "compute": {"into": True, "value": True},
    "record": {"values": True},
    "ask": {"message": True, "within": False},
    "repeat": {"times": True, "steps": True, "as": False},
}
# the PVs every procedure has
PVS = {"STATUS", "STATE", "MESSAGE", "DETAIL", "VERSION", "START", "ABORT", "CONTINUE", "PAUSE", "STEP_BY_STEP",
       "REHEARSE", "STEP", "STEP_COUNT", "ROWS", "RESTORED", "CONNECTED", "REPORT"}
STATES = ("IDLE", "RUNNING", "WAITING", "PAUSED", "RESTORING", "DONE", "FAILED", "ABORTED")
FUNCTIONS = s.FUNCTIONS | {"at_min", "at_max"}
NODES = (ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub, ast.UAdd, ast.Compare, ast.Eq,
         ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod,
         ast.Constant, ast.Name, ast.Load, ast.IfExp, ast.Call, ast.Tuple, ast.List)
ALWAYS = ("starts idle and writes nothing", "a rehearsal writes nothing", "an abort puts everything back")  # rig.tests()
MAX_STEPS, MAX_DEPTH = 200, 4
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_NUMBER = (int, float)


def _is_number(v) -> bool:
    return isinstance(v, _NUMBER) and not isinstance(v, bool) and math.isfinite(v)


class _Checker:
    def __init__(self, description: Mapping[str, Any]):
        self.raw, self.errors = description, []
        self.ids: set[str] = set()
        self.written: dict[str, bool] = {}      # PV -> every write of it is verified
        self.recorded: set[str] = set()
        self.count = 0

    def bad(self, where: str, what: str) -> None:
        self.errors.append(f"{where}: {what}")

    # --- expressions

    def expression(self, value: Any, where: str, known: set[str]):
        """A number, or an expression over known names."""
        if isinstance(value, bool):
            return int(value)
        if _is_number(value):
            return value
        if not isinstance(value, str) or not value.strip():
            self.bad(where, "a number or an expression")
            return 0
        try:
            tree = ast.parse(value.strip(), mode="eval")
        except SyntaxError as exc:
            self.bad(where, f"{value!r} is not an expression ({exc.msg})")
            return 0
        called = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS or node.keywords:
                    self.bad(where, f"{ast.unparse(node.func)}() cannot be used; functions: {', '.join(sorted(FUNCTIONS))}")
                else:
                    called.add(node.func.id)
            elif not isinstance(node, NODES):
                self.bad(where, f"{type(node).__name__} is not allowed in {value!r}"
                                + (" (use pow(a, b))" if isinstance(node, ast.Pow) else ""))
        for name in sorted({n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} - called - known):
            self.bad(where, f"unknown name {name!r}")
        return value.strip()

    def text(self, raw: Any, where: str, limit: int = 200) -> str:
        text = " ".join(str(raw or "").split())
        if not text or len(text) > limit:
            self.bad(where, f"a sentence of at most {limit} characters")
        return text[:limit]

    def value_of(self, name: str, value: Any, where: str):
        """A fixed value of a PV: a state by name or number, a number inside the limits, a text."""
        p = self.pvs[name]
        if p["choices"]:
            if isinstance(value, str) and value in p["choices"]:
                return p["choices"].index(value)
            if isinstance(value, bool):         # YAML reads On, Off, Yes and No as true and false
                words = ("on", "yes", "true") if value else ("off", "no", "false")
                named = [i for i, c in enumerate(p["choices"]) if c.lower() in words]
                if named or p["type"] == "bool":
                    return named[0] if named else int(value)
            elif isinstance(value, int) and 0 <= value < len(p["choices"]):
                return value
            self.bad(where, f"{name}: {value!r} is not one of {', '.join(p['choices'])}")
            return 0
        if p["type"] == "string":
            return str(value)[:s.EPICS_STRING]
        if not _is_number(value) or (p["type"] == "int" and value != int(value)):
            self.bad(where, f"{name}: {value!r} is not a{' whole' if p['type'] == 'int' else ''} number")
            return 0
        if p["limits"] and not p["limits"][0] <= value <= p["limits"][1]:
            self.bad(where, f"{name}: {value:g} is outside its limits {p['limits'][0]:g} to {p['limits'][1]:g}")
        return value

    # --- steps

    def steps(self, raw: Any, where: str, known: set[str], depth: int = 1) -> list[dict]:
        if not isinstance(raw, list) or not raw:
            self.bad(where, "a non-empty list of {do: ..., ...}")
            return []
        if depth > MAX_DEPTH:
            self.bad(where, f"at most {MAX_DEPTH} levels of repeat")
            return []
        return [x for x in (self.step(r, f"{where}[{i}]", known, depth) for i, r in enumerate(raw)) if x]

    def step(self, raw: Any, where: str, known: set[str], depth: int) -> dict | None:
        self.count += 1
        if self.count == MAX_STEPS + 1:
            self.bad("steps", f"at most {MAX_STEPS}")
        do = raw.get("do") if isinstance(raw, Mapping) else None
        if do not in STEPS:
            self.bad(where, f"do: one of {', '.join(STEPS)}")
            return None
        sid = str(raw.get("id") or f"{do}-{self.count}")
        where = f"{where} {sid}"
        if not _ID.fullmatch(sid) or len(sid) > s.EPICS_STRING:
            self.bad(where, f"id: letters, digits, '-', '_', at most {s.EPICS_STRING}")
        if sid.lower() in self.ids:
            self.bad(where, "duplicate id")
        self.ids.add(sid.lower())
        for key in sorted(set(raw) - set(STEPS[do]) - {"do", "id", "when"}):
            self.bad(where, f"{key}: unknown field for {do} (known: id, when, {', '.join(STEPS[do])})")
        for key, needed in STEPS[do].items():
            if needed and raw.get(key) in (None, "", []):
                self.bad(where, f"{key} is required")
                return None
        out: dict = {"do": do, "id": sid}
        if raw.get("when") is not None:
            out["when"] = self.expression(raw["when"], f"{where}: when", known)
        return getattr(self, "_" + do)(raw, out, where, known, depth)

    def _until(self, raw, out, where, known):
        out["until"] = self.expression(raw["until"], f"{where}: until", known)
        if raw.get("within") is None:
            self.bad(where, "until needs within: the seconds after which the procedure fails")
        else:
            out["within"] = self.expression(raw["within"], f"{where}: within", known)

    def _check(self, raw, out, where, known, _):
        return {**out, "that": self.expression(raw["that"], f"{where}: that", known),
                "message": self.text(raw["message"], f"{where}: message")}

    def _set(self, raw, out, where, known, _):
        name = str(raw["pv"])
        p = self.pvs.get(name)
        if p is None or p["source"]["kind"] != "link" or p["access"] != "rw":
            self.bad(where, f"{name} is not a linked PV with access: rw")
            return None
        verify = raw.get("verify", True)
        if not isinstance(verify, bool):
            self.bad(where, "verify: true or false")
        self.written[name] = self.written.get(name, True) and bool(verify)
        to = raw["to"]
        if p["type"] == "string":
            to = repr(str(to)[:s.EPICS_STRING])
        elif not isinstance(to, str) or to in p["choices"]:
            to = self.value_of(name, to, where)
        else:
            to = self.expression(to, f"{where}: to", known)
        out.update(pv=name, to=to, verify=bool(verify))
        if raw.get("until") is not None:
            self._until(raw, out, where, known)
        elif raw.get("within") is not None:
            self.bad(where, "within belongs to until")
        return out

    def _wait(self, raw, out, where, known, _):
        if (raw.get("seconds") is None) == (raw.get("until") is None):
            self.bad(where, "a wait has either seconds, or until and within")
            return None
        if raw.get("until") is not None:
            self._until(raw, out, where, known)
        else:
            out["seconds"] = self.expression(raw["seconds"], f"{where}: seconds", known)
        return out

    def _into(self, name: Any, where: str, numeric: bool = True) -> str:
        p = self.pvs.get(str(name))
        if p is None or p["source"]["kind"] != "soft" or p["access"] != "ro":
            self.bad(where, f"{name} is not a result (source: soft, access: ro)")
        elif numeric and p["type"] != "float":
            self.bad(where, f"{name} must be a float")
        return str(name)

    def _measure(self, raw, out, where, known, _):
        name = str(raw["pv"])
        if name not in self.pvs or self.pvs[name]["source"]["kind"] != "link" or self.pvs[name]["type"] == "string":
            self.bad(where, f"{name} is not a linked PV with a number")
        out.update(pv=name, into=self._into(raw["into"], where),
                   samples=self.expression(raw.get("samples", 1), f"{where}: samples", known),
                   every=self.expression(raw.get("every", 0.5), f"{where}: every", known))
        if raw.get("spread"):
            out["spread"] = self._into(raw["spread"], where)
        return out

    def _compute(self, raw, out, where, known, _):
        return {**out, "into": self._into(raw["into"], where, numeric=False),
                "value": self.expression(raw["value"], f"{where}: value", known)}

    def _record(self, raw, out, where, known, _):
        values = raw["values"]
        if not isinstance(values, list) or len(set(map(str, values))) != len(values):
            self.bad(where, "values: a list of different names")
            return None
        for name in values:
            if name not in known or name.endswith("_list") or (name in self.pvs and self.pvs[name]["type"] == "string"):
                self.bad(where, f"{name} is not a number known here")
        return {**out, "values": [str(v) for v in values]}

    def _ask(self, raw, out, where, known, _):
        return {**out, "message": self.text(raw["message"], f"{where}: message"),
                "within": self.expression(raw.get("within", 1800), f"{where}: within", known)}

    def _repeat(self, raw, out, where, known, depth):
        turn = str(raw.get("as") or f"turn{depth}")
        if not s._PV_NAME.fullmatch(turn) or turn in known:
            self.bad(where, f"as: {turn!r} is not a new name")
        return {**out, "times": self.expression(raw["times"], f"{where}: times", known), "as": turn,
                "steps": self.steps(raw["steps"], f"{where}: steps", known | {turn}, depth + 1)}

    # --- the whole

    def names(self, *kinds) -> set[str]:
        return {n for n, p in self.pvs.items() if (p["source"]["kind"], p["access"]) in kinds}

    def run(self) -> dict:
        raw = self.raw
        for key in sorted(set(raw) - KNOWN):
            self.bad(key, f"unknown field of a procedure (known: {', '.join(sorted(KNOWN))})")
        name = str(raw.get("name") or "")
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
            self.bad("name", "required, lower case letters, digits, '_' or '-'")
        version = str(raw.get("version") or "0.1.0")
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            self.bad("version", "three numbers, such as 1.0.0")
        self.pvs = self._pvs(raw.get("pvs"))
        parameters = raw.get("parameters") or {}
        if not isinstance(parameters, Mapping):
            self.bad("parameters", "maps names to fixed values")
            parameters = {}
        for key, value in parameters.items():
            if not s._PV_NAME.fullmatch(str(key)) or key in self.pvs:
                self.bad(f"parameters.{key}", "a name of its own that expressions can use")
            if not _is_number(value):
                self.bad(f"parameters.{key}", "a number")

        links, live = self.names(("link", "ro"), ("link", "rw")), set(parameters)
        live |= links | self.names(("soft", "rw"))
        # a list exists for every recorded name, wherever its record step is
        lists = {f"{n}_list" for n in self._recorded(raw.get("steps"))}
        for n in sorted(self._recorded(raw.get("steps"))):
            if f"{n}_LIST" in self.pvs or len(n) > 40:
                self.bad(f"record {n}", "its list needs a PV name of its own")
        guards = []
        for i, g in enumerate(raw.get("requires") or []):
            if not isinstance(g, Mapping) or set(g) != {"condition", "message"}:
                self.bad(f"requires[{i}]", "{condition, message}")
                continue
            guards.append({"condition": self.expression(g["condition"], f"requires[{i}]: condition", live),
                           "message": self.text(g["message"], f"requires[{i}]: message")})
        steps = self.steps(raw.get("steps"), "steps", live | self.names(("soft", "ro")) | lists)
        restore, safe = self._endings(raw)
        minutes = raw.get("max_minutes", 60)
        if not _is_number(minutes) or not 0 < minutes <= 1440:
            self.bad("max_minutes", "minutes, at most 1440")
            minutes = 60
        d = {"kind": "procedure", "name": name, "version": version,
             "description": " ".join(str(raw.get("description") or f"{name} procedure").split()),
             "devgroup": str(raw.get("devgroup") or "global"), "parameters": dict(parameters),
             "pvs": list(self.pvs.values()), "requires": guards, "steps": steps, "restore": restore, "safe": safe,
             "max_minutes": minutes, "recorded": sorted(self._recorded(raw.get("steps")))}
        d["simulate"] = self._simulate(raw.get("simulate"), parameters)
        d["tests"] = self._tests(raw.get("tests"), d)
        if self.errors:
            raise s.ScaffoldError(self.errors)
        return d

    def _recorded(self, steps: Any) -> set[str]:
        out: set[str] = set()
        for x in steps if isinstance(steps, list) else []:
            if isinstance(x, Mapping):
                if x.get("do") == "record" and isinstance(x.get("values"), list):
                    out |= {str(v) for v in x["values"]}
                out |= self._recorded(x.get("steps"))
        return out

    def _pvs(self, raw: Any) -> dict:
        if not isinstance(raw, list) or not raw:
            self.bad("pvs", "a non-empty list")
            raw = []
        pvs, seen, linked = {}, set(), set()
        for i, one in enumerate(raw):
            p = s._parse_pv(i, one, self.errors, writable_links=True)
            if p is None:
                continue
            where, kind = f"pvs {p['name']}", p["source"]["kind"]
            if p["name"].lower() in seen:
                self.bad(where, "duplicate name")
            seen.add(p["name"].lower())
            if p["name"] in PVS:
                self.bad(where, "every procedure has it already")
            if p["name"].endswith("_list") or p["name"] in FUNCTIONS:
                self.bad(where, "this name is taken by the expressions")
            if kind not in ("link", "soft"):
                self.bad(where, "source: a link to a PV of another IOC, or soft (a setting with access: rw, "
                                "a result with access: ro)")
            if p["type"] == "waveform" or p["buffer_size"] or p["latch"] or p["alarm_on"]:
                self.bad(where, "a waveform, buffer_size, latch and alarm_on have no use in a procedure")
            if kind == "link":
                if p["source"]["link"] in linked:
                    self.bad(where, f"{p['source']['link']} is linked twice")
                linked.add(p["source"]["link"])
            if any(isinstance(c, bool) for c in one.get("choices") or []):
                self.bad(where, "choices: put On, Off, Yes and No between quotes, YAML reads them as true and false")
            numeric = p["type"] in ("float", "int")
            limits = p["limits"]
            if limits and not (all(_is_number(x) for x in limits) and limits[0] < limits[1]):
                self.bad(where, "limits: [low, high]")
                p["limits"] = limits = None
            elif numeric and p["access"] == "rw" and not limits:
                self.bad(where, "a number that is written or set by the operator needs limits: [low, high]")
            pvs[p["name"]] = p
        self.pvs = pvs
        for p in pvs.values():      # what it holds before anything runs; for a link, in the tests
            if p["default"] is None and p["access"] == "rw" and p["source"]["kind"] == "soft" and p["type"] in ("float", "int"):
                self.bad(f"pvs {p['name']}", "a setting needs a default")
            result = p["source"]["kind"] == "soft" and p["access"] == "ro" and p["type"] == "float"
            p["start"] = math.nan if p["default"] is None and result else self.value_of(
                p["name"], p["default"], f"pvs {p['name']}: default") if p["default"] is not None else \
                "" if p["type"] == "string" else 0
        return pvs

    def _endings(self, raw) -> tuple[list, dict]:
        """Every PV it writes has an answer to: and how is it left?"""
        restore, leave, safe = raw.get("restore") or [], raw.get("leave") or [], raw.get("safe") or {}
        if not isinstance(restore, list) or not isinstance(leave, list) or not isinstance(safe, Mapping):
            self.bad("restore, leave, safe", "restore and leave are lists of PV names, safe maps PV names to values")
            return [], {}
        for key, names in (("restore", restore), ("leave", leave), ("safe", safe)):
            for n in names:
                if n not in self.names(("link", "rw")):
                    self.bad(key, f"{n} is not a linked PV with access: rw")
        for n in sorted(self.names(("link", "rw")) - set(self.written)):
            if n not in safe:
                self.bad(f"pvs {n}", "access: rw, but no step writes it")
        for n in sorted(self.written):
            if n in restore and n in leave:
                self.bad(n, "either in restore or in leave")
            if n not in restore and n not in leave:
                self.bad(n, "it is written: put it in restore (its value from before the run comes back at the end) or "
                            "in leave (it stays), and in safe if it needs a given value after a failure")
            if not self.written[n] and (n in restore or n in safe):
                self.bad(n, "written with verify: false, so nobody can tell whether it was put back: use leave")
        return list(restore), {n: self.value_of(n, v, "safe") for n, v in safe.items() if n in self.pvs}

    # --- the machine of the tests

    def _simulate(self, raw: Any, parameters: Mapping) -> dict:
        if raw is not None and not isinstance(raw, Mapping):
            self.bad("simulate", "maps linked PVs to expressions over linked PVs")
            return {}
        out = {}
        for n, text in (raw or {}).items():
            if n not in self.names(("link", "ro")):
                self.bad("simulate", f"{n} is not a linked PV that is only read")
            else:
                out[n] = self.expression(text, f"simulate {n}", self.names(("link", "ro"), ("link", "rw")) | set(parameters))
        return out

    def _tests(self, raw: Any, d: dict) -> list[dict]:
        if raw is None:
            return []
        if not isinstance(raw, list) or len(raw) > s.MAX_TESTS:
            self.bad("tests", f"a list of at most {s.MAX_TESTS}")
            return []
        settable = self.names(("link", "ro"), ("link", "rw"), ("soft", "rw"))
        out = []
        for i, t in enumerate(raw):
            where = f"tests[{i}]"
            if not isinstance(t, Mapping) or set(t) - {"name", "set", "during", "rehearse", "answer", "expect", "within"}:
                self.bad(where, "{name, set, during: {step, set}, rehearse, answer, expect, within}")
                continue
            name = " ".join(str(t.get("name") or f"test {i + 1}").split())[:120]
            where = f"{where} {name}"
            case = {"name": name, "set": self._values(t.get("set") or {}, settable, f"{where}: set"),
                    "rehearse": bool(t.get("rehearse")), "answer": bool(t.get("answer", True))}
            during = t.get("during")
            if during is not None:
                if not isinstance(during, Mapping) or set(during) != {"step", "set"} \
                        or str(during["step"]).lower() not in self.ids:
                    self.bad(where, "during: {step: <id of a step>, set: {...}}")
                else:
                    case["during"] = {"step": str(during["step"]), "set": self._values(
                        during["set"], settable | {"ABORT", "PAUSE", "CONTINUE"}, f"{where}: during")}
            expect = t.get("expect") or {}
            if not isinstance(expect, Mapping) or expect.get("STATE") not in ("DONE", "FAILED", "ABORTED"):
                self.bad(where, "expect: at least STATE: DONE, FAILED or ABORTED")
                continue
            for key in expect:
                if key not in self.pvs and key not in ("STATE", "ROWS", "RESTORED", "STEP"):
                    self.bad(where, f"expect {key}: not a PV of this procedure")
            case["expect"] = {k: self.value_of(k, v, f"{where}: expect") if k in self.pvs and self.pvs[k]["choices"]
                              else v for k, v in expect.items()}
            within = t.get("within", 60)
            if not _is_number(within) or not 0 < within <= 600:
                self.bad(where, "within: seconds, at most 600")
            case["within"] = within
            out.append(case)
        return out

    def _values(self, raw: Any, allowed: set[str], where: str) -> dict:
        if not isinstance(raw, Mapping):
            self.bad(where, "maps PV names to values")
            return {}
        out = {}
        for n, v in raw.items():
            if n not in allowed:
                self.bad(where, f"{n}: not a linked PV or a setting")
            elif n not in self.pvs:
                out[n] = int(bool(v))
            elif self.pvs[n]["choices"]:
                out[n] = self.value_of(n, v, where)
            else:       # may lie outside the limits: that is worth a test
                out[n] = v
        return out


def normalize(description: Mapping[str, Any]) -> dict:
    """Validate the description of a procedure and fill in the defaults; raises ScaffoldError."""
    return _Checker(description).run()


# --- the project ---------------------------------------------------------------------------

def config(d: dict) -> dict:
    """config.yaml, as procedure.py reads it."""
    def pv(p):
        out = {"type": p["type"], "value": p["start"]}
        if p["choices"]:
            out["choices"] = p["choices"]
        if p["limits"]:
            out["low"], out["high"] = p["limits"]
        if p["precision"] is not None:
            out["prec"] = int(p["precision"])
        for key in ("unit", "description"):
            if p[key]:
                out[key] = p[key]
        return out

    def pick(kind, access):
        return {p["name"]: pv(p) for p in d["pvs"] if p["source"]["kind"] == kind and p["access"] in access}
    links = {}
    for p in d["pvs"]:
        if p["source"]["kind"] == "link":
            links[p["name"]] = {"link": p["source"]["link"], "write": p["access"] == "rw",
                                **{k: v for k, v in pv(p).items() if k != "value"}}
    return {"parameters": d["parameters"],
            "procedure": {"version": d["version"], "max_minutes": d["max_minutes"], "pvs": links,
                          "settings": pick("soft", ("rw",)), "results": pick("soft", ("ro",)), "requires": d["requires"],
                          "steps": d["steps"], "restore": d["restore"], "safe": d["safe"]}}


def machine(d: dict) -> dict:
    """What the tests need: the stand-in for the linked PVs, the scenarios and how the run must leave them."""
    links = {p["name"]: {"link": p["source"]["link"], "type": p["type"], "choices": p["choices"], "start": p["start"],
                         "write": p["access"] == "rw"} for p in d["pvs"] if p["source"]["kind"] == "link"}
    return {"links": links, "simulate": d["simulate"], "parameters": d["parameters"], "restore": d["restore"],
            "safe": d["safe"], "settings": {p["name"]: p["start"] for p in d["pvs"]
                                            if p["source"]["kind"] == "soft" and p["access"] == "rw"},
            "results": [p["name"] for p in d["pvs"] if p["source"]["kind"] == "soft" and p["access"] == "ro"],
            "tests": d["tests"]}


def _start_sh() -> str:
    return '''#!/bin/bash
# Rendered by ioc-chart with the softiocs: entry of values.yaml, then run in the
# epik8s-softioc-mng image. The IOC starts idle: only START runs the procedure.
script_dir=$(dirname "$0")
cd $script_dir
echo "Starting {{iocname}}"
echo $$ > /tmp/procedure.pid      # for stop.sh
exec iocmng-run \\
  --module procedure \\
  --class-name Procedure \\
  --config config.yaml \\
  --prefix {{iocprefix}} \\
  --name {{iocname}} \\
  --pva {{pva|default("false")}} \\
  --pvout {{config_dir}}/pvlist.txt \\
  --log-level {{log_level|default("INFO")}}
'''


_STOP_SH = '''#!/bin/bash
# Run by Kubernetes before it ends the pod (stop: in values.yaml). The pod's first process is a shell that does not
# pass on the signal to stop: without this, a run would be cut off and nothing put back.
pid=$(cat /tmp/procedure.pid) || exit 0
kill -TERM "$pid" 2>/dev/null
while kill -0 "$pid" 2>/dev/null; do sleep 0.1; done
'''


def entry(d: dict) -> dict:
    """The softiocs: entry of values.yaml, without what only the beamline knows."""
    return {"name": d["name"], "devgroup": d["devgroup"], "softiocType": "procedure", "module": "procedure",
            "className": "Procedure", "ioc_version": s.IOCMNG_VERSION, "stop": "bash /epics/ioc/config/stop.sh",
            "description": d["description"]}


def plan(d: dict) -> list[dict]:
    """What it does, line by line, for the person who approves it: {kind, n, depth, id, text}.

    ``kind`` is guard (all the time), step, or end; ``text`` has PV names in ** and expressions in backquotes.
    """
    pvs = {p["name"]: p for p in d["pvs"]}

    def value(name, to):
        p = pvs[name]
        if p["choices"] and isinstance(to, int):
            return p["choices"][to]
        return f"{to}{' ' + p['unit'] if p['unit'] and not isinstance(to, str) else ''}"

    def tell(steps, number, depth):
        for i, x in enumerate(steps, 1):
            n, do = f"{number}{i}", x["do"]
            until = f", then wait until `{x['until']}`, at most {x['within']} s" if x.get("until") else ""
            text = {
                "check": lambda: f"Check that `{x['that']}`, else stop: {x['message']}",
                "set": lambda: f"Set **{x['pv']}** (`{pvs[x['pv']]['source']['link']}`) to `{value(x['pv'], x['to'])}`{until}"
                               + ("" if x["verify"] else ", without checking that it took it"),
                "wait": lambda: f"Wait until `{x['until']}`, at most {x['within']} s" if until else f"Wait {x['seconds']} s",
                "measure": lambda: f"Measure {x['pv']}: the mean of {x['samples']} samples, one every {x['every']} s, into {x['into']}",
                "compute": lambda: f"Compute {x['into']} = `{x['value']}`",
                "record": lambda: f"Record a row: {', '.join(x['values'])}",
                "ask": lambda: f"Ask the operator, and wait for CONTINUE: {x['message']}",
                "repeat": lambda: f"Repeat {x['times']} times ({x['as']} = 0, 1, ...):",
            }[do]()
            yield {"kind": "step", "n": n, "depth": depth, "id": x["id"], "do": do,
                   "text": text + (f" (only when `{x['when']}`)" if x.get("when") else "")}
            if do == "repeat":
                yield from tell(x["steps"], n + ".", depth + 1)

    def line(kind, text):
        return {"kind": kind, "n": "", "depth": 0, "id": "", "do": "", "text": text}
    lines = [line("guard", f"Needs all the time: `{g['condition']}`, else it stops: {g['message']}") for g in d["requires"]]
    lines.append(line("guard", f"Fails after {d['max_minutes']:g} minute{'' if d['max_minutes'] == 1 else 's'}, pauses not counted"))
    lines += tell(d["steps"], "", 0)
    if d["safe"]:
        lines.append(line("end", "After a failure or an abort, first set: "
                          + ", ".join(f"{n} to {value(n, v)}" for n, v in d["safe"].items())))
    if d["restore"]:
        lines.append(line("end", f"However it ends, put back: {', '.join(d['restore'])}"))
    left = sorted({x["pv"] for x in _every(d["steps"]) if x["do"] == "set"} - set(d["restore"]))
    if left:
        lines.append(line("end", f"Left as last written: {', '.join(left)}"))
    return lines


def _every(steps):
    for x in steps:
        yield x
        yield from _every(x.get("steps") or [])


def in_words(d: dict) -> list[str]:
    """The plan as text, numbered."""
    return [f"{'   ' * x['depth']}{x['n']}. {x['text']}" if x["n"] else x["text"] for x in plan(d)]


def _readme(d: dict) -> str:
    def rows(kind, access):
        for p in d["pvs"]:
            if p["source"]["kind"] == kind and p["access"] == access:
                limits = f"{p['limits'][0]:g} to {p['limits'][1]:g}" if p["limits"] else ", ".join(p["choices"])
                yield f"| `{p['name']}` | {'`' + p['source']['link'] + '`' if kind == 'link' else p['type']} | {limits} " \
                      f"| {p['unit']} | {p['description']} |"

    def table(title, second, kind, access):
        body = "\n".join(rows(kind, access))
        return f"\n### {title}\n\n| Name | {second} | Allowed | Unit | Description |\n|---|---|---|---|---|\n{body}\n" if body else ""
    plan = "\n".join(f"- {line}" if not line.lstrip()[0].isdigit() else f"{line}" for line in in_words(d))
    more = "".join(f"    {line}\n" for line in s._yaml_dump(
        {k: v for k, v in entry(d).items() if k != "name"}).splitlines()).rstrip()
    prefix = f"BEAMLINE:PROC:{re.sub(r'[^A-Z0-9]', '', d['name'].upper())}"
    return f'''# {d['name']} {d['version']}

{d['description']}. A procedure: a soft IOC with a start and an end, generated by epik8s-pyioc {s.PYIOC_VERSION} from
`description.yaml`. Change the description and generate it again; do not edit the other files.

## What it does

{plan}

{table("It writes", "PV", "link", "rw")}{table("It reads", "PV", "link", "ro")}{table("Settings", "Type", "soft", "rw")}{table("Results", "Type", "soft", "ro")}
## Running it

`<iocprefix>:START` runs it once. A restart of the IOC never does. `ABORT` ends it, `PAUSE` holds it, `CONTINUE` answers
it. With `STEP_BY_STEP` on it waits for `CONTINUE` before every step: use it for the first run on the machine. With
`REHEARSE` on it reads the machine, computes everything and lists its writes in `REPORT`, but writes nothing.

`STATE` is {', '.join(STATES)}; `DETAIL` says why. `RESTORED` is `No`, in alarm, when a PV could not be put back.
It is no substitute for an interlock. A pod that is stopped has 5 seconds to put things back, through `stop.sh`; one that is
killed, or whose node fails, puts nothing back and starts idle again.

## Tests

```sh
pip install 'iocmng>={s.IOCMNG_VERSION}' pytest
pytest tests        # on simulated PVs, on this computer only
```

## Deploy (epik8s)

Tag this version, then add it to the beamline's `softiocs:`. `branch` takes the tag, so that what runs only changes with
this entry:

```yaml
softiocs:
  - name: {d['name']}
    iocprefix: {prefix}
{more}
    gitRepoConfig:
      url: <the repository of the procedures>
      path: {d['name']}
      branch: {d['name']}-{d['version']}
```
'''


_TEST = '''"""{name} on simulated PVs, over real Channel Access on this computer. Generated: change description.yaml."""

import json
from pathlib import Path

import pytest

from rig import Rig

FOLDER = Path(__file__).resolve().parent
MACHINE = json.loads((FOLDER / "machine.json").read_text())


@pytest.fixture(scope="module")
def rig():
    rig = Rig(MACHINE, FOLDER.parent)
    try:
        rig.start()
        yield rig
    finally:
        rig.stop()


def test_it_starts_idle_and_writes_nothing(rig):
    assert rig.stays_idle() == ""


def test_a_rehearsal_writes_nothing(rig):
    assert rig.rehearses() == ""


def test_an_abort_puts_everything_back(rig):
    assert rig.aborts() == ""


@pytest.mark.parametrize("case", MACHINE["tests"], ids=[t["name"] for t in MACHINE["tests"]])
def test_scenario(rig, case):
    assert rig.scenario(case) == ""
'''


def files(d: dict) -> dict:
    import json

    copied = (f"# Copied by epik8s-pyioc {s.PYIOC_VERSION}: do not change it here.\n")
    head = (f"# {d['name']} {d['version']}: {d['description']}.\n"
            "# Generated from description.yaml by epik8s-pyioc and run by procedure.py: do not change it here.\n")
    return {
        "README.md": _readme(d),
        "config.yaml": head + s._yaml_dump(config(d)),
        "procedure.py": copied + (HERE / "procedure.py").read_text(encoding="utf-8"),
        "start.sh.j2": _start_sh(),
        "stop.sh": _STOP_SH,
        "tests/rig.py": copied + (HERE / "rig.py").read_text(encoding="utf-8"),
        "tests/machine.json": json.dumps(machine(d), indent=1) + "\n",
        "tests/test_procedure.py": _TEST.format(name=d["name"]),
    }


def check_files(files: Mapping[str, str]) -> dict:
    import yaml

    errors = []
    for path, text in files.items():
        try:
            if path.endswith(".py"):
                compile(text, path, "exec")
            elif path.endswith(".yaml"):
                yaml.safe_load(text)
        except (SyntaxError, yaml.YAMLError) as exc:
            errors.append(f"{path}: {exc}")
    return {"ok": not errors, "errors": errors, "notes": []}
