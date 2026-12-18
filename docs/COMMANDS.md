# 命令参考（自动生成，勿手改）

共 **78** 条命令。本文件由 `python tools/gen_docs.py` 从 `core/app.py` 的命令表生成，
改动命令后请重新生成本文件。

调用方式（任选其一，能力完全一致）：

```bash
python tools/rpc.py call <命令> '{"参数":"值"}'        # 命令行客户端
curl -s -X POST http://127.0.0.1:8766/call -H "Content-Type: application/json" \
     -d '{"command":"<命令>","args":{}}'                # 直接 HTTP
```

危险命令必须带 `allow_dangerous: true`（客户端用 `--danger`），否则总线直接拒绝。

## 操作能力与 AI 权限

每条命令另标「操作能力」，与上面的 risk 三级叠加，用于约束 AI 代理：
- `read` / `analyze` / `draft`：AI 可直接调用。
- `write_once`：AI 调用需本轮用户明确授权（发送/查询/打开/设置等指令），在命令总线强制。
- `persistent` / `destructive`：AI 不可调用，工具列表不暴露，界面手动执行。
非 AI 来源（GUI / CLI / MCP / 场景执行）不受能力闸门影响，行为与从前一致。

---

## 只读命令（35 条）

### `app.audit`

最近的命令审计日志，含调用来源（gui/ai/mcp）

- 操作能力：只读查询

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `limit` | integer |  | `20` | 条数 |

返回：audit: [{ts, source, name, args, ok}]

### `app.status`

汇总状态：串口、TCP/UDP、缓冲、脚本、定时发送、运行时长

- 操作能力：只读查询

_无参数_

返回：综合状态字典

### `calib.analyze`

分析导出的 CSV（F1 ADC + A1 温度帧），找 A1 稳定窗口并给出 8 路中位计数/电阻/校准系数 K/ppm。对应 tools/calib_from_csv.py

- 操作能力：分析推断

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `path` | string | 是 | `""` | CSV 路径（frames.export 导出的） |
| `ref` | number |  | `4930386.347` | 基准计数（对应 1000Ω），默认 4930386.347 |
| `band` | number |  | `0.1` | 稳定判据：A1 温度极差上限 ℃ |
| `min_frames` | integer |  | `5` | 稳定段最少帧数 |
| `nomin` | boolean |  | `False` | True=不反序(A1 a..h→dout1..8)，默认反序 |

返回：{channels:[{dout,a1,stable:{counts,ohm,k,ppm,...}}], frames_adc, frames_temp}

### `checksum.calc`

计算校验值：crc16_modbus / crc16_ccitt / crc8 / lrc / sum8 / sum16 / xor8

- 操作能力：分析推断

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `algo` | string | 是 | `""` | 算法（可选值：`crc16_modbus` / `crc16_ccitt` / `crc8` / `lrc` / `sum8` / `sum16` / `xor8`） |
| `data` | string | 是 | `""` | 数据（HEX 或文本） |
| `encoding` | string |  | `hex` | hex 或 text（可选值：`hex` / `text`） |

返回：{algo, value, hex, bytes_be, bytes_le}

### `checksum.infer`

反推校验算法：给定一帧数据，尝试所有算法看哪个校验字段吻合。用于接陌生设备时判断校验类型

- 操作能力：分析推断

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `data` | string | 是 | `""` | 整帧 HEX（含校验字段） |
| `at` | string |  | `auto` | 校验字段位置：last(末尾1字节) / last2(末尾2字节小端) / auto(全部尝试) |

返回：{matches:[{algo,field,ok}], best}

### `codec.list`

可用的字符编码

- 操作能力：只读查询

_无参数_

返回：codecs: [名称]

### `frames.capture`

阻塞抓取指定时长内收到的所有帧，可按 HEX 片段过滤。适合观察一段持续输出

- 操作能力：只读查询

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `ms` | integer |  | `1000` | 抓取时长毫秒 |
| `contains` | string |  | `""` | 只保留 HEX 中包含该片段的帧，如 'EF EF' |
| `limit` | integer |  | `50` | 最多返回多少帧 |
| `since_seq` | integer |  | `-1` | 从哪个序号之后开始算；传 -1 表示从当前时刻算。主动发送后想保证不漏应答，先取 last_seq 再传进来 |

返回：frames 列表，结构同 frames.tail

### `frames.inspect`

