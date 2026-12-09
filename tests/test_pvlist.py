import os
import subprocess
import sys
import textwrap

import pytest
import yaml

from epik8s_pyioc import pvlist


def test_path_selection(tmp_path, monkeypatch):
    monkeypatch.delenv("PYIOC_PVLIST", raising=False)
    assert pvlist.pvlist_path({}) is None
    assert pvlist.pvlist_path({"config_dir": "/nfs/config/ioc1"}) == pvlist.Path("/nfs/config/ioc1/pvlist.txt")
    assert pvlist.pvlist_path({"config_dir": "/c", "pvlist": "/x/pvs.txt"}) == pvlist.Path("/x/pvs.txt")
    assert pvlist.pvlist_path({"config_dir": "/c", "pvlist": True}) == pvlist.Path("/c/pvlist.txt")
    for off in (False, None, "", "false", "no"):
        assert pvlist.pvlist_path({"config_dir": "/c", "pvlist": off}) is None
    monkeypatch.setenv("PYIOC_PVLIST", str(tmp_path / "env.txt"))
    assert pvlist.pvlist_path({"config_dir": "/c"}) == tmp_path / "env.txt"
    monkeypatch.setenv("PYIOC_PVLIST", "off")
    assert pvlist.pvlist_path({"config_dir": "/c"}) is None


def test_write_is_sorted_unique_and_atomic(tmp_path):
    path = tmp_path / "sub" / "pvlist.txt"
    assert pvlist.write_pvlist(path, ["B:2", "A:1", "B:2", ""]) == 2
    assert path.read_text() == "A:1\nB:2\n"
    assert [p.name for p in path.parent.iterdir()] == ["pvlist.txt"]


def test_dump_failure_does_not_raise(tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("")
    assert pvlist.dump(blocker / "pvlist.txt", ["A"]) is None
    assert "cannot write the PV list" in capsys.readouterr().err
    assert pvlist.dump(None, ["A"]) is None


def test_pyioc_run_dumps_softioc_records(tmp_path):
    pytest.importorskip("softioc")
    package = tmp_path / "pvdemo"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "ioc.py").write_text(textwrap.dedent("""
        from softioc import asyncio_dispatcher, builder, softioc

        def run(instance):
            builder.SetDeviceName(instance.iocprefix)
            builder.aIn("X")
            builder.stringOut("NAME")
            builder.records.calc("PLAIN", CALC="1")   # plain record, not device support
            builder.LoadDatabase()
            softioc.iocInit(asyncio_dispatcher.AsyncioDispatcher())
            return 0
        """))
    spec = tmp_path / "pyioc.yaml"
    spec.write_text(yaml.safe_dump({"pyioc": 1, "name": "pvdemo", "entrypoint": "pvdemo.ioc:run"}))
    config_dir = tmp_path / "config" / "pvdemo"
    config = tmp_path / "iocconfig.yaml"
    config.write_text(yaml.safe_dump({"iocname": "pvdemo", "iocprefix": "T:PV", "devtype": "pvdemo",
                                      "config_dir": str(config_dir)}))
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "EPICS_CA_SERVER_PORT": "59064",
           "EPICS_CAS_INTF_ADDR_LIST": "127.0.0.1"}
    env.pop("PYIOC_PVLIST", None)
    result = subprocess.run([sys.executable, "-m", "epik8s_pyioc.runner", str(config), "--spec", str(spec)],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert (config_dir / "pvlist.txt").read_text().split() == ["T:PV:NAME", "T:PV:PLAIN", "T:PV:X"]
