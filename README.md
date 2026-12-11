# 串口调试助手 · AI 可控版

一个 Python 重写的串口调试工具，参照「串口调试助手 + TCP/UDP」的交互习惯，但把**AI 控制**
当作第一等需求：大模型不只聊天，它能自己写解析脚本、在历史帧上验证、激活，然后读结构化结果。

## 文档导航

| 文档 | 给谁看 | 内容 |
|---|---|---|
| 本文件 | 人 | 定位、安装、架构、限制 |
| [AGENTS.md](AGENTS.md) | **AI 会话** | 零上下文上手手册：流程、脚本模板、陷阱、排错表 |
| [docs/COMMANDS.md](docs/COMMANDS.md) | 双方 | 69 条命令的完整参数表（自动生成，与代码同步） |

把 AGENTS.md 整份丢给一个新会话，它就能直接接管这个程序，不需要你解释背景。

## 为什么这么设计

传统串口助手把能力锁在按钮里，AI 只能"看截图、点坐标"，既脆又慢。这里的做法是：
所有能力都是**命令**，界面按钮、内置 AI、外部 MCP 三路客户端调同一张命令表。

```
界面 / 内置 AI / 外部 Agent  →  CommandBus  →  串口(唯一持有者)
                                     ↑
                              EventBus（帧到达、状态变化）
```

好处是能力对等：界面上能做的，AI 全都能做；AI 做了什么，审计日志里全能查到。

## 快速开始

需要 Python 3.10+。建议在虚拟环境里装依赖（任选其一）：

```bash
# Windows
python -m venv .venv && .venv\Scripts\activate
pip install -r requirements.txt

# macOS / Linux
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

> `requirements.txt`：`pyserial` / `PySide6` / `openai` / `fastmcp`。核心收发、脚本、网络、GUI 全平台可用。
> 少数工具是 Windows 专属且**不影响主程序**：`tools/to_csv.py`（需 `pip install pywin32` + Excel）、
> `tools/dap_reset.py` / `tools/wholock.py`（用系统 API，无第三方依赖）。
> 校准工具另需可选环境变量 `MD32_PROJECT_DIR`（指向固件工程目录），仅用校准功能时才需要。

之后所有命令都用同一个 `python`（已激活环境里的解释器）：

```bash
# 图形界面（默认在 127.0.0.1:8765 起 MCP 服务）
python runsd.py

# 只开界面
python runsd.py --no-mcp

# 命令行模式
python runsd.py --cli

# 常驻服务（无界面，供外部 Agent 控制）
python runsd.py --serve

# 无硬件自测（loop:// 虚拟串口）
python runsd.py --selftest

# 界面冒烟测试并截图
python tests/smoke_ui.py
```

`loop://` 是 pyserial 的虚拟回环口，发什么收什么，没有硬件也能验证全链路。

## AI 怎么控制它

### 方式一：界面内置对话

右侧「AI 控制」面板（**默认收起**，点标签栏右上角「AI 控制 ▸」或按 `Ctrl+I` 展开），
点「设置」填三项，或者用环境变量：

```bash
set OPENAI_BASE_URL=https://api.deepseek.com/v1
set OPENAI_API_KEY=sk-xxx
set OPENAI_MODEL=deepseek-chat
```

Key 只存内存、不落盘。想让 AI 能调危险命令（关串口、清缓冲、删脚本），
勾选设置里的「允许危险命令」或设 `SERIPORT_AI_ALLOW_DANGEROUS=1`。

典型一句话：

> 打开 COM3，115200，抓 2 秒看看设备在发什么，然后写个解析脚本把通道值取出来，验证后激活。

它会依次：`port.open` → `frames.capture` → `script.create` → `script.validate` → `script.activate`，
每一步结果都回灌给模型，最后告诉你解析出什么。

### 方式二：MCP 接口（外部 Agent 直接控）

应用启动即在 `http://127.0.0.1:8765/mcp` 提供 MCP 服务，工具是：

- `serial_list_commands()` — 拿全部命令与参数 schema
- `serial_call(command, args_json)` — 调任意一条命令
- `serial_snapshot(frames)` — 一次拿状态 + 最近帧

在 WorkBuddy / Claude Desktop / Cursor 里挂上这个地址就能直接操作，
不需要人点按钮，也不需要额外进程（串口是独占资源，MCP 必须跑在应用进程内）。

