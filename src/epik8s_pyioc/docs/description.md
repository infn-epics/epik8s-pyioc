# The description of an IOC

`pyioc init --from`, ARGUS and the dashboard's assistant all start from one description. It is data: names,
types, sources and expressions, never a program. Every PV says where its value comes from.

## Two kinds

- A **box** has no driver PV and no `transport`: logic over PVs that other IOCs already serve (interlocks,
  derived values, monitoring). It runs in a shared image, as a `softiocs:` entry.
- A **device IOC** has at least one PV with `source: driver`. It drives one device, runs in its own image and
  starts on a simulator; a person completes its driver.

Choose a box whenever the PVs needed exist already. Choose a device IOC only for hardware that has no IOC.

## Fields

| Field | Meaning |
|---|---|
| `name` | required; lower case letters, digits, `-`, `_` |
| `description`, `devgroup` | one sentence; a group such as `vac`, `mag`, `rf`, `diag`, `io` |
| `mode` | `continuous` (default): evaluated every `interval` seconds. `reactive`: when a linked PV changes; it does **not** act on a value that is already bad when the IOC starts, so never use it for an interlock |
| `interval` | seconds, default 1 |
| `parameters` | box: name to value, usable in expressions (`max_pressure: 1.0e-6`). Device IOC: name to `{type, default, min, max, unit, description}` |
| `device_parameters` | device IOC only: parameters of each device, same format |
| `transport` | device IOC only: `tcp` (line-oriented socket) or `none`; with `default_port` |
| `pvs` | required list, below |
| `rules`, `rule_defaults` | below |
| `tests` | scenarios, below |

## PVs

`name` (letters, digits, `_`; starts with a letter), `type`, `access`, `source`, and optionally `description`,
`unit`, `precision`, `limits: [low, high]`, `default`, `choices`, `length`, `buffer_size`, `alarm_on`, `latch`,
`latch_dir`.

- `type`: `float`, `int`, `bool` (two `choices`, `[Off, On]` by default), `enum` (2 to 16 `choices`), `string`
  (39 characters), `waveform` (`length`; driver PVs only).
- `source`:
  - `{link: "FULL:PV:NAME", mode: monitor}` follows a PV of another IOC. Read only; a rule writes it with
    `actuators`. `default` is the value before it connects, and the start value of the tests.
  - `{expr: "P1 / P2 if P2 else 0"}` is computed.
  - `{target: "FULL:PV:NAME"}` is only written, by the `actuators` of a rule; its value is not followed.
  - `soft`: a setting of the operator with `access: rw`, or a result set by rules with `access: ro`.
  - `driver` (the default): read from the device; `access: rw` is a setting, `access: cmd` (a bool) an action.
- `buffer_size: N` on a numeric link or driver PV keeps its last N samples as `<name>_buf` for expressions.
- `latch: true` on a soft bool keeps it set until an operator writes CLEAR or RESET. `alarm_on: MAJOR` or
  `MINOR` makes it an alarm when it is 1.
- These exist in every IOC and must not be declared: STATUS, MESSAGE, ENABLE, RUN, CYCLE_COUNT, VERSION, CLEAR,
  RESET, CONNECTED, CONN_INP, CONN_OUT; in a device IOC also Connected, LastError, LastErrorLong.

## Expressions and rules

Expressions use numbers, names, `+ - * / %`, comparisons, `and or not`, `a if c else b`, and the functions `abs`,
`round`, `sqrt`, `log`, `exp`, `pow`, `floor`, `ceil`, `clamp`, `mean`, `std`, `variance`, `median`, `rms`, `min`,
`max`, `any_of`, `all_of`, `count_true`, `length`, `sum_of`, `diff`, `last`, `moving_avg`, `derivative`. No
attributes, indexing, strings methods, `**` or other functions.

They see **only** link and driver PVs, their `<name>_buf`, and the parameters. An `expr` PV also sees the `expr` PVs
before it. A rule does **not** see `expr` or `soft` PVs: repeat the expression in its condition.

A bool or enum PV is its state number in expressions (0, 1, ...).

A rule: `{id, condition, tolerance, message, message_pv, outputs, actuators}`.

- `tolerance`: seconds the condition must hold before the rule acts. Use it to ignore glitches.
- `outputs`: soft PVs (or driver settings) to set. `actuators`: link or target PVs whose linked PV is **written**.
- `message_pv`: a soft string PV, or `MESSAGE`, that receives `message`.
- Rules are evaluated in order. `rule_defaults` (soft PV to value) are applied before each evaluation, so a result
  returns to normal when no rule sets it, unless it is latched.

## Tests

`{name, set, expect, within, hold}`. Before each one, linked PVs and readings return to their `default` and the IOC is
reset. `set` gives values to linked PVs, readings and settings. `expect` lists what must follow within `within` seconds
(default: the longest tolerance plus 10) and still be so a second later; with `hold`, it must also stay so for that many
seconds. Use the state names for bool and enum PVs. Write one test for each rule, and one with normal values where
nothing happens (`hold: 3`).
`default` values must be normal ones, so that no rule fires before the test sets anything.

## Example: a box

```yaml
name: gun-vacuum-interlock
description: Closes the gun valve when the vacuum is bad for five seconds
devgroup: vac
interval: 1
parameters: {max_pressure: 1.0e-7}
pvs:
  - {name: Pressure, type: float, unit: mbar, precision: 3, default: 1.0e-9, source: {link: "LAB:VAC:GUN01:PRES_RB"}}
  - {name: Valve, type: bool, choices: [Closed, Open], default: Open, source: {link: "LAB:VAC:VLV01:OPEN_SP"}}
  - {name: Margin, type: float, precision: 1, source: {expr: "max_pressure / Pressure if Pressure > 0 else 0"}}
  - {name: Tripped, type: bool, source: soft, choices: [OK, TRIPPED], latch: true, alarm_on: MAJOR}
  - {name: Reason, type: string, source: soft}
rule_defaults: {Tripped: 0}
rules:
  - id: BAD_VACUUM
    condition: "Pressure > max_pressure"
    tolerance: 5
    message: "Vacuum above the limit: valve closed"
    message_pv: Reason
    outputs: {Tripped: 1}
    actuators: {Valve: 0}
tests:
  - {name: normal vacuum, set: {Pressure: 2.0e-9}, expect: {Tripped: OK, Valve: Open}, hold: 7}
  - {name: bad vacuum, set: {Pressure: 5.0e-7}, expect: {Tripped: TRIPPED, Valve: Closed}, within: 15}
```

## Example: a device IOC

```yaml
name: acme-chiller
description: ACME chiller over TCP
devgroup: io
transport: tcp
default_port: 4001
device_parameters:
  max_temperature: {type: float, default: 30, unit: C, description: Temperature that raises the alarm}
pvs:
  - {name: Temperature, type: float, access: ro, unit: C, precision: 2, default: 20}
  - {name: Setpoint, type: float, access: rw, unit: C, precision: 1, limits: [5, 35], default: 20}
  - {name: Run, type: bool, access: rw, choices: [Stopped, Running]}
  - {name: Overheat, type: bool, source: soft, choices: [OK, HOT], alarm_on: MAJOR}
rules:
  - {id: HOT, condition: "Temperature > max_temperature", tolerance: 2, outputs: {Overheat: 1}}
rule_defaults: {Overheat: 0}
tests:
  - {name: hot, set: {Temperature: 40}, expect: {Overheat: HOT}, within: 10}
```
