# 串口调试助手 · AI 可控版

一个 Python 重写的串口调试工具，参照「串口调试助手 + TCP/UDP」的交互习惯，但把**AI 控制**
当作第一等需求：大模型不只聊天，它能自己写解析脚本、在历史帧上验证、激活，然后读结构化结果。

## 文档导航

| 文档 | 给谁看 | 内容 |
|---|---|---|
| 本文件 | 人 | 定位、安装、架构、限制 |
| [AGENTS.md](AGENTS.md) | **AI 会话** | 零上下文上手手册：流程、脚本模板、陷阱、排错表 |
| [docs/COMMANDS.md](docs/COMMANDS.md) | 双方 | 77 条命令的完整参数表（自动生成，与代码同步） |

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

右侧「AI 控制」面板（**默认收起**，点顶栏「AI 控制 ▸」、按 `Ctrl+I` 或点右缘竖向拉手展开），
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
   被当成历史帧。用 `query` —— 发送、等待、收帧在同一次调用内完成。设备在请求间隙
   主动上报时，给 `query` 传 `response_matcher`（如 `{"contains":"01 04 10"}`）过滤应答；
   不匹配的上报帧仍留在缓冲里供 `frames.tail/capture` 查看。
2. **开了系统代理时，`127.0.0.1` 也会被代理劫持**，表现为 502 Bad Gateway。
   `tools/rpc.py` 已强制本地直连（`ProxyHandler({})`）；自己写客户端也要注意。

## 命令表

共 77 条：只读 34、写入 34、危险 9。完整参数表见 **[docs/COMMANDS.md](docs/COMMANDS.md)**（由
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
| 观察 | `frames.tail` / `frames.capture` / `frames.stats` / `frames.inspect` / `protocol.analyze` | readonly |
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
| 自动化测试 | `scenario.list` / `scenario.get` / `scenario.status` | readonly |
| | `scenario.save` / `scenario.stop` | write |
| | `scenario.run` / `scenario.delete` | dangerous |
| 配置 | `profile.list` / `modbus.map.get` | readonly |
| | `profile.save` / `profile.apply` / `modbus.map.put` / `profile.export` / `profile.import` | write |
| | `profile.delete` | dangerous |
| 其他 | `app.status` / `app.audit` | readonly |

危险命令默认被总线拦下，必须显式授权。加新命令只改 `core/app.py`，三路客户端自动获得能力。

**参数校验**：总线默认严格模式——传入 schema 未声明的参数会直接报错（如把 `interval_ms` 拼成 `intervel_ms` 不再静默用默认值），同时校验 `enum` / `min` / `max` / `min_len` / `max_len`。需要兼容不规范的旧客户端时设 `BUS_STRICT_ARGS=0` 退回"忽略未知参数"。

**审计落盘**：每次命令调用（成功/失败/危险拦截都一样）由 `CommandBus` 追加一行 JSON 到 `logs/audit.log`（JSONL，`{ts, source, name, args, ok, error?}`），内存也保留最近 800 条供 `app.audit` / `GET /audit` 查询。**脱敏在入队前统一做**：参数名含 token/password/api-key 等的值打码为 `***`，内存、磁盘、HTTP 三个出口看到的是同一份脱敏记录，凭据不会出现在任何审计出口；磁盘写失败静默跳过，不影响命令；文件超 2MB 轮转为 `audit.log.1`。`logs/` 已加入 `.gitignore`，不进版本库。


**自动化测试与协议分析**：Scenario Runner 通过 `scenario.save/list/get/run/stop/status/delete` 管理 JSON 测试场景；场景最多 100 步，支持命令、延时和断言，失败即停止。由于运行场景可能向真实设备发送数据，`scenario.run` 属于危险命令，必须显式授权。协议分析器 `protocol.analyze` 对最近捕获帧做只读启发式分析，提供帧头/帧尾、字节分布、长度字段和校验候选，不会自动应用规则。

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
也可传自定义 `rules=[{mode,header,length,len_offset,len_size,len_endian,tail,checksum,direction}]`。
`mode=modbus` 时 `direction` 可选 `master`/`slave`/`auto`（默认，两方向候选 + CRC 消歧），
工业现场建议显式指定以避开 CRC 碰撞歧义。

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