## 外部 Agent 怎么控制它

三种通道，能力完全一样，都走同一张命令表：

| 通道 | 地址 | 适用 |
|---|---|---|
| HTTP JSON | `POST http://127.0.0.1:8766/call` | **推荐**，curl / 任何语言一行就能调 |
| MCP | `http://127.0.0.1:8765/mcp` | WorkBuddy / Claude Desktop / Cursor |
| CLI | `python runsd.py --cli` | 人工交互、批处理管道 |

启动服务后：

```bash
python runsd.py --serve

# 存活与命令数
curl -s http://127.0.0.1:8766/health

# 调一条命令（读）
curl -s -X POST http://127.0.0.1:8766/call ^
     -H "Content-Type: application/json" ^
     -d "{\"command\":\"frames.tail\",\"args\":{\"n\":5}}"

# 危险命令需显式授权
curl -s -X POST http://127.0.0.1:8766/call ^
     -H "Content-Type: application/json" ^
     -d "{\"command\":\"port.close\",\"allow_dangerous\":true}"
```

也可以用自带客户端，输出格式化好读：

```bash
python tools/rpc.py health
python tools/rpc.py call query '{"data":"01 04 00 00 00 08"}'
python tools/rpc.py call port.open '{"port":"COM3","baud":115200}'
python tools/rpc.py call port.close '{}' --danger
```

`tests/demo_agent_control.py` 是一份完整的"外部 Agent 控制"脚本：
观察原始帧 → 写解析脚本 → 历史帧回放验证 → 激活 → 读结构化结果 → 查审计，
一条命令跑完，可作为接入模板。

⚠️ 两个实战踩过的坑，已经在代码里处理：

1. **`send` + `capture` 两次调用会漏应答。** 快设备的应答可能比你的第二次调用先到，
   被当成历史帧。用 `query` —— 发送、等待、收帧在同一次调用内完成。
2. **开了系统代理时，`127.0.0.1` 也会被代理劫持**，表现为 502 Bad Gateway。
   `tools/rpc.py` 已强制本地直连（`ProxyHandler({})`）；自己写客户端也要注意。

## 命令表

共 69 条：只读 30、写入 32、危险 7。完整参数表见 **[docs/COMMANDS.md](docs/COMMANDS.md)**（由
`python tools/gen_docs.py` 从命令表生成，改代码后重跑即可，不会漂移）。

| 分类 | 命令 | 风险 |
|---|---|---|
| 端口 | `port.list` / `port.status` | readonly |
| | `port.open` | write |
| | `port.close` | dangerous |
| 网络 | `link.connect`（tcp-c / tcp-s / udp） / `link.status` / `net.hosts` | 写 / 只读 |
| | `link.disconnect` | dangerous |
| 收发 | `send` / `timer.start` / `timer.stop` | write |
| | `query`（发+等+收，一问一答必用它） | write |
| 观察 | `frames.tail` / `frames.capture` / `frames.stats` / `frames.inspect` | readonly |
| | `frames.clear` | dangerous |
| 帧定界 | `framing.templates` / `framing.get` / `framing.test` | readonly |
| | `framing.set` / `framing.clear` | write |
| 脚本 | `script.list` / `script.read` / `script.validate` / `script.state` | readonly |
| | `script.create` / `script.update` / `script.activate` / `script.timeout` | write |
| | `script.delete` | dangerous |
| 扩展命令 | `macro.sets` / `macro.get` / `macro.loop_status` | readonly |
| | `macro.put` / `macro.add_item` / `macro.remove_item` / `macro.send_item` / `macro.run` | write |
| | `macro.loop_start` / `macro.loop_stop` | write |
| | `macro.delete_set` | dangerous |
| 会话 | `session.list` / `codec.list` / `codec.set` | 只读 / 写 |
| | `session.create` / `session.use` | write |
| | `session.close` | dangerous |
| 工具 | `checksum.calc` / `checksum.infer` / `send.history` / `net.hosts` | readonly |
| | `frames.set_capacity` / `frames.export` / `frames.replay` | write |
| 校准 | `calib.analyze` | readonly |
| | `calib.export` | write |
| 485 OTA | `ota.parse` / `ota.packets` | readonly |
| | `ota.build` | write |
| 配置 | `profile.list` / `modbus.map.get` | readonly |
| | `profile.save` / `profile.apply` / `modbus.map.put` / `profile.export` / `profile.import` | write |
| | `profile.delete` | dangerous |
| 其他 | `app.status` / `app.audit` | readonly |