帧结构探测：对缓冲区最近帧找公共帧头、长度字段偏移/字节序、固定尾，给出可用于 framing.set 的规则建议

- 操作能力：分析推断

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `last_n` | integer |  | `50` | 分析最近多少帧 |

返回：{count, header, tail, len_offset, len_size, len_endian, rule, confidence}

### `frames.stats`

接收统计：总帧数、总字节、缓冲内帧数、脚本解析计数

- 操作能力：只读查询

_无参数_

返回：{total_frames, total_bytes, buffered}

### `frames.tail`

读取最近 N 帧（含时间戳、HEX、解析字段）。AI 观察数据首选这个，不要拉全量

- 操作能力：只读查询

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `n` | integer |  | `20` | 取最近多少帧 |
| `with_fields` | boolean |  | `True` | 是否包含脚本解析字段 |

返回：frames: [{seq, ts, dir, len, hex, fields}]

### `framing.get`

查看当前会话的断帧模式与规则（含半包字节数）

- 操作能力：只读查询

_无参数_

返回：{active, mode, rules, gap_ms, pending}

### `framing.templates`

列出内置帧定界模板（FF8/A1/EF8/485 OTA/Modbus）及其规则参数

- 操作能力：只读查询

_无参数_

返回：templates: [{key, name, rule}]

### `framing.test`

离线测试：把一段 HEX 字节流喂给当前规则，返回切出的帧与半包诊断，不碰真实连接

- 操作能力：分析推断

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `hex` | string | 是 | `""` | 待切分的 HEX 字节流，如 'FF FF FF F1 ...' |
| `rules` | array |  | `[]` | 规则数组；空则用当前会话已设置的规则 |
| `template` | string |  | `""` | 内置模板 key，可叠加多个用逗号分隔 |

返回：{mode, frames:[{hex,len,rule}], pending, noise_dropped}

### `link.status`

查询 TCP/UDP 连接状态、客户端列表、最近活跃对端

- 操作能力：只读查询

_无参数_

返回：{open, kind, params, peers, last_peer}

### `macro.get`

取某个命令集的全部条目

- 操作能力：只读查询

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `set` | string |  | `""` | 命令集名称，空则默认集 |

返回：items: [{label, data, encoding, eol, enabled}]

### `macro.loop_status`

循环发送状态：是否在跑、第几轮、配置、最近错误

- 操作能力：只读查询

_无参数_

返回：{running, round, config, last_error}

### `macro.sets`

列出所有扩展命令集（对应界面上的命令集下拉）

- 操作能力：只读查询

_无参数_

返回：sets: [名称]

### `modbus.map.get`

查看 Modbus 寄存器映射表（从站→地址→名称）

- 操作能力：只读查询

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `slave` | integer |  | `0` | 从站地址，0 表示全部 |

返回：映射表

### `net.hosts`

远端 IP 候选：本机回环、本机网卡地址、最近连过的地址

- 操作能力：只读查询

_无参数_

返回：{local, recent, suggestions:[{ip, desc}]}

### `ota.packets`

把固件 bin 切成 OTA DATA 包序列（偏移4B+序号2B+数据+CRC16），输出每包的 ota.build 用 HEX

- 操作能力：分析推断

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `path` | string | 是 | `""` | 固件 bin 路径 |
| `block` | integer |  | `240` | 每包数据字节数，默认 240 |
| `cmd` | integer |  | `18` | DATA 命令字，默认 0x12 |

返回：{total, blocks:[{seq,offset,hex,len}]}

### `ota.parse`

解析 HEX 流里的所有 485 OTA 应答帧，返回 cmd/status/payload 与校验结果

- 操作能力：分析推断

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `hex` | string | 是 | `""` | 原始 HEX 字节流 |

返回：{frames:[{cmd,status,payload,checksum_ok}], count}

### `port.list`

列出本机可用串口（含描述与硬件 ID）

- 操作能力：只读查询

_无参数_

返回：ports: [{port, description, hwid}]

### `port.status`

查询串口是否打开、当前参数、收发字节计数

- 操作能力：只读查询

_无参数_

返回：{open, params, rx_bytes, tx_bytes}

### `profile.list`

列出一键切换用的会话配置

- 操作能力：只读查询

_无参数_

返回：profiles: [{name, kind, target, script, macro_set}]

### `protocol.analyze`

