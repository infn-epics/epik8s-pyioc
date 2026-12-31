# The description of a procedure

A procedure is a soft IOC with a start and an end, for example a scan with a measurement at each point. The IOC is
always on and idle; `START` runs the steps once, and a restart never does. A description with `steps` is a procedure.
It is data, never a program: `pyioc init <name> --from description.yaml` makes the project, with its tests.

Use a box, not a procedure, for what must always be watched. A procedure does not replace an interlock.

## Fields

| Field | Meaning |
|---|---|
| `name`, `description`, `devgroup` | as for every IOC |
| `version` | three numbers; the Git tag to deploy is `<name>-<version>` |
| `parameters` | fixed numbers for the expressions |
| `pvs` | required, below |
| `requires` | list of `{condition, message}` that must hold before the start and during the whole run |
| `steps` | required, below |
| `restore` | PVs whose value from before the run comes back at the end, however it ends |
| `leave` | PVs that keep the last value written |
| `safe` | PV to value: written first when it fails or is aborted after its first write |
| `max_minutes` | the longest run without its pauses, default 60 |
| `simulate`, `tests` | below |

Every PV that is written must be in `restore` or in `leave`.

## PVs

`name`, `type` (`float`, `int`, `bool`, `enum`, `string`), `source`, `access`, and optionally `description`, `unit`,
`precision`, `limits`, `choices`, `default`.

- `source: {link: "FULL:PV:NAME"}` with `access: ro` (the default) is read. With `access: rw` it may also be written:
  a number then needs `limits: [low, high]`, and the run fails before writing a value outside them. `default` is its
  value at the start of the tests.
- `source: soft` with `access: rw` is a setting of the operator, with `limits` and `default`. Its value is taken at
  START. With `access: ro` it is a result, written by `measure` and `compute`.
- Every procedure has these, and they must not be declared: STATUS, STATE, MESSAGE, DETAIL, VERSION, START, ABORT,
  CONTINUE, PAUSE, STEP_BY_STEP, REHEARSE, STEP, STEP_COUNT, ROWS, RESTORED, CONNECTED, REPORT.

## Steps

Each has `do`, and optionally `id` (say what it does: tests refer to it) and `when` (an expression: skipped if false).

| `do` | Fields |
|---|---|
| `check` | `that`: an expression that must be true, `message`: why it stops otherwise |
| `set` | `pv`, `to`: a number, a state name or an expression; `until` and `within`: what must follow, and in how many seconds |
| `wait` | `seconds`, or `until` and `within` |
| `measure` | `pv`, `samples`, `every` (seconds), `into`: a float result that gets the mean, `spread`: one that gets the standard deviation |
| `compute` | `into`: a result, `value`: an expression |
| `record` | `values`: names whose values become a row of the table |
| `ask` | `message`: waits until the operator writes CONTINUE; `within` seconds, default 1800 |
| `repeat` | `times`, `as`: the name of the counter, from 0; `steps` |

After a `set`, the PV must show the value within 5 seconds, and it must keep it: if somebody else changes it, the run fails
and leaves that PV alone. `verify: false` turns this off, for a PV that resets itself; it must then be in `leave`.

Expressions use the same language and functions as those of a box, and see all linked PVs, settings, results, parameters
and counters. `<name>_list` holds all values recorded for a name. `at_min(xs, ys)` and `at_max(xs, ys)` give the x where
y is smallest or largest. `requires` sees linked PVs, settings and parameters. A bool or enum is its state number.
Put the state names On, Off, Yes and No between quotes.

## Tests

`simulate` makes a linked PV follow others: `Readback: "Current"`. A PV that is not in it keeps its `default`.

A test is `{name, set, during, rehearse, answer, expect, within}`. `set` gives values to settings and linked PVs before
START; a simulated PV that is set stays there. `during: {step: <id>, set: {...}}` does so when that step is first reached,
and may also set `ABORT: 1`. `expect` needs `STATE` (`DONE`, `FAILED` or `ABORTED`), and may name results, linked PVs,
`ROWS` and `RESTORED`. `ask` is answered with CONTINUE, unless `answer: false`. `within` is in seconds, default 60.

