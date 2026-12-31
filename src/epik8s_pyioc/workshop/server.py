"""The workshop's HTTP server, for the dashboard backend only.

    GET  /healthz                            open
    GET  /guide                              how to write a description, for people and for language models
    POST /check  {description | config,name} the errors, or the generated files and the entries for values.yaml
    POST /bench  {description | config,name} the IOC on a bench: JSON lines until either side closes (bench.py)
    POST /act    {bench, do, ...}            set a value, run the scenarios, stop

Every request but /healthz carries ``X-Workshop-Key``, and ``X-Workshop-User``, whose benches it may touch.

Only descriptions come in, never programs: names and expressions are checked, and the files come from this
package.  A bench still runs with a clean environment, limits, a time limit and its own folder.

Environment: WORKSHOP_KEY (at least 16 characters), WORKSHOP_PORT (8791), WORKSHOP_BIND (127.0.0.1),
WORKSHOP_BENCHES (4 at the same time), WORKSHOP_MINUTES (20 per bench), WORKSHOP_DIR (the temporary folder).
"""

from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import traceback
import uuid

import yaml

from .. import procedures, scaffold, tools
from ..describe import describe
from ..spec import parse_spec

MAX_BODY = 1_000_000
MAX_PVS = 300
REACTIVE = ("mode reactive: it does not act on a value that is already bad when it starts, only on the next change. "
            "Use mode continuous for an interlock.")
KEEP_ENV = ("PATH", "LANG", "PYTHONPATH", "LD_LIBRARY_PATH", "VIRTUAL_ENV")


class Refused(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _plain(value):
    """JSON of a description: YAML may hold dates and the like."""
    return json.loads(json.dumps(value, default=str))


def read_request(body: dict) -> tuple[dict | str, list[str]]:
    """The description of a request, given as such or as an iocmng config.yaml, and what the latter loses."""
    if body.get("config") is not None:
        config = body["config"]
        if isinstance(config, str):
            try:
                config = yaml.safe_load(config)
            except yaml.YAMLError as exc:
                raise Refused(f"config.yaml is not YAML: {exc}") from exc
        if not isinstance(config, dict):
            raise Refused("config.yaml must be a mapping")
        if "procedure" in config:
            raise Refused("This is a procedure: open its description.yaml")
        name = re.sub(r"[^a-z0-9_-]+", "-", str(body.get("name") or "box").lower()).strip("-") or "box"
        found = describe(config, name, str(body.get("about") or ""), str(body.get("devgroup") or ""))
        return found["description"], found["lost"]
    description = body.get("description")
    if isinstance(description, str):
        try:
            description = yaml.safe_load(description)
        except yaml.YAMLError as exc:
            raise Refused(f"The description is not YAML: {exc}") from exc
    if not isinstance(description, dict):
        raise Refused("Give a description, or the config.yaml of a box")
    return description, []


def check(body: dict) -> dict:
    description, lost = read_request(body)
    out = {"ok": False, "description": _plain(description), "lost": lost, "errors": []}
    try:
        project = scaffold.render_project(description)
    except scaffold.ScaffoldError as exc:
        return {**out, "errors": exc.errors}
    d = project["description"]
    if len(d["pvs"]) > MAX_PVS:
        return {**out, "errors": [f"pvs: at most {MAX_PVS} here"]}
    out.update(ok=project["self_check"]["ok"], errors=project["self_check"]["errors"], kind=project["kind"],
               files=project["files"], tests=d["tests"], notes=project["self_check"]["notes"],
               warnings=[REACTIVE] if d["kind"] == "box" and d["mode"] == "reactive" else [],
               normalized=_plain({k: d[k] for k in ("name", "description", "devgroup", "mode", "interval", "parameters",
                                                    "pvs", "rules", "rule_defaults", "multiple", "image", "version", "requires",
                                                    "steps", "restore", "safe", "max_minutes") if k in d}))
    if project["kind"] == "device":
        spec = parse_spec(yaml.safe_load(project["files"][f"src/{d['package']}/pyioc.yaml"]))
        out["defaults"] = _plain(tools.ioc_defaults(spec))
    elif project["kind"] == "procedure":
        out["entry"], out["plan"] = procedures.entry(d), procedures.plan(d)
        for p in out["normalized"]["pvs"]:
            del p["start"]      # NaN for a result: not JSON
        # the bench runs these three before the scenarios
        out["tests"] = [{"name": name, "auto": True} for name in procedures.ALWAYS] + d["tests"]
    else:
        module, cls = scaffold._box_module(d)
        out["entry"] = {"name": d["name"], "devgroup": d["devgroup"], "module": module, "className": cls,
                        "description": d["description"]}
    # the description as a file of the project, so that the box can be opened again without loss
    out["files"]["description.yaml"] = scaffold._yaml_dump(out["description"])
    return out


def _limits() -> None:
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (20_000_000, 20_000_000))
    resource.setrlimit(resource.RLIMIT_CPU, (900, 900))


