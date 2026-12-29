"""An existing iocmng ``config.yaml`` read back into the description it could have come from.

``pyioc init`` turns a description into a box; this is the way back, for boxes written by hand or by
older tools, so that they can be shown, changed and tested like generated ones.  What a description
cannot say is listed in ``lost``: such a box can be looked at, but writing it again would change it.
"""

from __future__ import annotations

from typing import Any, Mapping

from .scaffold import LATCH_DIRS, LINK_MODES, MODES

_PV_KEYS = {"type", "value", "unit", "prec", "low", "high", "znam", "onam", "link", "link_mode", "poll_rate", "trigger",
            "buffer_size", "latch", "latch_dir", "alarm_on", "choices", "description", "source", "access", "length"}
_RULE_KEYS = ("id", "condition", "tolerance", "message", "message_pv", "outputs", "actuators")
_TOP = {"parameters", "arguments", "pvs", "transforms", "rules", "rule_defaults", "prefix"}


def _map(value: Any) -> dict:
    return dict(value) if isinstance(value, Mapping) else {}


def describe(config: Mapping[str, Any], name: str, description: str = "", devgroup: str = "") -> dict:
    """``{"description": {...}, "lost": [...]}`` of an iocmng configuration."""
    config, lost = _map(config), []
    for key in sorted(set(config) - _TOP):
        lost.append(f"{key}: not part of a description")
    if config.get("prefix"):
        lost.append("prefix: comes from the softiocs entry")
    parameters = _map(config.get("parameters"))
    mode = str(parameters.pop("mode", "continuous"))
    if mode not in MODES:
        lost.append(f"mode {mode}: only {' and '.join(MODES)} can be described")
    out: dict = {"name": name}
    if description:
        out["description"] = " ".join(str(description).split())
    if devgroup:
        out["devgroup"] = devgroup
    out["mode"] = mode
    if parameters.get("interval") is not None:
        out["interval"] = parameters["interval"]
    parameters.pop("interval", None)
    for key in list(parameters):
        if not isinstance(parameters[key], (int, float, str, bool)):
            lost.append(f"parameters.{key}: not a number, a string or a bool")
            del parameters[key]
    if parameters:
        out["parameters"] = parameters

    transforms = {}
    for raw in config.get("transforms") or []:
        raw = _map(raw)
        transforms[str(raw.get("output"))] = str(raw.get("expression") or "")
    arguments = _map(config.get("arguments")) or _map(config.get("pvs"))
    pvs = {}
    for direction in ("inputs", "outputs"):
        for pv_name, raw in _map(arguments.get(direction)).items():
            pvs[str(pv_name)] = _pv(str(pv_name), _map(raw), direction, transforms, mode, lost)
    for target in transforms:
        if target not in pvs:
            lost.append(f"transform {target}: its PV is not declared")
    # iocmng evaluates the transforms in their order, which is the order of the expression PVs here
    ordered = [p for n, p in pvs.items() if n not in transforms] + [pvs[t] for t in transforms if t in pvs]
    out["pvs"] = ordered
    rules = []
    for i, raw in enumerate(config.get("rules") or []):
        raw = _map(raw)
        for key in sorted(set(raw) - set(_RULE_KEYS)):
            lost.append(f"rule {raw.get('id', i + 1)}: {key} is not part of a description")
        rules.append({k: raw[k] for k in _RULE_KEYS if raw.get(k) not in (None, "", {})})
    if rules:
        out["rules"] = rules
    if config.get("rule_defaults"):
        out["rule_defaults"] = _map(config["rule_defaults"])
    return {"description": out, "lost": lost}


def _pv(name: str, raw: dict, direction: str, transforms: dict, mode: str, lost: list[str]) -> dict:
    for key in sorted(set(raw) - _PV_KEYS):
        lost.append(f"PV {name}: {key} is not part of a description")
    kind = str(raw.get("type") or "float").lower()
    pv: dict = {"name": name, "type": kind}
    link = raw.get("link")
    if raw.get("source") == "driver":
        pv["access"] = str(raw.get("access") or "ro")
        if raw.get("length"):
            pv["length"] = raw["length"]
    elif link and direction == "outputs":
        pv["source"] = {"target": str(link).removeprefix("ca://").removeprefix("pva://")}
    elif link:
        source = {"link": str(link).removeprefix("ca://").removeprefix("pva://")}
        if source["link"] != str(link):
            lost.append(f"PV {name}: the protocol of {link} (set pva in the parameters)")
        # iocmng polls unless told otherwise, a description monitors
        source["mode"] = str(raw.get("link_mode") or raw.get("mode") or "poll").lower()
        if source["mode"] not in LINK_MODES:
            source["mode"] = "poll"
        if raw.get("poll_rate") is not None:
            source["poll_rate"] = raw["poll_rate"]
        pv["source"] = source
        if raw.get("trigger") or mode == "reactive":
            pv["trigger"] = bool(raw.get("trigger"))
    elif name in transforms:
        pv["source"] = {"expr": transforms[name]}
    else:
        pv["source"] = "soft"
        if direction == "inputs":
            pv["access"] = "rw"
    value = raw.get("value")
    if kind == "bool":
        pv["choices"] = [str(raw.get("znam", "Off")), str(raw.get("onam", "On"))]
        if value in (1, True, "1"):
            pv["default"] = pv["choices"][1]
    elif kind == "enum":
        pv["choices"] = [str(c) for c in raw.get("choices") or []]
        if isinstance(value, int) and 0 <= value < len(pv["choices"]):
            value = pv["choices"][value]
        if value:
            pv["default"] = value
    elif value not in (None, "", 0):
        pv["default"] = value
    if raw.get("unit"):
        pv["unit"] = str(raw["unit"])
    if raw.get("prec") is not None and kind in ("float", "waveform"):
        pv["precision"] = raw["prec"]
    if raw.get("low") is not None and raw.get("high") is not None and kind in ("float", "int"):
        pv["limits"] = [raw["low"], raw["high"]]
    for key in ("buffer_size", "alarm_on", "description"):
        if raw.get(key):
            pv[key] = raw[key]
    if raw.get("latch"):
        pv["latch"] = True
        turn = {"0->1": "rise", "1->0": "fall"}.get(str(raw.get("latch_dir", "rise")).lower(), raw.get("latch_dir", "rise"))
        if turn != "rise" and turn in LATCH_DIRS:
            pv["latch_dir"] = turn
    return pv