**整体布局**（对齐 `tests/ui_mockup_v2.html` 效果图）：顶栏（品牌 + 连接徽章 + 主题切换 + AI 控制 + 设置）；左侧导航栏（工作台 / 协议解析 / 命令集 / 设备配置 / AI 助手 / 审计日志）+ 设备状态卡片 + 固定的「会话 / 配置」组（含 保存 / 套用 / 删除）+ 可滚动的连接参数区；中间三标签工作区（实时终端 / 扩展命令 / 实时波形）+ 帧详情面板 + 底部发送区；右侧可收缩 AI 面板。深色为默认主题，点顶栏「◐ 浅色」切换深/浅。

**实时波形**（中间「实时波形」页）：把解析脚本 `parse()` 输出里的**数据数值**画成多通道曲线，X 轴为采样序号、Y 轴自动缩放。左侧导航栏的「协议解析」入口同样进入此页。
- 数据来源：`rx` 事件的 `frame.fields`，由当前激活的解析脚本产生——**先激活脚本才有通道**。
- **画什么由脚本声明**：脚本在 `parse()` 返回里加 `_wave = {"通道名": 数值}`，波形页只画这里列出的通道，通道名和数值都由脚本决定（与解析文本一致）。这样帧元数据（`len`/`frame_count`/`offset`/`extra_bytes`/`frames[0].len`）、通道号 `ch`、未选中的 `u32`/`f32` 表示都不会混进波形；`s32`/`u32`/`f32` 用哪个由脚本自己的显示模式（如 `ADC_VALUE_MODE`）决定。没有 `_wave` 的老脚本回退到"展开所有数值字段"，保持兼容。
- 通道名示例：FF8 脚本声明 `dout1`~`dout8`（8 路 ADC 按 `ADC_VALUE_MODE` 取值）；温度脚本 `a`~`h`（℃）；漏水脚本只画报警段米位；`w2l8ws` 用 `T1`/`Q1`/`H1` 等 tag。
- **颜色由脚本或默认配色决定**：脚本可在 `parse()` 返回里加 `_wave_colors = {"通道名": "#rrggbb"}` 给通道指定颜色（只接受合法 hex，大小写归一），运行中改色即时生效；未声明的通道按"首次出现顺序"从 UI 默认调色板取色——默认 8 色，且颜色绑定通道而非勾选顺序，取消勾选不会让其余通道颜色整体前移。深色/浅主题只改图表背景/坐标轴/图例，曲线颜色不变。
- 只画 `int`/`float`（排除 bool 与字符串），NaN/Inf 忽略；每通道有界环形缓冲（默认 2000 点），长时间运行不涨内存。
- 控件：通道多选（自动发现脚本声明的通道）、点数上限、暂停（只停显示不停采集）、清空、冻结快照、自动/手动 Y 轴；配色随深/浅主题切换。
- 数据层在 `core/waveform.py`（纯 Python、无 Qt 依赖），UI 只负责渲染；150ms 批量刷新，不逐帧重绘。

**首次运行自适应**：窗口默认尺寸以 **2560×1600 屏幕下的 1642×1417** 为基准换算比例（宽 64.14% / 高 88.56%），在当前屏幕上按该比例打开，最小 960×560；首次显示时在可用区域居中。注意：Qt 在 `show()` 时会先按布局最小约束把窗口压到 `minimumSize`，所以在 `showEvent` 里 `super().showEvent()` 之后会再 `resize()` 回目标比例尺寸，避免窗口只开成 960×645。左栏默认按**最小可用宽度**打开（约 380px，够放配置表单且不出现横向滚动条），窗口拉伸时增量全给中间工作区；「会话 / 配置」组固定在滚动区上方（固定高度，窗口变矮时优先压缩下方滚动区），会话下拉与保存/套用/删除按钮一开窗口就可见；AI 拉手按「帧操作行 / 发送区」的实际位置向上避让，不再按窗口百分比盲定位而遮挡「清缓冲」按钮。启动时不再有 `Unknown property top-margin` / `QFont::setPointSize -1` 警告（QSS 已去除非法属性，全局字体改用 `9pt`，避免 `px` 让 `pointSize()` 变成 -1）。

