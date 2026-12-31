"""Descriptions with scenarios, configurations read back into descriptions, and the workshop server."""

import importlib.util
import json
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest
import yaml

from epik8s_pyioc import scaffold, simulate
from epik8s_pyioc.describe import describe
from epik8s_pyioc.workshop import bench, server as workshop

DOC = Path(scaffold.__file__).parent / "docs" / "description.md"
BOX, DEVICE = (yaml.safe_load(block) for block in re.findall(r"```yaml\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S))
# as written by hand at a beamline
HAND_WRITTEN = yaml.safe_load("""
parameters: {mode: continuous, interval: 2.0, timeout: 1.0, pva: false}
arguments:
  inputs:
    BUSY: {type: int, value: 0, link: "LAB:MOT:M1:BUSY", trigger: true}
    CHILLER: {type: int, value: 0, link: "LAB:CHL:STATUS:RUN", link_mode: monitor}
  outputs:
    MOVING: {type: bool, value: 0, znam: Stopped, onam: Moving, latch: true, latch_dir: any, alarm_on: MAJOR}
    SHUTTER: {type: int, value: 1, link: "LAB:SHT:SH1_SP"}
rule_defaults: {MOVING: 0}
rules:
  - {id: MOVES, condition: "BUSY == 1 or CHILLER == 0", tolerance: 60, message: closed, message_pv: MESSAGE,
     outputs: {MOVING: 1}, actuators: {SHUTTER: 0}}
""")


def errors_of(description, **change):
    with pytest.raises(scaffold.ScaffoldError) as info:
        scaffold.render_project({**description, **change})
    return " ".join(info.value.errors)


@pytest.mark.parametrize("description, kind", [(BOX, "box"), (DEVICE, "device")])
def test_documented_examples_become_projects_with_their_scenarios(description, kind):
    project = scaffold.render_project(description)
    assert project["kind"] == kind and project["self_check"]["ok"], project["self_check"]
    test = project["files"]["tests/test_box.py" if kind == "box" else "tests/test_ioc.py"]
    compile(test, "test", "exec")
    assert "SCENARIOS = [" in test and description["tests"][-1]["name"] in test


def test_scenarios_are_checked():
    def wrong(**test):
        return errors_of(BOX, tests=[{"name": "t", "set": {}, "expect": {"Tripped": "OK"}, **test}])
    assert "not a PV" in wrong(set={"Nothing": 1})
    assert "computed" in wrong(set={"Margin": 1})
    assert "computed" in wrong(set={"Tripped": 1})
    assert "not one of OK, TRIPPED" in wrong(expect={"Tripped": "BROKEN"})
    assert "expect is required" in wrong(expect={})
    assert "at most 600" in wrong(within=9999)
    assert "unknown field" in wrong(after=3)
    within = scaffold.normalize(BOX)["tests"][0]["within"]
    assert within == 15      # the longest tolerance and ten seconds


def test_a_target_is_written_only():
    pv = {"name": "Shutter", "type": "int", "source": {"target": "LAB:SHT:SH1_SP"}}
    rule = {"id": "R", "condition": "Pressure > 1", "actuators": {"Shutter": 0}}
    config = yaml.safe_load(scaffold.render_project({**BOX, "pvs": [*BOX["pvs"], pv], "rules": [rule]})["files"]["config.yaml"])
    assert config["arguments"]["outputs"]["Shutter"]["link"] == "LAB:SHT:SH1_SP"
    assert "Shutter is a target PV" in errors_of(BOX, pvs=[*BOX["pvs"], pv], rules=[{**rule, "condition": "Shutter == 1"}])


def meaning(config):
    plugin_spec = pytest.importorskip("iocmng.core.plugin_spec")
    spec = plugin_spec.PluginSpec.from_config(config)
    def pvs(side):
        return {n: {k: getattr(p, k) for k in ("type", "value", "link", "link_mode", "poll_rate", "trigger", "buffer_size",
                                               "latch", "latch_dir", "alarm_on", "znam", "onam", "unit", "choices")}
                for n, p in side.items()}
    return (pvs(spec.inputs), pvs(spec.outputs), [r.to_dict() for r in spec.rules], dict(spec.rule_defaults),
            [t.to_dict() for t in spec.transforms], dict(spec.parameters))


@pytest.mark.parametrize("config", [HAND_WRITTEN, yaml.safe_load(scaffold.render_project(BOX)["files"]["config.yaml"])],
                         ids=["hand written", "generated"])
def test_a_configuration_read_back_means_the_same(config):
    found = describe(config, "again")
    assert found["lost"] == []
    again = yaml.safe_load(scaffold.render_project(found["description"])["files"]["config.yaml"])
    assert meaning(again) == meaning(config)


def test_what_a_description_cannot_say_is_told():
    found = describe({"parameters": {"mode": "triggered", "table": [1, 2]}, "extra": 1,
                      "arguments": {"inputs": {"A": {"type": "float", "link": "pva://X:Y", "colour": "red"}}},
                      "rules": [{"id": "R", "condition": "A > 1", "priority": 3}]}, "x")
    text = " ".join(found["lost"])
    for word in ("triggered", "table", "extra", "pva://X:Y", "colour", "priority"):
        assert word in text


def test_simulated_values_follow_the_file(tmp_path):
    values = simulate.Values(tmp_path / "v.json")
    assert values() == {}
    simulate.write(tmp_path / "v.json", {"P": 4})
    assert values() == {"P": 4}
    (tmp_path / "v.json").write_text("{half")
    assert values() == {"P": 4}


# --- the server

@pytest.fixture
def ask(tmp_path):
    server = workshop.Workshop(("127.0.0.1", 0), "a-key-for-the-tests", benches=1, root=str(tmp_path))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(path, body=None, key="a-key-for-the-tests", user="anna", stream=False):
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}",
                                         None if body is None else json.dumps(body).encode(),
                                         {"X-Workshop-Key": key, "X-Workshop-User": user})
        try:
            answer = urllib.request.urlopen(request, timeout=90)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())
        return answer.status, answer if stream else json.loads(answer.read())
    yield call
    server.shutdown()
    for bench in [b for b in server.benches.values() if b]:
        bench.end()
    server.server_close()


