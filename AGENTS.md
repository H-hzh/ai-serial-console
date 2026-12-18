# AGENTS.md · 给 AI 会话的操作手册

> 你（另一个 AI 会话）接手这个项目时，只读这一份文件就能开始干活。
> 命令的完整参数表在 [`docs/COMMANDS.md`](docs/COMMANDS.md)（自动生成，与代码同步）。

---

## 0. 三十秒速览

| 项 | 值 |
|---|---|
| 这是什么 | Python 重写的串口调试助手，**所有能力都是命令**，GUI / AI / 外部 Agent 走同一条通道 |
| 项目根 | 本仓库根目录（下面用 `python` 指代已激活环境里的解释器） |
| Python | 任意 Python 3.10+，依赖见 `requirements.txt`（`pip install -r requirements.txt`） |
| 控制端口 | HTTP `8766`、MCP `8765`（都只监听 `127.0.0.1`） |
| 命令数 | 77（只读 34 / 写入 34 / 危险 9） |
| 解析脚本 | `scripts/receive/*.py`，改文件 ≤100ms 自动热重载 |
| 会话 | 可同时开多路（2 串口 / 串口+TCP），各自独立缓冲与脚本，`session.use` 切换 |

**最小启动**：

```bash
cd <本仓库根目录>
python runsd.py --serve        # 无界面常驻，给 Agent 用
python tools/rpc.py health     # 确认活着，返回 77 条命令
```

安全默认值：**只绑 127.0.0.1、无 token（兼容本机脚本）、危险操作默认禁用**。
需要 token 或放开危险命令时：

```bash
python runsd.py --serve --rpc-token mysecret --rpc-allow-danger
# 客户端从环境变量自动带 token：set SERIAL_RPC_TOKEN=mysecret（Windows）
# SERIAL_RPC_ALLOW_DANGEROUS=1 等价于 --rpc-allow-danger；=0 强制禁用。
# token 只接受 X-RPC-Token 头或 JSON 体 token 字段，禁止 ?token= URL 参数。
# 连续 10 次错误 token 后该来源 5 分钟内返回 429。
# 绑定非回环地址（如 0.0.0.0）时必须配 token，否则拒绝启动；
#   确需裸监听：serve(..., allow_insecure_bind=True) 或 SERIAL_RPC_ALLOW_INSECURE_BIND=1。
```

RPC 请求边界：1 MB 体、POST 必须带合法 Content-Length 且实读字节数必须相等
（短读/提前断开直接 400，不执行命令）、JSON 必须是对象、10 秒读超时、
最多 8 并发；超限分别返回 400/411/413/408/429。

---

## 1. 我能做什么 / 不能做什么

**能做**：开关串口、开关 TCP/UDP、发帧、收帧、抓时间窗数据、写/改/验证/激活解析脚本、读解析结果、批量发送预置命令集、运行可复用 Scenario Runner 场景、查审计日志、定时发送。

**不能做**：点界面按钮（GUI 是给人类看的，我走命令总线）；硬实时闭环（HTTP + 推理有 0.1~3s 延迟，只能"发一条、等、判断、再发"）。

**同一时刻只能有一个进程占用串口。** GUI 模式和 `--serve` 模式都会持有端口，别同时开两个去开同一个 COM 口。
串口与 TCP/UDP 在**同一个会话内**互斥：一边开着时另一边会拒绝打开。

**多路并行**：需要同时收两路数据时，新建会话再连接，各自独立：

```bash
rpc.py call session.create '{"name":"s2"}'
rpc.py call session.use    '{"name":"s2"}'
rpc.py call port.open      '{"port":"COM7","baud":9600}'   # 第二路串口
rpc.py call session.use    '{"name":"default"}'            # 切回第一路
rpc.py call session.list
```

每路有自己的帧缓冲、激活脚本、字符编码；`send` / `query` / `frames.*` 都作用在当前会话。

## 1.1 连接类型（换传输，命令名不变）

`send` / `query` / `frames.*` 三种传输通用，只是建立连接的调用不同：

| 类型 | 建立连接 | 关键参数 |
|---|---|---|
| 串口 | `port.open` | `port`（`COM3` 或 `loop://`）/ `baud` / `parity` / `stopbits` |
| TCP 客户端 | `link.connect` | `kind="tcp-c"`，`remote_ip` + `remote_port` |
| TCP 服务端 | `link.connect` | `kind="tcp-s"`，`local_port`（`local_ip` 可空=0.0.0.0） |
| UDP | `link.connect` | `kind="udp"`，`local_port`，可选 `remote_ip`/`remote_port` |

```bash
rpc.py call link.connect '{"kind":"tcp-c","remote_ip":"192.168.111.10","remote_port":8989}'
rpc.py call link.connect '{"kind":"tcp-s","local_port":8989}'
rpc.py call net.hosts                        # 远端 IP 候选：回环 / 本机网卡 / 最近连过
rpc.py call link.status                       # 看对端列表与最近活跃对端
rpc.py call send '{"data":"01 04 00 00 00 08","target":"192.168.1.5:51234"}'   # 服务端多客户端时指定目标
rpc.py call link.disconnect '{}' --danger
```

---

## 2. 三条控制通道

优先用 **HTTP JSON**，它最适合被脚本调用；MCP 适合在客户端里挂连接器。