分析最近捕获帧：公共帧头/帧尾、字节分布、长度字段、校验候选与协议特征；只读启发式分析

- 操作能力：分析推断

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `last_n` | integer |  | `100` | 分析最近多少帧（2~200） |

返回：{count, format, signatures, length_fields, checksum_candidates, byte_positions, examples}

### `scenario.get`

读取一个自动化测试场景

- 操作能力：只读查询

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` |  |

返回：场景定义

### `scenario.list`

列出已保存的自动化测试场景

- 操作能力：只读查询

_无参数_

返回：scenarios: [{name, steps}]

### `scenario.status`

查看 Scenario Runner 执行状态

- 操作能力：只读查询

_无参数_

返回：{running, stop_requested}

### `scenario.validate`

执行前静态预检场景（命令存在/参数 schema/能力/结构上限），不执行不落盘

- 操作能力：只读查询

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `scenario` | object | 是 | `""` |  |

返回：{ok, errors, warnings, stats}

### `script.list`

列出 scripts/receive 下的所有解析脚本及当前激活项

- 操作能力：只读查询

_无参数_

返回：scripts: [{name, file, mtime, active}]

### `script.read`

读取某个解析脚本的源码

- 操作能力：只读查询

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` | 脚本名（不含 .py） |

返回：{name, code}

### `script.state`

当前脚本状态：激活项、解析帧数、错误数、超时次数、隔离模式，以及 Worker 的 OS 级资源护栏（Windows Job Object）状态

- 操作能力：只读查询

_无参数_

返回：{active, errors, last_error, frames_parsed, timeouts, timeout_ms, isolation, worker{pid, broken, rebuilds, running, job}}

### `script.validate`

用缓冲里的历史帧回放某个脚本，返回每帧解析结果或异常。写脚本后必须先跑这个

