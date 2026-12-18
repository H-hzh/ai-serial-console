# Scenario Runner

Saved JSON workflows execute sequentially through CommandBus. No Python, shell, eval,
or arbitrary expression execution is supported.

Commands: scenario.list/get/save/validate/run/stop/status/delete. Scenario
steps may call only non-dangerous CommandBus commands whose capability is
read/analyze/draft/write_once, or the background-task commands (timer.start,
macro.loop_start, macro.run); recursive scenario calls, destructive commands and
other persistent commands are rejected. Runs fail fast. Stop is observed between
steps and during delay steps; it cannot forcibly interrupt an already-running command.

## Preflight (scenario.validate)

`scenario.run` runs a static preflight before executing anything; `scenario.validate`
exposes the same check without running or saving. The check is purely static — it
never invokes a real command handler — and verifies: command existence, arguments
against each command's schema, capability level, assertion paths, and step/time/data
limits. It returns `{ok, errors, warnings, stats}`; any error blocks execution.
A preflight failure is reported as `result.ok=false` with a `preflight` field, and
no step is executed.

## Background task lifecycle

A scenario may start `timer.start` / `macro.loop_start`. Each task started by a
scenario is tagged with an owner token; on run end — success, failure, stop, timeout
or exception — only tasks owned by that scenario are reclaimed (stopped). Timer and
macro loops started manually through the GUI/CLI have no owner and are never
stopped by a scenario. A `scenario_reclaim` event is emitted when anything is reclaimed.

Example:
```json
{"name":"Modbus smoke","steps":[
 {"type":"command","command":"port.status","args":{}},
 {"type":"assert","check":"truthy","path":"open"},
 {"type":"command","command":"query","args":{"data":"01 03 00 00 00 02","timeout_ms":500}},
 {"type":"assert","check":"truthy","path":"frame_count"}
]}
```

Step types: command (command + args), delay (ms, max 30000), assert
(check=truthy|equals|contains|exists, path, optional value). For `contains`,
if the extracted value is a string/bytes/list/tuple/set/dict the check is
membership (`value in actual`); for a scalar (int/float/bool) it falls back to
equality (`actual == value`) to avoid a `TypeError` being misreported as a
step failure. Limits: 100 steps,
256KB scenario file, 10-minute run. `scenario.stop` is a soft stop: a `delay`
is interrupted immediately (reported as `cancelled`, not a failed step); a
command already in progress is **not** forcibly interrupted — it finishes
normally, then the run ends before the next step (also reported as `cancelled`).
This avoids cancelling a half-sent frame. Transmit commands can affect physical
devices; inspect scenarios before running them.