```bash
# ① HTTP（推荐）
curl -s --noproxy '*' -X POST http://127.0.0.1:8766/call \
     -H "Content-Type: application/json" \
     -d '{"command":"frames.tail","args":{"n":5}}'

# ② 自带客户端（输出已格式化，省得自己解析）
python tools/rpc.py call frames.tail '{"n":5}'
python tools/rpc.py call port.close '{}' --danger   # 危险命令
python tools/rpc.py status

# ③ MCP（给 WorkBuddy / Claude Desktop 挂连接器用）
#    http://127.0.0.1:8765/mcp
#    工具：serial_list_commands / serial_call / serial_snapshot
```

请求体格式固定：

```json
{"command": "命令名", "args": {"参数": "值"}, "allow_dangerous": false}
```

响应永远是结构化结果，**不会抛异常**：

```json
{"ok": true,  "command": "frames.tail", "result": [...], "elapsed_ms": 1.2}
{"ok": false, "command": "port.open", "error": "RuntimeError: 串口未打开", "elapsed_ms": 0.4}
```

`GET /health` 看存活，`GET /commands` 拿全部 schema，`GET /audit` 看谁干了什么。
所有命令调用（成功/失败/危险拦截）由 `CommandBus` 追加到 `logs/audit.log`（JSONL），入队前统一脱敏（内存/磁盘/HTTP 三出口一致无凭据明文），写盘失败旁路、超 2MB 轮转；内存留最近 800 条供查询。`logs/` 已被 gitignore。

> 界面上的 AI 对话面板**默认收起**（省屏幕）。展开：顶栏「AI 控制 ▸」按钮、`Ctrl+I`、右缘竖向拉手、左侧「AI 助手」导航项（第一次点）；
> 收起：面板头部 `×`、展开态面板左缘拉手、顶栏按钮再点一次、`Ctrl+I`、再点一次「AI 助手」导航项。收起后导航高亮自动回到之前选中的项。
> 拉手始终可见（收起贴右缘 / 展开贴面板左缘），顶栏按钮文字随状态切换 `▸/◂`。
> 收起不影响任何命令能力——AI 控制走的是总线，不是那个面板。
> 界面为深色主题（顶栏可切浅色），整体布局见 `tests/ui_mockup_v2.html` 效果图。

---

## 3. 标准作业流程

### 流程 A：接入真实设备并解析协议

```bash
# 1) 找口（不要猜 COM 号）
rpc.py call port.list
#    → [{"port":"COM3","description":"USB-SERIAL CH340","hwid":"USB\\VID_1A86..."}]

# 2) 开
rpc.py call port.open '{"port":"COM3","baud":115200,"gap_ms":15}'

# 3) 观察（先看真实字节再动手写解析，绝不凭猜）
rpc.py call query '{"data":"01 04 00 00 00 08","timeout_ms":400}'
#    持续输出用：rpc.py call frames.capture '{"ms":2000,"contains":"EF EF"}'
#    设备会在请求间隙主动上报时，给 query 加应答过滤器，避免把上报帧当应答：
rpc.py call query '{"data":"01 04 00 00 00 08","response_matcher":{"contains":"01 04 10"}}'
#    matcher 支持 hex/contains/prefix/dir/min_len/max_len/fields（可叠加）；
#    未匹配的帧仍留在缓冲里，可用 frames.tail/capture 观察。

# 4) 写脚本（代码字符串走 JSON，注意转义；大段脚本建议先写文件再读取）
rpc.py call script.create '{"name":"dev_a","code":"def parse(raw):\n    ..."}'

# 5) 必须回放验证，ok=true 才继续
rpc.py call script.validate '{"name":"dev_a","last_n":30,"limit":5}'

# 6) 激活，之后新帧自动带 fields
rpc.py call script.activate '{"name":"dev_a"}'

# 7) 再发一帧，读结构化结果
rpc.py call query '{"data":"01 04 00 00 00 08"}'
```

### 流程 B：没有硬件时验证全链路

用 `loop://` 虚拟口（发什么收什么）：

```bash
rpc.py call port.open '{"port":"loop://","baud":115200,"gap_ms":10}'
rpc.py call query '{"data":"EF EF 06 01 1B 58 00 64 00 C8","timeout_ms":400}'
```

### 流程 C：改脚本并重新验证（脚本坏了不能中断采集）

```bash
rpc.py call script.read '{"name":"dev_a"}'          # 先看现状
rpc.py call script.update '{"name":"dev_a","code":"..."}'   # 语法错会拒绝落盘
rpc.py call script.validate '{"name":"dev_a"}'      # 再回放
rpc.py call script.state                            # 激活项 / 错误数 / 最近错误
```

脚本文件改动会被自动热重载，`script.update` 后即使不重新 activate 也生效。

### 流程 D：接 TCP 设备

```bash
rpc.py call link.connect '{"kind":"tcp-c","remote_ip":"192.168.111.10","remote_port":8989,"gap_ms":30}'
rpc.py call query '{"data":"00 01 00 00 00 06 01 04 00 00 00 08","timeout_ms":800}'
rpc.py call link.status
rpc.py call link.disconnect '{}' --danger
```

做服务端让设备来连你：

```bash
rpc.py call link.connect '{"kind":"tcp-s","local_ip":"192.168.111.200","local_port":8989}'
rpc.py call frames.capture '{"ms":5000}'       # 等设备连上来并发数据
rpc.py call link.status                        # peers 里能看到设备地址
```

### 流程 E：用扩展命令批量轮询

预置一组帧存成"命令集"，一键顺序发出并逐条收应答。这是原软件"扩展命令"表格的等价物。