- 操作能力：只读查询

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` | 脚本名 |
| `last_n` | integer |  | `30` | 取最近多少帧做回放 |
| `limit` | integer |  | `5` | 最多返回多少个样本 |

返回：{ok, tested, failed, samples}

### `send.history`

最近发过的数据（最多 50 条，新的在前）

- 操作能力：只读查询

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `n` | integer |  | `20` | 取多少条 |

返回：history: [数据字符串]

### `session.list`

列出所有会话及各自连接状态、脚本、帧数（可同时开多路）

- 操作能力：只读查询

_无参数_

返回：sessions: [{name, open, kind, codec, script, frames}]

## 写入命令（34 条）

### `calib.export`

把校准分析出的稳定段数据行导出为 TXT（每行 8 路计数，制表符分隔，可直接粘进 Excel）

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `path` | string | 是 | `""` | 源 CSV 路径 |
| `out` | string |  | `""` | 输出 TXT 路径，空则自动放 exports/ |
| `band` | number |  | `0.1` | 稳定判据 ℃ |
| `min_frames` | integer |  | `5` | 稳定段最少帧数 |

返回：{path, rows}

### `codec.set`

设置当前会话的收发编码（GBK 中文乱码时改它）

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `codec` | string | 是 | `""` | 编码名（可选值：`utf-8` / `gbk` / `gb18030` / `big5` / `shift_jis` / `latin-1`） |

返回：{codec}

### `frames.export`

把缓冲里的帧导出成 CSV 或 TXT（CSV 含时间/来源/HEX/解析字段）

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `path` | string |  | `""` | 输出路径，空则自动放到 exports/ |
| `fmt` | string |  | `csv` | csv 或 txt（可选值：`csv` / `txt`） |
| `last_n` | integer |  | `0` | 导出最近多少帧，0 表示全部缓冲 |

返回：{path, count, bytes}

### `frames.replay`

离线回放：从导出的 CSV/TXT 里读帧，重新过一遍当前脚本，不用连设备

- 操作能力：一次性写设备（AI 调用需本轮明确授权）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `path` | string | 是 | `""` | CSV/TXT 文件路径 |
| `limit` | integer |  | `200` | 最多回放多少帧 |
| `into_buffer` | boolean |  | `True` | 是否写入缓冲（界面会显示出来） |

返回：{replayed, parsed, failed, samples}

### `frames.set_capacity`

调整接收帧缓冲上限并记住（每帧约 7 KB 内存）

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `capacity` | integer | 是 | `""` | 帧数，100~200000 |

返回：{capacity, buffered, est_mb}

### `framing.clear`

清空帧定界规则，恢复空闲断帧

- 操作能力：草稿/本地配置

_无参数_

返回：{mode: gap, gap_ms}

### `framing.set`

设置帧定界规则。传 template=内置模板名，或 rules=[{mode,header,length,...}] 自定义；不传 rules 但传 gap_ms 则切回空闲断帧。对已打开的连接即时生效

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `template` | string |  | `""` | 内置模板 key（见 framing.templates），可叠加多个用逗号分隔 |
| `rules` | array |  | `[]` | 自定义规则数组，每项含 mode/header/length/len_offset/len_size 等 |
| `gap_ms` | integer |  | `0` | 空闲断帧毫秒；给定时切回 gap 模式 |

返回：{mode, rules, serial, net}

### `link.connect`

建立 TCP/UDP 连接。kind=tcp-c 主动连远端；tcp-s 监听本地端口；udp 绑定本地端口并向远端发

- 操作能力：一次性写设备（AI 调用需本轮明确授权）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `kind` | string | 是 | `""` | 连接类型（可选值：`tcp-c` / `tcp-s` / `udp`） |
| `remote_ip` | string |  | `""` | 远端 IP（tcp-c 必填；udp 可选） |
| `remote_port` | integer |  | `0` | 远端端口（tcp-c 必填；udp 可选） |
| `local_ip` | string |  | `""` | 本地绑定 IP，空表示 0.0.0.0 |
| `local_port` | integer |  | `0` | 本地端口（tcp-s/udp 必填，tcp-c 可留 0） |
| `gap_ms` | integer |  | `30` | TCP 流的空闲断帧毫秒（流式协议靠它切帧） |

返回：连接后的状态 {open, kind, params, peers}

### `macro.add_item`

向命令集追加一条扩展命令

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `set` | string |  | `""` | 命令集名称，空则默认集 |
| `data` | string | 是 | `""` | 数据（hex 或文本） |
| `encoding` | string |  | `hex` | hex 或 text（可选值：`hex` / `text`） |
| `eol` | string |  | `none` | 行尾 none/cr/lf/crlf（可选值：`none` / `cr` / `lf` / `crlf`） |
| `label` | string |  | `""` | 备注名 |

返回：{index, count}

### `macro.loop_start`

循环发送：反复按顺序发送命令集里所有已启用条目，直到 macro.loop_stop。rounds>0 时跑完指定轮数自动停

- 操作能力：持续后台任务（AI 不可调用）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `set` | string |  | `""` | 命令集名称，空则默认集 |
| `interval_ms` | integer |  | `120` | 两条之间的间隔 |
| `reply_ms` | integer |  | `0` | 每条之后等应答的时间，0 表示不等 |
| `rounds` | integer |  | `0` | 跑多少轮，0 表示一直循环到手动停止 |

返回：{started, config}

### `macro.loop_stop`

停止循环发送

- 操作能力：一次性写设备（AI 调用需本轮明确授权）

_无参数_

返回：{stopped, was}

### `macro.put`

整体覆盖保存一个命令集（AI 一次写入整张扩展命令表）

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `set` | string |  | `""` | 命令集名称，空则默认集 |
| `items` | array | 是 | `""` | 条目数组，每项 {label, data, encoding, eol, enabled} |

返回：{saved, count, path}

### `macro.remove_item`

按索引删除命令集里的一条（0 基）

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `set` | string |  | `""` | 命令集名称 |
| `index` | integer | 是 | `""` | 0 基索引 |

返回：{removed, count}

### `macro.run`

按顺序发送命令集里所有 enabled 的条目，并在每条之后抓应答。用于一键轮询/回归

- 操作能力：持续后台任务（AI 不可调用）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `set` | string |  | `""` | 命令集名称 |
| `interval_ms` | integer |  | `120` | 两条之间的间隔 |
| `reply_ms` | integer |  | `200` | 每条之后等应答的时间，0 表示不等 |

返回：{sent, skipped, results: [{index, data, ok, frames}]}

### `macro.send_item`

发送命令集里指定的一条（0 基索引）

- 操作能力：一次性写设备（AI 调用需本轮明确授权）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `set` | string |  | `""` | 命令集名称 |
| `index` | integer | 是 | `""` | 0 基索引 |

返回：{written, hex, item}

### `modbus.map.put`

写入 Modbus 寄存器映射表；应答帧会自动附上寄存器名

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `slave` | integer | 是 | `""` | 从站地址 |
| `registers` | object | 是 | `""` | {起始地址: {name, unit, scale}} 或 {地址: 名称} |

返回：{slave, count}

### `ota.build`

构造 485 OTA 帧 FE FE len addr cmd payload sum（sum8 校验）。cmd: 0x11 BEGIN / 0x12 DATA / 0x13 END / 0x01 PING / 0x05 进升级

- 操作能力：分析推断

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `addr` | integer |  | `255` | 设备地址，广播用 255 |
| `cmd` | integer | 是 | `""` | 命令字 |
| `payload` | string |  | `""` | 载荷 HEX，可空 |

返回：{hex, len, sum}

### `port.open`

打开串口。port 支持 COM3 这类真实端口，也支持 loop:// 虚拟口用于无硬件自测

- 操作能力：一次性写设备（AI 调用需本轮明确授权）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `port` | string | 是 | `""` | 端口名，如 COM3 或 loop:// |
| `baud` | integer |  | `115200` | 波特率 |
| `bytesize` | integer |  | `8` | 数据位 5/6/7/8 |
| `parity` | string |  | `N` | 校验位 N/E/O/M/S |
| `stopbits` | number |  | `1` | 停止位 1/1.5/2 |
| `flow` | string |  | `none` | 流控 none/rtscts/xonxoff |
| `gap_ms` | integer |  | `15` | 空闲断帧毫秒数 |

返回：打开后的串口参数

### `profile.apply`

套用配置：自动按配置连接、激活脚本、载入命令集、设置编码

- 操作能力：一次性写设备（AI 调用需本轮明确授权）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` | 配置名 |

