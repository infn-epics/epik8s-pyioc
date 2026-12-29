"""Run an IOC on iocmng's simulator with readings that a test can set.

``python -m epik8s_pyioc.simulate example.yaml`` is ``pyioc-run example.yaml`` where the simulated
device returns the values of a JSON file, ``{"Pressure": 4}``, for the PVs it names (on every device of
the IOC).  ``$PYIOC_SIM_VALUES`` is its path.  The file is read again when it changes, so a test writes
it and waits for the PV to follow.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

ENV = "PYIOC_SIM_VALUES"


class Values:
    """The JSON file, read again when it changed; an unreadable file keeps the last values."""

    def __init__(self, path: str | os.PathLike):
        self.path, self._stamp, self._data = Path(path), None, {}

    def __call__(self) -> dict:
        try:
            stat = self.path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
            if stamp != self._stamp:
                data = json.loads(self.path.read_text())
                self._data, self._stamp = data if isinstance(data, dict) else {}, stamp
        except (OSError, ValueError):
            pass
        return self._data


def write(path: str | os.PathLike, values: dict) -> None:
    """Replace the file in one step: the IOC never reads half of it."""
    path = Path(path)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(values))
    temporary.replace(path)


def install(path: str | os.PathLike) -> None:
    from iocmng.core.driver import SimulatedDriver

    values, plain_read = Values(path), SimulatedDriver.read

    def read(self, names):
        out = plain_read(self, names)
        for name, value in values().items():
            if name in out:
                spec = self.specs.get(name)
                if isinstance(value, str) and spec is not None and spec.type in ("enum", "bool"):
                    states = list(spec.choices) or [spec.znam, spec.onam]
                    value = states.index(value) if value in states else 0
                # what an operator wrote since stays, like on a device
                if getattr(self, "_set_from_file", {}).get(name) != value:
                    self.__dict__.setdefault("_set_from_file", {})[name] = value
                    self.values[name] = value
                out[name] = self.values[name]
        return out

    SimulatedDriver.read = read


def main(argv: list[str] | None = None) -> int:
    from .runner import main_run

    if os.environ.get(ENV):
        install(os.environ[ENV])
    return main_run(argv)


if __name__ == "__main__":
    sys.exit(main())