```bash
# 整表覆盖写入（AI 一次写完，最常用）
rpc.py call macro.put '{"set":"轮询","items":[
  {"label":"读8","data":"01 04 00 00 00 08","encoding":"hex"},
  {"label":"读16","data":"01 04 00 00 00 10","encoding":"hex"},
  {"label":"跳过项","data":"FF","encoding":"hex","enabled":false}]}'

rpc.py call macro.get '{"set":"轮询"}'                       # 回读确认
rpc.py call macro.send_item '{"set":"轮询","index":0}'        # 只发第 1 条（0 基）
rpc.py call macro.run '{"set":"轮询","interval_ms":120,"reply_ms":200}'   # 全发并收应答
```

`macro.run` 返回 `{sent, skipped, results:[{index,label,data,ok,frames}]}`，
`frames` 就是每条命令的应答帧，已经过当前激活的解析脚本。
`enabled:false` 的条目会被跳过，不用删掉。

**循环发送**（按间隔反复轮询，直到手动停）：

```bash
rpc.py call macro.loop_start '{"set":"轮询","interval_ms":120,"reply_ms":100}'
rpc.py call macro.loop_status            # {running, round, config, last_error}
rpc.py call macro.loop_stop              # 立刻停，不用等当前轮跑完
```

- `rounds` 默认 0 = 一直循环；给个正数则跑完该轮数自动停（测试时用它保证有界）。
- 只发 `enabled:true` 的行；循环期间改表格不会生效，要停→改→再开。
- 断链或发送异常会自动中止循环，并在 `last_error` 留原因；`port.close` / `link.disconnect`
  也会先停循环。
- ⚠️ `interval_ms` 可以给到 10ms，没人拦你——对真实设备别开这么猛，容易把设备打挂。

存储位置 `profiles/commands/<命令集>.json`，纯文本，可直接编辑。

---

## 4. 解析脚本契约

**放哪、怎么生效**：脚本就是普通 `.py` 文件，直接放在 `scripts/receive/` 下即可，
不需要注册、不需要重启——文件改动 ≤100ms 自动热重载。

```bash
# 方式一：直接用命令写（推荐，会自带语法校验）
rpc.py call script.create '{"name":"dev_a","code":"def parse(raw):\n    ..."}'

# 方式二：拿到路径自己写文件，效果一样
#   <本仓库根目录>/scripts/receive/dev_a.py
```

⚠️ **写文件不会自动激活**。热重载只对"当前已激活的那个脚本"生效；
新脚本要么 `rpc.py call script.activate '{"name":"dev_a"}'`，要么在界面下拉里选它。
激活前建议先 `script.validate` 回放。

**文件名**：字母、数字、中文、下划线、短横线、点、空格、括号都可以；
最终存成 `<名字>.py`。别用路径分隔符。

**硬性要求**（缺一不可）：

| 要求 | 不满足的后果 |
|---|---|
| 是合法 Python | `script.create/update` 直接拒绝落盘（先 `compile()` 校验） |
| 有可调用的 `parse(raw: bytes)` | 激活时报"脚本缺少 parse(raw) 函数" |
| `parse` 返回 `dict` 或 `None` | 返回别的类型会被包成 `{"value": ...}`，字段名不好用 |
| 不 `import` | 脚本在受限命名空间里跑，`import` 没有意义 |

**软约束**：单帧内快速返回（毫秒级），不要 sleep、不要做重活，否则拖慢收帧。

**执行保护（默认 process）**：主进程只做读源码/大小/`compile()` 语法检查，**不执行用户脚本**。
`LOAD/PARSE/RENDER/RENDER_HTML` 全在子进程跑；`script.validate` 用临时 Worker 回放，
不污染已激活脚本。单帧默认 500ms 超时（`script.timeout` 可调），超时 kill 子进程；
连续超时 3 次自动停用；Worker 崩溃最多重建一次并重新 LOAD，再失败则安全停用且只影响本会话。
`while True` 无出口在 `script.create/activate` 时给 warnings。超时帧 `fields.__error__`
写明原因，采集不中断。`script.state` 看 `timeouts` / `last_error` / `isolation` /
`worker{job}`（含 OS 级护栏的实际状态与降级原因）。

**Windows Job Object（process 模式）**：每个 Worker 一个 Job，内存默认 512MB、
CPU 硬上限默认 25%，`KILL_ON_JOB_CLOSE` + `TerminateJobObject` 在超时/kill/退出时
连同孙进程一起清理。超限的分配在脚本里表现为 `MemoryError`。`worker.job.status=active`
表示护栏全部生效；`degraded` 表示部分限制失败（读 `reason` 看失败项）；
`inactive` 表示平台级不可用。`--script-job-required` 是严格校验：Job 创建、
进程关联、每一项已启用的内存/CPU 限制都必须成功，否则拒绝启动 Worker。

IPC 两侧都做有界行读取（`readline(MAX_MESSAGE_BYTES + 1)`），超长行在读阶段阻断；
Worker 回 `INVALID` 并以退出码 2 结束。`loads()` 先剥行尾 `\r\n` 再算长度（正好 1MB
的合法消息可通过），字节超限（含多字节 UTF-8）抛 `MessageTooLarge` 并终止 Worker。`ProcessWorker.shutdown()` /
`ScriptEngine.close()` 幂等且注销 atexit 回调；退出统一走 `App.close()`（GUI 关窗、
CLI 退出、`--serve` Ctrl+C 均已接入），释放所有会话的连接/Worker/Job 句柄。
`session.close` 默认只断连接；传 `delete=true` 时额外释放该会话的脚本 Worker/Job
并移除会话项（同名可重建，关闭当前会话自动切到 default），会话数上限 32。