危险命令默认被总线拦下，必须显式授权。加新命令只改 `core/app.py`，三路客户端自动获得能力。

## 连接类型

同一套收发/解析/脚本能力，底层换传输即可，命令名不变（`send` / `query` / `frames.*` 通用）：

| 类型 | 关键参数 | 说明 |
|---|---|---|
| 串口 | `port` / `baud` / `parity` / `stopbits` / `flow` | `loop://` 是虚拟回环口，无硬件也能跑全链路 |
| TCP 客户端 | `remote_ip` / `remote_port`，可选 `local_ip` | 主动连设备；远端 IP 是可编辑下拉，候选含 `127.0.0.1`、本机网卡地址、最近连过的地址 |
| TCP 服务端 | `local_ip` / `local_port` | 监听并接受多个客户端，`send` 默认发给最近活跃的那个，可用 `target` 指定 |
| UDP | `local_ip` / `local_port`，可选远端 | 记住最近对端用于回发 |

串口和 TCP 互斥：一边开着时另一边会拒绝打开，避免抢资源。

## 扩展命令（命令集）

对应原软件的"扩展命令"表格：一组预置帧，可勾选启用、可单条发、可一键顺序发并逐条收应答。

- 界面：中间「扩展命令」页，`启用 / HEX / 字符串 / \n / 发送` 五列，行尾按钮就是单条发送
- 存储：`profiles/commands/<命令集>.json`，纯文本，可手改也可让 AI 整表覆盖
- AI 用法：`macro.put` 一次写入整张表 → `macro.run` 顺序发送并返回每条的应答帧

```bash
rpc.py call macro.put '{"set":"轮询","items":[
  {"label":"读8","data":"01 04 00 00 00 08","encoding":"hex"},
  {"label":"读16","data":"01 04 00 00 00 10","encoding":"hex","enabled":false}]}'
rpc.py call macro.run '{"set":"轮询","interval_ms":120,"reply_ms":200}'
```

**循环发送**：按间隔反复轮询所有已启用的行，直到手动停止。

- 界面：底部「循环发送」按钮，按下变「停止循环」，期间「全部发送」自动禁用
- 命令：`macro.loop_start` / `macro.loop_stop` / `macro.loop_status`
- `rounds` 默认 0 = 一直循环；给正数则跑完自动停（测试用）
- 断链、发送异常会自动中止；`port.close` / `link.disconnect` 也会先停循环

```bash
rpc.py call macro.loop_start '{"set":"轮询","interval_ms":120,"reply_ms":100}'
rpc.py call macro.loop_status        # {running, round, config, last_error}
rpc.py call macro.loop_stop
```

`loop_start` / `run` 的 `interval_ms < 20` 且连着真实串口时会返回 `warning`（虚拟口不告警），
提示从机可能被压垮；不强制拦截。

## 协议工具箱

**帧定界**（解决连续发送粘包 / TCP 无帧边界，界面左侧「断帧 → 规则…」可图形化配置）：

```bash
rpc.py call framing.templates                                    # 内置模板
rpc.py call framing.test '{"template":"ef16_rsp","hex":"EF EF ..."}'   # 离线验证切帧
rpc.py call frames.inspect '{"last_n":50}'                        # 从缓冲帧探测帧头/长度/帧尾
rpc.py call framing.set  '{"template":"ef16_rsp,adc32_ff8"}'      # 应用，对已连接即时生效
rpc.py call framing.get                                           # 回读（界面标签同步显示"规则×N"）
rpc.py call framing.clear                                         # 恢复空闲断帧
```

内置模板：`adc32_ff8`(40B) / `ptc_a1`(24B) / `ef16_rsp` / `fefe_ota` / `modbus_rtu`；
也可传自定义 `rules=[{mode,header,length,len_offset,len_size,len_endian,tail,checksum}]`。

**校准分析**（8 路 ADC + A1 温度，找稳定段算系数 K）：

```bash
rpc.py call calib.analyze '{"path":"exports/uid8读取adc.csv"}'   # 8 路 stable:{counts,ohm,k,ppm}
rpc.py call calib.export  '{"path":"exports/uid8读取adc.csv"}'   # 导出稳定段数据行 TXT
```

