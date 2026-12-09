"""PV list dump, as ibek IOCs do with ``dbl("*") > {{config_dir}}/pvlist.txt``.

The channelfinder feeder reads ``<config share>/<iocname>/pvlist.txt``: with the
beamline's NFS ``config`` mount, ioc-chart sets ``config_dir`` to that directory.
``pyioc-run`` wraps pythonSoftIOC's ``iocInit`` so that every IOC built on it
writes the list once the database is running, with no code in the IOC itself.

Where the list goes (top-level key of the IOC entry):

- ``pvlist: <path>``  that file;
- ``pvlist: false``   no list;
- no ``pvlist`` key   ``$PYIOC_PVLIST``, else ``<config_dir>/pvlist.txt``, else no list.

A failure to write is reported and never stops the IOC.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Iterable, Mapping

FILENAME = "pvlist.txt"
_RECORD_RE = re.compile(r'^\s*record\s*\(\s*[^,]+,\s*"([^"]+)"', re.MULTILINE)
_OFF = {"", "0", "false", "no", "off", "none"}


def pvlist_path(raw: Mapping[str, Any]) -> Path | None:
    """The file the PV list goes to, or None for no list."""
    if "pvlist" in raw:
        value = raw.get("pvlist")
        if value is None or value is False or str(value).strip().lower() in _OFF:
            return None
        if value is True:
            return _in_config_dir(raw)
        return Path(str(value))
    env = os.environ.get("PYIOC_PVLIST")
    if env is not None:
        return None if env.strip().lower() in _OFF else Path(env)
    return _in_config_dir(raw)


def _in_config_dir(raw: Mapping[str, Any]) -> Path | None:
    config_dir = raw.get("config_dir")
    return Path(str(config_dir)) / FILENAME if config_dir else None


def write_pvlist(path: str | os.PathLike, names: Iterable[str]) -> int:
    """Write the sorted, unique names one per line, atomically; return how many."""
    path = Path(path)
    unique = sorted({str(n) for n in names if n})
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            out.write("".join(f"{name}\n" for name in unique))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)      # the feeder never reads a partial file
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return len(unique)


def softioc_record_names() -> list[str]:
    """Names of every record created with pythonSoftIOC's builder (device and plain records)."""
    names: set[str] = set()
    try:
        from softioc.device_core import LookupRecordList
        names.update(name for name, _ in LookupRecordList())
    except ImportError:
        pass
    try:                                   # plain records (builder.records.*) too
        import io
        from epicsdbbuilder.recordset import recordset
        text = io.StringIO()
        recordset.Print(text, False)
        names.update(_RECORD_RE.findall(text.getvalue()))
    except (ImportError, AttributeError):
        pass
    return sorted(names)


def dump(path: Path | None, names: Iterable[str] | None = None) -> int | None:
    """Write the list to ``path`` (default names: the softioc records); report, never raise."""
    if path is None:
        return None
    try:
        count = write_pvlist(path, softioc_record_names() if names is None else names)
    except Exception as exc:  # noqa: BLE001 - a missing list must not stop the IOC
        print(f"pyioc-run: warning: cannot write the PV list {path}: {exc}", file=sys.stderr)
        return None
    print(f"pyioc-run: wrote {count} PVs to {path}", file=sys.stderr)
    return count


def install_softioc_hook(path: Path | None) -> bool:
    """Make ``softioc.iocInit`` write the PV list after it returns. False if not applicable."""
    if path is None:
        return False
    try:
        from softioc import softioc
    except ImportError:
        return False
    original = softioc.iocInit
    if getattr(original, "_pyioc_pvlist", False):
        return True

    def iocInit(*args, **kwargs):
        result = original(*args, **kwargs)
        dump(path)
        return result

    iocInit._pyioc_pvlist = True
    iocInit.__doc__ = original.__doc__
    softioc.iocInit = iocInit
    try:                                   # `from softioc import iocInit` callers
        import softioc as package
        if getattr(package, "iocInit", None) is original:
            package.iocInit = iocInit
    except ImportError:
        pass
    return True