- **导航分组折叠**：点左侧「工作空间」标题折叠 / 展开下方 6 个导航模块，箭头 `▾/▸` 随状态切换
- **AI 助手项开关**：点「AI 助手」导航项第一次展开 AI 面板、再点一次收起；收起后高亮自动回到之前的导航项（其他入口 × / 拉手 / Ctrl+I 收起时同样同步）
- **AI 面板收缩**：默认收起。展开入口三种——顶栏「AI 控制 ▸」按钮、`Ctrl+I`、右缘竖向渐变拉手；收起入口四种——面板头部 `×`、展开态面板左缘拉手（点一下即收）、顶栏按钮再点一次、`Ctrl+I`。拉手始终可见：收起时贴窗口右缘，展开时贴面板左缘；顶栏按钮文字随状态在 `▸/◂` 间切换
- **帧详情**：最新收到的帧实时显示在中间详情面板（hexdump + 解析字段）
- **会话 / 配置**：左上角可新建会话并行开多路（每路独立缓冲、脚本、编码）；「配置」一行有 保存 / 套用 / 删除 三个按钮——保存当前连接参数+脚本+编码成配置，一键套用，删除需确认（走 dangerous 命令）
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

**执行保护（默认 process 模式）**：主进程只做源码读取、大小检查和 `compile()` 语法校验，
**永远不执行用户脚本**。`LOAD/PARSE/RENDER/RENDER_HTML` 全部在独立子进程运行；
`script.validate` 用临时子进程回放，不污染已激活脚本。单帧默认 500ms 超时
（`script.timeout` 可调），超时直接 kill 子进程；连续超时 3 次自动停用。
Worker 崩溃最多自动重建一次并重新 LOAD，再失败则安全停用，且只影响本会话。
进程隔离隔离的是**崩溃与普通资源故障**，不是完整沙箱——子进程与宿主同用户权限，
受限 builtins/禁 import 仍作为纵深防御保留。

**Windows OS 级硬限制（process 模式）**：每个 Worker 单独挂一个 Job Object：

| 约束 | 默认值 | 效果 |
|---|---|---|
| 进程/Job 内存上限 | 512 MB | 超限后脚本分配抛 `MemoryError`，不拖垮整机 |
| CPU 硬上限 | 25% | `CPU_RATE_CONTROL_HARD_CAP`，Job 内所有进程共享配额 |
| `KILL_ON_JOB_CLOSE` + `TerminateJobObject` | 常开 | 超时/kill/退出时连同脚本派生的孙进程一起清理 |

`--script-job-required` 是**严格校验**：Job 创建、进程关联、以及每一项已启用的
内存/CPU 限制都必须成功，任何一项失败就拒绝启动 Worker（不会把"Job 创建成功"
当成"资源限制全部生效"）。非严格模式遇到部分限制失败会降级运行，
`script.state` 的 `worker.job.status` 显示 `degraded`，`reason` 指明失败项；
平台级不可用（非 Windows / 显式关闭限制）显示 `inactive`。`worker.job` 同时回显
`memory_mb` / `cpu_percent` / `assigned` / `memory` / `cpu` 的实际状态。

IPC 两侧都做**有界行读取**：`readline(MAX_MESSAGE_BYTES + 1)` 在读阶段就阻断超长行，
不等 1MB+ 的整行进入内存再校验。Worker 收到超长请求回 `INVALID` 并以退出码 2 结束。
`loads()` 先剥掉行尾 `\r\n`（分隔符不计入消息长度），因此正好 1MB 的合法消息可通过；
字节数超限（含多字节 UTF-8 字符数不超但字节超）统一抛 `MessageTooLarge` 并终止 Worker。
`ProcessWorker.shutdown()` / `ScriptEngine.close()` 幂等且会注销 atexit 回调，
`App.close()` 在 GUI 关窗、CLI 退出、`--serve` 收到 Ctrl+C 时统一释放全部会话的
连接、Worker 和 Job 句柄。`session.close` 默认只断连接；加 `delete=true` 会释放脚本
Worker 并删除会话（同名可重建），会话数上限 32。

