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
(check=truthy|equals|contains|exists, path, optional value). Limits: 100 steps,
256KB scenario file, 10-minute run. A command currently in progress is not
forcibly interrupted by scenario.stop. Transmit commands can affect physical
devices; inspect scenarios before running them.