```bash
python runsd.py --serve --script-memory-mb 256 --script-cpu-percent 10
python runsd.py --serve --script-job-required   # 没护栏就拒绝启动 Worker
# 或 SERIAL_SCRIPT_JOB_MEMORY_MB / SERIAL_SCRIPT_JOB_CPU_PERCENT / SERIAL_SCRIPT_JOB_REQUIRED=1
```

模式切换：`python runsd.py --serve --script-isolation thread`（或 `SERIAL_SCRIPT_ISOLATION=thread`）。
`thread` 是高频回退模式，仍在宿主 `exec()` 用户代码、只有 `settrace` 超时保护，
**不提供故障隔离且不受 Job 约束**；显式命令行参数优先于环境变量。进程隔离不是完整沙箱——
子进程与宿主同用户权限，Job 只管内存/CPU/进程树，不做权限隔离，
受限 builtins/禁 import 仍是纵深防御。

```python
def parse(raw: bytes) -> dict | None:
    """返回结构化字段；返回 None 表示该帧不解析。"""
    ...

def render(fields: dict) -> str:        # 可选：纯文本，给日志 / AI / CLI 看
    ...

def render_html(fields: dict) -> str:   # 可选：富文本，只给界面接收区用
    ...
```

- **不允许 `import`**，内建函数走白名单。
- 可用助手：`u16be/u16le/u32be/s16be/u16/s16/crc16_modbus/hexs/struct`
  `hexs(raw, True)` → 空格分隔大写 HEX。
- 抛异常不会中断采集，该帧 `fields` 变成 `{"__error__": "..."}`，同时 `script.state.errors +1`。

**`render_html` 的限制**：接收区是 `QTextEdit`，只吃 **Qt 富文本子集**。可用
`font-family / color / background-color / font-size / font-weight / font-style / line-height /
<div> / <span> / <br> / &nbsp;`；**不要用** `display:inline-block`、`margin`、`padding` 之外很少、
`flex`、`min-width` —— 这些会被忽略，排版会挤在一起或整段回退成纯文本。
多个值并排时用 `&nbsp;` 撑间距，不要指望 CSS 的 margin。
`render_html` 抛异常时界面自动回退到 `render()` 的纯文本，不会中断收帧。

**模板 1：帧头 + 长度 + 通道值**

```python
def parse(raw: bytes):
    if len(raw) < 6 or raw[0] != 0xEF or raw[1] != 0xEF:
        return None
    length = raw[2]
    if len(raw) < length + 3:
        return None
    return {
        "cmd": raw[3],
        "ch1": u16be(raw, 4),
        "ch2": u16be(raw, 6),
        "crc_ok": crc16_modbus(raw[:-2]) == u16le(raw, len(raw) - 2),
    }
```

**模板 2：Modbus RTU 读保持寄存器应答**

```python
def parse(raw: bytes):
    # 01 04 04 00 64 00 C8 CRC_L CRC_H
    if len(raw) < 5 or raw[1] != 0x04:
        return None
    nbytes = raw[2]
    values = [u16be(raw, 3 + i * 2) for i in range(nbytes // 2)]
    return {"slave": raw[0], "count": len(values), "values": values}
```

---

## 4.5 常用增强命令

**字符编码**（设备回中文乱码时先改这个）：

```bash
rpc.py call codec.list
rpc.py call codec.set '{"codec":"gbk"}'     # utf-8/gbk/gb18030/big5/shift_jis/latin-1
```

**校验计算**（不用再写脚本算 CRC）：

```bash
rpc.py call checksum.calc '{"algo":"crc16_modbus","data":"01 04 00 00 00 08"}'
# → {"hex":"...","bytes_be":".. ..","bytes_le":".. .."}
# algo: crc16_modbus / crc16_ccitt / crc8 / lrc / sum8 / sum16 / xor8

rpc.py call checksum.infer '{"data":"01 04 00 00 00 08 F3"}'   # 反推校验算法 → best=lrc
```

**帧定界规则**（设备连续发送 / TCP 粘包时必用，替代 gap 断帧）：

```bash
rpc.py call framing.templates                                   # 看内置模板
rpc.py call framing.test '{"template":"ef16_rsp","hex":"EF EF 00 05 ..."}'  # 离线验证切帧
rpc.py call framing.set  '{"template":"ef16_rsp,adc32_ff8"}'    # 应用（对已连接即时生效）
rpc.py call framing.get                                          # 回读当前模式/规则
rpc.py call framing.clear                                        # 恢复空闲(gap)断帧
```

模板：`adc32_ff8`(定长40) / `ptc_a1`(定长24) / `ef16_rsp`(EF EF+len+sum+尾) /
`fefe_ota`(FE FE+len) / `modbus_rtu`。也可传 `rules=[{mode,header,length,len_offset,len_size,...}]`
自定义（`mode`: fixed/header/raw/modbus）。界面左侧「断帧 → 规则…」可图形化配置。

Modbus 规则支持 `direction`：`master`（按请求长度切）/ `slave`（按响应长度切）/
`auto`（默认，两方向候选 + CRC 消歧）。工业现场建议显式指定，避免 CRC 碰撞时
短帧前缀被误切；auto 模式下会扫描帧起点跳过噪声，多个候选都通过 CRC 时优先
像连续多帧的短帧，否则取更长候选。

**帧结构探测**（接陌生设备，不知道帧头/长度字段时）：

```bash
rpc.py call frames.inspect '{"last_n":50}'   # 从缓冲帧推公共头/尾/长度字段，给 framing.set 的 rule 建议
```