```bash
python runsd.py --serve                    # 默认 process，512MB / CPU 25% Job 护栏
python runsd.py --serve --script-memory-mb 256 --script-cpu-percent 10
python runsd.py --serve --script-job-required       # 护栏不可用则拒绝启动 Worker
python runsd.py --serve --script-isolation thread   # 回退到宿主线程（含 exec，仅供高频场景）
# 环境变量：SERIAL_SCRIPT_JOB_MEMORY_MB / SERIAL_SCRIPT_JOB_CPU_PERCENT /
#           SERIAL_SCRIPT_JOB_REQUIRED=1；显式参数优先
```

`thread` 回退模式仍在宿主进程 `exec()` 用户代码，只有 `settrace` 超时保护，
**不提供故障隔离**，也不受 Job Object 约束；选择它即表示接受该风险。
创建/激活时 `while True` 无出口会给出静态警告。

脚本文件改动会被自动热重载（界面模式 60ms、服务模式 100ms 查一次 mtime），所以 AI 用
`script.update` 改完文件，即使不调用 `script.activate` 也会生效。热重载在锁外加载新脚本，
提交前用激活代际 + 脚本名 + 文件 mtime 三重校验：若期间用户切换/停用了脚本，
新 Worker 被丢弃、当前 executor 不受影响（详见 `tests/check_reload_race.py`）。

## 实测结果