def test_only_the_holder_of_the_key_gets_in(ask):
    assert ask("/healthz", key="")[0] == 200
    for path, body in (("/guide", None), ("/check", {"description": BOX}), ("/bench", {"description": BOX}), ("/act", {})):
        assert ask(path, body, key="wrong")[0] == 401
    assert ask("/nothing")[0] == 404


def test_check_gives_files_and_entries_or_every_error(ask):
    status, box = ask("/check", {"description": BOX})
    assert status == 200 and box["ok"] and box["entry"]["className"] == "DeclarativeTask"
    assert yaml.safe_load(box["files"]["description.yaml"]) == BOX
    assert ask("/check", {"description": yaml.safe_dump(DEVICE)})[1]["defaults"]["start"] == "pyioc-run"
    bad = ask("/check", {"description": {"name": "Bad Name", "pvs": [{"name": "1"}]}})[1]
    assert not bad["ok"] and len(bad["errors"]) >= 2 and "files" not in bad
    read = ask("/check", {"config": yaml.safe_dump(HAND_WRITTEN), "name": "Hand Written"})[1]
    assert read["ok"] and read["lost"] == [] and read["description"]["name"] == "hand-written"
    assert ask("/check", {"description": "a: [b"})[0] == 400
    assert ask("/check", {})[0] == 400


def test_a_description_cannot_name_a_program(ask):
    for change in ({"parameters": {"driver": "os:system"}}, {"parameters": {"driver_args": "x"}},
                   {"pvs": [{"name": "X", "source": {"expr": "__import__('os').system('id')"}}]}):
        answer = ask("/check", {"description": {**BOX, **change}})[1]
        assert not answer["ok"], change


needs_ioc = pytest.mark.skipif(not all(importlib.util.find_spec(m) for m in ("softioc", "epics", "iocmng")),
                               reason="needs iocmng and pyepics")


@needs_ioc
@pytest.mark.parametrize("description", [BOX, DEVICE], ids=["box", "device"])
def test_a_bench_runs_the_ioc_and_its_scenarios(ask, tmp_path, description):
    status, stream = ask("/bench", {"description": description}, stream=True)
    assert status == 200
    bench, results, refused = json.loads(stream.readline())["id"], [], None
    assert ask("/bench", {"description": description}, user="ben")[0] == 429       # one bench in this test
    assert ask("/act", {"bench": bench, "do": "test"}, user="ben")[0] == 404       # and it is Anna's
    for line in stream:
        message = json.loads(line)
        if message["t"] == "ready":
            ask("/act", {"bench": bench, "do": "set", "name": "STATUS", "value": 1})
            ask("/act", {"bench": bench, "do": "test"})
        elif message["t"] == "refused":
            refused = message["name"]
        elif message["t"] == "test" and message["state"] != "running":
            results.append((message["state"], message["why"]))
        elif message["t"] in ("tested", "end"):
            break
    assert refused == "STATUS"
    assert results == [("passed", "")] * len(description["tests"])
    ask("/act", {"bench": bench, "do": "stop"})
    for _ in stream:
        pass
    for _ in range(50):
        if not list(tmp_path.iterdir()):
            break
        threading.Event().wait(0.1)
    assert not list(tmp_path.iterdir())     # nothing is left behind