class Bench:
    def __init__(self, user: str, body: dict, root: str | None):
        description, self.lost = read_request(body)
        try:
            project = scaffold.render_project(description)
        except scaffold.ScaffoldError as exc:
            raise Refused("; ".join(exc.errors)) from exc
        d = project["description"]
        if len(d["pvs"]) > MAX_PVS:
            raise Refused(f"At most {MAX_PVS} PVs here")
        self.id, self.user, self.lock = str(uuid.uuid4()), user, threading.Lock()
        self.folder = Path(tempfile.mkdtemp(prefix="bench-", dir=root))
        for name, text in project["files"].items():
            path = self.folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        (self.folder / "bench.json").write_text(json.dumps(d, default=str))
        env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
        env.update(HOME=str(self.folder), TMPDIR=str(self.folder), PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
        self.proc = subprocess.Popen([sys.executable, "-m", "epik8s_pyioc.workshop.bench"], cwd=self.folder, env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                     start_new_session=True, preexec_fn=_limits)

    def send(self, message: dict) -> None:
        with self.lock:
            try:
                self.proc.stdin.write(json.dumps(message) + "\n")
                self.proc.stdin.flush()
            except (BrokenPipeError, ValueError, OSError):
                raise Refused("That bench has ended", 404) from None

    def end(self) -> None:
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        self.proc.wait()
        shutil.rmtree(self.folder, ignore_errors=True)


class Workshop(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, key: str, benches: int = 4, minutes: float = 20, root: str | None = None):
        super().__init__(address, Handler)
        self.key, self.max, self.seconds, self.root = key, benches, minutes * 60, root
        self.benches: dict[str, Bench | None] = {}      # by user: one each
        self.guard = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server: Workshop
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *_):
        pass

    def _json(self, status: int, body) -> None:
        data = json.dumps(body, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if not 0 < size <= MAX_BODY:
            self.close_connection = True
            raise Refused("The request is empty or too large", 413)
        try:
            body = json.loads(self.rfile.read(size))
        except ValueError:
            raise Refused("The request is not JSON") from None
        if not isinstance(body, dict):
            raise Refused("The request is not a JSON object")
        return body

    def _handle(self, routes: dict) -> None:
        if self.path == "/healthz":
            return self._json(200, {"ok": True})
        try:
            if not hmac.compare_digest((self.headers.get("X-Workshop-Key") or "").encode(), self.server.key.encode()):
                self.close_connection = True
                raise Refused("Not allowed", 401)
            action = routes.get(self.path)
            if action is None:
                self.close_connection = True
                raise Refused("Not found", 404)
            action()
        except Refused as exc:
            self._json(exc.status, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:    # a fault of the workshop, told as such
            traceback.print_exc()
            self.close_connection = True
            self._json(500, {"error": f"The workshop failed: {type(exc).__name__}: {exc}"})

    def do_GET(self):
        self._handle({"/guide": self._guide})

    def do_POST(self):
        self._handle({"/check": lambda: self._json(200, check(self._body())), "/bench": self._bench, "/act": self._act})

    @property
    def user(self) -> str:
        return self.headers.get("X-Workshop-User") or "-"

    def _guide(self) -> None:
        text, procedure = ((Path(scaffold.__file__).parent / "docs" / f"{n}.md").read_text(encoding="utf-8")
                           for n in ("description", "procedure"))
        self._json(200, {"text": text, "procedure": procedure, "version": scaffold.PYIOC_VERSION, "iocmng": scaffold.IOCMNG_VERSION,
                         "functions": sorted(scaffold.FUNCTIONS), "benches": self.server.max})

    def _act(self) -> None:
        body = self._body()
        bench = self.server.benches.get(self.user)
        if bench is None or bench.id != body.get("bench"):
            raise Refused("That bench has ended", 404)
        bench.send({k: body.get(k) for k in ("do", "name", "value") if k in body})
        self._json(200, {"ok": True})

    def _bench(self) -> None:
        body, server, user = self._body(), self.server, self.user
        with server.guard:
            old = server.benches.pop(user, None)
        if old:
            old.end()   # its stream closes, and only removes itself
        with server.guard:
            if len(server.benches) >= server.max or user in server.benches:
                raise Refused("All benches are in use. Try again in a few minutes", 429)
            server.benches[user] = None      # keeps the place while the process starts
        bench = None
        try:
            bench = Bench(user, body, server.root)
            with server.guard:
                server.benches[user] = bench
            self._stream(bench)
        finally:
            with server.guard:
                if server.benches.get(user) is bench:
                    del server.benches[user]
            if bench:
                bench.end()

    def _stream(self, bench: Bench) -> None:
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        write = threading.Lock()

        def send(line: str) -> None:
            with write:
                self.wfile.write(line.encode())
                self.wfile.flush()
        over = threading.Event()

        def beat():     # notices a browser that went away, and ends a bench that was forgotten
            waited = 0
            while not over.wait(10):
                waited += 10
                try:
                    if waited >= self.server.seconds:
                        send(json.dumps({"t": "end", "why": f"A bench runs for {self.server.seconds / 60:g} minutes"}) + "\n")
                        break
                    send('{"t":"beat"}\n')
                except OSError:
                    break
            if not over.is_set():
                bench.end()
        threading.Thread(target=beat, daemon=True).start()
        try:
            send(json.dumps({"t": "bench", "id": bench.id, "lost": bench.lost}) + "\n")
            for line in bench.proc.stdout:
                send(line)
        except OSError:
            pass
        finally:
            over.set()


def main() -> int:
    key = os.environ.pop("WORKSHOP_KEY", "")
    if len(key) < 16:
        print("WORKSHOP_KEY needs at least 16 characters", file=sys.stderr)
        return 2
    address = (os.environ.get("WORKSHOP_BIND", "127.0.0.1"), int(os.environ.get("WORKSHOP_PORT", "8791")))
    server = Workshop(address, key, int(os.environ.get("WORKSHOP_BENCHES", "4")),
                      float(os.environ.get("WORKSHOP_MINUTES", "20")), os.environ.get("WORKSHOP_DIR"))
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    print(f"Workshop on port {address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    for bench in [b for b in server.benches.values() if b]:
        bench.end()
    return 0