**校准分析**（8 路 ADC + A1 温度，找稳定段算系数 K）：

```bash
rpc.py call calib.analyze '{"path":"exports/uid8读取adc.csv"}'   # 8 路 stable:{counts,ohm,k,ppm}
rpc.py call calib.export  '{"path":"exports/uid8读取adc.csv"}'   # 导出稳定段数据行 TXT
# 采原始数据前必须把该芯片组系数置 1.0，否则 F1 计数已被补偿，会重复补偿
```

**485 OTA 帧工具**（手动跑 A 方案升级协议，配合 send/query）：

```bash
rpc.py call ota.build   '{"addr":255,"cmd":17,"payload":"00 00 10 00"}'  # 0x11 BEGIN
rpc.py call ota.packets '{"path":"firmware.bin"}'                         # 切成 DATA 包序列
rpc.py call ota.parse   '{"hex":"FE FE 07 FF 11 00 00 10 00 23"}'         # 解析应答
# cmd: 0x01 PING / 0x05 进升级 / 0x11 BEGIN / 0x12 DATA / 0x13 END；len=3+payload，末尾 sum8
```

**配置分享**（连接参数+脚本源码+编码+断帧规则打包）：

```bash
rpc.py call profile.export '{"name":"现场柜A"}'           # 导出 JSON（含激活脚本源码）
rpc.py call profile.import '{"path":"exports/profile-现场柜A.json"}'  # 导入并注册
```

**缓冲上限**（每帧约 7 KB，含解析字段）：

```bash
rpc.py call frames.set_capacity '{"capacity":20000}'   # 100~200000，立即生效并记住
```

默认 10000（约 70 MB）。按本机 17 帧/秒算，10000 帧≈10 分钟历史；
调大前先估内存：`帧数 × 7 KB`。设置在 `profiles/settings.json`。

**导出与离线回放**（没设备也能调协议）：

```bash
rpc.py call frames.export '{"fmt":"csv"}'            # 落到 exports/，含时间/来源/HEX/字段
rpc.py call frames.replay '{"path":"exports/default-20261029-112323.csv","limit":200}'
```

回放会把帧重新过一遍当前激活的脚本，`parsed` / `failed` 告诉你脚本能覆盖多少。
回放是**按帧头切帧**的（不是逐行），碎片行会自动拼回整包；帧的时间戳沿用 CSV 里的
原始采集时间，界面标 `<replay>` 但仍显示当时的时间，便于和实时数据对照。

**会话配置**（多台设备来回切）：

```bash
rpc.py call profile.save  '{"name":"现场柜A"}'   # 存连接参数+脚本+编码
rpc.py call profile.list
rpc.py call profile.apply '{"name":"现场柜A"}'   # 自动连接+激活脚本+设编码
```

**Modbus 寄存器映射**（应答自动带上寄存器名）：

```bash
rpc.py call modbus.map.put '{"slave":1,"registers":{"0":{"name":"温度1","unit":"℃"},"8":{"name":"湿度1"}}}'
```

映射按"最近一次读寄存器请求"的起始地址对齐；应答帧的 `fields._modbus` 里会有
`{addr, name, unit, value}` 数组，界面接收区会在帧下面多显示一行寄存器表。

## 5. 已知陷阱（都是踩过的）

| # | 陷阱 | 后果 | 正确做法 |
|---|---|---|---|
| 1 | `send` 之后另调 `frames.capture` | 快设备的应答在第二次调用前就到了，被当历史帧漏掉 | **用 `query`**，发送+等待+收帧在一次调用内 |
| 2 | 开了 VPN / 系统代理，访问 `127.0.0.1` | 返回 `502 Bad Gateway`，像是服务坏了 | curl 加 `--noproxy '*'`；`tools/rpc.py` 已强制 `ProxyHandler({})` |
| 3 | 串口已被占用还去 `port.open` | `RuntimeError: 串口已打开，请先关闭` | 先 `port.status` 判断，必要时 `port.close`（危险命令，带 `--danger`） |
| 4 | 连续数据流靠"空闲断帧"切分 | 设备不停发（无 15ms 空隙）时会粘成一大帧 | 用 `framing.set` 配帧定界规则（内置模板或自定义），或 `frames.inspect` 先探测结构 |
| 5 | 脚本被当成沙箱 | 白名单只挡误伤，挡不住蓄意代码 | 不要运行来源不明的脚本 |
| 6 | 用 `&` / `nohup` 起 `--serve` | 进程随 shell 退出被清理，端口消失 | 用受管后台任务启动，或在前台单开一个终端 |
| 7 | 直接 `rm` 脚本目录里的文件纠结是否生效 | 激活项被删后 `script.state.active` 仍指向旧名 | 用 `script.delete`，它会先停用再删 |
| 8 | 忘记 `allow_dangerous` | 危险命令永远返回 `ok:false` | 明确要用时带 `--danger`，并在回复里说明理由 |
| 9 | 把 TCP 当成有帧边界 | 连续发送不间歇时多帧粘成一帧 | TCP 是字节流，靠 `gap_ms` 空闲断帧；有长度字段的协议在脚本里自己切 |
| 10 | TCP 服务端还没客户端就去 `send` | 报"没有已连接的客户端" | 先 `frames.capture` 等 peers 出现，或 `link.status` 确认 |
| 11 | 串口开着就去 `link.connect` | 报"串口还开着，请先 port.close" | 先关一边再开另一边 |
| 12 | `macro.run` 前没 `macro.put` | 发的是磁盘上的旧表，不是你以为的内容 | 先 put 再 run；界面点"全部发送"时也会先落盘 |