返回：{applied, profile}

### `profile.export`

把当前配置（连接参数/编码/断帧规则/激活脚本及源码）打包导出成单个 JSON 文件，便于分享或备份

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string |  | `""` | 配置名 |
| `path` | string |  | `""` | 输出 JSON 路径，空则自动放 exports/ |

返回：{path, bytes, profile}

### `profile.import`

从导出的 JSON 导入配置：安装脚本源码并注册配置（不自动连接，需 profile.apply）

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `path` | string | 是 | `""` | JSON 文件路径 |
| `name` | string |  | `""` | 导入后配置名，空则用文件内的 |

返回：{name, script_installed, profile}

### `profile.save`

保存当前连接参数+脚本+命令集+编码成一条配置

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` | 配置名 |

返回：{saved, profile}

### `query`

发送一帧并等待应答，在同一个调用内返回收到的帧。避免 send+capture 两次调用之间的竞态（应答可能比第二次调用先到）

- 操作能力：一次性写设备（AI 调用需本轮明确授权）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `data` | string | 是 | `""` | 要发送的数据 |
| `encoding` | string |  | `hex` | hex 或 text（可选值：`hex` / `text`） |
| `timeout_ms` | integer |  | `300` | 等首帧的最长时间 |
| `idle_ms` | integer |  | `40` | 收到首帧后再等多久收齐剩余帧 |
| `response_matcher` | object |  | `None` | 应答过滤：hex/contains/prefix/dir/min_len/max_len/fields（可叠加）；不传则任意新帧都算应答 |

返回：{sent, frames:[...], frame_count, unmatched_frames, timeout, seq_start, seq_end, elapsed_ms}

### `scenario.save`

校验并保存场景定义（JSON 步骤，不执行任意代码）

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `scenario` | object | 是 | `""` |  |

返回：{saved, steps, path}

### `scenario.stop`

请求停止当前场景（在步骤边界或 delay 中生效）

- 操作能力：一次性写设备（AI 调用需本轮明确授权）

_无参数_

返回：{stop_requested, running}

### `script.activate`

激活某个解析脚本（传空字符串表示停用）。激活后新收到的帧会自动解析

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string |  | `""` | 脚本名；空字符串表示停用 |

返回：{active}

### `script.create`

新建解析脚本。不传 code 时生成带注释的模板

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` | 脚本名（不含 .py），如 modbus_parser |
| `code` | string |  | `""` | 完整脚本源码；为空则生成模板 |

返回：{created, path}

### `script.timeout`

设置单帧解析超时与自动停用阈值。防死循环脚本卡死收帧；连续超时达阈值会停用脚本

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `timeout_ms` | integer |  | `500` | 单帧超时毫秒，50~5000 |
| `max_timeouts` | integer |  | `3` | 连续多少次超时自动停用，1~20 |