| 检查 | 结果 |
|---|---|
| `runsd.py --selftest` | **59 项全通过**：虚拟串口收发、`query` 发+等+收、脚本创建/回放/激活、TCP 客户端连本地回显服务并收到应答、扩展命令写入/批量发送/单条发送/删除/循环发送与停止、会话新建与切换、GBK 编码发送、CRC16/LRC 计算、CSV 导出与回放、Modbus 映射注解、配置保存删除、危险命令拦截、工具 schema 过滤、审计留痕；**帧定界**（粘包/半包/定长/Modbus）、**脚本超时熔断**（死循环挡下+自动停用）、**校准分析**、**校验反推**、**OTA 帧往返**、**配置分享** |
| `tests/smoke_ui.py` | 主窗口构造 + 两个标签页渲染 + 连接类型切换 + 三张截图 |
| `tests/check_ai_handle.py` | AI 面板双向拉手（收起贴右缘/展开贴左缘）+ 头部 × 收起 + 顶栏按钮状态化 + Ctrl+I 双向 + 缩放重定位 + 不遮挡底部按钮（25 项） |
| `tests/check_nav_combo.py` | 左侧导航高亮互斥 + 标签页联动 + AI 助手项开关面板 + 「工作空间」折叠导航模块 + 下拉框/数字框统一 chevron 箭头（23 项） |
| `tests/check_profile_delete.py` | 配置行删除按钮：确认后删除 + 取消保留 + dangerous 放行 + 空下拉框保护（7 项） |
| `tests/check_startup_layout.py` | 首次启动布局：`show()` 后默认尺寸按屏幕比例自适应（防止被布局压到最小）+ 下拉框无 `setPointSize -1` 警告 + 左栏默认最小可用宽度 + 会话/配置两行完整 + 拉手不遮挡帧操作按钮（8 项） |
| `tests/check_security_import.py` | P0 配置导入路径穿越：`../`/反斜杠/绝对路径被拒 + 语法错误不落盘 + 覆盖前备份 + 导出侧防护（13 项） |
| `tests/check_modbus_framing.py` | Modbus RTU 请求/响应双向分帧（CRC 消歧）：读/写单/写多个/异常帧 + 粘包/半包/噪声（18 项） |
| `tests/check_query_race.py` | 并发 query 事务锁：确定性验证第二事务被锁挡住 + 起点唯一 + 应答不串扰（8 项） |
| `tests/check_security_rpc.py` | HTTP RPC 安全：token 全端点校验 + 危险操作默认禁用 + 请求边界 + 错误限流 + 并发上限 + 来源审计（24 项） |
| `tests/check_framing_health.py` | 断帧缓冲可观测性：超限计数/事件 + drop/emit 策略 + 噪声计数 + stats（19 项） |
| `tests/check_query_matcher.py` | query 应答过滤：主动上报与应答消歧 + 多条件叠加 + 空条件拒绝 + 命令总线透传（20 项） |
| `tests/check_framing_threads.py` | 帧缓冲线程安全：4 生产 / 2 消费 / 1 统计并发不丢帧 + gap 模式并发 reset（6 项） |
| `tests/check_import_atomic.py` | 配置导入事务：原子写无残留 + 保存失败回滚 + 大小限制 + Windows 保留名（16 项） |
| `tests/check_modbus_direction.py` | Modbus 方向参数 + CRC 碰撞消歧 + 连续多帧 + 随机噪声模糊 + 碰撞诊断计数（21 项） |
| `tests/check_modbus_bound.py` | Modbus 半包缓冲有界：持续噪声裁剪 + 半包超时丢弃 + 丢弃统计 + 噪声中合法帧仍切出（10 项） |
| `tests/check_security_bind.py` | RPC 短读防护（提前断开不执行命令）+ 非回环强制 token + 显式逃生开关 + 回环兼容（7 项） |
| `tests/check_script_worker.py` | 进程隔离 Phase 1 基础设施：JSONL 边界 + 子进程执行 + 超时 kill + 崩溃/协议错 + 重建 + 无孤儿（30 项，独立三层） |
| `tests/check_script_isolation.py` | 进程隔离 Phase 2 业务路径：主进程零 exec + validate 临时 Worker + render 死循环不阻塞 + 跨会话崩溃隔离 + 重建上限 + 热重载 + P50/P95/P99（24 项） |
| `tests/check_script_job.py` | Windows Job Object 硬限制：内存/CPU 回读与实测 + 孙进程随 Job 清理（闸门消除启动竞态）+ strict 故障注入 + 降级状态 + 生命周期清理 + 配置透传（44 项） |
| `tests/check_ipc_bounds.py` | IPC 有界读取与边界：超长行读阶段阻断（只消费 limit+1 字符）+ Worker 回 INVALID 并退出 + 宿主标记协议故障 + 正好 MAX 字节被接受 / MAX+1 带换行被拒 / 多字节 UTF-8 按字节超限（12 项） |
| `tests/check_multisession_close.py` | 多会话退出清理：多 Session 各自激活独立 Worker、部分连接 UDP、定时器/宏循环线程运行中，App.close() 一次释放全部 Worker/连接/线程且幂等（9 项） |
| `tests/check_close_threads.py` | App.close 线程退出：正常关闭无警告 + 卡住线程记录到 close_warnings + close_incomplete 事件 + 幂等（8 项） |
| `tests/check_event_bus.py` | EventBus 丢事件统计：满队列丢弃计数 + published/size 快照 + total_dropped 汇总 + 发布不阻塞 + 退订（11 项） |
| `tests/check_arg_validation.py` | 命令参数校验：未知键/拼写错报错 + enum/min/max/min_len/max_len + 类型收敛 + `BUS_STRICT_ARGS=0` 兼容开关（13 项） |
| `tests/check_reload_race.py` | 脚本热重载并发竞态：加载期间 activate(B)/deactivate() 不得覆盖当前 executor + 新 Worker 关闭无泄漏 + 返回 False（10 项） |
| `tests/check_audit_log.py` | 审计落盘与脱敏统一：JSONL 追加 + 字段完整 + 失败/危险拦截留痕 + 敏感参数脱敏（含连字符键）+ 内存/磁盘出口一致无明文 + 写盘失败旁路 + 超限轮转 + 未配置不落盘（18 项） |
| `tests/check_waveform.py` | 波形数据层：数值筛选（bool/字符串/NaN 排除）+ 有界环形缓冲 + 多会话隔离 + 嵌套 list/dict 展开 + 深度截断 + 清空/快照 + `_wave` 脚本声明（只画声明通道、排除元数据、回退兼容）+ `_wave_colors` 配色（hex 校验、改色、清空、首次出现序号）（40 项） |
| `tests/check_waveform_ui.py` | 实时波形 UI：波形页构建 + 通道自动发现 + 勾选出曲线 + 点数上限 + 冻结/清空 + 主题切换 + 脚本 `_wave` 8 路通道且不含元数据 + 脚本色写入 pen + 默认 8 色调色板（18 项） |
| `tests/check_net_init.py` | NetManager 初始化：首次 link.connect(TCP/UDP) 不预置 framing 也成功 + open 前 framing_status 不抛 + 既有 framing.set 路径不破坏（8 项） |
| `tests/check_net_lifecycle.py` | NetManager 连接生命周期：多客户端断开后按对象身份注销 + _last_peer 自动切换存活连接 + write 跳过已断连接 + TCP/UDP 快速 close/open 30 次无残留线程/无串扰（13 项） |
| `tests/check_agent_choices.py` | AI 异常响应：空/非列表 choices 与缺 message 转结构化 error + 正常 reply 不受影响（5 项） |
| `tests/check_mcp_snapshot.py` | MCP snapshot：命令失败时返回结构化错误而非 KeyError + 正常路径不变（5 项） |
| `tests/stress_modbus.py` | 规模压力（单独跑）：Modbus 随机帧 + CRC 碰撞 1 万组（`STRESS_FULL=1` 为 10 万）+ 持续噪声缓冲有界 |
| `tests/stress_proto.py` | 规模压力（单独跑）：TCP 粘包/半包 1 万组 + 并发 Query/RPC 各 1000 + 导入回滚 100（`STRESS_FULL=1` 各 3 倍） |
| `tests/demo_agent_control.py` | 外部 Agent 经 HTTP 走完"观察 → 写脚本 → 回放 → 激活 → 读字段"全流程 |
| `tools/gen_docs.py --check` | 文档与命令表一致 |