Write one test in which all goes well and one for each thing that can go wrong: a guard that no longer holds, a readback
that does not follow, a setting out of range. Three tests always run by themselves: it starts idle, a rehearsal writes
nothing, and an abort after the first write puts everything back.

## Example

```yaml
name: quad-scan
description: Scans one quadrupole, measures the beam size on a camera and finds the smallest
devgroup: diag
version: 0.1.0
max_minutes: 20
pvs:
  - {name: Current, type: float, unit: A, precision: 2, access: rw, limits: [-5, 5], default: 0.5, source: {link: "LAB:MAG:QUAD01:CURRENT_SP"}}
  - {name: Readback, type: float, unit: A, precision: 2, default: 0.5, source: {link: "LAB:MAG:QUAD01:CURRENT_RB"}}
  - {name: SizeX, type: float, unit: mm, precision: 3, default: 1, source: {link: "LAB:DIA:CAM01:Stats1:SigmaX_RBV"}}
  - {name: Vacuum, type: float, unit: mbar, precision: 2, default: 1.0e-9, source: {link: "LAB:VAC:GAUGE01:PRES_RB"}}
  - {name: From, type: float, unit: A, access: rw, limits: [-5, 5], default: -2, source: soft, description: First current}
  - {name: To, type: float, unit: A, access: rw, limits: [-5, 5], default: 2, source: soft, description: Last current}
  - {name: Points, type: int, access: rw, limits: [3, 41], default: 9, source: soft}
  - {name: Settle, type: float, unit: s, access: rw, limits: [0, 30], default: 0.5, source: soft, description: Wait at each point}
  - {name: Size, type: float, unit: mm, precision: 3, source: soft, description: Mean beam size at this point}
  - {name: Best, type: float, unit: A, precision: 2, source: soft, description: Current with the smallest beam}
requires:
  - {condition: "Vacuum < 1.0e-6", message: The vacuum is above 1e-6 mbar}
steps:
  - {id: range, do: check, that: "From < To", message: From must be below To}
  - {id: confirm, do: ask, message: "Beam on, camera in place?"}
  - id: scan
    do: repeat
    times: Points
    as: i
    steps:
      - {id: move, do: set, pv: Current, to: "From + (To - From) * i / (Points - 1)", until: "abs(Readback - Current) < 0.05", within: 5}
      - {id: settle, do: wait, seconds: Settle}
      - {id: camera, do: measure, pv: SizeX, samples: 3, every: 0.2, into: Size}
      - {id: point, do: record, values: [Current, Size]}
  - {id: best, do: compute, into: Best, value: "at_min(Current_list, Size_list)"}
restore: [Current]
simulate:
  Readback: Current
  SizeX: "0.2 + 0.1 * pow(Readback - 1, 2)"
tests:
  - {name: finds the smallest beam, set: {Settle: 0.2}, expect: {STATE: DONE, Best: 1, ROWS: 9, Current: 0.5}, within: 90}
  - {name: the vacuum gets worse, during: {step: camera, set: {Vacuum: 1.0e-5}}, expect: {STATE: FAILED, Current: 0.5, RESTORED: true}}
  - {name: the magnet does not follow, set: {Readback: 0}, expect: {STATE: FAILED, ROWS: 0, Current: 0.5}}
  - {name: somebody else moves the magnet, during: {step: settle, set: {Current: 3}}, expect: {STATE: FAILED, Current: 3}}
  - {name: the range is wrong, set: {From: 3}, expect: {STATE: FAILED, ROWS: 0, Current: 0.5}}
  - {name: a setting out of range, set: {Points: 100}, expect: {STATE: FAILED, ROWS: 0}}
  - {name: the operator aborts, during: {step: point, set: {ABORT: 1}}, expect: {STATE: ABORTED, Current: 0.5}}
```