---

## 6. 故障排查表

| 现象 | 原因 | 动作 |
|---|---|---|
| 连不上 8766 / `10061 拒绝` | 服务没起 | `runsd.py --serve` |
| `link.connect` 报 `连接 ... 失败: 10061` | 对端端口没在监听 / IP 错 | 先 `ping`，再确认设备确实在监听该端口 |
| `link.connect` 报 `监听 ... 失败: 10048` | 端口已被占用 | 换端口，或用 `netstat -ano` 找出占用该端口的进程 |
| UDP `send` 报"还没有对端地址" | 还没收到过包 | 指定 `remote_ip`/`remote_port` 打开，或先让设备发一包 |
| 返回 `502 Bad Gateway` | 系统代理劫持了 localhost | 加 `--noproxy '*'`，或用 `tools/rpc.py` |
| `[WinError 5] 拒绝访问` 开串口 | 被别的程序占用（旧串口助手、另一个 Python 进程、GUI 实例） | `tasklist` 找占用进程，或先关掉别的实例 |
| `query` 返回 `timeout: true` | 设备没应答：波特率/接线/地址错 | 核对 `port.status` 参数；用 `frames.capture` 看有没有自发数据 |
| 帧有了但 `fields` 全是 `null` | 没激活脚本，或脚本对该帧返回 `None` | `script.state` 看 active；`script.validate` 回放看结果 |
| `fields` 里有 `__error__` | 脚本运行时异常（越界、类型） | `script.state.last_error`，或 `script.validate` 的 `trace` 字段 |
| `script.create` 报 FileExistsError | 同名脚本已存在 | 用 `script.update` 覆盖，或换名 |
| 接收区看到但 CLI 读不到 | 用的是另一个进程/另一个服务实例 | 确认只有一个 `--serve`，且端口一致 |

---

## 7. 不要做的事

- ❌ 不要为了"看看界面"去启 GUI 再让 Agent 控制同一个串口 —— 端口会冲突。
- ❌ 不要直接改 `Settings\settings.dat`（运行中的设置数据库，非明文，会被覆盖）。
- ❌ 不要在没 `script.validate` 通过的情况下 `script.activate` —— 坏脚本会让整条采集链的 `fields` 全变错误。
- ❌ 不要用 `frames.tail` 拉几百帧塞进上下文，用 `capture` + `contains` 过滤，或先激活脚本读字段。
- ❌ 不要假设串口已打开，任何操作前先 `port.status`。

---

## 8. 文件地图