## 已知限制

- **实时流不能全丢给模型。** 115200 下每秒几百帧，必须用 `frames.tail` / `frames.capture`
  采样，否则上下文直接爆。
- **只适合"慢闭环"。** 网络 + 推理延迟 0.5~3 秒，能编排测试序列、解释异常，
  不能做毫秒级硬实时控制。
- **脚本执行仍不是真沙箱。** 白名单能挡误伤，挡不住蓄意攻击；Job Object 只限制内存/CPU/进程树，
  不做权限或文件系统隔离，子进程与宿主同用户权限。超时熔断只防死循环/重活拖垮采集。
- **TCP 是字节流，没有天然帧边界。** 默认靠 `gap_ms` 空闲断帧；设备连续发送不间歇时会粘帧。
  用 `framing.set` 配帧定界规则（帧头/长度/帧尾）可根治，或 `frames.inspect` 先探测结构；
  仍不行才在解析脚本里自己切。
- **TCP 服务端不做鉴权**，监听 `0.0.0.0` 时任何能连上来的客户端都会被接受，只在内网使用。
- **HTTP RPC 只绑 127.0.0.1、默认无 token、危险操作默认禁用**；需要鉴权时用
  `--rpc-token xxx`（或 `SERIAL_RPC_TOKEN`）开启——开启后所有端点含 `/audit` 都要带
  `X-RPC-Token` 头（或 JSON 体 `token` 字段；`?token=` URL 参数被拒，防日志泄漏）。
  旧脚本若要危险命令，需显式 `--rpc-allow-danger` 或 `SERIAL_RPC_ALLOW_DANGEROUS=1`；
  `--rpc-no-danger` 保留作强制关闭。`tools/rpc.py` 自动从环境变量带 token。
  请求体上限 1 MB、必须带合法 Content-Length 且实读字节数相等（短读或提前断开
  直接返回 400、不执行命令）、JSON 必须是对象、10 秒读超时、最多 8 并发；
  单 IP 连续 10 次错误 token 后拒绝 5 分钟。来源 IP 记入审计。
  绑定非回环地址（如 `0.0.0.0`）时必须配 token 才允许启动；确需裸监听用
  `serve(..., allow_insecure_bind=True)` 或 `SERIAL_RPC_ALLOW_INSECURE_BIND=1`。
- **循环发送没有速率保护**，`interval_ms` 可以调到 10ms。对真实设备别开这么猛，
  高频轮询会把从机压垮或造成总线冲突。
