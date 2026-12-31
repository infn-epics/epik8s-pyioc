"""Procedures: what a description may not say, and the engine on a rig when things go wrong."""

import contextlib
import functools
import importlib.util
import json
import multiprocessing
from pathlib import Path
import re
import time
import traceback

import pytest
import yaml

from epik8s_pyioc import procedures, scaffold

DOC = Path(scaffold.__file__).parent / "docs" / "procedure.md"
SCAN = yaml.safe_load(re.findall(r"```yaml\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)[0])
# a shutter with a safe state, a lamp that stays, a text, and all steps the scan does not use
SHUTTER = yaml.safe_load("""
name: shutter-test
version: 1.2.0
parameters: {level: 5}
max_minutes: 1
pvs:
  - {name: Shutter, type: bool, choices: [Closed, Open], access: rw, default: Closed, source: {link: "LAB:SHT01:CMD"}}
  - {name: Mode, type: enum, choices: ["Off", Slow, Fast], access: rw, default: Slow, source: {link: "LAB:MOT01:MODE"}}
  - {name: Label, type: string, access: rw, default: before, source: {link: "LAB:RUN:LABEL"}}
  - {name: Kick, type: int, access: rw, limits: [0, 1], source: {link: "LAB:RUN:KICK"}}
  - {name: Light, type: float, default: 0, source: {link: "LAB:PM01:POWER"}}
  - {name: Interlock, type: bool, choices: [Bad, Good], default: Good, source: {link: "LAB:ITL:OK"}}
  - {name: Hold, type: float, access: rw, limits: [0, 60], default: 0.5, source: soft}
  - {name: Extra, type: bool, access: rw, source: soft}
  - {name: Mean, type: float, source: soft}
  - {name: Spread, type: float, source: soft}
  - {name: Turns, type: int, source: soft}
requires: [{condition: Interlock, message: The interlock is bad}]
steps:
  - {id: label, do: set, pv: Label, to: running}
  - {id: kick, do: set, pv: Kick, to: 1, verify: false}
  - {id: mode, do: set, pv: Mode, to: Fast}
  - {id: open, do: set, pv: Shutter, to: Open}
  - {id: light, do: wait, until: "Light > level", within: 3}
  - {id: hold, do: wait, seconds: Hold}
  - {id: measure, do: measure, pv: Light, samples: 3, every: 0.1, into: Mean, spread: Spread}
  - {id: extra, do: compute, into: Turns, value: 7, when: Extra}
  - {id: close, do: set, pv: Shutter, to: Closed}
restore: [Shutter, Mode, Label]
leave: [Kick]
safe: {Shutter: Closed, Mode: "Off"}
simulate: {Light: "10 if Shutter else 0"}
tests:
  - {name: goes well, set: {Hold: 0.2}, expect: {STATE: DONE, Mean: 10, Turns: 0, Mode: Slow, Label: before, Kick: 1}}
  - {name: with the extra, set: {Extra: "On", Hold: 0.2}, expect: {STATE: DONE, Turns: 7}}
  - {name: no light, set: {Light: 0}, expect: {STATE: FAILED, Shutter: Closed, Mode: "Off", Label: before}}
  - {name: interlock bad before, set: {Interlock: Bad}, expect: {STATE: FAILED, Mode: Slow, Kick: 0}}
""")


def errors_of(description, **change):
    with pytest.raises(scaffold.ScaffoldError) as info:
        scaffold.render_project({**description, **change})
    return " ".join(info.value.errors)


def with_step(step, at=0):
    return {"steps": [*SCAN["steps"][:at], step, *SCAN["steps"][at:]]}


# --- the description

@pytest.mark.parametrize("description", [SCAN, SHUTTER], ids=["scan", "shutter"])
def test_a_description_with_steps_becomes_a_procedure(description):
    project = scaffold.render_project(description)
    assert project["kind"] == "procedure" and project["self_check"] == {"ok": True, "errors": [], "notes": []}
    config = yaml.safe_load(project["files"]["config.yaml"])["procedure"]
    assert config["version"] == description["version"] and len(config["steps"]) == len(description["steps"])
    assert f"branch: {description['name']}-{description['version']}" in project["files"]["README.md"]


def test_the_plan_is_told_in_words():
    plan = "\n".join(procedures.in_words(scaffold.normalize(SHUTTER)))
    assert "4. Set **Shutter** (`LAB:SHT01:CMD`) to `Open`" in plan
    assert "first set: Shutter to Closed, Mode to Off" in plan and "(only when `Extra`)" in plan
    assert "Fails after 1 minute, pauses not counted" in plan
    assert plan.endswith("Left as last written: Kick")


def test_every_written_pv_has_limits_and_an_ending():
    free = [{**p, "limits": None} if p["name"] == "Current" else p for p in SCAN["pvs"]]
    assert "needs limits" in errors_of(SCAN, pvs=free)
    assert "put it in restore" in errors_of(SCAN, restore=[])
    assert "either in restore or in leave" in errors_of(SCAN, leave=["Current"])
    assert "outside its limits" in errors_of(SCAN, safe={"Current": 50})
    assert "outside its limits" in errors_of(SCAN, **with_step({"do": "set", "pv": "Current", "to": 6}))
    assert "nobody can tell" in errors_of(SCAN, **with_step({"do": "set", "pv": "Current", "to": 1, "verify": False}))


def test_it_writes_only_what_is_declared():
    assert "access: rw" in errors_of(SCAN, **with_step({"do": "set", "pv": "Vacuum", "to": 1}))
    assert "access: rw" in errors_of(SCAN, **with_step({"do": "set", "pv": "Points", "to": 5}))
    spare = {"name": "Spare", "type": "float", "access": "rw", "limits": [0, 1], "source": {"link": "LAB:X"}}
    assert "no step writes it" in errors_of(SCAN, pvs=[*SCAN["pvs"], spare])
    twin = {**spare, "source": {"link": "LAB:MAG:QUAD01:CURRENT_SP"}}
    assert "linked twice" in errors_of(SCAN, pvs=[*SCAN["pvs"], twin])


def test_yaml_words_for_true_and_false_never_pick_a_wrong_state():
    def shutter_set(pv, to):
        return {**SHUTTER, "steps": [*SHUTTER["steps"], {"id": "last", "do": "set", "pv": pv, "to": to}]}
    assert scaffold.normalize(shutter_set("Mode", False))["steps"][-1]["to"] == 0
    assert "not one of Off, Slow, Fast" in errors_of(shutter_set("Mode", True))
    turned = [{**p, "choices": ["On", "Off"], "default": 0} if p["name"] == "Shutter" else p for p in SHUTTER["pvs"]]
    steps = [{**x, "to": True} if x.get("pv") == "Shutter" else x for x in SHUTTER["steps"]]
    d = scaffold.normalize({**SHUTTER, "pvs": turned, "steps": steps, "safe": {"Shutter": False}, "tests": []})
    assert d["safe"] == {"Shutter": 1} and d["steps"][3]["to"] == 0
    unquoted = [{**p, "choices": [False, "Slow"]} if p["name"] == "Mode" else p for p in SHUTTER["pvs"]]
    assert "between quotes" in errors_of(SHUTTER, pvs=unquoted)


def test_expressions_and_steps_are_checked():
    def check(that):
        return errors_of(SCAN, **with_step({"do": "check", "that": that, "message": "no"}))
    assert "unknown name 'Nothing'" in check("Nothing > 1")
    assert "unknown name 'i'" in check("i > 1")         # only inside its repeat
    assert "cannot be used" in check("open('x')") and "cannot be used" in check("Current.real()")
    assert "not allowed" in check("Current.__class__") and "pow(a, b)" in check("2 ** 3 > 1")
    assert "needs within" in errors_of(SCAN, **with_step({"do": "wait", "until": "Vacuum < 1"}))
    assert "either seconds, or until" in errors_of(SCAN, **with_step({"do": "wait"}))
    assert "do: one of" in errors_of(SCAN, **with_step({"do": "python", "code": "1"}))
    assert "unknown field" in errors_of(SCAN, **with_step({"do": "ask", "message": "x", "shell": "x"}))
    assert "duplicate id" in errors_of(SCAN, **with_step({"id": "scan", "do": "wait", "seconds": 1}))
    assert "every procedure has it" in errors_of(SCAN, pvs=[*SCAN["pvs"], {"name": "START", "type": "bool", "source": "soft"}])
    assert "is not a result" in errors_of(SCAN, **with_step({"do": "compute", "into": "Points", "value": 1}))


# --- the engine: needs iocmng and pyepics, as in the image that runs it

needs_iocs = pytest.mark.skipif(not all(importlib.util.find_spec(m) for m in ("iocmng", "softioc", "epics")),
                                reason="needs iocmng and pyepics")


def on_a_rig(description):
    """The test in a process of its own: libca reads the addresses of its servers only once."""
    def decorate(test):
        def body(folder, answer):
            try:
                with make(folder, description) as rig:
                    test(rig)
                answer.put("")
            except BaseException:
                answer.put(traceback.format_exc())

        @needs_iocs
        @functools.wraps(test, assigned=("__name__", "__doc__"), updated=())
        def alone(tmp_path):
            context = multiprocessing.get_context("fork")
            answer = context.Queue()
            process = context.Process(target=body, args=(tmp_path, answer))
            process.start()
            try:
                wrong = answer.get(timeout=240)
            finally:
                process.kill()
            assert not wrong, wrong
        del alone.__wrapped__       # or pytest takes rig for a fixture
        return alone
    return decorate


@contextlib.contextmanager
def make(tmp_path, description):
    from epik8s_pyioc.rig import Rig
    folder = tmp_path / description["name"]
    scaffold.scaffold(description["name"], folder, description=description)
    rig = Rig(json.loads((folder / "tests" / "machine.json").read_text()), folder)
    try:
        rig.start()
        rig.reset()
        yield rig
    finally:
        rig.stop()


def until(rig, step, timeout=10):
    assert rig.wait(lambda: rig.now.get("STEP") == step, timeout), (rig.now.get("STEP"), rig.now.get("DETAIL"))


@on_a_rig(SHUTTER)
def test_shutter_scenarios(shutter):
    assert [shutter.stays_idle(), shutter.rehearses(), shutter.aborts()] == ["", "", ""]
    for case in shutter.m["tests"]:
        assert shutter.scenario(case) == "", case["name"]


@on_a_rig(SHUTTER)
def test_a_pause_stops_the_clock_but_not_the_guards(shutter):
    shutter.set("Hold", 1.5)
    shutter.begin()
    until(shutter, "hold")
    shutter.set("PAUSE", 1)
    assert shutter.wait(lambda: shutter.state == "PAUSED", 2)
    time.sleep(2.5)
    assert shutter.state == "PAUSED" and shutter.now["STEP"] == "hold"
    shutter.set("PAUSE", 0)
    paused = time.monotonic()
    assert shutter.wait(lambda: shutter.now["STEP"] == "measure", 5) and time.monotonic() - paused > 0.7
    assert shutter.wait(shutter.fresh, 10) and shutter.state == "DONE"

    shutter.reset()
    shutter.set("Hold", 30)
    shutter.begin()
    until(shutter, "hold")
    shutter.set("PAUSE", 1)
    assert shutter.wait(lambda: shutter.state == "PAUSED", 2)
    shutter.set("Interlock", 0)
    assert shutter.wait(shutter.fresh, 10)
    assert shutter.differs({"STATE": "FAILED", "Shutter": 0, "Mode": 0, "RESTORED": 1}) == ""
    assert "The interlock is bad" in shutter.now["DETAIL"]


@on_a_rig(SHUTTER)
def test_start_during_a_run_and_abort_before_it_do_nothing(shutter):
    shutter.set("ABORT", 1)
    shutter.set("Hold", 1)
    shutter.begin()
    until(shutter, "hold")
    shutter.set("START", 1)
    assert shutter.wait(shutter.fresh, 10) and shutter.state == "DONE"
    time.sleep(1.5)
    assert shutter.state == "DONE"      # the second START was not kept for later


@on_a_rig(SHUTTER)
def test_an_ioc_told_to_stop_puts_everything_back(shutter):
    shutter.set("Hold", 30)
    shutter.begin()
    until(shutter, "hold")
    assert shutter.now["Shutter"] == 1
    shutter.procs[1].terminate()
    shutter.procs[1].wait(timeout=20)
    assert shutter.pvs["Shutter"].get(use_monitor=False) == 0 and shutter.pvs["Mode"].get(use_monitor=False) == 0
    assert shutter.pvs["Label"].get(use_monitor=False) == "before"


@on_a_rig(SHUTTER)
def test_a_machine_that_goes_away_is_told_and_not_hidden(shutter):
    shutter.set("Hold", 30)
    shutter.begin()
    until(shutter, "hold")
    shutter.procs[0].kill()
    shutter.procs[0].wait()
    time.sleep(1)
    shutter.over.clear()        # the rig gives up when one of its programs ends: here it goes on
    assert shutter.wait(lambda: shutter.state == "FAILED", 60), shutter.state
    assert shutter.now["RESTORED"] == 0 and shutter.now["DETAIL"].startswith("NOT put back: Shutter, Mode, Label")


@on_a_rig(SHUTTER)
def test_the_report_tells_the_whole_run(shutter):
    shutter.set("Hold", 0.2)
    shutter.begin()
    assert shutter.wait(shutter.fresh, 15)
    report = shutter.report()
    assert report["state"] == "DONE" and report["version"] == "1.2.0" and report["settings"]["Hold"] == 0.2
    assert [(w["step"], w["to"]) for w in report["writes"] if w["name"] == "Shutter"] == [("open", 1), ("close", 0), ("put back", 0)]
    assert report["writes"][0] == {**report["writes"][0], "pv": "LAB:RUN:LABEL", "from": "before", "to": "running"}


@on_a_rig(SCAN)
def test_the_scan_step_by_step(rig):
    rig.set("STEP_BY_STEP", 1)
    rig.begin()
    assert rig.wait(lambda: rig.state == "WAITING", 5) and "Next: range (check)" in rig.now["DETAIL"]
    writes = rig.now["#"]
    for step in ("confirm", "confirm", "move"):         # the question itself waits too
        rig.set("CONTINUE", 1)
        assert rig.wait(lambda: rig.now["STEP"] == step and rig.state == "WAITING", 5)
        time.sleep(0.3)
    assert rig.now["#"] == writes and "Next: move" in rig.now["DETAIL"]
    rig.set("ABORT", 1)
    assert rig.wait(rig.fresh, 5) and rig.state == "ABORTED" and rig.now["#"] == writes


@needs_iocs
def test_a_pv_that_does_not_answer_does_not_keep_the_others_waiting(monkeypatch):
    from epik8s_pyioc import procedure
    p = procedure.Procedure.__new__(procedure.Procedure)
    p.p, p.links = {"safe": {}, "restore": ["A", "B", "C"]}, {n: {"link": n} for n in "ABC"}
    p.touched, p.taken, p.writes, p.overlay, p.rehearsal = ["A", "B", "C"], set(), [], {}, False
    p.before, p.live, p.connected = dict.fromkeys("ABC", 1), dict.fromkeys("AB", 5), {"A": True, "B": True, "C": False}
    p.pvs, p.step = {n: type("Pv", (), {"set": lambda self, v: None})() for n in ("STEP", "STATE")}, ""
    began, done = time.monotonic(), {}

    def put(name, value):
        p.live[name], done[name] = value, time.monotonic() - began
    p._put = put
    monkeypatch.setattr(procedure, "PUT_BACK_TIME", 1.0)
    assert p._put_back("ABORTED") == ["C"]
    assert set(done) == {"A", "B"} and max(done.values()) < 0.5


def test_the_names_of_the_tests_every_procedure_has():
    from epik8s_pyioc.rig import Rig
    assert tuple(name for name, _ in Rig({"links": {}, "tests": []}, Path(".")).tests()) == procedures.ALWAYS