```
core/bus.py           命令总线（命令表 / 三级风险 / 审计）+ 事件总线
core/frames.py        帧模型、环形缓冲（默认 10000，可调）、断帧策略（gap + 规则双模式）
core/waveform.py      实时波形数据层（按会话/字段环形缓冲、脚本 _wave 声明通道、_wave_colors 声明颜色、无声明回退展开，纯 Python 无 Qt）
core/framing.py       帧定界规则模型（帧头/长度/帧尾/校验）+ 内置协议模板
core/serial_mgr.py    串口读写线程，唯一持有 pyserial 句柄
core/scripts.py       脚本引擎（加载 / 校验 / 回放 / 热重载 / 超时熔断 / 隔离模式）
core/script_job.py    Windows Job Object 护栏（内存/CPU 硬上限、进程树清理、降级）
core/script_process.py 宿主侧 Worker 代理（JSONL IPC / 超时 / 重建上限）
core/script_worker.py  子进程入口（用户代码唯一执行点）
core/net_mgr.py       TCP 客户端 / TCP 服务端 / UDP，与串口同样的 open/write/status 契约
core/macros.py        扩展命令集存储（profiles/commands/*.json）
core/app.py           装配层 + 77 条命令的实现 ← 加新命令改这里
agent/llm.py          内置 AI 的 tool calling 循环
agent/prompt.py       系统提示词（约束"先观察再写脚本"）
agent/tools.py        命令表 → OpenAI tools schema
mcp_server.py         MCP 服务端
rpc_server.py         HTTP JSON 控制端点
tools/rpc.py          控制客户端 CLI
tools/gen_docs.py     从命令表生成 docs/COMMANDS.md
ui/main_window.py     PySide6 界面
tests/smoke_ui.py     界面冒烟测试（产出截图）
tests/check_ai_handle.py  AI 面板双向拉手 / 头部 × 收起 / 顶栏按钮状态化 / 不遮挡底部按钮验证（25 项）
tests/check_nav_combo.py  导航高亮互斥 + 标签页联动 + AI 助手项开关面板 + 工作空间折叠 + 统一 chevron 箭头验证（23 项）
tests/check_profile_delete.py  配置行删除按钮：确认删除 / 取消保留 / dangerous 放行 / 空下拉框保护（7 项）
tests/check_startup_layout.py  启动布局：show() 后默认尺寸按屏幕比例自适应（防压到最小）+ 字体警告 + 左栏宽度 + 会话/配置两行 + 拉手避让（8 项）
tests/check_security_import.py  配置导入路径穿越（P0/RCE）：../、绝对路径拒绝 + 语法预校验 + 覆盖备份 + 导出防护（13 项）
tests/check_modbus_framing.py  Modbus RTU 请求/响应双向分帧：CRC 消歧 + 读/写/异常 + 粘包半包噪声（18 项）
tests/check_query_race.py  并发 query 事务锁：第二事务被挡 + 起点唯一 + 应答不串扰（8 项）
tests/check_security_rpc.py  HTTP RPC：token 全端点鉴权 + 危险操作默认禁用 + 请求边界 + 限流（24 项）
tests/check_framing_health.py  断帧超限可观测性：丢弃计数/事件 + drop/emit 策略 + stats（19 项）
tests/check_query_matcher.py  query 应答过滤：主动上报消歧 + 多条件叠加 + 总线透传（20 项）
tests/check_framing_threads.py  帧缓冲线程安全：4 生产/2 消费/1 统计并发不丢帧（6 项）
tests/check_import_atomic.py  配置导入事务：原子写 + 失败回滚 + 大小/保留名边界（16 项）
tests/check_modbus_direction.py  Modbus 方向参数 + CRC 碰撞消歧 + 随机噪声模糊 + 碰撞诊断计数（21 项）
tests/check_modbus_bound.py  Modbus 半包缓冲有界：噪声裁剪 + 半包超时 + 统计 + 噪声中合法帧（10 项）
tests/check_security_bind.py  RPC 短读防护（提前断开不执行命令）+ 非回环强制 token + 显式逃生开关（7 项）
tests/check_script_worker.py  脚本 Worker 进程基础设施 Phase 1：JSONL 边界 + 子进程执行 + 超时 kill + 崩溃/协议错 + 重建 + 无孤儿（30 项）。仅测新增三层，未接入 ScriptEngine
tests/check_script_isolation.py  进程隔离 Phase 2：主进程零 exec + validate 临时 Worker 隔离 + render/render_html 死循环不阻塞 + 崩溃跨会话隔离 + 重建上限 + 无孤儿 + 热重载清状态 + P50/P95/P99（24 项）
tests/check_script_job.py  Windows Job Object 加固：回读/实测 + 孙进程清理（闸门去竞态）+ strict 故障注入 + 生命周期清理 + 配置透传（44 项）
tests/check_ipc_bounds.py  IPC 有界读取与边界：超长行读阶段阻断 + Worker 拒绝 + 宿主标记故障 + 正好 MAX / MAX+1 带换行 / 多字节 UTF-8 按字节超限（12 项）
tests/check_multisession_close.py  多会话退出清理：多 Session 独立 Worker + 部分连接 + 定时器/宏循环线程，App.close 全释放且幂等（9 项）
tests/check_close_threads.py  App.close 线程退出：正常关闭无警告 + 卡住线程记 close_warnings + close_incomplete 事件 + 幂等（8 项）
tests/check_event_bus.py  EventBus 丢事件统计：满队列丢弃计数 + stats 快照 + 发布不阻塞 + 退订（11 项）
tests/check_arg_validation.py  命令参数校验：未知键/拼写错报错 + enum/min/max/min_len/max_len + 类型收敛 + BUS_STRICT_ARGS=0 兼容开关（13 项）
tests/check_reload_race.py  热重载并发竞态：锁外加载期间 activate(B)/deactivate 不覆盖当前 executor + 新 Worker 关闭无泄漏（10 项）
tests/check_audit_log.py  审计落盘与脱敏统一：JSONL 追加 + 字段完整 + 失败/危险拦截留痕 + 敏感参数脱敏（连字符键）+ 内存/磁盘出口一致无明文 + 写盘失败旁路 + 超限轮转 + 未配置不落盘（18 项）
tests/check_waveform.py  波形数据层：数值筛选 + 有界环形缓冲 + 多会话隔离 + 嵌套展开 + 深度截断 + 清空/快照 + _wave 声明/回退 + _wave_colors 配色校验/改色/序号（40 项）
tests/check_waveform_ui.py  实时波形 UI：波形页 + 通道发现 + 勾选出曲线 + 点数上限 + 冻结/清空 + 脚本 _wave 8 路通道/无元数据 + 脚本色写 pen + 默认 8 色（18 项）
tests/check_net_init.py  NetManager 初始化：首次 link.connect(TCP/UDP) 不预置 framing 成功 + open 前 framing_status 不抛 + 既有路径不破坏（8 项）
tests/check_net_lifecycle.py  NetManager 生命周期：Peer 退出按对象身份注销 + _last_peer 切换存活连接 + write 跳过已断连接 + TCP/UDP 快速重连无残留线程/无串扰（13 项）
tests/check_agent_choices.py  AI 异常响应：空/非列表 choices + 缺 message 转结构化 error，正常 reply 不变（5 项）
tests/check_mcp_snapshot.py  MCP snapshot：命令失败返回结构化错误而非 KeyError，正常路径不变（5 项）
tests/stress_modbus.py  Modbus 规模压力：随机帧 + CRC 碰撞 1 万组（FULL=10 万）+ 持续噪声缓冲有界。单独跑，不进默认 check_*
tests/stress_proto.py  TCP 粘包/半包 1 万组 + Query 并发 1000 + RPC 非法 1000 + 导入回滚 100（FULL 各 3 倍）。单独跑
tests/demo_agent_control.py  外部 Agent 控制全流程演示（可当接入模板）
runsd.py              入口：GUI / --cli / --serve / --selftest
scripts/receive/      解析脚本目录
profiles/commands/    扩展命令集（JSON，可手改）
docs/COMMANDS.md      命令参考（自动生成）
```

## 9. 改动后必跑的回归