- 目前只做了空闲断帧 + 脚本解析，没有独立的"协议帧解析器"可视化配置。

## 目录

```
core/bus.py        命令总线（命令表/风险分级/审计）+ 事件总线
core/frames.py     帧模型、环形缓冲、断帧策略（gap + 规则双模式）
core/framing.py    帧定界规则模型 + 内置协议模板
core/serial_mgr.py 串口读写线程
core/scripts.py    脚本引擎（加载/校验/回放/热重载/超时熔断/隔离模式选择）
core/script_job.py Windows Job Object 护栏（内存/CPU 硬上限 + 进程树清理 + 降级）
core/script_process.py 宿主侧 Worker 代理（JSONL IPC / 超时 / 重建上限）
core/script_worker.py  子进程入口（用户代码唯一执行点）
core/net_mgr.py    TCP 客户端 / TCP 服务端 / UDP，与串口同样的 open/write/status 契约
core/macros.py     扩展命令集存储（profiles/commands/*.json）
core/app.py        装配层 + 77 条命令实现
agent/llm.py       OpenAI 兼容 tool calling 循环
agent/prompt.py    系统提示词（约束"先观察再写脚本"）
agent/tools.py     命令表 → LLM tools schema
mcp_server.py      MCP 服务端（fastmcp）
rpc_server.py      HTTP JSON 控制端点（给 Agent / curl 用）
tools/rpc.py       控制客户端 CLI
tools/gen_docs.py  从命令表生成 docs/COMMANDS.md
ui/main_window.py  PySide6 界面
tests/smoke_ui.py  界面冒烟测试（截图）
tests/check_ai_handle.py  AI 面板竖向拉手显隐联动验证
tests/check_nav_combo.py  导航互斥 + AI 助手开关 + 工作空间折叠 + 统一箭头验证
tests/check_profile_delete.py  配置行删除按钮验证（确认 / 取消 / dangerous 放行）
tests/check_startup_layout.py  启动布局 / 字体警告 / 拉手避让验证
tests/check_security_import.py  配置导入路径穿越安全验证
tests/check_modbus_framing.py  Modbus 请求/响应双向分帧验证
tests/check_query_race.py  并发 query 事务锁验证
tests/check_security_rpc.py  HTTP RPC 安全默认 / 请求边界验证
tests/check_framing_health.py  断帧缓冲超限可观测性验证
tests/check_query_matcher.py  query 应答过滤与总线透传验证
tests/check_framing_threads.py  帧缓冲线程安全验证
tests/check_import_atomic.py  配置导入原子化与回滚验证
tests/check_modbus_direction.py  Modbus 方向参数与 CRC 碰撞验证
tests/check_modbus_bound.py  Modbus 半包缓冲有界与超时验证
tests/check_security_bind.py  RPC 短读防护与非回环强制鉴权验证
tests/check_script_worker.py  脚本 Worker 进程基础设施验证（Phase 1）
tests/check_script_isolation.py  脚本进程隔离业务路径验证（Phase 2）
tests/check_script_job.py  Windows Job Object 内存/CPU/进程树硬限制验证
tests/check_ipc_bounds.py  IPC 有界读取与精确边界验证
tests/check_multisession_close.py  App.close 多会话退出清理验证
tests/check_waveform.py  波形数据层验证
tests/check_waveform_ui.py  实时波形 UI 验证
tests/check_net_init.py  NetManager 首次连接属性初始化验证
tests/check_agent_choices.py  AI 异常 choices 响应防护验证
tests/check_mcp_snapshot.py  MCP snapshot 失败解包防护验证
tests/stress_modbus.py  Modbus 规模压力（随机帧/碰撞/持续噪声）
tests/stress_proto.py   TCP 粘包半包 / 并发 Query / RPC / 导入回滚 规模压力
tests/demo_agent_control.py  外部 Agent 控制全流程演示
AGENTS.md          给 AI 会话的零上下文操作手册
docs/COMMANDS.md   命令参考（自动生成）
profiles/commands/ 扩展命令集（JSON，可手改）
scripts/receive/   解析脚本目录
runsd.py           入口：GUI / CLI / serve / 自测
```