返回：{timeout_ms, max_timeouts}

### `script.update`

覆盖写入解析脚本源码。写入前先做语法校验，语法错不会落盘

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` | 脚本名 |
| `code` | string | 是 | `""` | 完整脚本源码 |

返回：{updated, path, bytes}

### `send`

向当前连接发送数据。encoding=hex 时 data 为空格分隔的十六进制字符串

- 操作能力：一次性写设备（AI 调用需本轮明确授权）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `data` | string | 是 | `""` | 要发送的数据；hex 模式如 '01 04 00 00 00 08' |
| `encoding` | string |  | `hex` | hex 或 text（可选值：`hex` / `text`） |
| `eol` | string |  | `none` | 追加行尾 none/cr/lf/crlf（可选值：`none` / `cr` / `lf` / `crlf`） |
| `target` | string |  | `""` | TCP 服务端模式下指定目标客户端 ip:port，空则发给最近活跃的 |

返回：{written, hex, target}

### `session.create`

新建会话，用来并行开另一路连接

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` | 会话名 |

返回：{created}

### `session.use`

切换当前会话；之后的 port.open / send / query 都作用在它上面

- 操作能力：草稿/本地配置

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` | 会话名 |

返回：{active}

### `timer.start`

启动定时重复发送（调试轮询）

- 操作能力：持续后台任务（AI 不可调用）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `data` | string | 是 | `""` | 要循环发送的数据 |
| `interval_ms` | integer |  | `1000` | 发送间隔毫秒 |
| `encoding` | string |  | `hex` | hex 或 text（可选值：`hex` / `text`） |

返回：{started: true, config}

### `timer.stop`

停止定时发送

- 操作能力：一次性写设备（AI 调用需本轮明确授权）

_无参数_

返回：{stopped: true}

## 危险命令（9 条）

### `frames.clear`

清空接收帧缓冲

- 操作能力：破坏性（AI 不可调用）

_无参数_

返回：{cleared: 帧数}

### `link.disconnect`

断开 TCP/UDP 连接

- 操作能力：破坏性（AI 不可调用）

_无参数_

返回：{closed: true, peers: n}

### `macro.delete_set`

删除整个命令集文件

- 操作能力：破坏性（AI 不可调用）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `set` | string | 是 | `""` | 命令集名称 |

返回：{deleted}

### `port.close`

关闭当前串口连接

- 操作能力：破坏性（AI 不可调用）

_无参数_

返回：{closed: true}

### `profile.delete`

删除一条配置

- 操作能力：破坏性（AI 不可调用）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` | 配置名 |

返回：{deleted}

### `scenario.delete`

删除已保存场景

- 操作能力：破坏性（AI 不可调用）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` |  |

返回：{deleted}

### `scenario.run`

执行可能向真实设备发送数据的自动化场景；必须显式授权，失败即停止

- 操作能力：破坏性（AI 不可调用）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` |  |
| `timeout_ms` | integer |  | `600000` |  |

返回：{ok, completed, results}

### `script.delete`

删除解析脚本文件

- 操作能力：破坏性（AI 不可调用）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string | 是 | `""` | 脚本名 |

返回：{deleted}

### `session.close`

关闭会话连接；delete=true 时释放脚本进程并删除会话（可同名重建）

- 操作能力：破坏性（AI 不可调用）

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `name` | string |  | `""` | 会话名，空则当前会话 |
| `delete` | bool |  | `False` | 是否删除会话并释放其脚本 Worker（默认只断连接） |

返回：{closed, deleted, actions, active?}

---

## 返回结构约定

成功：

```json
{"ok": true, "command": "frames.tail", "result": [...], "elapsed_ms": 1.2}
```

失败（不会抛异常给调用方，永远是结构化结果）：

```json
{"ok": false, "command": "port.open", "error": "RuntimeError: 串口未打开", "elapsed_ms": 0.4}
```

## 帧结构

```json
{
  "seq": 12,
  "ts": "17:10:39.555",
  "dir": "rx",
  "len": 10,
  "hex": "EF EF 06 01 1B 58 00 64 00 C8",
  "fields": {"cmd": 1, "ch1": 7000},
  "note": "脚本解析异常"
}
```

`fields` 为 `null` 表示没有激活解析脚本，或该帧被脚本判定为不解析。