```bash
python runsd.py --selftest        # 59 项，必须全 PASS
python tests/smoke_ui.py          # 界面两个标签页 + 类型切换
python tests/check_ai_handle.py   # AI 面板双向拉手 + 头部 × 收起 + 不挡按钮 25 项
python tests/check_nav_combo.py   # 导航互斥 + AI助手开关 + 工作空间折叠 + 统一箭头 23 项
python tests/check_profile_delete.py  # 配置行删除按钮：确认删除 / 取消 / dangerous 7 项
python tests/check_startup_layout.py  # 启动布局 / 默认尺寸 / 字体警告 / 左栏宽度 / 拉手避让 8 项
python tests/check_security_import.py  # 配置导入路径穿越（P0）13 项
python tests/check_modbus_framing.py   # Modbus 双向分帧 18 项
python tests/check_query_race.py       # 并发 query 事务锁 8 项
python tests/check_security_rpc.py     # HTTP RPC 安全默认与请求边界 24 项
python tests/check_framing_health.py   # 断帧超限可观测性 19 项
python tests/check_query_matcher.py    # query 应答过滤器 + 总线透传 20 项
python tests/check_framing_threads.py  # 帧缓冲并发线程安全 6 项
python tests/check_import_atomic.py    # 配置导入原子化与回滚 16 项
python tests/check_modbus_direction.py # Modbus 方向参数与 CRC 碰撞 21 项
python tests/check_modbus_bound.py    # Modbus 半包缓冲有界 / 超时 / 统计 10 项
python tests/check_security_bind.py   # RPC 短读防护 / 非回环强制 token 7 项
python tests/check_script_worker.py   # 脚本 Worker 进程基础设施 Phase 1 30 项（独立三层）
python tests/check_script_isolation.py # 脚本进程隔离 Phase 2 24 项（业务路径）
python tests/check_script_job.py       # Windows Job Object 内存/CPU/进程树 44 项
python tests/check_ipc_bounds.py       # IPC 有界读取与边界 12 项
python tests/check_multisession_close.py  # 多会话退出清理 9 项
python tests/check_waveform.py         # 波形数据层 40 项（含 _wave 声明/回退、_wave_colors 配色）
python tests/check_waveform_ui.py      # 实时波形 UI 18 项（脚本声明通道 + 脚本色 + 默认 8 色）
python tests/check_net_init.py         # NetManager 首次连接初始化 8 项
python tests/check_agent_choices.py    # AI 异常 choices 响应防护 5 项
python tests/check_mcp_snapshot.py     # MCP snapshot 失败解包防护 5 项
python tools/gen_docs.py --check  # 文档与命令表一致

# 规模压力（耗时较长，按需单独跑，不进上面的默认清单）
python tests/stress_modbus.py           # Modbus 随机帧/碰撞 1 万组，约 2s
python tests/stress_proto.py            # TCP 1 万 + Query/RPC 1000 + 回滚 100，约 6s
STRESS_FULL=1 python tests/stress_modbus.py  # 10 万组，约 6s
STRESS_FULL=1 python tests/stress_proto.py   # 各 3 倍规模，约 17s
```

改了命令表就重跑 `python tools/gen_docs.py` 重新生成命令参考，否则 `--check` 会失败。

## 10. 最常用命令速查

```bash
rpc.py call port.list                                    # 有哪些串口
rpc.py call port.open '{"port":"COM3","baud":115200}'    # 开串口
rpc.py call link.connect '{"kind":"tcp-c","remote_ip":"192.168.111.10","remote_port":8989}'  # 开 TCP
rpc.py call query '{"data":"01 04 00 00 00 08"}'         # 发+等+收（核心）
rpc.py call query '{"data":"01 04 00 00 00 08","response_matcher":{"contains":"01 04 10"}}'  # 带应答过滤
rpc.py call frames.tail '{"n":10}'                       # 最近 10 帧
rpc.py call frames.capture '{"ms":2000}'                 # 抓 2 秒
rpc.py call script.create '{"name":"x","code":"..."}'    # 新建解析脚本
rpc.py call script.validate '{"name":"x"}'               # 回放验证
rpc.py call script.activate '{"name":"x"}'               # 激活
rpc.py call macro.run '{"set":"轮询"}'                    # 批量发预置命令集
rpc.py call macro.loop_start '{"set":"轮询","interval_ms":120}'  # 循环发，直到 loop_stop
rpc.py call macro.loop_stop                              # 停循环
rpc.py status                                            # 汇总状态
rpc.py call port.close '{}' --danger                      # 关串口
rpc.py call link.disconnect '{}' --danger                 # 断 TCP
```


## Scenario Runner

场景以 JSON 保存在 `profiles/scenarios/`。通过 `scenario.save/list/get/run/stop/status/delete` 管理；步骤仅支持 CommandBus 命令、有限延时和结果断言。运行时禁止递归调用 scenario 命令及所有 dangerous 命令，失败即停止。单场景最多 100 步、256KB、单次运行最长 10 分钟；停止请求在步骤边界或延时中生效，不能中断正在执行的底层命令。详见 [docs/SCENARIO_RUNNER.md](docs/SCENARIO_RUNNER.md)。


## Protocol Analyzer

`protocol.analyze` 对最近 2~200 帧做只读启发式分析，输出常量字节位置、公共帧头/帧尾、候选长度字段、尾部校验候选和协议特征。分析结果仅作提示，不会自动应用断帧规则或发送设备命令。

## AI 协作边界

AI 可调用 `protocol.analyze` 进行只读分析，并可按用户明确要求保存场景定义。由于 `scenario.run` 可能对真实设备产生写入或控制动作，该命令标记为 dangerous，必须显式授权；AI 不得将“生成/设计场景”推断为“执行场景”。