**校准工具依赖的固件工程路径**：`tools/pt1000.py` / `calib_from_csv.py` / `check_calib_sync.py` /
`wholock.py` 需要 md32 固件工程目录（含 `PT1000分度表.xlsx`、`副本cs1237温度校准.xlsx`、
`Aplication/adc_uid_calibration.h`）。路径不写死在代码里，用环境变量指定：

```bash
export MD32_PROJECT_DIR="D:/path/to/temperature_8_channel - 副本"   # Git Bash
# 或在命令行参数/load_table(path) 里显式传路径
```

未设置时会退回仓库内的 `md32_project/` 占位目录。

**校验反推 / 485 OTA / 配置分享**：

```bash
rpc.py call checksum.infer '{"data":"01 04 00 00 00 08 F3"}'      # → best=lrc
rpc.py call ota.build  '{"addr":255,"cmd":17,"payload":"00 00 10 00"}'
rpc.py call ota.parse  '{"hex":"FE FE 07 FF 11 00 00 10 00 23"}'
rpc.py call ota.packets '{"path":"firmware.bin"}'                # 切成 DATA 包序列
rpc.py call profile.export '{"name":"现场柜A"}'                   # 含激活脚本源码
rpc.py call profile.import '{"path":"exports/profile-现场柜A.json"}'
```


## 界面能力

- **会话 / 配置**：左上角可新建会话并行开多路（每路独立缓冲、脚本、编码）；「配置」一键保存/套用连接参数+脚本+编码
- **断帧规则**：「断帧」行显示当前模式（空闲 / 规则×N，命令改动实时同步）；点「规则…」打开配置对话框，选模板或编辑 JSON，可离线测试切帧再应用
- **接收区**：关键字或 HEX 片段过滤、按来源/槽位筛选、命中高亮，切换过滤会重绘缓存的最近 800 帧
- **发送区**：`↑`/`↓` 翻最近 50 条发送历史；「校验」计算 CRC16/CRC8/LRC 并一键插入发送框
- **导出 / 回放**：CSV 导出（时间/来源/HEX/解析字段），回放把文件里的帧重新过一遍脚本，不连设备也能调协议
- **编码**：utf-8 / gbk / gb18030 / big5 / shift_jis / latin-1，按会话独立设置
- **Modbus 映射**：填好地址→名称后，应答帧自动附寄存器名，接收区多显示一行寄存器表

## 解析脚本契约

脚本放在 `scripts/receive/*.py`，激活后新收到的每帧都会过一遍：

```python
def parse(raw: bytes) -> dict | None:
    """返回结构化字段；返回 None 表示该帧不解析。"""
    if len(raw) < 6 or raw[:2] != b"\xEF\xEF":
        return None
    return {"cmd": raw[3], "value": u16be(raw, 4)}


def render(fields: dict) -> str:   # 可选：纯文本，给日志 / AI / CLI
    return f"cmd={fields['cmd']} value={fields['value']}"


def render_html(fields: dict) -> str:   # 可选：富文本，只给界面接收区
    return (f'<div style="font-family:\'Microsoft YaHei UI\';font-size:12px;color:#1f4e79;">'
            f'cmd 0x{fields["cmd"]:02X}</div>'
            f'<div style="font-family:\'Cascadia Mono\',Consolas,monospace;font-size:12px;">'
            f'value <b>{fields["value"]}</b></div>')
```

`render_html` 让接收区能分字体、分颜色显示（标题雅黑、数值等宽、报警红色底色）。
它只支持 **Qt 富文本子集**：`font-family / color / background-color / font-size / font-weight /
<div> / <span> / <br> / &nbsp;` 可用，`display:inline-block`、`margin`、`flex`、`min-width` 无效。
抛异常时自动回退到 `render()` 的纯文本，不影响收帧。

可用助手：`u16be/u16le/u32be/s16be/u16/s16/crc16_modbus/hexs/struct`。
脚本内**不允许 import**，内建函数走白名单 —— 这能挡住 AI 生成的明显越权代码，
但不构成沙箱。别运行来源不明的脚本。