def test_a_result_that_is_only_passed_through_does_not_count():
    """Outputs are set one after the other, so for a moment the PVs show a mix of before and after."""
    fake = SimpleNamespace(over=threading.Event())
    fake._wait = lambda predicate, timeout: bench.Bench._wait(fake, predicate, timeout)
    began = time.monotonic()
    after = lambda a, b=99: lambda: a <= time.monotonic() - began < b
    assert not bench.Bench._settles(fake, after(0.1, 0.4), began + 1.5)
    began = time.monotonic()
    assert bench.Bench._settles(fake, after(0.3), began + 2)


@needs_ioc
def test_a_failing_scenario_says_what_happened(ask):
    wrong = {**BOX, "tests": [{"name": "wrong", "set": {"Pressure": 5e-7}, "expect": {"Tripped": "OK", "Valve": "Closed"}, "within": 7}]}
    _, stream = ask("/bench", {"description": wrong}, stream=True)
    bench = json.loads(stream.readline())["id"]
    for line in stream:
        message = json.loads(line)
        if message["t"] == "ready":
            ask("/act", {"bench": bench, "do": "test"})
        if message["t"] == "test" and message["state"] != "running":
            break
    assert message["state"] == "failed" and "Tripped is TRIPPED, expected OK" in message["why"]


@needs_ioc
def test_a_box_acts_on_a_fault_that_was_there_before_it_started(ask):
    faulty = [{**p, "default": 5e-7} if p["name"] == "Pressure" else p for p in BOX["pvs"]]
    _, stream = ask("/bench", {"description": {**BOX, "pvs": faulty, "tests": []}}, stream=True)
    run = json.loads(stream.readline())["id"]
    limit = threading.Timer(30, lambda: ask("/act", {"bench": run, "do": "stop"}))
    limit.start()
    seen = None
    for line in stream:
        message = json.loads(line)
        if message["t"] == "pv" and message["name"] == "Tripped" and message["text"] == "TRIPPED":
            seen = message
            break
    limit.cancel()
    ask("/act", {"bench": run, "do": "stop"})
    assert seen, "it did not trip"
    _, warned = ask("/check", {"description": {**BOX, "mode": "reactive"}})
    assert "already bad" in warned["warnings"][0]


SCAN = yaml.safe_load(re.findall(r"```yaml\n(.*?)```", DOC.with_name("procedure.md").read_text(encoding="utf-8"), re.S)[0])


def test_check_of_a_procedure(ask):
    _, scan = ask("/check", {"description": SCAN})
    json.dumps(scan, allow_nan=False)       # a browser refuses NaN
    assert scan["ok"] and scan["kind"] == "procedure" and scan["entry"]["stop"].endswith("stop.sh")
    assert yaml.safe_load(scan["files"]["description.yaml"]) == SCAN
    assert [t.get("auto") for t in scan["tests"][:4]] == [True] * 3 + [None] and [x["id"] for x in scan["plan"] if x["depth"]] == ["move", "settle", "camera", "point"]
    status, refused = ask("/check", {"config": scan["files"]["config.yaml"], "name": "scan"})
    assert status == 400 and "description.yaml" in refused["error"]
    assert "# The description of a procedure" in ask("/guide")[1]["procedure"]


@needs_ioc
def test_a_procedure_on_the_bench(ask):
    description = {**SCAN, "tests": SCAN["tests"][1:2]}
    _, stream = ask("/bench", {"description": description}, stream=True)
    bench, results, seen, refused = json.loads(stream.readline())["id"], [], [], None
    limit = threading.Timer(120, lambda: ask("/act", {"bench": bench, "do": "stop"}))
    limit.start()
    for line in stream:
        message = json.loads(line)
        if message["t"] == "ready":
            ask("/act", {"bench": bench, "do": "set", "name": "Best", "value": 1})
            ask("/act", {"bench": bench, "do": "test"})
        elif message["t"] == "refused":
            refused = message["name"]
        elif message["t"] == "test" and message["state"] != "running":
            results.append((message["state"], message["why"]))
        elif message["t"] == "tested":
            ask("/act", {"bench": bench, "do": "set", "name": "START", "value": 1})
            results.append((message["passed"], message["of"]))
        elif message["t"] == "pv" and message["name"] == "STATE" and len(results) == 5:
            seen.append(message["text"])
            if message["text"] == "WAITING":
                ask("/act", {"bench": bench, "do": "set", "name": "ABORT", "value": 1})
            if message["text"] == "ABORTED":
                break
        elif message["t"] == "end":
            break
    limit.cancel()
    ask("/act", {"bench": bench, "do": "stop"})
    assert refused == "Best" and results == [("passed", "")] * 4 + [(4, 4)]
    assert "WAITING" in seen and seen[-1] == "ABORTED"
