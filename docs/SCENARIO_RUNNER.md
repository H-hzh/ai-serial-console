# Scenario Runner

Saved JSON workflows execute sequentially through CommandBus. No Python, shell, eval,
or arbitrary expression execution is supported.

Commands: scenario.list/get/save/run/stop/status/delete. Scenario commands are
non-dangerous CommandBus commands only; recursive scenario calls and dangerous
commands are rejected. Runs fail fast. Stop is observed between steps and during
delay steps; it cannot forcibly interrupt an already-running command.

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