**执行保护**：解析在独立守护线程里跑，单帧默认 500ms 超时（`script.timeout` 可调），
用逐行计时在超时点中断脚本；连续超时 3 次会自动停用该脚本，防止 AI 写出的死循环卡死采集。
创建/激活时 `while True` 无出口会给出静态警告。

脚本文件改动会被自动热重载（界面模式 60ms、服务模式 100ms 查一次 mtime），所以 AI 用
`script.update` 改完文件，即使不调用 `script.activate` 也会生效。

## 实测结果

| 检查 | 结果 |
|---|---|
| `runsd.py --selftest` | **59 项全通过**：虚拟串口收发、`query` 发+等+收、脚本创建/回放/激活、TCP 客户端连本地回显服务并收到应答、扩展命令写入/批量发送/单条发送/删除/循环发送与停止、会话新建与切换、GBK 编码发送、CRC16/LRC 计算、CSV 导出与回放、Modbus 映射注解、配置保存删除、危险命令拦截、工具 schema 过滤、审计留痕；**帧定界**（粘包/半包/定长/Modbus）、**脚本超时熔断**（死循环挡下+自动停用）、**校准分析**、**校验反推**、**OTA 帧往返**、**配置分享** |
| `tests/smoke_ui.py` | 主窗口构造 + 两个标签页渲染 + 连接类型切换 + 三张截图 |
| `tests/demo_agent_control.py` | 外部 Agent 经 HTTP 走完"观察 → 写脚本 → 回放 → 激活 → 读字段"全流程 |
| `tools/gen_docs.py --check` | 文档与命令表一致 |

## 已知限制

- **实时流不能全丢给模型。** 115200 下每秒几百帧，必须用 `frames.tail` / `frames.capture`
  采样，否则上下文直接爆。
- **只适合"慢闭环"。** 网络 + 推理延迟 0.5~3 秒，能编排测试序列、解释异常，
  不能做毫秒级硬实时控制。
- **脚本执行不是真沙箱。** 白名单能挡误伤，挡不住蓄意攻击；超时熔断只防死循环/重活拖垮采集，不做权限隔离。
- **TCP 是字节流，没有天然帧边界。** 默认靠 `gap_ms` 空闲断帧；设备连续发送不间歇时会粘帧。
  用 `framing.set` 配帧定界规则（帧头/长度/帧尾）可根治，或 `frames.inspect` 先探测结构；
  仍不行才在解析脚本里自己切。
- **TCP 服务端不做鉴权**，监听 `0.0.0.0` 时任何能连上来的客户端都会被接受，只在内网使用。
- **循环发送没有速率保护**，`interval_ms` 可以调到 10ms。对真实设备别开这么猛，
  高频轮询会把从机压垮或造成总线冲突。
- 目前只做了空闲断帧 + 脚本解析，没有独立的"协议帧解析器"可视化配置。

## 目录

```
core/bus.py        命令总线（命令表/风险分级/审计）+ 事件总线
core/frames.py     帧模型、环形缓冲、断帧策略（gap + 规则双模式）
core/framing.py    帧定界规则模型 + 内置协议模板
core/serial_mgr.py 串口读写线程
core/scripts.py    脚本引擎（加载/校验/回放/热重载/daemon 线程+超时熔断）
core/net_mgr.py    TCP 客户端 / TCP 服务端 / UDP，与串口同样的 open/write/status 契约
core/macros.py     扩展命令集存储（profiles/commands/*.json）
core/app.py        装配层 + 69 条命令实现
agent/llm.py       OpenAI 兼容 tool calling 循环
agent/prompt.py    系统提示词（约束"先观察再写脚本"）
agent/tools.py     命令表 → LLM tools schema
mcp_server.py      MCP 服务端（fastmcp）
rpc_server.py      HTTP JSON 控制端点（给 Agent / curl 用）
tools/rpc.py       控制客户端 CLI
tools/gen_docs.py  从命令表生成 docs/COMMANDS.md
ui/main_window.py  PySide6 界面
tests/smoke_ui.py  界面冒烟测试（截图）
tests/demo_agent_control.py  外部 Agent 控制全流程演示
AGENTS.md          给 AI 会话的零上下文操作手册
docs/COMMANDS.md   命令参考（自动生成）
profiles/commands/ 扩展命令集（JSON，可手改）
scripts/receive/   解析脚本目录
runsd.py           入口：GUI / CLI / serve / 自测
```
