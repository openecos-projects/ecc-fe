# ECC-FE CLI 使用指南

ECC-FE CLI 可以在不启动 ECOS Studio 桌面端的情况下创建前端工程、检查环境、
运行流程并管理工具资源。命令风格与后端 `ecc` 对齐。

## 安装

发布版安装只要求系统已有 `python3`。无需 clone 仓库：

```bash
curl -fsSL \
  https://raw.githubusercontent.com/openecos-projects/ecc-fe/main/docs/ecc-fe-cli-setup.sh \
  -o /tmp/ecc-fe-cli-setup.sh
sh /tmp/ecc-fe-cli-setup.sh
```

脚本从公共 registry 获取与当前平台匹配的发布资产，校验大小与 SHA256，并安装
ECC-FE 运行时和必需资源。下载后单独执行脚本，便于安装前审阅内容。

在仓库内安装开发版本：

```bash
uv tool install .
ecc-fe resource install --required
ecc-fe --version
```

已经 clone 仓库时，也可以直接运行同一脚本：

```bash
bash docs/ecc-fe-cli-setup.sh
```

只安装 CLI 本体可使用：

```bash
bash docs/ecc-fe-cli-setup.sh --runtime-only
```

只检查现有安装：

```bash
bash docs/ecc-fe-cli-setup.sh --check-only
```

默认命令链接位于 `~/.local/bin`。如该目录不在 `PATH`：

```bash
export PATH="$HOME/.local/bin:$PATH"
```

## 最短工作流

创建一个使用内置 PicoRV32 的工程：

```bash
ecc-fe init frontend-demo
cd frontend-demo
ecc-fe check
ecc-fe param list
ecc-fe run
ecc-fe status
ecc-fe report qor
```

每次工程运行都位于独立的 `runs/<run-id>` 目录。run id 只能是普通名字（1-64 个字母、
数字、`.`、`_`、`-`，以字母或数字开头），不能是路径；其他写法会被拒绝并返回
`invalid_run_id`。创建另一个实验运行：

```bash
ecc-fe run --run-id faster-sim --set sim.compile_preset=speed
ecc-fe status --run-id faster-sim
ecc-fe log sim --run-id faster-sim
ecc-fe config sim --resolved --run-id faster-sim
```

工程引用的是 RTL 的路径，不会把 RTL 拷进工程，所以改了 RTL 之后不需要"重新导入"：

```bash
ecc-fe status      # 结果已过期的步骤会带 stale=True 和原因，并给出继续的命令
ecc-fe run --resume
```

`status` 只读运行记录。下一次 `run --resume` 会从第一个过期的步骤开始重跑。
例如嵌套清单使用 `+incdir+$HDL_SEARCH` 时，如果环境变量指向了另一个目录，
即使清单的文本没有改变，`prepare` 也要重新整理输入。`-y` 库目录同样按实际路径
和目录是否存在来检查。CPU 和 SoC 分别提供清单时，还会跟踪合并搜索路径中找到的
头文件和库文件。CPU 交接仍单独核对 CPU 的依赖。

运行记录保存在工作区的 `home/flow.json`。除了总签名，ECC-FE 还会核对每一步保存的输入、
配置、工具、上游结果和各自的指纹。即使步骤标成 `Success`，这些内容彼此矛盾或仍带有失败、
运行中或过期标记时，也不能复用或通过默认交接。旧工程缺少全部步骤的来源记录时，
`status` 仍可只读查看，第一次 `run --resume` 会从 `prepare` 开始重新生成记录。

`ecc-fe run` 在开始处理每一步时输出 `started`，随后检查旧结果能否复用。
复用时结束行显示 `reused`。`--jsonl` 和 `--plain` 将进度作为 `kind=progress` 记录
逐行写到 stdout。复用的步骤会在 `step_finished` 进度和最终 `kind=step` 记录中
标注 `reused=true`，步骤状态仍为 `success`。`--json` 只在最终步骤记录中标注。
该标记表示复用了整步结果。重新执行 `sim` 时仍可能复用编译产物。

另开一个终端可以跟随日志。

```bash
ecc-fe log sim --follow      # 打印日志末尾并持续输出新增内容，run 结束后自动退出
ecc-fe log --follow          # 跟随整个流程的日志
```

在已有的 run 上迭代（改了 RTL 后只重跑需要的步骤）：

```bash
ecc-fe run --to lint                 # 新建 run，只跑到 lint，跳过耗时的 sim
ecc-fe run --resume                  # 从第一个未完成的步骤继续
ecc-fe run --from review             # 从 review 开始重跑后面的步骤
ecc-fe run --from review --to lint   # 只重跑 review 到 lint
ecc-fe run --only lint --force       # 只重跑 lint
ecc-fe run --only sim --clean        # 重跑 sim，并且全部从头构建
ecc-fe run --run-id faster-sim --only sim
```

这些选择器在原地继续已有的 run，不会新建；run 不存在时报 `run_not_found`。run 的参数在
创建时就固定了，之后改 `[params]` 不会影响它，要换参数请用 `--run-id` 新建一个 run。

Linux 上如果主程序被强制终止，可先用 `ecc-fe status --run-id faster-sim` 查看状态，再用 `ecc-fe run --run-id faster-sim --resume` 恢复。将示例运行名换成实际值。`status` 只读。恢复时，ECC-FE 先取得工作区锁，按步骤内的会话记录清理残留工具进程，再重跑未完成的步骤。

如果决定放弃旧结果，`run --overwrite` 和 `runs delete` 也会在移走旧目录前清理残留工具。
工作区仍被占用时，恢复、覆盖和删除都会返回 `workspace_busy`。清理依赖可读取的 `/proc`
与会话记录，使用会话标识和工具记录的原始目录核对进程，不扫描工作区外的自定义程序构建目录。

重新仿真时会清除上一轮的当前报告，保留 CPU 已归档的历史运行。CPU 和通用 RTL 都会核对 `sim_verilator/report/sim.rpt` 里的 `cases_sha256` 与本轮 `cases.json` 的文件摘要。仅有成功日志、用例字段 `ok` 为字符串或报告内容变化时，不能据此判定通过。旧版报告缺少摘要时可用 `ecc-fe run --run-id faster-sim --from sim` 重新生成。

单独运行 `ecc-fe run --only prepare` 会复用仍然有效的结果。加上 `--force` 会重新执行 Prepare。
若原结果有效、重跑成功且输入、配置、工具和输出指纹均未改变，ECC-FE 会逐步复核下游的记录和文件，
保留仍有效的成功结果。发现差异时，从第一个不匹配的步骤起重新计算。使用 `--from` 或整条流程的
`--rerun` 仍会强制重跑指定范围。独立的 `review.timing` 等检查始终生成新的诊断报告。

重跑时，ECC-FE 在清理旧报告之前先将要重跑的步骤及其下游标记为未完成。失败或中断后，
`status --json` 的 `previous_success_at`（如有）只表示历史成功时间。即使清理失败，
也不能用上一次的成功结果通过默认交接。如果 `ecc-fe report failure --run-id faster-sim --json`
显示 `io_error`，先查看错误信息里的文件路径和系统错误码。例如 `Errno 28` 表示没有可用空间。
排除原因后再执行 `--resume`。若连工作区状态也无法写入，保留终端报错，恢复磁盘空间后再检查运行状态。

如果 `status` 报 `workspace_unreadable`，先看报错中的文件路径和原因。工作区的
`home/home.json`、`home/parameters.json`、`home/flow.json` 都必须能解析为 JSON 对象。
同一对象中出现重复字段时，ECC-FE 会拒绝读取，即使两个值相同。旧工程的 `home.json`
没有 `schema_version` 字段时仍按版本 1 读取。`runs list` 会将损坏的
运行标为 `unreadable`，其余运行仍可查看。只缺少预期步骤时，`run --resume` 可以按已保存的
参数补回并执行缺失步骤。若步骤列表为空、重复、乱序或包含无法解析的记录，续跑和重置都会
保留原文件并报错。请从同一次运行的完整备份恢复，或在工程目录用新的运行名重新执行，例如
`ecc-fe run --run-id recovery`。新运行采用当前工程配置，需重新指定原运行用过的 `--set` 参数。

已存在的 run 默认不会被覆盖；确认替换时显式使用 `--overwrite`。覆盖前 CLI 会
验证目标确实是 ECC-FE run，并拒绝项目根目录、`runs/` 容器、内部模板及符号链接
重定向的路径。

ECOS Studio 创建的旧工作区和 M3 工作区仍可直接使用。恢复、从指定步骤重跑、
只运行一个步骤并查看日志：

```bash
ecc-fe run --workspace ./legacy-workspace --resume
ecc-fe run --workspace ./legacy-workspace --from review
ecc-fe run --workspace ./legacy-workspace --only lint --force
ecc-fe log lint --workspace ./legacy-workspace
```

原有 `--step lint --rerun` 和 `log --step lint` 写法继续兼容。

自定义 CPU 使用 filelist：

```bash
ecc-fe init ./my-cpu \
  --design my-cpu \
  --cpu-filelist ./rtl/filelist.cpu.f \
  --cpu-top-module my_cpu_top
```

`--cpu-top-module` 省略时，filelist 形式默认顶层模块名为 `cpu_top`。

顶层模块的端口要和 SoC 插槽的接口一致：接口里的端口一个不能少，方向和位宽要对上。
接口之外多出的**输出**端口可以有（比如完整 AXI 的 `io_master_awlock`、`awcache`、
`awprot`），插槽不接它们；`init` 会用 `cpu_top_outputs_unconnected` 提示列出这些端口。
多出的**输入**端口不行，插槽里没有信号驱动它们，`init` 会报 `cpu_top_ports_mismatch`。

### 不是 CPU 的 RTL 设计

通用 RTL 工程默认运行 prepare、review、elab、lint。提供测试平台或启用自动激励后，流程会增加 sim。

**仅有 RTL 时自动建工程**　用 `--auto` 启用通用 RTL 模式。需要能运行 Slang，无需 AI 服务、验证脚本或预先编写的工程配置。

```bash
ecc-fe init demo --auto --rtl ./rtl/counter.sv
ecc-fe run --project demo
```

多个源文件可重复使用 `--rtl`，也可改用 `--filelist ./rtl/design.f`。Slang 按展开阶段的宏（含 `SYNTHESIS`）、头文件搜索目录和库设置解析设计。若源文件里同时有 CPU 核和多个封装，直接用 `--top picorv32` 选核。此时 CPU 走通用 RTL 检查，执行指令测试仍需 CPU 工程和匹配的仿真环境。

- `init --auto` 输出 `rtl_interface` 记录。加 `--json` 可读取顶层、端口方向、位宽和默认值参数。标量、常用整数和紧凑数组（packed array）按展开后的范围计算位宽，无法确定时为 `null`。记录反映本次初始化时的设计，后续参数覆盖或源码修改可能改变接口。
- 只自动选择唯一顶层。多个入口会列出候选并提示 `--top`。从一位输入的常用时钟名及边沿信号筛选主时钟，排除复位候选。工具从子模块和已展开的生成块反查边沿信号，支持一位端口直连、`wire c = clk`、`assign` 连线和一位取反。多个候选或只有非常规边沿信号时，用 `--clock` 指定一位输入。遇到时钟总线或时钟位宽未知时，先用封装模块引出单独的一位时钟。选定主时钟不代表其他时钟域已经验证。
- `clock_source` 区分显式指定、推断和未检出。顶层和选中的时钟写入工程。未检出时显示 `no_clock_port`，请检查内部连线、时钟门控和内部产生的时钟。
- `reset_candidates` 结合名称和边沿用途提示复位。对常见的双边沿事件列表，如 `@(posedge clk or negedge rst_n)`，会追踪首个 `if (!rst_n)` 测试的复位信号，经过子模块端口改名或反相仍能识别。若信号还单独触发其他寄存器，则保留其时钟用途。自动激励仍需明确复位端口和有效电平。
- 自动识别失败时检查依赖、Slang 诊断和 `ECOS_FE_TIMEOUT_ELAB`。为限制内存占用，Slang 展开后的语法树 JSON 超过 128 MiB 时停止自动识别。可按下文显式指定顶层建工程，后续 elab 仍会检查设计。
- 可同时传入自带的 `--testbench` 和 `--testbench-top`。仅有 RTL 且未启用自动激励时，`run` 成功表示静态流程通过，尚未仿真或与参考模型比对。

**手动指定顶层**　不加 `--auto` 时沿用原有入口和时钟规则。

```bash
ecc-fe init ./counter --top counter --filelist ./rtl/design.f
ecc-fe init ./counter --kind rtl --top counter --rtl ./rtl/counter.sv --rtl ./rtl/fifo.sv
cd counter && ecc-fe run
```

- 给了 `--filelist` 就按 RTL 设计处理。只给 `--rtl` 时默认仍当作自定义 CPU，手动创建通用工程要加 `--kind rtl`。
- 源文件原地引用、不复制，改完 RTL 直接 `ecc-fe run --resume` 就会重跑受影响的步骤。
- `init` 会先检查 filelist 和文件是否存在、top 模块是否恰好定义一次，不满足时不会
  创建任何东西。
- 时钟：用 `--clock <端口>` 指明 top 的时钟输入，例如
  `ecc-fe init ./counter --top counter --filelist ./rtl/design.f --clock clk_sys`。
  不给时，top 恰好有一个名字像时钟的输入（`clk`、`clock`、`clk_i`、`clk_in`、`i_clk`、
  `in_clk`，不分大小写）就用它。没有这样的输入时：
  - 如果有输入名里带 `clk` 或 `clock`（如 `wb_clk_i`、`HCLK`），它可能是时钟，时钟
    记为未知，给出 `clock_port_unknown` 提醒，请用 `--clock` 指明；
  - 否则先按无时钟设计建工程，给出 `no_clock_port` 提醒并列出所有输入。
    默认交接会在独立展开时复核无时钟声明。

  给的端口不是 top 的输入（`clock_port_not_found`），或者有多个输入名字像时钟又没
  指明（`clock_port_ambiguous`），`init` 都会失败。
- 这类工程的 `check` 不要求 RISC-V 工具链。未启用仿真时也不要求 C++ 编译器和
  Make，并且 `run --only sim` 之类会直接报 `step_not_in_flow`。如果只是因为这个 run 建得比
  testbench 的设置早，报错里会说明并给出新建 run 的命令。`param list` 不显示
  CPU 的 `sim.*` 参数。

工程类型记录在 `ecc-fe.toml` 的 `[design].kind`（`cpu` 或 `rtl`），创建后不能改。

### 仅提供 RTL 时自动生成测试平台

`init --auto` 负责建立工程。`testbench.stimulus` 默认是 `off`，在新运行中设为 `auto` 或 `fifo` 才会生成测试平台。需要 Slang、Verilator、C++ 编译器和 Make，无需 AI 或工艺库。以下示例可在空目录运行。

```bash
printf '%s\n' 'module adder(input [3:0] a,b, output [3:0] y); assign y=a+b; endmodule' > adder.sv
ecc-fe init add --auto --rtl adder.sv
ecc-fe run --project add --run-id probe --set testbench.stimulus=auto --json
```

查看 `sim` 记录中的 `stimulus`。两个 4 位输入有 256 种组合，默认预算正好够全部遍历，预期看到 `strategy=exhaustive`、`samples=256`。**`reference_check=not_performed` 表示没有与独立预期比对**。即使把加法写成减法，也可能完成全部采样。严格验收请提供自检测试，自动激励不能与 `testbench.strict=true`、自带测试平台、套件或成功匹配规则一起使用。

- 每次仿真用 Slang 按仿真宏和参数重新展开端口，生成模式的 `design.parameters` 只接受十进制整数。仅支持位宽已知的普通输入、输出端口，总位宽不超过 4096 位。
- `testbench.samples` 默认 256，范围 1 到 65536。组合输入空间超出预算时先给边界值，再使用 `testbench.seed`（默认 1）生成伪随机输入。组合电路驱动后等待 1 ns 采样，适用于零延时 RTL。
- 单时钟电路在有效边沿后 1 ns 采样。时钟不明确时在建工程时给 `--clock clk`，已知边沿时可加 `--set testbench.edge=posedge` 或 `negedge`。边沿和复位极性都按顶层输入填写。例如 `wire c = ~clk` 的 `posedge c` 对应顶层 `clk` 的下降沿。有复位候选时须显式指定端口和有效电平，如 `--set testbench.reset=rst_n:low` 或 `--set testbench.reset=reset:high`。先复位两个周期，再开始采样。
- 检出多个时钟，或发现门控、分频、悬空等无法追溯到单个顶层输入的边沿时，自动激励会停止。即使显式指定主时钟和边沿，也需要自带测试平台来控制这些信号。仍可单独运行静态检查。
- 对已知的单时钟 FIFO，用 `--set testbench.stimulus=fifo --set testbench.reset=rst_n:low --set testbench.fifo_depth=4`，深度按设计填写（1 到 4096）。要求端口为输入 `in_data/in_valid/out_ready` 与输出 `out_data/out_valid/in_ready`，数据等宽，控制信号一位。在有效边沿前采样，双方 valid 和 ready 同时为高才传输。接收端暂停时保持待发送数据。随机阶段之外另有定向读写和排空周期，所以总样本数大于随机预算。
- 普通 `auto` 只按位驱动输入，不推断总线协议、程序或 CPU 指令语义。检查层级内部的时钟、复位和接口约定。需要特定外设响应时请自带测试平台。

在 `runs/probe/sim_verilator/report/cases.json` 中查看该用例的 `stimulus`。`source`、`vectors`、`trace` 分别指向生成的测试平台、输入向量和采样记录。每行先写从 0 开始的序号，再按 `columns` 顺序写十六进制信号值。缺样、格式错误或未到达结束标记会使仿真失败。FIFO 的 `observations` 记录端口现象，`depth_writes` 统计每次复位之间累计写满一个深度的次数，不能据此确认内部指针实现。

每轮生成向量时记录 `vectors_sha256`。仿真结束后，逐个核对采样时刻的 DUT 数据与复位输入，包括 FIFO 暂停时保持的发送数据。门级对照也要与同一轮向量一致。`input_check=passed` 表示输入核对完成，`clock_only` 表示只有时钟可驱动。此检查不覆盖采样间的毛刺或内部时钟，也不能替代输出参考比对。输入不符或向量文件改变时仿真失败。旧报告缺少输入核对记录时，在交接前执行 `ecc-fe run --project add --run-id probe --resume`，将工程名和运行名换成实际值。

### 独立参考比对

`testbench.reference` 默认是 `off`，可单独运行自动激励。启用比对前先确认设计应遵守的规则。以下命令复用上面的加法器工程，两个输入按无符号整数相加，保留输出位宽允许的低位。

```bash
ecc-fe run --project add --run-id checked --set testbench.stimulus=auto --set testbench.reference=adder --json
```

查看 `sim` 记录里的 `stimulus.reference_check`。加法器示例应得到 `passed`，`scoreboard.compared=256`、`scoreboard.mismatches=0`。结论仅适用于已核对的输入和规则。未选模型时为 `not_performed`。选定模型后，比对未完成（`incomplete`）或结果不符（`failed`）都会让运行失败。配置错误会在编译前报告。正常交接会检查每轮的比对证据。

| 模型 | 需要确认的条件 | 比对规则 |
| --- | --- | --- |
| `adder` | `stimulus=auto`，组合输入为 `a,b`，输出为 `y` | 每次采样核对截断后的和。 |
| `fifo` | 在上面的 FIFO 激励参数后加 `--set testbench.reference=fifo`。复位清空，无空队列直通，队满时即使本周期读出也不接受新写入。 | 独立队列按周期预测 `in_ready`、`out_valid`。只要队列非空就核对队首，包括下游暂停时。复位周期不计入比对。要求至少读出一次且最后排空。 |
| `trace` | `stimulus=auto`，只跑一轮，使用 `--set testbench.expected=golden.json` 指定独立预期。 | 默认逐次采样核对所有输出。时序设计可指定一位输出作为 `valid`，仅在其为高时消费下一条预期。额外或缺少事件均失败。 |

自定义模型或第三方工具可以按以下格式生成 JSON。文件路径相对工程根目录，直接工作区模式相对工作区。文件最大 64 MiB，信号值为符合位宽的非负十进制整数。ECC-FE 只读数据，不执行模型代码。可先运行一次无模型仿真，从采样文件提取输入交给独立模型计算预期。直接复制待测设计的输出会让相同的错误同时出现在两边。

以下示例只比较两次采样。保持默认种子和参数，用 `testbench.samples=2` 生成全零、全一两组边界输入。第二组输入的和为 30，低 4 位是 14。

```bash
printf '%s\n' '{"inputs":[{"a":0,"b":0},{"a":15,"b":15}],"events":[{"y":0},{"y":14}]}' > add/golden.json
ecc-fe run --project add --run-id external --set testbench.stimulus=auto --set testbench.samples=2 \
  --set testbench.reference=trace --set testbench.expected=golden.json --json
```

存在普通输入时，`inputs` 必须逐次列出所有普通输入，省略时钟和复位。输入错位会停止比对。只有时钟和复位的外壳可省略 `inputs`。例如外壳输出一位 `commit` 和 `pc,rd,data` 时，可以用以下预期核对两次提交。每条事件列出除有效信号外的全部输出。

```json
{"valid":"commit","events":[{"pc":0,"rd":1,"data":5},{"pc":4,"rd":2,"data":8}]}
```

`scoreboard.first_difference` 记录从 0 开始的采样号、事件号、信号、预期和实际值。若仿真结束仍缺事件，采样号为末行序号加一。多轮内置模型每轮重新初始化，逐轮结果见 `feedback.rounds`。外部文件内容摘要为 `expected_sha256`，修改文件会使旧仿真结果过期。重放前需保留原文件。

### RTL 与通用门级网表对照

`testbench.gate=true` 可选地用 Yosys 对当前 RTL 做不依赖工艺库的通用综合，再让 Icarus Verilog 分别运行原 RTL 和综合网表。两次运行使用同一份自动生成的 testbench 与向量，逐样本比较所有输出。它要求 `testbench.stimulus=auto` 或 `fifo`，并且需要 Yosys、Icarus Verilog 和 VVP。未配置此项时，既有仿真流程不变。

```bash
ecc-fe run --project add --run-id gate --set testbench.stimulus=auto --set testbench.gate=true --json
```

检查 `sim` 用例中的 `gate_equivalence.status`、`compared` 和 `first_difference`。通过表示本轮样本在 RTL 与零延迟网表上逐项一致，不代表设计满足规格，也不覆盖标准单元延时、SDF 反标或芯片工艺。综合失败、工具缺失、样本不完整和任一输出差异都会令该仿真失败。启用后，交接也要求本轮门级对照通过。逐轮对照记录和重放命令保存在 `feedback.json`，重放保留门级开关。

通用综合使用 `synth -noabc`，保留 Yosys 的门级展开，省去额外的 ABC 优化。这个网表只供仿真，交接包仍使用原 RTL。工艺映射与面积估算采用独立流程。

门级对照以二进制逐位保留 X 与 Z，双方相同的未知值仍可能意味着未初始化，不能据此确认复位完整。`testbench.reference` 可同时启用，用独立规则补充规格验证。

### 用覆盖率反馈补测和重放

接着上面的加法器工程，在同一目录运行以下命令。第一条最多运行 5 轮，第二条检查合并后仍未命中的覆盖点。

```bash
ecc-fe run --project add --run-id guided --set testbench.stimulus=auto --set testbench.rounds=5 --json
ecc-fe report coverage --project add --run-id guided --gaps
```

`testbench.rounds` 默认 1，范围 1 到 32。多轮需要 `auto` 或 `fifo`，自动启用代码覆盖率。只编译一次，每轮启动独立的仿真进程。每轮沿用相同的样本预算，种子从 `testbench.seed` 开始逐轮加一，超过 2147483647 回到 0。

查看 `sim` 的 `feedback.rounds` 或 `runs/guided/sim_verilator/report/cases.json` 里的同名字段。只统计设计的行、分支和信号翻转点，排除生成的测试平台。每轮 `new_points` 只计首次命中的点，`covered` 是累计点数，`remaining` 按类型列出缺口。失败或无可用统计时 `new_points` 为 `null`。每轮的 `points` 文件列出新增点和当轮命中次数。

例如，4 位加法器从小到大遍历所有输入时，最高位 `a[3]` 只从 0 变到 1。实测首轮命中 23/24 个翻转点。第二轮用全 1 和全 0 补测反向翻转，新增 1 点。可测点数会随设计和工具版本变化。

- 普通端口先尝试未命中的顶层 `if (输入 == 常量)`，按文件和行号匹配，最多提取 256 个候选。若没有匹配且存在翻转缺口，优先尝试相反位值。其余预算使用伪随机输入。复杂表达式和内部状态依然可能没有命中。
- FIFO 每轮继续按握手约束生成数据，改变随机阶段和数据值。多个周期没有接收数据时可以继续等待，整轮都没有接收才报 `no_transfers`。
- `feedback.stop` 记录停止原因。全部命中为 `all_covered`，连续两轮无新增为 `no_progress`，达到预算为 `round_limit`，只有时钟可驱动为 `clock_only`，单轮未开启覆盖为 `coverage_off`。首次仿真失败即停止。多轮缺少设计覆盖点或轮间点集变化时报告失败。
- 通过 `sampling` 区分未采样、部分采样和完整采样，通过 `activity` 查看输入是否变化、是否只有时钟或 FIFO 是否接收数据。即使覆盖点全部命中，`reference_check=not_performed` 仍表示没有独立的功能比对。

复现时查看 `feedback.first_failure` 和 `feedback.replay_cmd`。工程模式下，复制命令会创建新的运行，从第一轮重新计算后续输入。再次运行同一命令需另选未用过的 `--run-id`。直接工作区模式会在原工作区重跑仿真。保持源码、工程设置和工具版本一致，核对各轮的 `vectors_sha256`、采样文件和首次失败种子。输入文件与配置保存在本地，重放不会还原已改动的 RTL。

工程重放会显式保留原运行中未设置的复位、预期文件和失败规则。`--set testbench.reset=` 和 `--set testbench.expected=` 仅清空本次运行的对应值，`--set testbench.fail_pattern=` 使用默认失败规则。工程配置不会被改写。若工程后来启用了严格验证或自带测试平台，仍会检查与自动激励的冲突。

### 用自己的 testbench 仿真 RTL 设计

RTL 设计用它自带的 SystemVerilog testbench 仿真。建工程时给出 testbench 文件和它的
顶层模块，流程里就多出 `sim` 步骤：

```bash
ecc-fe init ./counter --kind rtl --top counter --rtl ./rtl/counter.sv \
  --testbench ./tb/tb_counter.sv --testbench-top tb_counter
ecc-fe run --project ./counter
ecc-fe log sim --project ./counter
```

- `--testbench` 可以重复给多个文件，必须和 `--testbench-top` 一起给。
- testbench 不属于设计：不参与 review 和 lint，也不会进入交接清单。
- 已经建好的工程也可以后加：设置 `testbench.top` 和 `testbench.files`，
  之后新建的 run 就带 `sim` 步骤。

判定通过的规则（三条都满足才算通过）：

1. 仿真程序在时限内以退出码 0 结束。`$fatal` 和断言失败会让退出码非 0；
   testbench 一直不调用 `$finish` 会超时（时限由 `ECOS_FE_TIMEOUT_SIM_CASE` 控制）。
2. 输出不能匹配失败规则 `testbench.fail_pattern`。
3. 设置了 `testbench.pass_pattern` 时，输出必须匹配它。

规则匹配会排除仿真器的结束位置和运行统计。测试台的原始输出保留在用例日志里。日志超过 32 MiB 时，工具逐行读取完整日志，仍检查默认失败规则和 `^PASS$` 这样的简单单行规则。自定义规则含换行符、反斜杠、`[` 或 `(?` 时无法保证逐行匹配等价，返回 `unverified`。需要检查的长日志中，单行超过 1 MiB 也会返回 `unverified`。此时请减少打印或使用简单的单行标记。

失败规则不用设置就有一条默认的：某一行以大写的 `FAIL`、`FAILED` 或 `ERROR` 开头
（前面可以有 `TEST ` 或方括号），或者是 Verilator 自己报的 `%Error`，就判为失败。
所以 testbench 打印 `FAIL q=3` 再正常 `$finish`，会被判为失败。计数为零的汇总行
（`FAILED: 0`、`ERRORS: 0`、`0 errors`）不算，小写的 `failed`、`error` 也不算。

```bash
ecc-fe param set testbench.fail_pattern 'MISMATCH|TIMEOUT'   # 换成自己的规则
ecc-fe param set testbench.fail_pattern none                  # 关掉失败规则
ecc-fe param set testbench.pass_pattern 'TEST PASSED'         # 另外要求必须打印这一句
```

`testbench.fail_pattern` 显示为空表示"没有设置"，此时用的就是默认规则。被默认规则
判为失败时，日志最后会多一行提示怎么改或关掉。失败规则关掉、也没设通过规则时，
日志最后一行会说明这次只按退出码判定。其余参数：`testbench.plusargs`（传给仿真的 `+arg`）和
`testbench.extra_args`（额外的 Verilator 编译参数），以及 `testbench.coverage`
（收集设计的覆盖率，见"覆盖率"一节）。

`design.parameters` 通过 testbench 作用于仿真。仿真的顶层是 testbench，而工具只能
覆盖顶层模块的参数，所以规则是：testbench 模块自己声明了同名 `parameter` 的那些
覆盖值会传给它，由 testbench 再传给设计；testbench 没有声明的不生效。两类都会写在
日志最后几行和 `cases.json` 的 `design_parameters` 里：

```systemverilog
module tb #(parameter WIDTH = 8);
  fifo #(.WIDTH(WIDTH)) dut (.*);   // design.parameters 里的 WIDTH=16 经这里到达设计
endmodule
```

头文件：`testbench.files` 里列出的 `.vh` / `.svh` 不会被当作源文件编译，只把所在
目录加入 include 搜索路径。跟踪 `` `include `` 时会检查设计的搜索目录和该测试用例
列出的所有文件所在目录，包括间接引用的头文件。不同用例的同名头文件分别跟踪。
如果只修改了测试台引用的头文件，`status` 会显示 `sim` 过期。此时交接会被拦截，
用 `ecc-fe run --resume` 可复用仍有效的静态检查结果并重新仿真。

### 在 Studio 导入测试清单并用命令行复跑

在支持清单导入的 Studio 中，依次选择 **Frontend Design → New Workspace → General RTL**。
在 **Choose RTL Files** 中选择设计文件，在 **Choose Suite** 中选择下一节格式的 JSON 清单。
把测试平台和依赖写进清单，路径相对清单所在目录。清单可以运行测试代码，只选择可信的文件。
设计参数每行写一个，例如 `WIDTH=8`。选择清单时默认启用严格检查。
只提供 RTL 时可保留静态检查流程，未选择清单的工程默认运行到 Lint。

运行后打开 **Sim → Cases**，检查每行的种子、实际应用的参数和结果。选中用例后在 **Log** 中切换运行或编译日志，**Problems** 显示所选日志中的错误。进程退出码为 0 但缺少所要求的通过标记时，状态仍为 `UNVERIFIED`。

在加载相同 ECC-FE 版本和工具环境的终端里复制 **Replay suite in a terminal** 下的命令。
例如工作区是 `/work/counter/ws_0001` 时，运行以下命令。

```bash
ecc-fe run --workspace /work/counter/ws_0001 --only sim --force
```

这会使用当前工作区配置重跑整套仿真。复现超时时还要保持 `ECOS_FE_TIMEOUT_SIM_CASE` 一致。
先记录原来的 `sim_verilator/report/cases.json`，再与新报告中的用例、种子、状态和日志路径核对。

### 多个 testbench、随机种子和形式验证

在 RTL 工程的 `ecc-fe.toml` 旁放一份 `verify.json`。下例假设有两个测试顶层，
`tb_fifo` 把参数 `WIDTH` 传给设计，`tb_reset` 验证复位，两者通过时都打印 `PASS`。
`formal/fifo.sby` 的 `safety` 任务检查用户写的断言。

```json
{
  "cases": [
    {"name": "fifo8", "top": "tb_fifo", "files": ["tb/fifo.sv"],
     "parameters": ["WIDTH=8"], "seeds": [17, 19], "pass_pattern": "^PASS"},
    {"name": "fifo16", "top": "tb_fifo", "files": ["tb/fifo.sv"],
     "parameters": ["WIDTH=16"], "plusargs": ["+full"], "pass_pattern": "^PASS"},
    {"name": "reset", "top": "tb_reset", "files": ["tb/reset.sv"], "pass_pattern": "^PASS"}
  ],
  "formal": [
    {"name": "capacity", "config": "formal/fifo.sby", "task": "safety"}
  ]
}
```

在工程目录运行，给每次新建的运行取一个新名字。

```bash
ecc-fe param set testbench.suite verify.json
ecc-fe check --step sim
ecc-fe run --run-id regression
ecc-fe log --step sim --run-id regression
ecc-fe report failure --run-id regression
ecc-fe report export --format junit --run-id regression --output regression.xml
```

- 只试一次可以直接用 `ecc-fe run --run-id trial --set testbench.suite=verify.json`。
  清单路径相对工程目录，清单内的路径相对清单目录。可以只写 `cases` 或只写 `formal`。
  所有条目的 `name` 必须唯一，用英文字母、数字、下划线、点或短横线，首字符只能是字母、数字或下划线。
- 清单列出本轮全部任务。SystemVerilog 仿真条目可以省略 `top`、`files`、`plusargs`、`pass_pattern`
  和 `fail_pattern`，省略时沿用工程的对应设置。每组 `parameters` 只覆盖本组测试顶层的同名参数。
  不认识的测试参数会报错。设计的静态检查、交接和形式任务各自使用原有配置。
- 每条 SystemVerilog 仿真配置编译一次，省略 `seeds` 就运行一次。种子范围是 1 到 2147483647，
  同组内不能重复。比如 Verilator 用例的种子 17 会传入 `+verilator+seed+17` 和 `+seed=17`，
  前者控制仿真器的随机序列，后者可用 `$value$plusargs("seed=%d", seed)` 读取。
  使用 `seeds` 时请从 `plusargs` 移除已有的种子选项。
- 形式验证通过 SymbiYosys（`sby`）运行。把它、Yosys 和配置中使用的求解器加入
  `PATH`。只运行可信的配置，`.sby` 可以执行脚本。由它选择 RTL、断言、假设、时钟、
  验证模式和深度，内部文件路径相对 `.sby` 所在目录。多任务文件每条选一个 `task`。
  普通 `[files]` 输入会自动跟踪，脚本动态读取的其他依赖在该条目补充
  `"inputs": ["formal/data.hex"]`。退出码为 0 且任务状态为 `PASS` 才通过。
  有界检查只覆盖指定深度，`cover` 通过表示目标可达。
- 合法清单默认依次运行，失败后继续。上例有四次仿真和一个形式任务，全通过时汇总显示
  `5/5 passed`。任一项失败，`sim` 失败。每项沿用 `ECOS_FE_TIMEOUT_SIM_CASE` 超时设置。
  打开 `testbench.coverage` 可以合并各次仿真的设计覆盖率。
- 查看 `runs/regression/sim_verilator/report/cases.json` 中的 `summary` 和 `cases`。
  每项都有日志路径，失败原因在 `failure`。测试平台用 `$dumpfile("wave.vcd")`
  和 `$dumpvars` 写波形时，每个种子有独立目录。`waves` 列出生成的 VCD、FST 和形式验证轨迹，
  `wave` 指向其中第一份。重新执行会在 `output/` 生成新的独立目录，保留上次的文件。

`sim.*` 用于 CPU 工程中的测试程序，`testbench.*` 用于 RTL 工程。

### 形式验证的要求与结果

从 ECC-FE 源码根目录运行双时钟桥示例。工具要求见[双时钟协议回归](#双时钟协议回归)。

```bash
project=$(mktemp -d)/bridge
ecc-fe init "$project" --kind rtl --top bridge --clock src_clk --rtl test/cdc_protocols/bridge.sv
ecc-fe run --project "$project" --run-id check --set testbench.strict=true \
  --set review.sdc="$PWD/test/cdc_protocols/bridge.sdc" \
  --set testbench.suite="$PWD/test/cdc_protocols/bridge.json"
cat "$project/runs/check/sim_verilator/report/log.txt"
```

[双时钟清单](../test/cdc_protocols/bridge.json) 声明哪些证据必须存在。
以下字段可选，填写后即使关闭严格模式也会检查。实际运行方式仍由 `.sby` 决定。

| 字段 | 检查方式 |
| --- | --- |
| `mode` | 与所选任务的有效模式 `bmc`、`prove` 或 `cover` 一致。 |
| `min_depth` | 仅配合 `mode=bmc` 使用。要求从初始状态开始，配置深度至少为指定的正整数，禁止跳步。 |
| `properties` | 各名称在预处理后的模型中必须唯一。前两种模式检查断言，`cover` 还要求报告中有每个目标的到达记录。 |
| `assumptions` | 与模型中保留的假设名称逐一核对，顺序不限。`[]` 要求没有保留的假设。省略时仅记录。 |
| `crossings` | 每项给出 `kind`（跨时钟域 `cdc` 或跨复位域 `rdc`）、`from`、`to` 和 `properties` 中的 `property`。按方向匹配本轮 Review 的路径。 |

查看 `sim.rpt` 的 `formal_results` 和 `cases.json` 各用例的 `formal_evidence`。

- `bounded_pass` 表示在模型约束和检查深度内未发现反例。`proven` 表示该模型中的断言得到证明。
- `reached` 表示覆盖目标可达。`not_reached` 表示本次覆盖检查未达到目标，增加深度后可能达到。
- `counterexample` 表示有断言失败记录。`observations` 给出规则、位置和可用的时间步，没提供步数时为 `null`。波形路径见用例的 `waves`。
- `inconclusive` 表示未能得出结论。先看 `formal_status`、`failure` 和 `gaps`。
  例如要求 64 步时，8 步的 `PASS` 会被拒绝。归纳证明返回 `UNKNOWN` 时，归纳步骤中的轨迹也可能从不可达的状态开始。

`crossings.links` 保留原始和补充检查的匹配记录，`clock_groups` 保留时钟分组。
约束未检查、报告缺失、路径找不到或匹配到多对域都会留下缺口，阻止该任务通过。
路径关联由清单作者指定。仍需核对断言的语义、假设是否过强，以及形式模型和设计使用的 RTL 和参数是否一致。
静态检查中的阻断错误仍会在 Review 阶段停止流程。

### 用 Icarus 检查复位后的 X 和 Z

把 Icarus Verilog 的 `iverilog` 和 `vvp` 加入 `PATH`。在 `verify.json` 里给需要四态检查的
SystemVerilog 用例加上 `four_state`。例如，`tb.sv` 中的 `tb` 用 `clk` 驱动实例 `dut`，
预期它的 `q` 在复位后每一位都为 0 或 1。测试台自行产生时钟、复位、激励，检查功能并输出 `PASS`。

```json
{
  "cases": [{
    "name": "reset",
    "top": "tb",
    "files": ["tb.sv"],
    "pass_pattern": "^PASS$",
    "four_state": {"clock": "clk", "signals": ["dut.q"], "start_cycle": 2, "cycles": 2}
  }]
}
```

在 RTL 工程根目录运行以下命令。

```bash
ecc-fe param set testbench.suite verify.json
ecc-fe doctor --step sim
ecc-fe run --run-id xcheck --set testbench.strict=true
ecc-fe report failure --run-id xcheck
```

- `clock` 是一位时钟。`signals` 填相对测试顶层的信号名或点分层次路径，支持整根线和完整向量，
  路径中只用普通标识符。用测试台中的别名观察位选、表达式或数组元素。
- 从第 1 个上升沿开始计数，在对应的下降沿读取信号。`start_cycle` 默认为 1，`cycles` 必填，
  两者均为 1 到 2147483647 的整数。上例检查第 2、3 个下降沿。让测试台在采样沿保持信号稳定，
  等最后一次采样结束再调用 `$finish`。检查只覆盖指定采样点，脉冲和周期内的瞬态需另设断言。
- 任一位出现未知值 X 或高阻态 Z 即失败，即使测试台打印 `PASS`。
  第一次异常会记录在 `cases.json` 的 `failure.signal`、`cycle`、`value`。例如 `tb.dut.q = xxxx`
  时检查复位是否生效，`z` 时检查驱动和端口连接。`report failure --json` 提供 `wave` 波形路径
  和 `case_cmd` 重跑命令。提前结束且没有其他失败证据时标记 `unverified`。
- 使用 `iverilog -g2012` 和 `vvp -N`。已验证参数化模块、时钟事件、非阻塞赋值、层次信号和
  `$test$plusargs`。请使用 Icarus 支持的 SystemVerilog 子集。监测器会请求生成 `four-state.vcd`，
  测试台自行调用 `$dumpfile` 时请核对实际波形文件和信号范围。种子以 `+seed=N` 传入，测试台负责读取并使用。
- 普通 SystemVerilog 用例继续使用 Verilator。混跑时两类都参与结果判定，`testbench.extra_args`、
  代码覆盖率和功能覆盖率采集只用于 Verilator。要求覆盖率时，完整回归至少要有一个 Verilator 用例。

### 用 cocotb 运行 Python 测试

在已有的 Verilator 环境中，把装有 cocotb 2.x 的环境的 `bin` 目录加入 `PATH`。
ECC-FE 通过 `cocotb-config --python-bin` 找到运行测试的 Python，测试依赖也要装在该环境中。
只运行可信的测试代码。下面的命令从 ECC-FE 仓库根目录运行。

```bash
ecc-fe init fifo-demo --kind rtl --top bridge --clock src_clk --rtl test/cdc_protocols/bridge.sv
ecc-fe param set testbench.suite ../test/cdc_protocols/cocotb.json --project fifo-demo
ecc-fe doctor --step sim --project fifo-demo
ecc-fe run --project fifo-demo --run-id full --set testbench.strict=true
```

[清单](../test/cdc_protocols/cocotb.json) 中的条目如下。

```json
{
  "name": "fifo",
  "cocotb": {"file": "bridge_checks.py", "test": "fifo_order", "waves": true},
  "seeds": [17, 19]
}
```

[测试函数](../test/cdc_protocols/bridge_checks.py) 用两个时钟驱动 FIFO，写入四个不同的随机字节，
检查写满、读出顺序和读空。预期结果是 `2/2 passed`。每个种子有独立的日志、XML 结果和波形，
路径见 `fifo-demo/runs/full/sim_verilator/report/cases.json`。加上
`--set 'testbench.case=fifo[seed=19]'` 并换用新的运行名，可以单独重跑种子 19。

- 每个条目指定一个可导入的 Python 文件和一个 `@cocotb.test()` 测试名。
  显式点名可能会执行标有 `skip=True` 的测试，请只列出本次要跑的测试。
  若有辅助模块或数据文件，在 `cocotb` 内加 `"inputs": ["model.py", "data.hex"]`，
  让它们的改动也能使旧结果过期。路径相对清单，测试的工作目录是独立的运行目录。
- 所有 Python 条目共享一次设计顶层编译，使用 `design.parameters`。
  可选 `plusargs` 和 `seeds` 放在条目外层。`waves` 默认关闭。
  可以与 SystemVerilog 条目和形式任务放进同一份清单。
- 进程正常退出，XML 中恰有一项匹配文件和测试名、实际执行且通过，指定种子也匹配，才算通过。
  报告的 `random_seed` 记录实际种子。严格模式还要求仿真时间大于零。
  测试中应自行断言预期结果，ECC-FE 无法判断断言是否覆盖了所有功能。

### 并行回归、结果对比和故障复现

在上面的 `fifo-demo` 工程中，可以并行运行两个种子，再故意让 FIFO 读错位置。
`fault` 应当失败。工程目录请使用无空格的路径，Verilator 的 Make 构建和部分
SymbiYosys 命令对含空格的输出路径有限制。

```bash
ecc-fe run --project fifo-demo --run-id parallel --set testbench.case_jobs=2 --set testbench.strict=true
ecc-fe run --project fifo-demo --run-id fault --set testbench.case_jobs=2 --set testbench.strict=true \
  --set 'design.parameters=["FAULT=6"]'
ecc-fe runs list --project fifo-demo
ecc-fe report compare parallel fault --project fifo-demo
ecc-fe report failure --project fifo-demo --run-id fault --limit 1
```

- `testbench.case_jobs` 取 1 到 256，默认 1。编译完成后，SystemVerilog、Python 和形式任务
  共用这个并发上限。各任务应能独立运行，避免向同一外部文件写数据。形式工具自身也可能启动
  多个进程。结果按清单顺序列出，先仿真后形式，每项的超时从它开始执行时算起。
- `runs list` 显示每轮用例通过数、并发上限、执行阶段耗时和单例诊断标记。用例通过数之外，
  还要检查本轮状态和功能覆盖目标。`cases.json` 的 `verification.status_counts` 按状态汇总，
  `elapsed_s` 表示实际经过的秒数，整轮统计从编译完成到全部任务结束。
- 对比以展开后的用例名为准。上例的 `new_failures` 应列出种子 17 和 19。
  还会列出持续失败、恢复通过、新增和移除的用例。请结合输入及参数变化判断原因。
  单例诊断不参加逐例对比。`--fail-on-regression` 能发现通过总数相同但失败用例发生替换的情况。
- `report failure` 的 `failure_counts` 汇总全部用例的失败原因，`--limit` 只限制展示条数。
  复制 `case_cmd` 可在新运行中单独重跑指定用例，保留可还原的参数，包括本例的 `FAULT=6`。
  重跑使用当前源文件、清单和环境。要复现随机输入，请在清单中明确指定种子。

### 严格验证、必跑用例和单例重跑

假设工程的 `verify.json` 里有一项 `protocol` 仿真，种子为 17 和 19，
成功标记为 `"pass_pattern": "^PROTOCOL_PASS"`，另有 `good` 和 `reach` 两个形式任务。
让测试平台在所有预期结果都比对成功后才打印该标记。在 RTL 工程目录运行以下命令。

```bash
ecc-fe param set testbench.suite verify.json
ecc-fe param set testbench.strict true
ecc-fe param set testbench.required '["protocol[seed=17]","protocol[seed=19]","good","reach"]'
ecc-fe run --run-id full
ecc-fe run --run-id debug19 --set 'testbench.case=protocol[seed=19]'
ecc-fe report export --format junit --run-id debug19 --output debug19.xml
```

- `testbench.required` 独立于清单，默认空列表。使用展开后的完整名称，省略种子的条目直接用名称。
  删除清单中的种子 19 后，完整回归会列出 `NOT_RUN protocol[seed=19]` 并失败。
  清单里的其他用例也参与判定。
- `testbench.strict` 默认关闭。打开后，SystemVerilog 测试平台还需要匹配非空成功文本，仅执行 `$finish` 会被拒绝。
  Verilator 通过两次 `--json-only` 展开设计和测试平台，Icarus 则读取分别编译生成的 VVP 文件。
  两种方式都比较设计顶层与仿真中各个被测模块变体的参数值，包括默认值和写死的覆盖值。结果在 `parameter_check`。
  无法检查、未实例化设计或参数不符都会阻止通过。上例的 FIFO 若实际有两种位宽，
  请按位宽分开运行，各自配置对应的 `design.parameters` 和清单。
- 形式任务的 `formal_evidence` 记录所选任务的模式和配置深度（未指定时为 `null`），
  并列出 Yosys 预处理后保留的断言、假设和覆盖目标的数量、名称及可用的源码位置。
  严格模式要求 `bmc`、`prove` 至少保留一个断言，`cover` 至少保留一个覆盖目标。
  形式模型由用户的 `.sby` 决定，仍需人工核对模型参数、假设和待验证的功能。
- `testbench.case` 只运行指定的一项，形式任务也可直接用名字。名称不存在会报错。
  即使该项通过，`verification.partial` 仍为真，其余三项列入 `verification.skipped`。
  默认交接要求完整运行。用 `--set` 临时选项调试后，运行 `ecc-fe run --run-id full2`；
  如果曾把选择写进工程，先执行 `ecc-fe param unset testbench.case`。
- 在 `cases.json` 中，`passed` 表示通过，`failed` 表示测试失败，`unverified` 表示证据不足或参数不一致，
  `not_run` 表示缺项或配置问题导致未运行，`timeout` 表示超时，`tool_error` 表示工具或编译异常。
  严格模式或配置了必跑列表时，交接还会核对 `sim.rpt` 记录的 `cases.json` 摘要。
  若报告丢失或内容发生变化，用 `ecc-fe run --run-id full --from sim` 重新生成。

### 移动工程目录

工程目录可以整体移动或复制。下一条命令会发现位置变了，把工程内部的路径（包括放在
工程目录里的 RTL 和 filelist）改写成新位置，并在 stderr 提示一行。放在工程目录之外的
输入仍按原来的绝对路径引用。移动后已有 run 的结果会被判为过期，下次运行会重跑。

用 `--workspace` 的直接工作区同样可以移动或复制，处理方式相同：下一条命令改写工作区
内部的路径并提示一行，已有结果会过期。

## 工作区版本

每个工作区在 `home/home.json` 里记录一个 `schema_version`（当前为 1），表示工作区目录
结构和 `home/` 下状态文件的版本。没有这个字段的旧工作区按版本 1 处理，不会被改写。

如果工作区是用更新的 ecc-fe 创建的（版本号比当前运行时认识的大），所有命令都会拒绝
读写它并提示升级 ecc-fe，不会按旧格式去猜。

## 环境诊断

`check` 是与 ECC 一致的工程检查入口；`doctor` 保留为环境诊断兼容名称，两者执行
相同检查。完整诊断：

```bash
ecc-fe doctor
```

只检查某个步骤所需工具：

```bash
ecc-fe doctor --step elab
ecc-fe doctor --step sim
```

在工程内，`doctor` 和 `check` 与 `flow list`、`param show` 使用相同的配置选择规则。
省略 `--run-id` 时按模板和当前工程参数检查下一次运行，即使 `flow.run` 指向的运行已存在。
要检查旧运行或它创建时的 `--set` 参数，显式指定 `--run-id`。运行不存在时返回
`run_not_found`。直接指定 `--workspace` 时只读该工作区的参数。

```bash
ecc-fe check --step sim                         # 预览当前工程的仿真配置
ecc-fe doctor --step sim --run-id default       # 检查已有 default 运行
```

两条命令按所选设计和步骤检查工具和资源。通用 RTL 工程
不检查 CPU 和 SoC 目录。CPU 工程的 `frontend_catalog` 只核对选中的 CPU、
SoC 及当前文件清单，`scope` 为 `workspace`。自带 CPU 源码时无需安装其他内核。
尚未配置 SoC 文件清单时，可先对 CPU 执行 `prepare` 和 `review`。
`elab` 和 `lint` 需要 SoC 顶层，完整检查和 `--step sim` 还会核对仿真驱动和脚本。
Yosys 和 clockcross 是 review 的可选工具，缺失时提示 `attention`。

工程外的 `doctor --step elab` 可单独检查 Slang。工程外不指定步骤的 `doctor`
保留全环境检查，`frontend_catalog` 的 `scope` 为 `all`。要在任意目录检查全部
CPU 和 SoC 适配器，可执行 `ecc-fe catalog check` 或 `ecc-fe workspace catalog-check --json`。

CPU 工程可以在安装资源前创建。`init` 会为缺少的受管资源分别给出 `init_issue`
警告。`check`、`doctor`、`catalog check` 和 `catalog validate` 的 JSON 结果中，
`missing_resources` 列出缺少的资源包，`remediation_cmd` 给出第一条修复命令。
缺少多个包时，`remediation_cmds` 列出全部安装命令。用户文件清单中的缺失文件
需要按报错路径修复。

| 缺少的内容 | 对应命令 |
|---|---|
| 内置 CPU 适配器引用的第三方 RTL | `ecc-fe resource install ecc-fe-cpu-rtl` |
| 默认 ysyxSoC 外壳 | `ecc-fe resource install ecc-fe-soc-ysyx-am` |

版本探测命令必须成功并输出版本信息。Slang、Verilator、Yosys、Clockcross、
rtl-buddy-cdc 还要能从输出中识别出对应工具的版本行。
`tool_version_unavailable` 表示未能确认版本，`tool_too_old` 表示版本低于要求。
Verilator 至少需要 5.0。若使用自定义启动脚本，请转发工具的版本输出和退出码。

CPU 工程的 `doctor --step sim` 按 ysyxSoC 构建脚本的顺序选择 RISC-V GCC。
设置 `RISCV_PREFIX` 后只检查该前缀，包含 `gcc`、`ld`、`objdump` 和 `objcopy`。
编译测试程序时还会检查 `HEXDUMP_BIN` 指定的命令，默认使用 `hexdump`。
`missing_tools` 会列出缺少的配套工具。通用 RTL 仿真无需 RISC-V 工具链。
已启用差分的 CPU 工程还会[核对差分参考库](#核对差分参考库)和 SoC 驱动。

### 核对 Review 使用的设计

`review_fe/report/yosys_precheck.json` 的 `inputs.parameters` 记录顶层参数。
即使没有安装跨域工具或配置工艺库，结构预检也会使用这些整数参数。
如果参数不是支持的整数字面量，结构预检会标为 `skipped` 并给出原因。
Elab 和 Lint 仍检查原参数，显式要求的工艺映射仍需预检成功。

文件列表中的 `-y` 指定库目录，`+libext+` 增加搜索后缀。使用自定义后缀
（如 `.rtl`）时，结构预检需要 Yosys 的 slang 插件。同一目录中同时有
`child.v` 和 `child.sv` 时，各工具可能选中不同实现。Review 会提示候选文件，
请在文件列表中直接列出所需的那一份源码。

### 单独运行 Review 检查

已有工作区可直接执行单项诊断。项目模式要指定已创建的运行记录。

```bash
ecc-fe run --workspace ./work --only review.cdc
ecc-fe run --workspace ./work --only review.timing --json
ecc-fe run --run-id full --only review.power
```

| 单项目标 | 会执行的分析 |
| --- | --- |
| `review.source` | RTL 源码扫描 |
| `review.yosys_precheck` | Yosys 结构检查 |
| `review.cdc`、`review.rdc` | Yosys 展平后用 ClockCross 联合检查两类跨域 |
| `review.rtl_buddy_cdc` | Yosys 展平后用 rtl-buddy-cdc 补充检查，需要 SDC |
| `review.mapping` | Yosys 结构检查和标准单元映射，需要 Liberty |
| `review.equivalence`、`review.timing`、`review.power` | 重新映射后只执行所选的等价、时序或功耗分析，时序和功耗还需要 SDC |

每次调用都会检查 Prepare 输入，在独立目录重建依赖，并保留源文件扫描信息。
显式选择会临时启用该检查，工作区保存的开关保持不变。重复执行即可重跑。
`--from` 和 `--to` 仍只接受完整流程步骤。

查看 JSON 的 `step.selection` 可了解各项结论和阻塞依赖，`report` 指向本次
`selected_review.json`。检查未通过或缺少必需工具、资源时，命令返回非零退出码。
每次诊断保留一个新的 `review.<目标>-*/` 目录。单项报告不更新完整 Review 或
交接证据。需要刷新正式结果时执行 `ecc-fe run --workspace ./work --only review --force`。

`ecc-fe version --json` 的 `runtime_path` 和 `review_targets` 分别显示当前使用的前端位置及支持的单项检查。
通过 `ecc fe version --json` 可核对两个入口是否使用同一份前端。

```bash
ecc-fe doctor --workspace ./work --step review.timing
ecc-fe check --workspace ./work --step review.timing
ecc-fe report files --workspace ./work --step review.timing
ecc-fe report failure --workspace ./work --step review.timing
```

预检按显式选择的目标检查依赖。时序与功耗预检只解析受支持的单时钟 SDC 语法，
实际端口及路径覆盖仍需运行分析。单项报告按修改时间从新到旧列出，标为 `diagnostic`。
按单项目标查询失败原因时读取最近一份报告，可能对应旧输入。省略目标时，
`report failure` 只检查正式流程。

### 提前估算标准单元面积

在项目目录中指定一个 Liberty 标准单元库（`.lib`）。库中定义了门和触发器的功能及面积。
基础 RTL 检查不需要安装 PDK（工艺设计包）。`review.liberty` 是高级参数，留空时跳过映射。
可直接指定一份 Liberty 标准单元库，绝对路径和相对于项目目录的路径都可以。
若已在 ECOS Studio 安装 PDK，也可用 `review.liberty=pdk:完整文件名.lib` 在资源清单的
`pdks_dir` 中查找。默认目录为 `$XDG_DATA_HOME/ecos-studio/pdks`，未设置 XDG 数据目录时
使用 `~/.local/share/ecos-studio/pdks`。只接受唯一匹配，找不到或重名时请指定确切路径。
选库前核对单元系列、电压和温度。映射、等价性、主工艺角时序和功耗共用同一份库快照。

```bash
ecc-fe run --run-id area --to review --set review.liberty=lib/typical.lib
ecc-fe doctor --run-id area --step review
cat runs/area/review_fe/report/mapping.json
```

`doctor` 检查库文件是否存在且非空，以及 Yosys 是否可用。运行时需要结构预检成功，
并使用支持 `stat -json -hierarchy` 的 Yosys 和 ABC。映射复用预检的设计文件、顶层、
宏和整数参数。Yosys 先综合，再将时序单元和组合逻辑映射到选定库。
映射默认限时 30 分钟，可用 `ECOS_FE_TIMEOUT_MAPPING` 设置秒数。

- `complete` 时，`cells_by_type` 按类型列出数量，`area` 是按库定义单位计算的总面积。
  `sequential_area` 包含触发器和锁存器，`combinational_area` 是其余面积。
  `modules` 按本层单元的面积贡献排序，同类模块已乘实例数，子模块单列。
  `runs/area/review_fe/output/mapped.v` 保存映射网表。交接继续使用原设计 RTL。
- `partial` 时，`gaps` 列出黑盒、未映射单元或缺少面积与模型的单元及所在模块。
  `known_area` 仅供排查，总面积、分类面积和占比留空。此时网表只供诊断。
- `partial`、`failed` 和 `timeout` 都会阻止 review 通过。用 `ecc-fe report failure --run-id area`
  查看原因。库内容变化会使已有结果过期，修好库后用 `ecc-fe run --run-id area --from review` 重跑。

比较面积时核对 `liberty_sha256`、设计参数和工具版本。面积估算仅覆盖映射的标准单元，
布局布线后的芯片面积、时序和功耗需要单独验证。

### 检查综合前后逻辑等价性

需要核对综合是否改变了输出行为时，在项目目录指定工艺库，同时设置高级参数
`review.equivalence=true`。该参数默认关闭。确保 `PATH` 能找到 EQY、Yosys、Make、
SymbiYosys（`sby`）、`yosys-abc` 和 `yosys-witness`。

```bash
ecc-fe run --run-id proof --to review --set review.liberty=lib/typical.lib --set review.equivalence=true
ecc-fe doctor --run-id proof --step review
cat runs/proof/review_fe/report/equivalence.json
```

ECC-FE 在综合前保存展开后的设计快照，EQY 使用同一次映射的网表和库模型，
通过 SymbiYosys 调用 ABC 的 PDR 算法，检查从初始状态出发能否出现输出差异。
只有检查覆盖全部顶层输出位、EQY 和 SymbiYosys 都确认通过时，才接受 `proven`。
例如 8 位计数器的 `outputs` 应同时包含 `count` 的 8 位与 `wrap` 的 1 位。

为帮助证明，EQY 会把两侧能匹配的内部信号和顶层输出一起比较。
例如 FIFO 的读写指针和存储位也要证明相等。若联合检查未能证明等价或发现差异，
ECC-FE 会在剩余时间内单独复查顶层输出，首次结果保存在 `initial_attempt`。
只有确认输出存在差异时才发布反例波形。旧报告需重新运行 review 才会更新。

| `status` | 怎么处理 |
| --- | --- |
| `proven` | 通过等价性检查。设计是否满足产品规格还需功能验证。 |
| `counterexample` | 打开同目录 `counterexample.vcd`，比较同一输入下 `gold`（原设计）与 `gate`（映射后）的输出。 |
| `unknown` | 当前策略未能证明，检查分组、状态和复位条件。 |
| `timeout` | 查 `equivalence.log` 中的求解进度。默认限时 1,800 秒，`ECOS_FE_TIMEOUT_EQUIVALENCE` 可指定秒数。 |
| `tool_error` | 检查可执行文件、库模型、端口和证明报告。 |
| `not_run` | 先处理 `review.liberty` 配置或映射不完整的问题。 |

启用后，除 `proven` 外均阻止 review 通过。用 `ecc-fe report failure --run-id proof` 查看原因。
修复后用 `ecc-fe run --run-id proof --from review` 重跑。此流程支持由字母、数字和下划线组成、
以字母或下划线开头的顶层名和端口名，要求至少一位输出，暂不支持双向端口。
存储器展开后，CPU 等大型设计的联合证明可能耗时较长。

### 用 OpenSTA 检查早期时序

`review.timing` 默认关闭。开启时，先确认 `PATH` 下的 `sta -version` 能运行，实测版本为
OpenSTA 2.5.0。时序分析复用本次映射的网表和 Liberty 库。以下示例用于输入为
`clk`、`rst`、`en` 的计数器。在项目根目录新建 `counter.sdc`，时间单位为 ns。

```tcl
create_clock -name main -period 5 [get_ports clk]
set_input_delay 1 -clock main [get_ports {rst en}]
set_output_delay 1 -clock main [all_outputs]
```

```bash
ecc-fe run --run-id timed --to review --set design.frequency_mhz=200 \
  --set review.liberty=lib/typical.lib --set review.sdc=counter.sdc --set review.timing=true
ecc-fe doctor --step review --run-id timed
cat runs/timed/review_fe/report/timing.json
```

需要复查其他工艺角时，在首次运行命令中加入
`--set 'review.timing_corners=["lib/slow.lib","lib/fast.lib"]'`。
每份附加库应能独立描述网表中所有单元。只映射一次，每个角单独计算。
`review.equivalence=true` 可同时启用，等价性检查使用映射库。

- 约束按行读取，支持一个字面量 `create_clock`、`set_input_delay` 和 `set_output_delay`。
  时钟名、顶层名与端口名使用字母、数字和下划线，首字符不能是数字。
  允许端口列表和尾部通配符。组合电路可用 `create_clock -name main -period 5`
  定义虚拟时钟，给数据输入和输出指定延时。延时同时用于建立与保持检查。
  多时钟、变量、任意 Tcl、路径例外及其他未支持命令均会阻止本项通过。
- `review.sdc` 决定本次分析的周期。请自行对齐 `design.frequency_mhz` 和交接用的
  `design.sdc`。预检不会改写交接配置。此处假设理想时钟，未提取布线寄生参数，也未加外部负载。
  导入回归使用的 ECC `46c3985e` 只接收五个 TOML 字符串字段组成的时序文件。通过 `handoff --sdc`
  附带普通 SDC 时，后端会提示 `fe_handoff_sdc_not_imported`，保留原有约束。
  可将 ECC 模板的 `primary_clocks` 和 `io_constraints` 填好，保留另外三个字段，
  把该文件交给 `design.sdc`。导入后核对 `ecc.toml` 中的 `design.sdc` 和实际延时设置。
- 在 `corners` 中查看建立时间 `setup` 和保持时间 `hold`。最差裕量
  `worst_slack_ns` 为负表示违例。最差负裕量 `wns_ns` 只保留负值，无违例时为零。
  `tns_ns` 汇总各违例端点的负裕量。用 `startpoint`、`endpoint` 和 `path` 定位关键路径。
- 只有所有角都为 `met` 才通过。负裕量为 `violated`。约束或路径不完整为 `incomplete`，
  查 `reason` 和 `coverage` 中的端点。缺少前提为 `not_run`。工具异常为 `tool_error`，
  超时为 `timeout`。每角默认限时 1,800 秒，可用 `ECOS_FE_TIMEOUT_TIMING` 调整。
  运行 `ecc-fe report failure --run-id timed` 查看失败原因，修正文件后用
  `ecc-fe run --run-id timed --from review` 重跑。

### 用 OpenSTA 估算早期功耗

`review.power` 默认关闭。启用后需要 Yosys、ABC、OpenSTA（可执行文件 `sta`）、
包含功耗数据的 `review.liberty` 和单时钟 `review.sdc`。可单独开启功耗估算。
以下命令沿用上面的 5 ns 计数器约束，在项目目录运行。

```bash
ecc-fe run --run-id baseline --to review --set design.frequency_mhz=200 \
  --set review.liberty=lib/typical.lib --set review.sdc=counter.sdc --set review.power=true
cat runs/baseline/review_fe/report/power.json
```

这次估算使用 OpenSTA 默认活动率。要比较实际负载，先用测试平台仿真，保存 VCD（记录信号变化的波形文件）。
假设波形中测试平台为 `tb`，待测实例为 `dut`，用斜杠连接这两层。分别对空闲和持续计数的波形执行以下命令。

```bash
for load in idle busy; do
  ecc-fe run --run-id "$load" --to review --set design.frequency_mhz=200 \
    --set review.liberty=lib/typical.lib --set review.sdc=counter.sdc --set review.power=true \
    --set "review.power_vcd=$load.vcd" --set review.power_scope=tb/dut
  cat "runs/$load/review_fe/report/power.json"
done
```

- `power.json` 的单位为瓦。内部功耗 `internal_w` 加开关功耗 `switching_w` 得到动态功耗
  `dynamic_w`，再加漏电功耗 `leakage_w` 得到 `total_w`。乘以一百万换算成微瓦。
  只分析映射库，按理想时钟计算，未加入布线寄生参数和外部负载。比较时核对库、时钟、网表和波形摘要。
- `activity.source` 为 `opensta_default` 或 `vcd`。VCD 模式要求同时提供波形和模块路径，
  每层使用简单标识符，波形头中的声明每行一条。检查 `port_match_ratio` 和 `missing_ports`。
  匹配率按顶层端口位统计，向量逐位计数。OpenSTA 的 `annotated_pins` 还可能包含内部引脚，
  顶层匹配率 100% 也不能说明所有内部信号都来自仿真。未直接标注的内部活动由工具估算。
- 仅 `estimated` 通过功耗检查。缺少完整映射或未配置约束为 `not_run`。
  `incomplete` 时查看 `reason`、时钟检查 `clock_coverage`、缺模型单元 `gaps` 和波形覆盖。
  OpenSTA 检查映射后每个寄存器和锁存器的时钟引脚。时钟绑错端口、遗漏时钟路径，
  或时序设计只声明虚拟时钟时，报告会列出未覆盖的引脚，不发布总功耗。
  纯组合设计仍可用虚拟时钟指定活动的参考周期。
  要求每种映射单元都有内部功耗表
  和漏电数据，波形覆盖全部顶层端口位，工具标注引脚数至少达到端口位数。
  有 OpenSTA 警告时也要复核，例如波形时钟周期与约束不一致。
  工具或文件错误为 `tool_error`，超时为 `timeout`。默认限时 1,800 秒，可设置 `ECOS_FE_TIMEOUT_POWER`。
  对失败用例运行 `ecc-fe report failure --run-id busy`，修正输入文件后用
  `ecc-fe run --run-id busy --from review` 重跑。做正式交接前还需跑完项目其余步骤。

### 工艺库估算回归

准备一份同时包含时序与功耗模型的标准单元 Liberty 库，以及能读取该库的 Yosys、EQY 和
OpenSTA。在 ECC-FE 源码根目录执行：

```bash
uv run --frozen --group test --python 3.11 python -B test/ppa_regression.py --liberty /path/to/cells.lib
```

输出目录的 `summary.json` 记录库摘要、面积、等价性、时序裕量、估算功耗和反例结果。
脚本用一个 8 位计数器验证四种运行。无库时基础 Review 可通过。提供库和通过的时钟约束后，
映射、等价性、时序和功耗一起通过。故意收紧时钟与省略约束时，Review 应当失败。
默认采用 5 ns 作为通过场景的周期，可用 `--period` 为不同的库调整。
功耗使用 OpenSTA 默认活动率。该套件独立于常规无 PDK 验收运行。

### 跨时钟域和跨复位域预检

注册表提供 `tool:clockcross` 后，可执行 `ecc-fe resource install clockcross`，
资源管理器会同时解析 Yosys 依赖。也可以用 `ECOS_CLOCKCROSS` 指定本地可执行文件，
或将 `clockcross` 加入 `PATH`。在工程目录运行

```bash
ecc-fe doctor --step review
ecc-fe run --run-id crossings --to review
```

检查结果位于 `runs/crossings/review_fe/report/`。先看 `rtl_review_summary.md`
里的 CDC / RDC 和源码位置。`rtl_review.json` 包含合并后的问题和检查状态，
`clockcross.json` 保存工具原始路径、时钟域和复位域，工具故障可查 `clockcross.log`。

- `completed` 表示工具执行结束。查看 `clockcross.analysis_limits`，其中
  `blackbox_instances` 列出不透明实例及可用的源码位置，`ignored_constraint_notes`
  记录工具明确跳过的约束。黑盒内部路径没有分析。遇到黑盒或约束需要复核时，
  汇总提示关注，也不自动把上轮消失的跨域问题标为已解决。
- `violations` 表示工具发现错误。用户 RTL 中未豁免的错误会阻止 review 通过。
- `unavailable` 或 `skipped` 表示缺少工具、Yosys 未成功或顶层参数覆盖超出整数范围。
  这时仍可查看其他检查的结果。安装工具后可执行 `ecc-fe run --run-id crossings --only review --force`。
- `failed` 或 `timeout` 表示执行失败、报告异常或超时，review 会停止。
  Clockcross 报告必须提供时钟域、复位域和两类路径列表，且路径数量与统计值一致。
  组合电路可以返回空表，缺少字段时不能确认检查覆盖范围。
  如果存在存储位却没有任何域记录，Review 会拒绝该报告。如果工具明确报告
  `<none>` 域，检查结果标为 `needs_review`，请核对时钟引脚与常量驱动。

确认某个问题在当前设计中可以接受后，使用 `rtl_review.json` 中该项的 `fingerprint`
和具体理由。下面的 `fp` 应设为核对过的 64 位十六进制指纹。

```sh
ecc-fe run --run-id reviewed --set review.sdc=clocks.sdc \
  --set "review.waivers=[{\"fingerprint\":\"$fp\",\"reason\":\"已核对该路径的外部同步逻辑\"}]"
```

`review.waivers` 默认为空列表。只接受 `fingerprint` 和非空字符串 `reason`，指纹不能重复。
检查 `waivers.applied` 和具体问题的 `waived`，未匹配的配置不会生效。豁免不会跳过工具失败。
Clockcross 发送域、接收域或严重程度变化后要重新核对。旧版跨域指纹需要更新。
本地豁免不提供有效期。需要限期授权时启用 `handoff.require_approvals`，由外部台账提供 `expires`。
在此审批模式下，如果存在未匹配的 Review 豁免，且 Yosys 或 Clockcross 检查不完整，
交接会停止。指纹本身无法区分问题已修复和对应检查未运行。请补齐检查或核实后移除过时的豁免。

例如，寄存器直接采样另一个异步时钟域的信号时，查 `CDC-UNSYNC`。
两个寄存器共用时钟但发送端能够独立异步复位时，查 `RDC-CROSS`。
ECC-FE 还会用 `RDC-RESET-LOGIC` 提醒检查直接驱动异步复位引脚的常见组合门，
需要结合复位顺序和电路时序判断是否会产生毛刺。

Clockcross 运行后，ECC-FE 还会在合并报告里给出以下两类警告。警告本身不阻断 Review。

- `CDC-PULSE-WIDTH` 指向输入边沿检测逻辑。例如 `prev <= d` 和
  `pulse <= d & ~prev` 产生单周期脉冲，再送入另一时钟域的同步器。
  源周期为 4 纳秒、接收周期为 12 纳秒时，整个脉冲可能落在两个采样沿之间。
  源周期小于或等于接收周期，或周期无法核实时会提示。若每次事件都必须送达，
  请检查是否需要展宽脉冲或采用握手协议。
- `RDC-RESET-BYPASS` 指出直接使用原始异步复位的寄存器。同一时钟和触发沿下，
  如果已有至少两级寄存器逐拍移入复位无效电平，且末级实际驱动其他寄存器的
  异步复位引脚，请对照 `evidence.endpoint` 和 `evidence.release_nets`
  核查旁路是否符合设计意图。同步链可以转换极性。例如原始复位低有效时，
  两级寄存器异步置 1、随后逐拍移入 0，可为高有效复位引脚提供同步释放。
  判断时请核对末级所驱动引脚的有效电平。

默认由工具推断时钟关系。要提供时钟约束，可在工程里写 `clocks.sdc`，例如

```tcl
create_clock -name A -period 10 [get_ports clk_a]
create_clock -name B -period 7 [get_ports clk_b]
set_clock_groups -asynchronous -group {A} -group {B}
```

执行 `ecc-fe run --run-id constrained --to review --set review.sdc=clocks.sdc`。
Clockcross 默认将约束文件中声明的时钟视为相关时钟。为防止遗漏异步分组，
Review 会将寄存器等使用的时钟和 `set_input_delay -clock` 直接指定的输入时钟
一起纳入复查。支持单个字面时钟名，如 `A`、`"A"`、`{A}` 和 `[get_clocks {A}]`。
即使外部时钟只负责发送输入数据，也会检查它到接收端的路径。
动态 Tcl 表达式需要人工复核，ECC-FE 不执行这些表达式。
两轮都保留原文件中的互斥约束。复查结果见 `clockcross_domains.json`，两轮的问题在
`rtl_review.json` 中合并去重。复查失败或超时会阻止 Review 通过。

如果设计者已确认 A 和 B 同步，可在新运行中指定
`--set review.sdc=clocks.sdc --set 'review.sync_groups=["A,B"]'`。
每组至少填写两个报告中的有效时钟名，各组不能重叠。
分组仅影响复查，原始约束中明确声明的异步路径仍会检查。只有一组时省去复查。
如果把 `clk_a` 的时钟命名为 `clk_b`，而另一个实际驱动寄存器的输入 `clk_b`
没有单独声明，工具可能将两个时钟域合并。Review 检出此类重名时会停止，
请在 `review.sdc` 中为两个输入分别声明不同的时钟名称。

对于下面的二分频声明，Review 会核对展平网表。只有确认单比特寄存器由
`clk_a` 直接驱动，且每个有效沿都执行 `div <= ~div` 时，才自动把 A 和 DIV
放入同一组。源时钟不匹配、带使能或时钟来源有歧义时，保留独立复查。

```tcl
create_clock -name A -period 4 [get_ports clk_a]
create_generated_clock -name DIV -source [get_ports clk_a] -divide_by 2 [get_nets div]
```

查看 `rtl_review_summary.md` 或 `rtl_review.json` 中的 `clockcross.constraints`。
`original_pairs` 记录按原约束发现的跨域方向，`conservative_only_pairs` 记录仅复查
发现的方向。例如后者出现 A → B，即使已经加了两级同步器，也要确认约束里是否漏写
异步分组。缺少时钟声明、目标拼错、使用无法静态核实的动态 Tcl 等情况也会提示
`needs_review`。此提示本身不阻断运行。`checked` 仅表示本次约束核对未发现上述
问题，仍需查看跨域错误。`incomplete` 表示复查未完成。

修改约束文件内容后，可用 `ecc-fe status --run-id constrained` 查看过期步骤。
`review.sdc` 用于预检，`design.sdc` 用于交接。

Review 默认启用第二套检查。注册表提供该资源后，Linux x86_64 用户可运行
`ecc-fe resource install rtl-buddy-cdc` 安装，资源管理器会同时解析 Yosys 依赖。
也可以把 `rtl-buddy-cdc` 加入 `PATH`，或用 `ECOS_RTL_BUDDY_CDC` 指定可执行文件。
已验证版本为 0.8.2。在工程目录执行

```bash
ecc-fe doctor --step review
ecc-fe run --run-id dual --to review --set review.sdc=clocks.sdc
```

工具可用且提供了 `review.sdc` 时自动运行，读取同一份展平网表和用户原始 SDC，
可独立于 Clockcross 运行。要临时关闭这项检查，可追加 `--set review.rtl_buddy_cdc=false`。
请按实际设计声明异步时钟组和输入时序。查看 `rtl_review.json` 中的
`rtl_buddy_cdc.status` 和 `summary.async_crossings`（位于 `rtl_buddy_cdc` 下）。
未提供 SDC 时显示 `skipped`，找不到工具时显示 `unavailable`，时钟域无法解析或
路径截断时可能显示 `partial`。漏写异步分组可能让工具识别到的异步路径数为零。
`violations` 表示有待核查的提示，详见 `rtl_buddy_cdc.json`。这些提示单独列出，
由设计者复核。启动失败、报告异常或超时会阻止 Review 通过，可查 `rtl_buddy_cdc.log`。

### 跨域静态回归

准备好 Yosys、Clockcross 0.1.0 和 rtl-buddy-cdc 0.8.2 后，在 ECC-FE 仓库根目录执行：

```bash
uv run --frozen --group test --python 3.11 python -B test/cli_acceptance.py --suite crossings
```

该套件跑 48 个 CDC/RDC 用例，包括跨域违例、外部输入时钟、时钟重名、
复位极性转换与旁路、黑盒和跳过的时钟约束。
汇总中的 `review_reports` 指向每个用例的结构化报告。CI 显式运行此套件。
本地默认的组合、时序和 CPU 验收仍沿用原有的工具要求。

### 双时钟协议回归

在 ECC-FE 源码仓库根目录运行下列命令，输出目录需为新目录。环境需能找到
`ecc-fe`、Slang、Verilator、Make、C++ 编译器、Yosys、Clockcross、
rtl-buddy-cdc、SBY、yosys-smtbmc 和 Bitwuzla。

```bash
python test/cdc_protocol_regression.py --output ./protocol-results
```

脚本先用 ECC-FE 建立 7 个 RTL 工程，跑完静态检查和自检仿真，再用 SBY
对同一份双时钟设计单独做形式验证。6 类错误同时在仿真和形式验证中检查，
另有 2 类错误单独检查形式反例。最后出现
`All protocol simulations and bounded formal checks matched expectations.`
表示整组结果符合预期。

| 注入故障 | 仿真错误 | 形式验证任务 |
|---|---|---|
| FIFO 满后继续写入 | `FIFO_OVERFLOW` | `fifo` |
| FIFO 读错位置 | `FIFO_ORDER` | `order` |
| 同一请求重复接收 | `HANDSHAKE_DUPLICATE` | `duplicate` |
| 请求未送达 | `HANDSHAKE_DRAIN` | `lost` |
| 接收前改写多位数据 | `BUS_COHERENCE` | `bus` |
| 接收端复位提前释放 | `RESET_ORDER` | `reset` |
| 快时钟的短脉冲未被慢时钟采到 | 仅形式检查 | `pulse` |
| 总线高低位经不同延时后重新拼接 | 仅形式检查 | `rejoin` |

例如，查看 `protocol-results/bus_coherence/runs/check/sim_verilator/report/log.txt`
和 `protocol-results/formal_bus/engine_0/trace.vcd`，可分别看到仿真失败时间
和形式验证找到的反例波形。省略 `--output` 时使用临时目录。

仿真会在有未完成传输时复位，随后逐笔核对读写顺序、内容和数量。
形式验证采用启动复位、4 和 10 个时间步的时钟周期、5 种上升沿错开的初始相位，
在 64 步内检查任意输入数据和请求。另检查复位释放、队列满、有效读、消息送达和再次请求
五个状态确实可达。亚稳态和实际时序需要另行验证。

运行 `python test/formal_regression.py` 复核 ECC-FE 严格交接。正常的桥和仲裁器应能交接，
重复接收、同时授权两路和深度不足应被拦住。脚本首行打印本次工程根目录。
借用[双时钟模板](../fecompiler/tools/verilator/protocol_checks.svh)时，按[示例外壳](../test/cdc_protocols/formal.sv)
接入错开的时钟边沿和送达采样时刻。示例允许一笔未完成消息，复位释放需两个本地上升沿。
[仲裁模板](../fecompiler/tools/verilator/arbiter_checks.svh)要求同周期响应、最多一路授权、授权有对应的请求，
有请求时必须授权。轮询公平性和优先级策略需要另写断言。

### RISC-V 专项回归

在 ECC-FE 源码根目录运行。默认使用仓库固定的 PicoRV32。普通 RTL 自动仿真无需安装
下列 CPU 专用工具，也不依赖 AI。准备好 `ecc-fe`、Slang、Verilator、主机编译工具和
前缀为 `riscv64-unknown-elf-` 或 `riscv32-unknown-elf-` 的 GCC、objcopy、objdump。
确认 `fecompiler/thirdparty/picorv32` 含源码与固件头文件，且当前主机能加载仓库提供的
`fecompiler/thirdparty/SoC/tools/riscv32-spike-so`。仅向 `--spike` 传入可信且兼容该接口的本机库。

```bash
uv run --frozen --group test --python 3.11 pytest -q test/test_riscv_trace.py
uv run --frozen --group test --python 3.11 python test/riscv_regression.py
```

第一条只检查轨迹编码、访存字节位置、指令统计和模型缺失诊断。第二条才运行 CPU。
Spike 先执行固定程序生成 `expected.json`，再由 ECC-FE 的 `testbench.reference=trace`
逐条核对 RVFI（RISC-V 指令提交接口）输出。异常、计数器和自定义中断另由测试平台检查。
脚本首行打印临时目录，其中的 `results.json` 保存输入摘要、执行过的指令、首次写回差异和各项结论。

- `baseline.mismatches` 应为 0。`writeback.first_difference` 来自专门注入的错误。
- `Missing-library test passed` 表示故意提供不存在的库时收到正确诊断。真正缺库时脚本提前退出。
- `counters.status=failed` 会使整次运行返回 1。当前固定核在两处多计 1，详见
  `events/runs/counters/sim_verilator/report/testbench.log`。修复后应重新运行并确认读数为 1 和 3。
- 默认 `formal.status=not_run`。额外检查 ADDI、LW、SW 时，准备 SymbiYosys、Bitwuzla 和
  YosysHQ/riscv-formal 提交 `c992aa61fdfe0846c5ed90324c596202a1c69b76` 的本地副本。
  脚本会核对三个指令模型文件的 SHA-256 摘要。下例将路径替换为该副本的根目录。

```bash
uv run --frozen --group test --python 3.11 python test/riscv_regression.py \
  --riscv-formal /path/to/riscv-formal
```

正常模型应各得到 `bounded_pass` 和 `reached`，分别表示 16 步内未发现违例和确实能执行到目标指令。
故障模型应得到 `counterexample`，可在 `instruction/formal/runs/fault/sim_verilator/report/cases.json`
查看失败断言与波形路径。测试范围见[路线图](commercial-readiness-roadmap.cn.md#p53-risc-v-专项验证)。

#### 对照计数器候选修正

在临时目录生成候选 RTL，复用原有测试和预期。只对上述固定核使用这份试验补丁。它在译码时保存递增前的完整计数值，供后续读取高低半字。第三方子模块和产品默认核保持原样。

```bash
candidate=$(mktemp -d)
patch -o "$candidate/picorv32.v" fecompiler/thirdparty/picorv32/picorv32.v < test/riscv/instret.patch &&
uv run --frozen --group test --python 3.11 python test/riscv_regression.py --core "$candidate/picorv32.v"
```

也可向 `--core` 提供兼容的 PicoRV32 源文件。程序、事件、故障注入及可选的形式检查都使用同一份源码快照，固件头文件沿用仓库版本。核对 `results.json` 的 `sha256`，除 RTL 外，程序和预期摘要应相同。候选应返回 0，原版应以计数器错误返回 1。这只验证给定程序的读数，未覆盖全部异常、计数器溢出或硬件开销。

### 判断 CPU 能否做差分验证

只有 RTL 时，可用 `ecc-fe init demo --auto --rtl ./cpu.v --top cpu` 建立通用 RTL 工程做静态检查。接入 ysyxSoC 后，
先在 ECC-FE 源码根目录检查 CPU 与平台的组合。差分验证指用独立参考模型执行相同程序，
按指令提交顺序核对结果。

```bash
ecc-fe catalog validate --core-id picorv32 --json
ecc-fe catalog validate --cpu-filelist examples/ysyx_00000000/filelist.cpu.f \
  --cpu-top-module ysyx_00000000 --json
```

查看 `records[0].normalized`。先核对 `soc_harness_id` 为 `ysyx-am-soc`，
再看 `cpu_isa` 和 `soc_isa` 声明的指令集、`cpu_socket_contract` 规定的连接接口及复位地址。
`core_sim_program_entry_offset` 是适配器设置的程序入口偏移，空字符串表示未指定。

- PicoRV32 的目录配置能运行程序，`cpu_supports_difftest` 为 `false`。即使平台的
  `soc_supports_difftest` 为 `true`，组合结果 `difftest_supported` 仍为 `false`。
- YSYX 示例的文件清单定义了 `ECOS_DIFFTEST`，RTL 中有 `difftest_step` 导入声明，
  配合当前平台得到 `difftest_supported=true`。这仅表示可以尝试比对。静态检查无法确认
  参考库能加载、接口调用正确或运行时确实有指令提交。

运行后打开 `runs/<run-id>/sim_verilator/report/cases.json`，逐项查看
`cases[].metrics.difftest`。`status=disabled` 时查看 `reason`，程序自检通过仍可能没有比对。
`status=passed` 时查看实际比对数 `compared` 和提交总数 `commits`，两者的差额不计入已比对指令。

### 核对差分参考库

在 CPU 工程目录执行 `ecc-fe doctor --step sim` 或 `ecc-fe check --step sim`。
检查已有运行时加 `--run-id <运行编号>`。两条命令均不加载动态库，也不执行 CPU 程序。
只有实际生效的仿真参数包含 `--diff` 时才出现以下两项。

| 检查项 | 失败时如何处理 |
|---|---|
| `difftest.reference` | 核对 `--ref` 指向的文件、摘要、寄存器布局和编译目标。缺少随附的 Spike 时可执行 `ecc-fe resource install ecc-fe-difftest-ref`。 |
| `difftest.driver` | 检查报错中的驱动路径。使用受管 ysyxSoC 时可执行 `ecc-fe resource update ecc-fe-soc-ysyx-am`。使用独立目录时请确保驱动和清单来自同一套兼容资源。 |

标准驱动 `driver/difftest.cpp` 所在资源包的 `manifest.json` 可通过 `difftest_abi`
声明寄存器传递格式，当前值为 `ecos-rv32-gpr32-csr16-pc-v1`。预检兼容未声明该字段的旧包，
同时检查标准驱动源码是否包含寄存器写入再读回成功时的诊断文本。自定义驱动布局
无法静态确认时显示 `attention`。预检通过只表示没有发现已知的不兼容，运行时仍须
逐个用例提供校验证据。

若创建 CPU 工程后才安装 ysyxSoC 或 Spike，`check` 和 `doctor` 会在内存中按当前资源
重新解析 CPU 测试的默认差分参数。原有模板和运行记录保持不变。指定的独立参考库
仍按原路径检查。要查看上一次实际失败的原因，请使用 `report failure`。

`sim` 在编译前重复检查。若预检失败，执行 `ecc-fe report failure --run-id <运行编号>`
查看 `sim_preflight` 原因及 `doctor_cmd`。修复后先复查路径，再用
`ecc-fe run --run-id <运行编号> --resume` 继续。标准驱动清单变化会使差分运行的旧结果过期。

差分仿真在编译前核对目标指令集 `sim.compile_march` 和程序调用约定
`sim.compile_mabi`。当前驱动使用不带版本号的 RV32I 目标和 `ilp32`。
随附的 Spike 按 SHA-256 识别，支持 `rv32im_zbc_zicsr`。例如要求压缩指令的
`rv32imc_zicsr` 会在 `cases.json` 的 `preflight_error` 中报告 `lacks c`。
自定义文件清单只声明 RV32 位宽，需按实际启用的硬件扩展设置编译目标。
预编译映像按调用者声明的目标检查，工具不会从裸二进制还原指令集。

使用其他可信的本机参考库时，在解析符号链接后的库文件旁放置同名加 `.json` 的文件。
例如 `model.so.json` 包含三个必填字段，`sha256` 为 `sha256sum model.so` 输出的摘要，
`isa` 为该库实际支持的指令集，`abi` 为 `ecos-rv32-gpr32-csr16-pc-v1`。
这个接口按顺序传递 32 个通用寄存器、16 个控制状态寄存器槽位和程序计数器，每项 32 位。
声明仅供兼容性检查，加载动态库会执行本机代码，请先确认来源可信。

仿真驱动在执行程序前写入并读回寄存器，检查通用寄存器、程序计数器和
`mstatus` 槽位，再恢复初始值。检查结果见 `cases[].metrics.difftest.register_round_trip`。
库和目标信息记录在 `cases.json` 的 `reference` 中。请配套更新运行包和 SoC 驱动。
未启用差分的程序自检无需参考库。

### 在 ysyxSoC 上比对两款 CPU

在 ECC-FE 根目录使用包含新驱动的 ysyxSoC、仓库固定的 PicoRV32 和 RV32 Spike 参考库。
工具要求见下节。以下命令只给新工程启用 RVFI（RISC-V 形式验证接口）。
原来的 `--core-id picorv32` 仍可在没有 Spike 时运行程序自检。

```bash
ecc-fe init pico-rvfi --soc-harness-id ysyx-am-soc \
  --cpu-filelist fecompiler/adapters/picorv32/filelist.rvfi.f \
  --cpu-top-module ecos_picorv32_cpu_wrapper
ecc-fe run --project pico-rvfi --run-id smoke --set sim.cases=smoke \
  --set sim.compile_march=rv32i_zicsr --set sim.commit_trace=true --set sim.dump_waveform=false
```

当前插槽会提示额外的 AXI 输出未连接。切换到其他核时，未驱动的额外输入会阻止建工程。
打开 `pico-rvfi/runs/smoke/sim_verilator/report/cases.json`，查看每个用例的 `metrics.difftest`。

- `source` 标明 `rvfi` 或 `difftest_step`。`checked` 列出与 Spike 核对的指令地址、下一地址和通用寄存器状态。
  `unchecked` 列出没有独立核对的字段。访存、异常、中断和控制状态寄存器等信息只在接口提供时记录。
- `trace` 指向当前运行历史目录内的 `commits.jsonl`，每行一条提交记录。`seq` 从 0 开始，包含启动代码。
  `pc`、`next_pc`、`insn` 分别是指令地址、下一地址和编码，`rd`、`data` 是写回寄存器编号与数据。
  `rd=0` 表示没有有效的通用寄存器写回。`result` 标明比对、跳过原因或首次差异。
- `skipped` 按原因汇总跳过的提交。发生差异时，`first_mismatch` 包含序号、指令地址、字段、预期值和实际值。
  若只有旧版 SoC 资源，需一并更新仿真驱动才能使用 RVFI 和记录开关。

要在上面的 PicoRV32 工程中验证 M 扩展（整数乘除法），运行

```bash
ecc-fe run --project pico-rvfi --run-id extended --set sim.cases=all \
  --set sim.compile_march=rv32im_zicsr --set sim.commit_trace=true --set sim.dump_waveform=false
```

在 `runs/extended/sim_verilator/report/cases.json` 中查看 `program_selection`。
`march` 来自编译目标，`selected` 列出本次计划运行的程序。使用本版 ysyxSoC 时，
`rv32im_zicsr` 选中 36 项，包含 `mul-div.soc`。改用 `rv32i_zicsr` 跑全套会选中 35 项，
`not_applicable` 中的 `mul-div.soc` 会注明 `lacks m`。这表示编译目标没有启用 M，
不能据此推断 CPU 硬件是否实现了 M。普通 C 程序中的除法也可能由软件计算。

要同时检验 YSYX、PicoRV32 和 Ibex，运行下列专项回归。脚本先以 `rv32i_zicsr` 构建 35 个共同程序，
分别与 Spike 比对，再逐项核对程序映像摘要和提交记录的共同字段。脚本只修改临时监视器副本，
让第一条程序指令报告错误写回。预期看到 `35 matching images and ordered traces` 、`35 Ibex matching images and ordered payloads` 和三条 `blocked`。
Ibex 采用 `fecompiler/adapters/ibex/filelist.rvfi.f` 和顶层 `ecos_ibex_cpu_wrapper`。
启动阶段的取指地址比另外两款核高 `0x80`，进入程序后逐条核对相同字段。
最后用 PicoRV32 跑 36 项，检查 `mul-div.soc` 中三种指令的编码和比对状态。
看到 `RV32M mul, div and rem compared` 表示乘法、除法和求余指令均已执行并与 Spike 核对了结果。

```bash
uv run --frozen --group test --python 3.11 python test/cross_core_regression.py
```

### 新核接入时先检查指令提交

若 CPU 已能接入 ysyxSoC 并提供差分信号，可先运行[寄存器和分支测试](../test/cpu_adapter_regression.py)。
从 ECC-FE 源码根目录执行，工具要求同下节。第一条命令跑仓库中的两款核，第二条使用你自己的文件清单和 CPU 顶层。

```bash
uv run --frozen --group test --python 3.11 python test/cpu_adapter_regression.py
uv run --frozen --group test --python 3.11 python test/cpu_adapter_regression.py \
  --cpu-filelist /path/to/filelist.cpu.f --cpu-top-module my_cpu
```

文件清单需定义 `ECOS_DIFFTEST`，包含适配器和 `difftest_step` 或 `difftest_rvfi_step` 监视器。
脚本在临时目录复用 ysyxSoC、启动代码、编译脚本和 Spike。[短程序](../test/riscv/registers.c)
自带入口，直接在寄存器中累加 5 到 1，最后向平台退出地址写入结果与 15 的差值。
它不需要 C 运行库的栈和数据区，适合把指令提交问题和存储器映射问题分开排查。

看到 `20 compared, smoke handoff blocked` 表示脚本已核对程序指令编码、累加结果、分支去向和差分记录。
退出写操作触发仿真结束，不计入这 20 条。短测试只运行了一个程序，因此正常交接仍会被拦截。
可加 `--fault-filelist /path/to/fault.f`，让另一个监视器副本将 `0x80000000` 处的 `x8` 写回值从 0 报成 1。
脚本要求两次程序映像一致，并检查首次差异和交接拦截。未提供故障清单时，外部核不做故障注入。

### 新核接入时检查栈读写

无栈程序通过后，可用 `--check-stack` 追加标准 C 程序 `add.soc`。两个程序使用相同的 CPU
和地址声明。以下命令从源码根目录运行，第一条检查仓库里的两款核。第二条故意让 YSYX
的数据范围少覆盖栈顶四字节，检查工具能否在启动标准程序前给出准确的错误。

```bash
uv run --frozen --group test --python 3.11 python test/cpu_adapter_regression.py \
  --check-stack --fetch-range 0x20000000-0x200fffff --fetch-range 0x80000000-0x87ffffff \
  --data-range 0x80000000-0x87ffffff
uv run --frozen --group test --python 3.11 python test/cpu_adapter_regression.py \
  --cpu-filelist examples/ysyx_00000000/filelist.cpu.f --cpu-top-module ysyx_00000000 \
  --expect-stack-conflict --data-range 0x80000000-0x80008ffb
```

- `--check-stack` 要求 `add.soc` 自检和差分通过。脚本将已比对指令的编码与程序映像核对，
  用寄存器 `x2`（栈指针 `sp`）的写回值和指令中的有符号偏移量，计算 `lw` 和 `sw`
  的字地址。要求栈内既有读也有写，读取的位置此前写过。输出中的 `stack loads` 和
  `stores` 是本次的读写次数，可能随编译器变化。若使用 RVFI，还会核对监视器报告的地址和
  读写字节掩码。这项检查不覆盖其他寻址方式，也没有独立观测总线上的数据。
- `--expect-stack-conflict` 要求无栈程序通过，标准程序因栈超出 `sim.cpu_data_ranges`
  被拦截，未产生仿真用例或指令记录，且交接被拒绝。其他失败会使脚本报错。
  测试自己的核时，替换文件清单和顶层，按真实情况重复传入 `--data-range` 或
  `--fetch-range`。两种栈检查互斥，省略时仍只运行无栈程序。

### 在仿真前检查 CPU 地址范围

复位后能取到指令，只说明取指路径可用。运行 C 程序还需要读写栈和数据区。
在上面的 PicoRV32 工程中，可以按适配器接入 ysyxSoC 后的地址分别声明这两类范围。
每段用十六进制写起止地址，两端都包含。相邻区间可以合并，中间缺一个字节也会报错。

```bash
ecc-fe run --project pico-rvfi --run-id memory --set sim.cases=smoke \
  --set sim.compile_march=rv32i_zicsr --set sim.dump_waveform=false \
  --set 'sim.cpu_fetch_ranges=["0x20000000-0x200fffff","0x80000000-0x87ffffff"]' \
  --set 'sim.cpu_data_ranges=["0x80000000-0x87ffffff"]'
```

上述范围仅用于演示。接入其他核时按实际地址译码和适配器转换填写。两个参数都可省略。
ECC-FE 会检查已知的平台和程序布局，将缺少声明的部分列入 `metrics.memory.unchecked`。
它不会从任意 RTL 自动推断可访问范围，也不会修改 CPU 的地址映射。

1. 差分模式下，ysyxSoC 从 `0x20000000` 启动，驱动从映像偏移 `0x100` 取出程序，
   将其装入 `0x80000000`，并让参考模型从同一地址执行。取指声明需覆盖预留的启动区和程序代码。
   直接启动的程序使用平台启动窗口及核声明的入口偏移，无需参考库。
2. 测试程序链接后，ECC-FE 用同一工具链的 `objdump` 读取 ELF 可执行文件，核对入口、
   装载内容、代码段、数据段和栈。所有选中程序检查结束后才启动仿真。
   随附的 [linker.ld](../fecompiler/thirdparty/SoC/tests/common/linker.ld) 只在程序引用
   `_stack_pointer` 时导出该符号。无栈短程序的 `stack` 为 `null`。旧版链接脚本可能始终导出该符号。
3. 查看 `runs/memory/sim_verilator/report/cases.json`。运行的每个用例在 `metrics.memory`
   中记录地址。发生冲突时 `cases` 为空，`preflight_error` 给出原因。例如 `add.soc` 的栈为
   `0x80001000-0x80008fff`，若数据范围只到 `0x80008ffb`，栈顶最后四字节无法写入。
   需核对适配器、平台与链接布局，避免仅扩大声明来绕过检查。

配套 Spike 使用 `0x80000000-0x87ffffff` 作为核对窗口。其他参考库可在同名 JSON 文件中
加入非空的 `"memory_ranges": ["0x80000000-0x87ffffff"]`，按该库实际情况填写。
省略时报告将列出 `reference_memory`。仅提供预编译差分映像时，只检查已知的加载范围，
无法核对 ELF 段和栈。要启用 CPU 范围检查，请从源码构建测试程序。
静态范围检查不覆盖运行时指针、实际栈深、堆和外设访问，仍需运行仿真和差分验证。

### 用命令行验收组合电路、时序电路和 CPU

从 ECC-FE 源码根目录执行。先初始化固定的 CPU RTL 子模块，并将 Slang、Verilator、
Yosys、Icarus Verilog（含 `vvp`）、RISC-V GNU 工具链、主机 C++ 编译器和 Make
加入环境。CPU 编译还需要 `hexdump`，Spike 参考库随源码检出。工具安装版本见
[CLI 验收工作流](../.github/workflows/cli-acceptance.yml)。运行无需桌面、Agent、AI 服务或 PDK。

```bash
git submodule update --init --recursive
uv run --frozen --group test --python 3.11 python -B test/cli_acceptance.py
```

这也是 CI 实际调用的命令。可追加 `--check-tools` 预检，或用
`--suite combinational`、`--suite sequential` 或 `--suite cpu` 单独复跑。
`--suite` 可以重复指定。每次都在 `build/cli-acceptance/` 下创建新目录，可通过
`--output /path/to/results` 指定其它父目录。

| 类别 | 验收内容 |
| --- | --- |
| 组合电路 | 4 位加法器穷举、独立参考和门级对照。综合时注入差异后定位首个不同样本，复跑并确认交接被拒绝。 |
| 时序电路 | FIFO 的独立队列比对、门级对照与覆盖率，计数器边沿、复位及激励回归。注入 FIFO 读出错误后，参考模型须检出并阻止交接。 |
| CPU | YSYX、PicoRV32、Ibex 在 ysyxSoC 上跑完全部适用程序，逐指令与 Spike 比对，并验证写回错误阻止交接。PicoRV32 另跑 M 扩展。交接只含 CPU 设计。 |

三类成功样例都要导出交接包，并用 Slang 在包内独立展开，确认交给后端的 RTL
及其依赖可以独立读取。标准输出和本次目录中的 `summary.json` 内容相同。
其中 `suites` 列出工具路径、日志、用例报告、交接清单、比对计数和 `replay_command`。
退出码 0 表示所选验证通过，或预检工具齐备。任何套件失败、工具缺失或交接证据缺失
都会返回非零。故障注入用例只有在确认预期差异和交接阻断后才算验收通过。
可在同一工具环境复制 `replay_command`，用新目录重跑失败套件。

需要检查跨时钟协议时，使用同一入口显式选择 `--suite cdc`。在默认仿真环境之外，
还需要 Clockcross、rtl-buddy-cdc、Yosys、SBY、yosys-smtbmc 和 Bitwuzla。

```bash
uv run --frozen --group test --python 3.11 python -B test/cli_acceptance.py --suite cdc
```

这组验收运行[双时钟协议回归](#双时钟协议回归)及严格交接回归。汇总列出 7 个协议仿真报告、
12 项形式任务状态、正常桥和仲裁器的交接清单。重复接收、同时授权两路和验证深度不足
都必须被交接门禁拦住。默认三类套件的工具要求保持不变。

这里的全量指每个样例声明的全部适用用例。对只有 RTL 的新项目，自动激励可检查是否能运行
以及输入响应。功能是否符合规格仍需要独立的预期。工艺库相关的面积、时序和功耗估算以及后端实现另行验收。

### CPU 全套差分与交接

对 CPU RTL，ECC-FE 的功能验证范围为差分测试。仿真运行测试程序，将 CPU 的指令提交结果
与参考模型比较。异常与中断等专项由独立验证工具负责。Lint、跨时钟域和跨复位域检查
继续按通用 RTL 流程执行。

在 ECC-FE 源码根目录运行下列命令。先将 Slang、Verilator、RISC-V 交叉编译器、
主机 C++ 编译器和 Make 加到 `PATH`。脚本使用独立的临时资源配置，选用本仓库的
`fecompiler/thirdparty/SoC` 和 Spike，避免其他版本的桌面资源影响结果。

```bash
uv run --frozen --group test --python 3.11 python test/cpu_handoff_regression.py
```

测试先用 `ysyx_00000000` 跑一个快速用例，再关闭差分跑全套。两次都应显示 `blocked`。
最后启用差分跑[清单中的 35 个程序](../test/riscv/ysyx-handoff.toml)，
独立展开 CPU 后导出包含 8 个 RTL 文件和 [100 MHz 时钟约束](../test/riscv/ysyx-timing.toml)的交接包。
追加 `--ecc /path/to/ecc` 可用支持 `rtl import --from-fe` 的 ECC 复核导入。
首行是临时目录，成功时查看其中的 `cpu/handoff/all/handoff.json`。

实际 CPU 工程可在 `ecc-fe.toml` 的 `[handoff]` 表里设置 `require_difftest = true`，
并用 `required_cases` 固定必跑程序名称。该开关默认关闭，适用于 `cpu_tests`。
它只规定交接条件。启用差分仍需 CPU 和 SoC 提供适配接口及参考库。
每个程序都要通过比对，且比对次数为正。比对数加按原因跳过的次数必须等于提交总数。
严格交接只接受启动代码（`boot`）和串口写入（`uart`）的跳过记录。旧报告中存在未归因的差额时应重跑。
参考库和仿真驱动 C++ 源文件
在运行后发生变化，或旧运行缺少文件摘要时，需重新仿真。与覆盖率要求合用时逐轮核对。
详见[交接清单](specification/handoff-manifest.md#project-requirements)。

如果多个程序首先在 `lbu` 或 `lh` 读出错误，先核对 `runs/<run-id>/home/parameters.json`
中的 `sim_soc_root` 和 `sim_cpp_sources`。旧版 `driver/dpi_mem.cpp` 从所给字节地址起读，
CPU 又根据地址低位选择字节，可能重复偏移。检查所用资源是否包含 `d98aeee` 的地址对齐修复。

## 资源管理

```bash
ecc-fe resource list
ecc-fe resource status
ecc-fe resource install --required
ecc-fe resource install slang
ecc-fe resource update --required
ecc-fe resource list --installed     # 只看已安装的，不联网
ecc-fe resource uninstall slang      # 卸载一个资源
ecc-fe resource prune                # 列出可以清理的东西；加 --apply 才真正删除
ecc-fe resource env --shell zsh
```

`resource install --required` 会在开始下载前记录完整的必需资源集合。即使安装中途
因网络问题退出，`resource status` 也会列出尚未安装的必需项并返回退出码 `1`；
可以按提示单独重试该资源。

CLI 与桌面端共用以下目录，不需要重复安装：

```text
~/.local/state/ecos-studio/resources/manifest.json
~/.local/share/ecos-studio/tools/
```

可用 `XDG_STATE_HOME`、`XDG_DATA_HOME`、`XDG_CACHE_HOME` 覆盖。registry 地址可
用 `ECOS_REGISTRY_URL` 覆盖，也可以指向一个本地文件。

### 资源清单损坏时

清单文件（`manifest.json`）损坏时，`resource` 的各条命令会报
`invalid_resource_manifest`，并给出文件路径、原因和处理办法：把这个文件挪到一边，
再执行 `ecc-fe resource install --required`。已经装好的工具目录不受影响。其他命令
会把损坏的清单当作空清单（也就是用不到已安装的工具），并在 stderr 打一行警告。

### 卸载和清理

- `resource list --installed` 只读本地清单，不发任何网络请求。
- `resource uninstall <id>` 删除清单里的条目和它的安装目录。目录不是资源管理器
  装的（例如手工登记的路径）时只删条目、不删文件。卸载的是 ECC-FE 必需的资源时，
  输出里会给出重新安装的命令。
- 安装新版本后旧版本目录不会自动删除。`resource prune` 列出三类可以清理的东西：
  旧版本目录、安装被杀后留下的临时目录、下载缓存里的压缩包和未完成的下载。
  默认只列出，确认后加 `--apply` 删除：

  ```text
  $ ecc-fe resource prune
    would_remove  old_version      19.9 MB  ~/.local/share/ecos-studio/tools/verilator/5.040
    would_remove  download          3.0 MB  ~/.cache/ecos-studio/downloads/yosys-....archive.part
    kept_recent   staging           0.0 MB  ~/.local/share/ecos-studio/tools/verilator/.extract-...
  ```

  不到一小时的临时目录和下载会保留（可能有安装正在使用）；已安装的版本不会被动。
- 安装过程被强行终止后，再次安装同一个资源会先自动修复：把被挪到一边的已安装目录
  放回去，并清掉过期的临时目录。

### 网络不好时

下载的每个文件都按 registry 给出的大小和 SHA256 校验，所以从哪里下载不影响安全性。

- **断点续传**：下载被打断（包括进程被杀）后，再执行同一条安装命令会从已下载的位置
  继续，stderr 里显示 `resuming 11%`。
- **自动重试**：网络错误会自动重试，默认最多 4 次，间隔 1、3、10、30 秒。
  `ECOS_DOWNLOAD_ATTEMPTS` 调次数，`ECOS_DOWNLOAD_TIMEOUT` 调单次读取的超时秒数。
- **镜像**：用 `ECOS_RESOURCE_MIRRORS` 给出"前缀=替换"规则，先试镜像，失败再回到
  原地址：

  ```bash
  export ECOS_RESOURCE_MIRRORS="https://github.com/=https://mirror.example.com/https://github.com/"
  ```

- **用已经下好的压缩包安装**：

  ```bash
  ecc-fe resource install riscv-toolchain --archive ~/Downloads/riscv.tar.gz
  ```

  压缩包必须是 registry 里登记的那一个（大小和校验和一致）。
- **完全离线**：registry 每次成功读取后会留一份副本，读不到时自动使用副本并在
  stderr 提示；也可以把 registry 文件拷过来，用 `ECOS_REGISTRY_URL=<文件>` 指定。
  再配合 `--archive` 就可以不联网安装。
- 下载完成但安装的后续步骤失败时，压缩包会留在缓存里，重试不用重新下载。

`resource env` 输出可用于一次性注入当前 shell：

```bash
eval "$(ecc-fe resource env --shell zsh)"
```

通常不需要执行这一步，因为 `ecc-fe` 启动时会自动读取资源清单。

受管工具以清单的 `path` 为安装目录。搬迁后，若清单仍记录着旧目录中的可执行文件，
ECC-FE 会在当前安装目录内重新查找。空安装路径按资源缺失处理。手动登记为
`managed = false` 的工具仍可引用安装目录外的命令。

Slang 按 `ECOS_SLANG`、`SLANG` 的顺序读取非空设置，Verilator 按 `ECOS_VERILATOR`、
`VERILATOR` 的顺序读取。显式路径不可执行时，`doctor` 会指出需要修正或取消的变量。
未指定时，优先使用已启用且完整的独立安装，再找受管工具套件附带的副本，最后搜索
系统 `PATH`。只有命令名时按进程的 `PATH` 搜索。相对路径请写成 `./tools/slang`，
相对于启动 CLI 的目录解析。

Yosys 依次使用 `YOSYS`、`ECOS_YOSYS`、`ECOS_OSS_CAD_BIN` 指定的命令，随后是
`CHIPCOMPILER_OSS_CAD_DIR`、`ECOS_ELECTRON_OSS_CAD_DIR`、`ECOS_OSS_CAD_DIR`
指定的套件目录下的 `bin/yosys`。第一个非空设置生效，即使不可执行也不会改用其他安装。
未设置时先搜索 `PATH`，再检查本机 Bazel 缓存。默认预检缺少 Yosys 只提示 `attention`，
要求工艺映射等依赖 Yosys 的操作时，`doctor` 会报告失败。

`doctor`、实际运行、运行记录与交接使用同一选择。切换工具后，用
`ecc-fe status --run-id <运行名>` 查看受影响的步骤，再用
`ecc-fe run --run-id <运行名> --resume` 更新结果后交接。

步骤记录包含可读取的工具文件的 SHA-256 摘要。同一路径的工具只改变修改时间时，
内容相同就能继续复用。替换工具内容即使保留大小和修改时间，仍会让对应步骤及下游
结果过期。工具只能执行、无法读取时，仍用大小和修改时间判断。对于常见安装布局，还会核对
`verilator_bin`、Yosys 的 `libexec/yosys`、Slang 插件及映射时使用的 ABC 文件。
OSS CAD Suite 的 `bin/` 中有些文件是启动脚本。选用这些工具时，还会跟踪
Verilator、Icarus Verilog、EQY 和 SymbiYosys 对应的 `libexec/` 程序。
自定义启动脚本间接调用的其他程序和系统动态库不一定在跟踪范围内。
升级后首次检查旧工程时，旧记录缺少工具摘要，按提示用 `--resume` 重跑。

Verilator 仿真还会核对 `include/verilated.mk`、Make 和构建文件中可识别的
C++ 编译器、链接器与归档工具。仿真步骤和本地编译产物共用这份工具记录。
只换编译器时，`status` 会标记 `sim` 过期，`--resume` 会重新编译仿真程序。
纯静态检查和只用 Icarus Verilog 的仿真不依赖这些宿主机构建工具。

用 `ecc-fe doctor --step sim` 核对编译器和 Make 路径。ECC-FE 读取
`VERILATOR_ROOT` 或安装目录下的构建文件，识别简单的字面赋值，以及 `MAKE`
和 `MAKEFLAGS` 中的工具选择。只设置环境变量 `CXX` 通常无法覆盖构建文件中的
`CXX = g++`。检查时不会执行 Make 解析动态表达式，复杂脚本或多层包装命令
请结合编译日志核对。交接清单的 `tools.verilator.build_tools` 记录所选编译器和 Make。

想用自己装的工具而不是受管版本时，设置对应的环境变量即可，例如
`ECOS_VERILATOR=/opt/verilator/bin/verilator`。同一个工具的几个变量是成组处理的：
只要你指定了自己的版本，这个工具的其他变量（如 `VERILATOR_ROOT`）就不会再被设成
受管版本的路径，不会出现"可执行文件是你的、数据目录是受管版本的"这种混用。
RISC-V 工具链的 `RISCV`、`RISCV_TOOLCHAIN`、`RISCV_PREFIX` 和 Yosys 的相关变量同理。

## 工程配置和参数

`ecc-fe init <工程目录>` 会生成工程级 `ecc-fe.toml`、`runs/` 和内部的未执行
工作区模板。其中 `[design]`、`[frontend]` 和 `[defaults]` 是创建工程时的快照，
`[flow].run` 是未指定 `--run-id` 时使用的 run，`[params]` 是后续 run 的持久参数
覆盖层。每个 run 中的 `home/parameters.json` 仍是流程引擎和桌面端读取的运行时
文件，因此不会破坏已有 workspace/RPC 协议。

查看常用参数或按步骤筛选：

```bash
ecc-fe param list
ecc-fe param list --step sim --all
ecc-fe param show design.frequency_mhz
ecc-fe param diff
```

设置和撤销覆盖：

```bash
ecc-fe param set design.frequency_mhz 150
ecc-fe param set sim.compile_preset speed
ecc-fe param set sim.compile_opt_level --value=-O3
ecc-fe param set sim.compile_extra_cflags '["-g", "-Wall"]'
ecc-fe param unset design.frequency_mhz
```

参数是强类型的：布尔值接受 `true/false`，整数和浮点数会检查范围，列表使用
JSON 字符串数组。以 `-` 开头的值使用 `--value=<值>`，避免被命令行解析器当作
选项。在工程模式中，每次有效变更只更新工程配置，供后续新 run 使用；已存在的
run 保持可复现。单次实验使用可重复的 `ecc-fe run --set key=value`，覆盖会写入
该 run 的 `home/cli-param-overrides.json`，不会写回工程配置。
一次命令可用多个 `--set` 设置不同的键，每个键只能出现一次。多个 RTL 顶层参数应放在
同一个列表中，例如 `--set 'design.parameters=["WIDTH=8","DEPTH=16"]'`。
每项都要写成 `NAME=value`，名称区分大小写，同名重复赋值会在替换旧 run 之前报错。

`review` 按该运行的 `design.frequency_mhz` 做结构预检。目标频率达到 200 MHz
且组合块数量超过时序块数量两倍时，会提示检查组合逻辑路径。这条提示只依据 RTL
结构，实际时序估算的时钟周期仍由 `review.sdc` 决定。运行记录缺少频率跟踪时，
`status` 会提示从 `review` 开始重跑，可用 `ecc-fe run --run-id <运行名> --resume` 更新。

查看某个 run 实际使用的参数（而不是工程当前的设置）：

```bash
ecc-fe param list --run-id faster-sim
ecc-fe param diff --run-id faster-sim
ecc-fe config --resolved --run-id faster-sim
```

带 `--run-id` 时显示该 run 创建时的值：来自 `run --set` 的标为 `cli`，其余与基线不同的
标为 `run`。不带 `--run-id` 时显示的是下一个新 run 会用的值。

已有的 run 保留创建时的值，所以工程设置改动之后，命令会明确提示两者不一致：

- `param set`、`param unset`：当前选中的 run 保留着另一个值时，输出里多出 `run`、
  `run_value`、`run_note`，以及让新值生效的 `overwrite_cmd`（用工程当前设置重建
  这个 run）和 `new_run_cmd`（另建一个 run）。
- `status`：在 `settings_changed` 里列出这些参数，并给出 `overwrite_cmd`。
- `handoff`：给出 `run_settings_differ` 提醒，逐项列出 run 的值和工程的值。交接清单
  写的是 run 的值。

用 `run --set` 给某个 run 单独指定的值属于那个 run，不算不一致。

参数只有一个来源，按模式区分：

- **工程模式**下，新建 run 时先取 `ecc-fe.toml` 的 `[defaults]` 基线，再应用 `[params]`，
  最后应用本次 `run --set`。`param show` 和 `flow list` 不带 `--run-id` 时预览前两层。
  带上 `--run-id` 可查看该次运行保存的参数和步骤。修改工程配置不会改变已有 run。
  默认运行名在 `[flow]` 下用 `run = "default"` 指定。`[params]` 和 `[defaults]` 下的键
  要用引号包住整个参数名，如 `"design.frequency_mhz" = 150`，引号内首尾不能有空格。
- **直接工作区模式**：`home/parameters.json` 是唯一来源，桌面端和 RPC 改的也是它。
  `param set` 直接写这个文件并重置旧流程状态；`ecc-fe run --workspace ...` 按工作区
  现状运行，不会再用 `ecc-fe.toml` 里的值去覆盖它。此时 `ecc-fe.toml` 只保存
  `[defaults]` 基线，供 `param unset` 恢复用，其中的 `[params]` 不生效。

旧版桌面工作区没有 `ecc-fe.toml` 时仍可直接查询。第一次执行 `param set` 时，
CLI 会根据现有 workspace 生成这份基线文件；只读命令不会修改旧工作区。

### CPU 仿真的运行方式

并行数和历史保留数可单独调整。改变用例、波形、指令记录或覆盖率设置后，需要重新仿真才能获得对应的结果。

| 参数 | 默认 | 作用 |
| --- | --- | --- |
| `sim.build_jobs` | `0` | 编译仿真程序和测试程序的并行数；`0` 表示用上所有核 |
| `sim.case_jobs` | `1` | 同时运行的用例数 |
| `sim.dump_waveform` | `true` | 每个用例是否写出 `wave.vcd`（CoreMark 始终不写） |
| `sim.commit_trace` | `false` | 为差分仿真的每个用例保存 `commits.jsonl`。未启用差分时显式请求会报错。 |
| `sim.cpu_fetch_ranges` | `[]` | ysyxSoC 上 CPU 可取指的地址区间。空数组表示未声明。 |
| `sim.cpu_data_ranges` | `[]` | CPU 可访问的程序数据与栈区间。空数组表示未声明。 |
| `sim.coverage` | `false` | 是否收集行覆盖率和翻转覆盖率，见下文"覆盖率" |
| `sim.cases` | `smoke` | `smoke` 跑一个快速用例，`all` 跑当前编译目标适用的全部 CPU 用例。交接还需满足项目指定的必跑清单。 |
| `sim.history_limit` | `20` | `report/runs/` 下保留最近多少次运行 |

几点说明：

- 仿真程序支持增量构建。Verilator 启动程序、对应的 `verilator_bin` 或已构建的
  仿真程序被替换后，下一次构建会重新生成目标文件。旧版构建记录首次使用时需要重建。
  从压缩包恢复 RTL、头文件或 C++ 驱动后，如果内容有变而修改时间不晚于上次构建，
  ECC-FE 也会重建目标文件，避免 Make 按时间戳误用旧代码。
- ysyxSoC 的 `tests/programs/*.c` 是共同用例，CoreMark 单独运行。
  扩展用例放在 `tests/programs/isa/<最低指令集>/*.c`，例如 `isa/rv32im/mul-div.c`。
  选取规则按 `sim.compile_march` 声明的扩展匹配，文件名须唯一。
  显式点名不适用的程序会报错。列在 `handoff.required_cases` 中的 `mul-div.soc`
  即使被列为不适用，缺跑也会阻止交接。所选程序的源码或清单改变后需重新仿真。
- 普通程序和 CoreMark 都会检查差分错误、坏陷阱和周期超时。即使仿真进程返回零，出现这些信息也会失败。用例日志超过 32 MiB 时，从完整日志逐行提取判定和计分信息。原文保存在 `report/runs/<运行编号>/cases/<用例>/raw.log`，跟随运行历史清理。单行或提取的内容超过 1,048,576 个字符时停止判定并报错，请减少打印。
- cpu-tests 并行编译测试程序。程序源码、公共运行库、编译选项、构建工具和产物
  均未变化时，`report/build_programs.log.txt` 里记为 `up to date`。
  替换 `gcc`、`ld`、`objdump`、`objcopy` 或 `hexdump` 后，`sim` 结果会过期，
  `ecc-fe run --resume` 会重新编译镜像。
- 想不复用任何东西、全部从头构建时加 `--clean`：
  `ecc-fe run --only sim --clean`。它会重建仿真程序（清空 `obj_dir`）并重编所有
  测试程序。`--clean` 要和 `--only`、`--from` 或 `--rerun` 一起用。
- 不需要看波形时把 `sim.dump_waveform` 设为 `false`：整套 cpu-tests 的波形约 500 MB。
- 用例运行参数里显式写了 `--wave <文件>` 的，始终照写。
- 波形只有 VCD 格式：SoC 外壳的 C++ 驱动只支持 VCD。

## Catalog 查询

CLI 直接复用桌面端和 RPC 使用的前端 catalog：

```bash
ecc-fe catalog list
ecc-fe catalog list --kind core --status experimental
ecc-fe catalog show picorv32
ecc-fe catalog check
ecc-fe catalog validate --core-id picorv32 --test-suite-id smoke
```

`catalog check` 检查全部静态 catalog 契约。`catalog validate` 检查指定 CPU、SoC、
工具链和测试套件组合，并核对所选适配器的本地文件。缺少必需文件时退出码为 1。
`support_level` 描述组合的支持级别，`status` 表示本次检查的结果。两条命令均不编译或仿真。
开发工具和差分参考库请在工程中用 `ecc-fe check --step sim` 另行检查。
如何判断能否与参考模型比对，见[判断 CPU 能否做差分验证](#判断-cpu-能否做差分验证)。

## 从寄存器规格生成外设

`ecc-fe soc registers` 单独运行，不要求创建工程，也不改变现有仿真流程。
SystemRDL 用一份规格描述寄存器的偏移、字段、权限和复位值。ECC-FE 调用
可选外部工具 PeakRDL，分别生成硬件、软件接口、验证模型和文档。
从 ECC-FE 源码目录试跑，以下命令只给本次调用提供工具：

```bash
work=$(mktemp -d)
uv venv --python 3.11 "$work/tools"
uv pip install --python "$work/tools/bin/python" peakrdl==1.5.0 \
  peakrdl-regblock==1.3.1 peakrdl-cheader==1.2.0 peakrdl-uvm==2.4.0 peakrdl-html==2.12.2
PATH="$work/tools/bin:$PATH" uv run --frozen --python 3.11 ecc-fe soc registers \
  test/registers/demo.rdl --top demo -o "$work/v1" --json
sed 's/@ 0x10/@ 0x20/' test/registers/demo.rdl > "$work/moved.rdl"
PATH="$work/tools/bin:$PATH" uv run --frozen --python 3.11 ecc-fe soc registers \
  "$work/moved.rdl" --top demo -o "$work/v2" --json
```

`--top` 指定规格里的地址表（`addrmap`），`-o` 必须是新目录。只使用可信的单个
静态 `.rdl` 文件，不支持 Perl 片段和外部包含文件。工具从 PATH 查找，
使用空配置，不加载本地 PeakRDL 配置。导出失败时不会发布半套产物。

| 示例产物 | 使用方式 |
| --- | --- |
| `rtl/demo_pkg.sv`、`rtl/demo.sv` | 按此顺序编译。APB4 接口使用独立端口和 32 位字节地址，传入相对外设基址的偏移。未映射地址、非法读写返回总线错误。 |
| `demo.h` | C 代码用 `offsetof(demo_t, control)` 取得偏移，第二版应为 `0x20`。 |
| `demo_uvm.sv` | UVM 验证环境使用的寄存器模型。查看 `add_reg(this.control, 'h20)`；生成不等于执行 UVM 仿真。 |
| `html/index.html` | 网页文档入口，保留整个 `html/` 目录。可用 `python3 -m http.server --bind 127.0.0.1 --directory "$work/v2/html"` 启动本地浏览。 |
| `source.rdl`、`registers.json` | 导出用的输入快照、SHA-256 摘要、工具与插件版本、产物路径。 |

确认安装了 C 编译器、Verilator 和仓库里的 ysyxSoC 后，运行：

```bash
PATH="$work/tools/bin:$PATH" uv run --frozen --group test --python 3.11 \
  pytest -q -ra test/test_soc_registers.py
```

检查有无跳过的测试。两版样例均通过 ysyxSoC 的 `APBFanout` 第 7 路读写，
测试台借用 GPIO0 窗口（基址 `0x10100000`），不改原 SoC。第二版仅允许在
`0x10100020` 访问 `control`，读写旧地址 `0x10100010` 均须报错。
这不是整机启动测试，也不能独立证明用户规格正确。

已知限制：PeakRDL-regblock 1.3.1 生成的多字段寄存器可能由不同过程分别写入
同一结构体的不同成员。在双字段样例上 Slang 通过，Verilator 5.050 严格检查报
`MULTIDRIVEN`。需逐设计核对，命令不自动豁免警告。

## 前端报告

汇总流程状态和各步骤的 `frontend_detail.json`：

```bash
ecc-fe report qor
ecc-fe report qor --output ./frontend-qor.json
ecc-fe report files
ecc-fe report files --step lint
```

`report qor` 会原样聚合各步骤正式生成的 `qor_metrics.json`、
`qor_summary.json` 和 `qor_hotspots.json`，包括前端 readiness/quality score、
质量门禁、指标来源与热点。它不会把不同步骤的分数另算成一个未经定义的总分，也
不会虚构后端物理设计的面积、时序或功耗指标。`report files` 同时列出 `report/`
与 `analysis/` 下的文件路径、相对路径、大小和格式，便于脚本继续处理。

`status` 描述上次运行，`freshness` 表示结果是否仍适用于当前输入。只读查询会像
`status` 命令一样核对指纹。`current` 表示成功运行的结果仍有效，`stale` 表示部分
结果已过期，查看 `stale_steps` 和 `stale_reasons`，按 `resume_cmd` 重跑。
工作区忙、运行未成功完成或缺少指纹等情况下显示 `unknown` 和 `freshness_reason`。
历史分数和命令退出码保持原有含义。

运行过 Review 后，分数下方的 `review_scope` 列出 Yosys 结构预检、ClockCross
跨时钟域和跨复位域检查、rtl-buddy-cdc 补充检查、工艺映射和面积、EQY 等价性、
OpenSTA 时序与功耗。JSON 中 `checks` 保留每项的原始状态和原因，`outcomes`
给出统一结论。即使评分为 100，也要看每项结论。

| 结论 | 如何解读 |
| --- | --- |
| `passed` | 该项在本次范围内成功。功耗的 `estimated` 表示得到了估算值，仍需自行对照功耗预算。 |
| `violations` | 工具报告违规或反例。需结合豁免和检查性质判断影响，rtl-buddy-cdc 仍只提供建议。 |
| `partial` | 分析范围受限。例如 ClockCross 已完成，但存在黑盒或时钟约束需要复核。 |
| `not_requested` | 本次明确未启用。 |
| `skipped` | 已跳过。例如启用了时序分析却缺少 `review.sdc`。 |
| `unavailable` | 工具不可用，可按 `doctor_cmd` 检查环境。 |
| `timeout`、`failed` | 分别表示超时和执行失败，请查看对应原因。 |
| `unknown` | 缺少记录、无法识别状态或等价性证明无结论。旧报告缺项时不会用当前配置推断当时的设置。 |

例如 `OpenSTA timing: violated  outcome=violations` 表示已有时序违规证据。
`not_run  outcome=skipped` 则需要先补齐分析条件。ClockCross 会在
`checks.clockcross.ignored_constraint_notes` 中记录跳过的命令，例如与跨域分析无关的
`set_output_delay`。判断覆盖范围时看 `constraint_status` 和黑盒信息。
评分、命令退出码和交接要求保持原样。

每个步骤有三个互相独立的结论：

- **状态**（`state`）：步骤有没有跑完。
- **质量**（`quality`）：结果有没有通过门禁。`blocked` 表示有硬性条件没过（比如有
  elaboration 错误），`incomplete` 表示有门禁没法判定（比如没装 Yosys）。
- **分数**（`score`）：结果有多好，满分 100。分数不影响质量结论。

分数遵循三条规则（详见 `docs/specification/quality-scoring.md`）：

1. 只算评估过的项。不适用于该设计的检查、没运行的工具，对应的项标为
   `"evaluated": false`，不得分也不扣分；`evaluated_weight` 说明这次实际评估了多少权重。
2. 警告按密度算，即每千行 RTL 的警告数；不足 200 行的设计按 200 行计。错误不按规模
   折算，每个固定扣分。
3. 分数只描述这一次运行，不依赖以前的运行。两次运行的比较用 `report compare`。

权重和容忍度在 `fecompiler/analysis/scoring_policy.json` 里。

比较同一工程的两个 run：

```bash
ecc-fe report compare default faster-sim
ecc-fe report compare default faster-sim --all                 # 连没变的指标也列出
ecc-fe report compare default faster-sim --fail-on-regression  # 变差时退出码为 1
```

第一个是基准，第二个是被评判的 run。输出包括每个步骤的状态、质量结论和分数，
以及数值发生变化的指标；指标按自身的方向（越高越好 / 越低越好）标为 `improved`
或 `regressed`，没有方向的只标 `changed`。汇总里的 `parameter_changes` 列出两个
run 之间不同的参数。某个步骤标出"inputs or settings differ"时，表示两边的输入
或设置不同，数字不能直接当作同一条件下的对比。

### 跨提交查看验证历史

在同一个 ECC-FE 工程中，每跑完一个版本就记录一次。不用等全部版本跑完。
例如在干净的设计仓库根目录执行（`project` 为已有的 ECC-FE 工程）：

```bash
revision=$(git rev-parse HEAD)
ecc-fe run --project project --run-id trial --set testbench.coverage=true
ecc-fe report history --project project --record trial --commit "$revision"
ecc-fe report history --project project
ecc-fe report history --project project --json
```

- 例子要求 RTL 工程已配置测试平台或用例清单。下一版换一个运行名。
  `--commit` 是调用方声明的设计提交号（40 或 64 位十六进制），不自动验证 Git 归属，
  也不代表未提交的改动。只查询时不用这两个选项。
- 按**导入顺序**和上一条比较，并非 Git 祖先关系。同一运行和相同证据重复导入返回
  `duplicate`，换提交号重贴同一结果会报错。记录在工程的 `.ecc-fe/history.sqlite3`，
  不归档原报告或 RTL 全文。重跑或删除运行后，原路径可能失效，历史读数仍保留。
- `line` 合计设计范围的行点与分支点，`toggle` 为翻转点，均为命中数/总数。
  `new line` 按同路径文件的行摘要对齐，统计新插入或改写行上的行点和分支点，
  不是两个版本总数相减。空白改动也可能计入，不识别重命名。仅统计有覆盖数据的文件。
  `0/0` 表示没有对应覆盖点，百分比为空；`-` 表示不可用，例如导入前源码已改动、
  缺少仿真时的源码摘要、两版无共同源文件或用例选择不完整。
- 用例按含种子的完整名称比较，部分运行不推算用例增删。JSON 的 `steps` 记录
  工具、输入和配置指纹以及质量指标；`cases` 保留用例结果、形式任务和断言信息；
  `crossings`、`ppa` 分别保存跨域检查及前端面积、时序和功耗估算，`reports` 指回原文件。
  失败步骤可能没有成功运行才保存的工具和输出指纹。导入成功不表示验证通过。
- 质量报告用输入指纹判断两次结果是否可比。对 RTL，指纹覆盖源码、显式头文件、
  `-y` 库候选文件和逐层引用的头文件。能直接读出文件名时，不会递归扫描整个源码目录。
  同名头文件会同时核对引用文件旁的版本和包含目录中最先命中的版本。
  使用宏指定头文件名时，质量报告和 `--resume` 仍会保守扫描搜索目录中的候选文件，
  建议将源码与输出分开存放。扫描范围和需要手动重跑的情况见 [流程说明](fe-flow.md)。
  历史只用于分析，不参与覆盖率合并、评分和交接。

### 覆盖率

```bash
ecc-fe param set sim.coverage true         # CPU 工程
ecc-fe param set testbench.coverage true   # RTL 设计（用自己的 testbench 仿真）
ecc-fe run --run-id cov
ecc-fe report coverage --run-id cov
```

打开后，仿真程序带行覆盖率和翻转覆盖率构建，每个用例的数据合并成一份：某个
覆盖点只要有一个用例覆盖到就算覆盖。结果在两个文件里：

- `sim_verilator/report/coverage.json`：汇总，按总体、按源文件归属（`cpu`、
  `design`、`soc` 等）、按文件三个角度给出 `covered / total / percent`；
- `sim_verilator/output/coverage.dat`：合并后的原始数据，可以交给
  `verilator_coverage --annotate <目录>` 生成逐行标注的源码。

```text
$ ecc-fe report coverage --ownership cpu --limit 3
  line 65.4% (117/179)  toggle 74.9% (5345/7134)  branch 63.4% (293/462)  rtl/core.v  [cpu]
```

`report coverage` 先给总数，再按覆盖率从低到高列出文件；`--ownership` 只看某一类
源文件，CPU 工程里通常只关心自己的 CPU，而不是 SoC 外壳。

几点说明：

- 种类有 `line`、`toggle`，以及 Verilator 归在行覆盖率里的 `branch`。
- RTL 设计的 testbench 自己的文件不计入。
- 单个用例的数据合并后就删除（一个 SoC 规模的设计每个用例约 10 MB）。
- CPU 的覆盖率要靠 SoC 的仿真外壳把数据写出来。外壳太旧时，仿真照常进行，报告里
  `status` 为 `unavailable` 并说明原因，执行 `ecc-fe resource update` 更新 SoC 资源
  即可。
- 开销：实测一次整套 cpu-tests（35 个用例、8 个并行）从 32 秒变为 37 秒。
- 覆盖率计入 CPU 仿真的分数：占 25 分，行覆盖率和翻转覆盖率按 6:4 计，分别达到
  90% 和 75% 即拿满。只算被测设计本身（CPU），不算 SoC 外壳。没开覆盖率时这一项
  标为"未评估"、不计分，分数和以前一样。
- 开了覆盖率后分数可能比不开时低：一个用例通过、不开覆盖率是 100 分，开了之后会
  如实反映这个用例没有跑到的部分。
- `report compare` 会列出两次运行之间行覆盖率和翻转覆盖率的变化。

### 合并多轮代码覆盖率

在同一工程下，先开启覆盖率，用不同激励分别跑出 `first` 和 `second`。例如，
测试平台通过 `$test$plusargs` 选择要走的分支时，可以这样运行。

```bash
ecc-fe run --run-id first --set testbench.coverage=true --set 'testbench.plusargs=["+A"]'
ecc-fe run --run-id second --set testbench.coverage=true --set 'testbench.plusargs=["+B"]'
ecc-fe report coverage --merge-run first --run-id second --gaps --limit 10
ecc-fe report coverage --merge-run first --run-id second --min-line 90 --min-toggle 70
ecc-fe report coverage --merge-run first --run-id second --fail-on-regression
```

- `--merge-run` 可按从早到晚的顺序重复指定，`--run-id` 选本轮。每轮单独统计，
  `delta_pp` 是相对前一轮的百分点变化。合并结果 `combined` 按完整覆盖点去重，
  同一行的不同分支和实例各自计数。行覆盖率包含分支，翻转覆盖率区分上升和下降。
- `--gaps` 列出合并后仍未命中的文件、行、列、实例和覆盖点。单独使用时只看本轮。
  `--limit` 控制显示数量，`uncovered` 给出全部缺口数。默认统计 `cpu`、`design`
  和 `third_party` 的代码，也可以用 `--ownership` 指定一个归属。内置 PicoRV32 的
  `picorv32.v` 归在 `third_party`，可在 `coverage.json` 的 `by_ownership` 查看工程实际归属。
- `--min-line`、`--min-toggle` 检查合并结果的实际比例，阈值范围为 0 到 100。
  `--fail-on-regression` 用本轮单独的结果与首轮比较。例如首轮命中 4/5、本轮 3/5，
  即使合并达到 5/5，行覆盖率仍下降了 20 个百分点。门槛未达到、指定指标没有覆盖点
  或启用退化检查后出现下降时，命令退出码为 1。自动化流程可在交接前运行这条命令。
- 这些选项需要完整通过的仿真及其原始数据。合并时检查 RTL 内容指纹、顶层、设计参数、
  编译附加参数、文件归属和覆盖点集合。源码版本变化、只重跑部分用例或数据缺失时，
  请用同一版设计重新运行完整仿真。合并结果只通过命令输出，各轮功能覆盖目标仍由原仿真判定。

### 从覆盖报告定位到源码

```bash
ecc-fe report coverage --run-id full --gaps --annotate reports/full.html
```

用浏览器打开新生成的 HTML 文件。两列数字分别统计行与分支、翻转的命中点数和总点数。
绿色表示该行全部命中，黄色表示只命中一部分，红色表示全部漏测，短横线表示没有对应的覆盖点。
例如，同一行的两个分支只走到一个，即使翻转为 4/4，这一行仍标黄。报告只显示所选的设计源码，
可以加 `--merge-run` 或用 `--ownership` 选择 `design`、`cpu`、`third_party`。

输出路径必须是尚未使用的 `.html` 文件。仿真时记录 RTL 和可解析的引用头文件的内容摘要。
标注前核对这些摘要、仿真结果和原始计数。旧运行缺少凭据时需要重跑仿真。合并多轮时把工程
输出目录放在 RTL 和头文件搜索目录之外，避免生成的头文件改变输入指纹。

### 项目级交接要求

在项目 `ecc-fe.toml` 添加可选的 `[handoff]`。下面的数值用于双时钟 FIFO 示例。

```toml
[handoff]
min_line = 90
min_toggle = 100
require_strict = true
required_cases = ["tb"]
require_plan = true
allow_waivers = false
require_standalone = true
```

- `ecc-fe handoff --run-id full` 每次读取当前规则，直接指定项目中的 `--workspace` 也会检查。
  设置比例门槛前要先在仿真中采集代码覆盖率。临时报告选项只影响当次报告。
- `require_strict` 要求 RTL 仿真启用 `testbench.strict`。必跑项写完整用例名，含种子时如
  `fifo[seed=17]`。`require_plan` 要求功能覆盖计划通过，`allow_waivers=false` 拒绝带豁免的计划。
  `require_standalone` 和 `require_strict` 都要求 Slang 成功独立展开交接设计，缺工具和
  `--no-check` 都会阻止完整交接。
- `require_strict` 还核对导出设计的时钟。已指定的主时钟必须是单比特输入，且不能与可追踪的
  边沿输入冲突。无法确认无时钟时会拒绝完整交接。例如计数器由 `posedge phase` 触发，
  可用 `ecc-fe handoff --clock phase` 明确指定。多时钟设计仍需另行检查跨域和时序约束。
  对 SystemVerilog 测试平台，严格仿真核对展开后的设计和仿真实例参数，
  `cases.json` 的 `parameter_check` 可用于定位不一致。外部报告与约束内容的绑定见下节。
- 默认只采用本轮。需要计入历史时在同一表里写 `merge_runs = ["base"]`，可按从早到晚列出多轮。
  各轮都要满足用例和功能要求。加上 `fail_on_regression = true` 后，独立比较本轮与首轮的
  行与分支、翻转覆盖率。任一指标下降都会阻止完整交接，即使合并比例达标。
- `handoff.json` 的 `flow.handoff_policy` 记录要求和判定依据。检查失败时查看 `blockers`。
  使用 `--allow-incomplete` 导出的诊断清单会标为 `incomplete`。使用清单前应检查本次命令成功
  且 `flow.status` 为 `complete`。

### 交接审批与外部检查

默认不启用。需要逐项审批时，在工程的 `ecc-fe.toml` 中设置：

```toml
[handoff]
require_approvals = true
external_checks = ["structure"]  # 可省略；只要求本次交接的外部报告
```

1. 在工程目录运行 `ecc-fe handoff --run-id full --json`。若报告或批准缺失，退出码为 1。
   查看 `records[0].evidence.approvals`。其中 `bindings.full` 是本次交接依据的摘要，
   `requests` 列出待审核项，`failures` 说明缺什么。先解决流程失败、过期或覆盖率不足等问题。
2. 如果指定了外部检查，用对应工具检查同一配置，把结果写入 `evidence/full/structure.json`。
   示例中的摘要、版本和结果须来自实际运行。这里的 `scope` 是交付的顶层模块，不是仿真外壳。

   ```json
   {
     "rule": "structure", "rule_version": "check-assert-v1", "scope": "bridge",
     "binding": "<bindings.full>", "tool": "yosys", "tool_version": "<yosys -V 的输出>",
     "status": "pass", "result": "<check -assert 的检查输出>"
   }
   ```

3. 再次运行交接，把 `requests` 和对应报告交给审核人。由受控审批系统确认身份、授权和理由，
   在工程**外**提供台账。下面只示范一项；每个待审核指纹都要有唯一记录。

   ```json
   {
     "schema_version": 1,
     "grants": [{"reviewer": "dv", "rule": "external:structure", "scope": "bridge"}],
     "approvals": [{
       "fingerprint": "<对应 request 的 fingerprint>", "owner": "rtl", "reviewer": "dv",
       "reason": "已核对默认配置下的结构检查输出", "expires": "2027-03-01T00:00:00Z"
     }]
   }
   ```

4. 在受控环境运行 `ECOS_FE_APPROVALS=/trusted/approvals.json ecc-fe handoff --run-id full --json`。
   核对 `handoff/full/handoff.json` 的 `flow.status` 和 `flow.handoff_policy.evidence.approvals.approved`。
   过期、权限撤销、变更报告或重新生成不同的运行结果后，需要重新核对。没有待审批项时无需台账。

检查范围包括已应用的 RTL Review 豁免、功能覆盖豁免、`lint.waiver_files`（按文件）、
`lint.rules_off`（按规则）和指定的外部报告。合并覆盖率时，逐轮核对内部豁免。
覆盖计划里的 `reviewer` 不等于已获批准。`allow_waivers=false` 仍禁止功能覆盖豁免。
本功能不扫描源码内的抑制注释或任意工具参数，也不会重新解释第三方工具的原生报告。
外部报告的真实性、审批人身份及策略和台账的写权限须由交付环境保证。
仅在本机自行指定一个文件不能证明已获团队批准。详见[交接格式](specification/handoff-manifest.md#approval-evidence)。
时序 CLI 验收使用真实的 Yosys 结构检查输出复跑该流程，确认缺少报告、缺少审批和报告变动均阻止交接。
验收使用测试台账，实际项目应由自己的审批系统签发。

### RTL 功能覆盖计划

假设要验证 FIFO 满时再次写入。测试平台用参考队列记录已写入、尚未读出的数据。
在源时钟上升沿，当队列确实已满、发出了写请求而且接口拒绝写入时，给这个场景计一次数。
在测试顶层 `tb` 中可以这样写。

```systemverilog
always @(posedge src_clk) begin
    if (rst_n && src_up && push && !fifo_ready && fifo_expected.size() == 4) begin
        fifo_full: cover (1);
    end
end
```

`cover` 记录条件出现次数。测试平台仍需检查是否溢出、读回的数据和顺序是否正确。
连续多个时钟周期满足条件会分别计数。完整示例见
[双时钟测试平台](../test/cdc_protocols/tb.sv) 和 [覆盖计划](../test/cdc_protocols/coverage.json)。

从 ECC-FE 仓库根目录运行以下命令，选择一个新的工程目录。

```bash
ecc-fe init bridge-demo --kind rtl --top bridge --clock src_clk \
  --rtl test/cdc_protocols/bridge.sv --testbench test/cdc_protocols/tb.sv --testbench-top tb
ecc-fe run --project bridge-demo --run-id full --set testbench.strict=true \
  --set testbench.pass_pattern=PROTOCOL_PASS \
  --set testbench.coverage_plan=../test/cdc_protocols/coverage.json
ecc-fe report coverage --project bridge-demo --run-id full
```

报告中 `met=3 required=3` 表示满时写、空时读和握手等待三个目标都已达到。
在自己的 RTL 工程中，可以将计划保存为 `goals.json`，运行
`ecc-fe param set testbench.coverage_plan goals.json`，然后新建一次运行。

```json
[
  {"point": "tb.fifo_full", "min_hits": 4, "risk": "high"},
  {"point": "tb.fifo_empty"},
  {"point": "tb.low_power", "waiver": {"reason": "此配置关闭低功耗模式", "reviewer": "验证负责人"}}
]
```

- 路径相对工程目录。每个 `point` 使用 Verilator 输出的完整层级名，区分大小写和实例。
  `min_hits` 是正整数，默认 1。`risk` 用于标记风险，目标次数由项目设定。
  豁免必须记录理由和审核人。豁免项单列，至少保留一个参与判定的目标。
- 配置计划会启用 Verilator 的 `--assert --coverage-user --coverage-per-instance`。
  逐实例计数会增加开销。可独立开启 `testbench.coverage` 同时收集代码覆盖率。
  `cases.json` 中的 `assertions_requested` 记录编译请求，`functional_hits` 记录各次仿真的原始计数。
- 完整回归按通过的仿真用例汇总，`by_case` 列出各用例和种子的贡献。
  `below_target` 表示有计数但次数不足，`missing` 表示在通过的仿真数据中找不到该点。
  任一必需目标未满足都会使 `sim` 失败，可用 `ecc-fe report failure` 查看原因。
  JUnit 会增加一个 `[functional coverage]` 失败项。修改计划后需重跑仿真。
- 单例重跑显示 `partial`，完整交接需要重新运行全部用例。
  `report coverage --limit N` 优先列出未达标项，文件和场景各显示最多 N 条。
  `--ownership` 只筛选代码覆盖率。

#### 在同一份计划中检查 Covergroup 分箱

假设测试平台 `tb` 在检查一个反相器，输入为 `x`，输出为 `y`。在模块中声明覆盖组，
在每次输入稳定、检查输出时调用 `a.sample()`。分箱分别统计低值和高值的采样次数。

```systemverilog
covergroup cg;
  cp: coverpoint x { bins lo = {0}; bins hi = {1}; }
endgroup
cg a = new;
```

如果检查代码里还有 `good: cover (y == ~x);`，可以把三个目标写在一起。
用自检断言或参考模型判断输出是否正确。命中 `good` 只代表这次比较成立。

```json
[
  {"point": "tb.good"},
  {"point": "covergroup:cg.cp.lo"},
  {"point": "covergroup:cg.cp.hi", "min_hits": 1}
]
```

- `covergroup:` 后填写 Verilator 输出的完整分箱名，依次是覆盖组、覆盖点和分箱。
  普通命名 `cover` 继续使用原有路径。数组和交叉分箱需按实际输出填写，如
  `covergroup:cg.cy.vals[0]`。仿真器支持的语法及输出字段随版本而异。
- `cg.cp.hi` 统计组总数。只有仿真器实际输出了完整实例名，才能使用
  `covergroup:tb.a.cg.cp.hi` 检查单个实例。仅有组总数或同名分箱来自多处定义时，
  相关目标显示 `ambiguous`。忽略、非法、默认分箱及元数据不完整的分箱显示 `unsupported`。
- `below_target` 时查看 `hits` 和 `by_case`。例如 `invert[seed=17]=0` 表示该用例
  已产生计数器但未命中。`missing` 时检查分箱名、构建选项和仿真器支持情况。
  上述状态都会阻止必需目标通过。每个通过用例的计数只能贡献给匹配的目标。

### 导出给 CI：SARIF 和 JUnit

```bash
ecc-fe report export --format sarif    # lint 诊断 -> lint.sarif
ecc-fe report export --format junit    # 仿真用例 -> sim.junit.xml
```

这条命令只转换流程已经写好的结果，不会重新运行任何步骤；无论结果好坏退出码都
是 0，流程通过与否看 `run` 的退出码。`-o` 指定输出文件。

SARIF（2.1.0）供 GitHub code scanning 这类界面使用：

- 默认只包含你自己源文件里的诊断和所有错误；SoC 外壳等不属于你的源文件里的
  警告不带，数量记在输出的 `left_out` 里，加 `--all` 可以全部带上。
- 位于 `--base-dir`（默认是当前目录）之下的文件写成相对路径，所以应当在仓库
  根目录执行，或者用 `--base-dir` 指向仓库根目录；其余文件保留绝对路径。
- 配置了 lint 基线时，已知警告标为 `unchanged`，新增警告标为 `new`。

JUnit 每个用例对应一个 `testcase`。测试失败或证据不足记录为 `failure`，带类型、原因和日志结尾。
RTL 回归中的超时、工具异常和未运行项记录为 `error`，单例重跑时其余项记录为 `skipped`。
如果 sim 步骤失败但没有任何用例失败（例如测试程序编译失败），报告里会有一条
名为 `sim` 的错误，避免"没有用例"被当成通过。用例耗时没有单独记录，所以不写。

GitHub Actions 里的用法示例：

```yaml
- run: ecc-fe run --project fe
- if: always()
  run: |
    ecc-fe report export --format sarif --project fe
    ecc-fe report export --format junit --project fe
- if: always()
  uses: github/codeql-action/upload-sarif@v3
  with:
    sarif_file: lint.sarif
```

## 排查问题

### 某一步为什么失败

```bash
ecc-fe report failure            # 第一个失败的步骤
ecc-fe report failure --step sim # 指定步骤
```

`doctor` 检查的是环境；这条命令回答的是"工具都跑了，这一步为什么没过"。它只读取
步骤留下的结果，不重新运行任何东西。`status` 和失败的 `run` 的输出里都带
`failure_cmd`，照着执行即可。

```text
$ ecc-fe report failure
  reason: the lint step failed: 2 warnings not in the lint baseline
  advice: ["fix the new warnings, waive them (lint.waiver_files), or accept them with `ecc-fe report lint-baseline`"]
  rerun_cmd: ecc-fe run --from lint
  [lint_new_warning]  rtl/adder.v:2:32  WIDTHEXPAND  Operator ADD expects 8 bits on the LHS ...
  [lint_new_warning]  rtl/adder.v:2:27  WIDTHTRUNC  Operator ASSIGNDLY expects 4 bits ...
```

每条原因带类别、位置和说明。各步骤会列出的内容：

| 步骤 | 列出什么 |
| --- | --- |
| prepare | 不可用的输入 |
| review | Yosys 报的原话，以及未豁免的 error 级问题和处理建议 |
| elab | slang 的错误、未定义的模块、找不到的顶层 |
| lint | Verilator 的错误；配了基线时，基线里没有的新警告 |
| sim | 未通过的用例（失败类型、第一条错误、日志和波形路径），或者没编过的 testbench / 测试程序 |

同一条 Yosys 编译错误只列一次，Slang 报出的缺失模块跟随对应的源码位置显示。
Yosys 的 `read_slang` 插件有时无法识别常量在左的异步复位比较。例如，事件列表中有
`negedge rst_n`，条件写成 `if (1'b0 == rst_n)` 时，插件可能无法将条件与复位信号关联。
当日志中能核对信号和有效电平时，处理建议会给出 `if (rst_n == 1'b0)` 这样的等价写法。
ECC-FE 保留原始错误，不自动改写 RTL。确认复位意图并修改后，运行 `ecc-fe run --from review` 复查。

当已列出的错误能解释对应的质量门禁数值时，`report failure` 会合并展示。
其余未通过的门禁仍列出实际值和要求值，全部门禁记录保留在 `frontend_detail.json`。
结果里完全找不到原因时，才会去日志里取第一条错误行。默认最多列 10 条，`--limit` 可以调。

### 其他

`ecc-fe init` 失败时会列出每一条原因（`init_issue` 记录，带 `code` 和 `message`），
并清掉它自己创建的目录；目录里原有的文件不会被动，修正后可以直接重新执行。

`status` 的每个步骤带有 `runtime_s`（精确到毫秒的耗时）和 `peak_memory_mb`
（该步骤期间 ECC-FE 及其子进程的内存峰值，仅 Linux，每秒采样 5 次）。

命令因内部异常失败时报 `internal_error`。加 `--debug`（放在子命令前）或设置
`ECC_FE_DEBUG=1` 可以把调用栈打印到 stderr：

```bash
ecc-fe --debug status
ECC_FE_DEBUG=1 ecc-fe run
```

## 通过其他命令调用

如果 `ecc-fe` 是被另一个命令转发调用的（例如 `ecc fe ...`），转发方设置
`ECC_FE_PROGRAM`，输出里的程序名就会跟着变：

```bash
ECC_FE_PROGRAM="ecc fe" ecc-fe status
# ecc fe: error: workspace_not_found
#   remediation_cmd: ecc fe run
```

受影响的只有输出：用法和帮助、文本模式下的消息前缀、所有 `*_cmd` 字段和
`reason` 里引用的命令。记录的种类、字段名、错误码和退出码不变。

写到磁盘上的内容不随它变化：`ecc-fe.toml`、运行目录、日志、lint baseline
和交接清单里出现的仍是 `ecc-fe`。`version` 也仍然报告 `ecc-fe`。

取值只接受 1 到 4 个由字母、数字和 `_ . + / -` 组成的词，其他取值会被忽略。

## 让 lint 收敛

lint 的行为通过参数配置，写在 `ecc-fe.toml` 的 `[params]` 里（或用 `param set`）：

```bash
ecc-fe param set lint.profile basic                       # 只用 Verilator 默认的警告集，不加 -Wall
ecc-fe param set lint.rules_off '["UNUSEDSIGNAL"]'        # 关掉某些规则
ecc-fe param set lint.waiver_files '["waivers.vlt"]'      # Verilator 的 .vlt 豁免文件
ecc-fe param set lint.extra_args '["--timescale","1ns/1ps"]'
ecc-fe param set elab.extra_args '["--max-generate-steps","200000"]'
ecc-fe param set design.parameters '["WIDTH=16"]'         # 覆盖 top 的参数，elab 和 lint 都生效
```

路径相对工程目录解析。豁免文件的内容变了，lint 会被判为过期并重跑。

### "不新增警告"的门禁

存量警告一时清不完时，可以先把现状记成 baseline，之后只拦新增的：

```bash
ecc-fe run --to lint
ecc-fe report lint-baseline            # 生成 lint-baseline.json
ecc-fe param set lint.baseline lint-baseline.json
```

之后每次 lint：

- baseline 里有的警告标为 `known`，没有的标为 `new`。
- 自己代码里出现 `new` 警告时 lint 失败，日志末尾会说明有几条；SoC、第三方代码里的新
  警告只报告、不拦。
- Prepare 记录由字面路径引用的头文件和 `-y` 库文件的归属。即使这些文件位于
  filelist 所在目录之外，其中属于用户设计的新增警告也受基线约束。
- 新写入的基线使用格式版本 2，核对顶层模块，按规则、文件相对路径、消息和是否属于
  用户处理范围识别并计数。移动行号不影响匹配，同一条警告多出现一次算新增。
  例如 `a/unit.sv` 的旧警告不能抵消 `b/unit.sv` 的同类新警告。
- 版本 1 只记录文件名，无法还原原始路径或归属。当前输入中存在有歧义的同名文件时，
  Lint 会拒绝该基线。请复核原设计的警告后用 `ecc-fe report lint-baseline` 重新生成。
  版本 2 不兼容旧版 CLI。启用基线后，质量报告中的 `lint_baseline` 单列该项门禁。
- 修掉的警告计入 `fixed`；想把 baseline 收紧，重新执行 `report lint-baseline` 即可。

没有设置 baseline 时行为和以前一样：警告不会让 lint 失败。

## 交接给后端

流程跑完后，用 `handoff` 生成交接清单，后续工具（如 ECC）只读这份清单：

```bash
ecc-fe handoff                         # 写到 handoff/<run-id>/，RTL 按路径引用
ecc-fe handoff --bundle -o ./export    # 把 RTL 一起复制进去，目录可以拷走
```

目录里有 `handoff.json`（清单）和供 Slang、Verilator 使用的 `design.f`（文件列表）。
后者包含 `+incdir+`、`+define+` 和本次运行的顶层参数覆盖（如 `-GWIDTH=3`）。
ECC 导入时从 JSON 重建文件列表，无需再次传入这些参数。

- 同一个 `include` 的搜索结果必须一致。Slang 先查引用文件所在目录，Verilator
  按包含目录顺序查找。如果两个位置命中不同文件，交接会报 `handoff_inputs_unavailable`，
  列出引用方和两个路径。请使用唯一的头文件路径或调整包含目录顺序，再重新运行流程。
  静态扫描也会检查行内、嵌套及条件编译分支中的字面量引用。
- ECC 导入时复制解析后的文件，可能改变工程根目录名称。请用相对路径引用实际头文件，
  或用 `+incdir+` 指定其目录。绝对引用、依赖符号链接别名或越出交接根目录再返回的
  引用会在交接时被拒绝。能在交接目录内找到同一文件的 `../inc/defs.svh` 仍可使用。
- 若 `include` 的文件名由宏提供，交接会调用 Slang 解析当前宏配置下实际使用的头文件，
  对比两种搜索顺序，并在临时目录验证这些依赖能否随设计迁移。仅这些动态引用需要
  额外解析。`--no-check` 只跳过独立展开，仍需完成依赖核对。若报告引用超出运行
  记录的跟踪范围，请将头文件显式列入原始文件列表，或改用字面量引用，再重新运行。
- ECC-FE 可以打包 `-y` 库目录。当前 ECC 导入器会拒绝这种清单并报
  `fe_handoff_unsupported`。交给 ECC 前，请在原始文件列表中显式列出需要的库文件，
  去掉对应的 `-y` 项，重新运行并交接。
- CPU 工程在仿真时使用 ysyxSoC，交接时从原始 `cpu_filelist` 读取设计，
  保留 CPU 顶层、源码、头文件和宏。CPU 清单中显式列出的适配器和差分监视器也会保留。
  例如 `ysyx_00000000` 示例保留 `ECOS_DIFFTEST`，仿真顶层 `ecos_sim_top`
  和外设只参与前端验证。可查看 `handoff.json` 的 `design.top`、`rtl.files`
  和 `excluded.soc_harness` 核对交接范围。
- 配置了 SoC 外壳时，请分别提供 CPU 与外壳清单。交接会展开嵌套清单，
  追踪可解析的字面量 `include` 引用和 `-y` 库文件，并解析符号链接。
  两边指向同一文件、CPU 顶层选成仿真顶层、缺少 CPU 清单或外壳清单缺文件时，
  会报 `handoff_inputs_unavailable`。即使用 `--allow-incomplete --no-check`
  也无法绕过。请按报错路径拆分输入，再重新验证。
- 正式交接会按照运行参数核对步骤、顺序和工具。纯 RTL 需要四步，配置仿真的 RTL
  和 CPU 需要五步。缺少步骤、成功记录缺少输入或输出指纹、无法核实结果是否过期，
  都会报 `handoff_not_ready`。参与覆盖率合并的运行也要通过核对。
  旧运行缺少来源记录时，使用诊断中的 `ecc-fe run --rerun` 重建证据。
- 交接期间会锁定对应工作区。若有其他命令正在运行，返回 `workspace_busy`，请等它结束再交接。重新调用 `handoff` 时，如果步骤失败、尚未完成或结果过期，ECC-FE 会撤销当前输出目录中属于同一工作区的旧 `handoff.json`。其他目录里已复制的包不会自动更新。修复后先 `ecc-fe run --resume`，再执行原交接命令。
- CPU 工程还要求仿真跑的是整套用例（`sim.cases` 为 `all`）。默认的运行只跑一个
  快速用例，说明不了 CPU 是否正确，所以同样报 `handoff_not_ready`。工程里的运行
  创建后参数不再变，要另起一个运行：

  ```bash
  ecc-fe run --run-id full --set sim.cases=all
  ecc-fe handoff --run-id full
  ```

  想让以后新建的运行都跑整套用例，用 `ecc-fe param set sim.cases all`。整套用例
  每个都写波形会占用很多磁盘（一次可达数 GB），可以同时设 `sim.dump_waveform false`。
  即使没有配置 `[handoff]`，也会核对本次 CPU 程序选择记录与实际通过的用例，
  拒绝单程序、漏跑、重复用例或缺少全套执行证据的报告。使用预编译映像时，
  会核对映像路径与用例名。要求每个用例都完成差分时，请设置 `require_difftest = true`。
- 默认还会用 slang 只凭清单内容把设计单独编译一遍，确认它离开前端环境也成立；
  不成立时报 `handoff_design_incomplete`，日志在 `standalone_check.log`。
- `--allow-incomplete` 可以强行生成，清单里会标明 `incomplete` 和原因。
- 写入正式清单前，交接会再次检查运行结果，并核对导出文件与交接开始时的内容。
  若此时 RTL、头文件、库文件、导出的 `design.f` 或时序约束发生变化，请检查
  是否有其他程序同时写入。确认输入稳定后，重新运行受影响的步骤并交接。
- 时序约束：`ecc-fe handoff --sdc ./constraints/top.sdc` 把一份 SDC 随设计一起交接，
  也可以事先用 `ecc-fe param set design.sdc <文件>` 记在工程里（对之后新建的 run
  生效）。交接在清单的 `constraints.sdc` 里记下路径和哈希，
  `--bundle` 时复制到 `constraints/` 下。文件不存在时报 `handoff_sdc_not_found`。
  重复交接时只清理同一工作区上一次打包且内容未变的约束副本，保留本次输入和其他文件。
  如有重名，副本会加编号，请使用清单中的实际路径。若输入在打包时会被重建的
  `rtl/` 下，请用 `--output` 指定其他目录。
  交接命令会按 [ECC 时序模板](../test/riscv/ysyx-timing.toml) 检查文件内容，不执行 Tcl。
  以下 `handoff_issue` 警告不改写文件，也不改变交接状态。使用 `--json` 时，最后一条记录是交接结果。
  - `ecc_timing_format` 表示文件不符合 ECC 要求的五个顶层 TOML 字符串字段。
    普通 SDC 也可以随包交付，ECC 导入时会保留后端原有约束。
  - `ecc_clock_mismatch` 表示模板中第一个主时钟与交接设计的端口或频率不同。
    例如前端设为 100 MHz，模板中周期为 5 ns，ECC 导入该模板后采用 200 MHz。
    请核对 `primary_clocks` 和 `ecc rtl import --plain` 输出的 `frequency_mhz`。
  - `ecc_clock_port_invalid` 列出在顶层输入中找不到的时钟目标。前端按展开宏
    （含 `SYNTHESIS`）读取端口，能识别输入时会核对每条主时钟声明的 `get_ports`，
    包括第二条及之后的目标。该检查不证明端口实际驱动寄存器，也不验证跨域约束。
  - `ecc_clock_unverified` 表示无法核对全部主时钟。支持每行一条
    `create_clock -name CLK_clk -period 10 [get_ports clk]`，可调整选项顺序，
    使用字面量 `-waveform {0 5}`、`get_ports -quiet` 及简单引号或花括号。
    对 `get_pins`、变量或不完整声明，请在 ECC 导入后核对实际生效的约束。
- 时钟：清单的 `design.clock_port` 按和 `init` 相同的规则确定。没有时钟的设计写成
  `clock_port: null`、`clock_port_source: "none"`，命令输出里同样有 `no_clock_port`
  提醒。独立展开成功后，若发现边沿触发或无法确认无时钟，交接会报
  `handoff_not_ready`。例如 `phase_a` 和 `phase_b` 分别驱动寄存器时，用
  `ecc-fe handoff --clock phase_a` 指定主时钟。跳过独立展开时没有这项复核。
  要改用别的端口，或者 init 时没有指明，用 `ecc-fe handoff --clock <端口>`，
  不需要重跑流程。端口不是 top 的输入时报 `handoff_clock_port_not_found`，有多个
  像时钟的输入又没指明时报 `handoff_clock_port_ambiguous`。

清单的字段见 `docs/specification/handoff-manifest.md`。

## 查看流程由哪些步骤组成

```bash
ecc-fe flow list          # 这个设计的流程有哪些步骤，按顺序
ecc-fe flow show sim      # 一个步骤的工具、参数，以及什么会让它的结果过期
```

这两条命令只读，说的是流程"由什么组成"；每一步跑没跑、结果如何看 `status`。
和 `param list` 一样，在工程里默认描述下一次新建的 run，加 `--run-id` 描述
已有的 run。

```text
$ ecc-fe flow list
  1  prepare   fe          prepare_fe
  2  review    fe          review_fe
  3  elab      slang       elab_slang
  4  lint      verilator   lint_verilator
  -  sim       not in this flow: an RTL design is simulated when it names a testbench (testbench.top) or suite (testbench.suite)
```

四列依次是顺序、步骤名、工具、步骤目录。不属于这个设计流程的步骤以 `-` 开头
并说明原因，上面是一个没有 testbench 的 RTL 设计。

`flow show <步骤>` 的主要内容：

| 字段 | 含义 |
| --- | --- |
| `after` / `before` | 流程里的前一步和后一步 |
| `inputs_from` | 它读的输入由哪一步准备 |
| `programs` | 用到的外部程序 |
| `environment_checks` | `doctor --step` 为它检查的项目 |
| `parameters` | 这个设计里作用于该步骤的参数 |
| `qor_report` | 质量分析读取的报告文件 |
| `stale_when` | 哪些东西变了，已成功的结果就算过期 |
| `run_cmd` / `params_cmd` / `doctor_cmd` | 只跑这一步、看它的参数、检查它的环境 |

`stale_when` 里 `parameters` 是会让结果过期的参数，`parameters_not_tracked` 是
只影响怎么跑、不影响结果的参数（例如 `sim.build_jobs`），`sources` 是参与步骤
签名的 ECC-FE 源文件。

## 管理 run

```bash
ecc-fe runs list                 # 列出工程里所有 run 及其状态
ecc-fe runs delete old-a old-b   # 删除 run
```

`runs list` 显示每个 run 的整体状态（与 `status` 一致）、完成的步骤数、最后
更新时间和创建时用 `--set` 指定的参数，并标出不带 `--run-id` 时默认使用的 run。

`runs delete` 不会询问确认，删除后无法恢复。正在运行的 run 会被拒绝
（`workspace_busy`）；run id 必须是普通名字，符号链接和非 run 目录不会被删除；
工程模板和 `ecc-fe.toml` 不受影响。

## 自动化输出

```bash
ecc-fe status --plain
ecc-fe status --json
ecc-fe status --jsonl
ecc-fe config --resolved --json
ecc-fe param diff --json
ecc-fe catalog validate --core-id picorv32 --json
ecc-fe report qor --json
```

- `--plain`：每行一个稳定的 `key=value` 记录，适合 shell。
- `--json`：单个 `{"records": [...]}` 对象。
- `--jsonl`：每行一个 JSON 对象，适合流式处理。

与 ECC 一致，`ecc-fe version --json` 是例外：它直接输出 schema 对象，不包裹
`records`。

布尔值在所有模式下都写作 `true` / `false`。文本模式下字段名与结构化模式一致
（例如 `status_cmd`），不会和 `status` 混在一起。

### 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 命令完成了它该做的事 |
| `1` | 命令失败：工作区不存在或读不了、流程步骤失败、检查未通过、资源或工具出错 |
| `2` | 调用方式有误：未知的选项、步骤、参数名，值无法解析，或选项互相冲突；此时不会读写任何东西 |
| `130` | 用户取消 |

退出码描述的是命令本身，不是设计的状态。`status`、`log`、`config`、`report`
只要能读到内容就返回 `0`，流程有步骤失败也一样；脚本应该读输出里的状态：

```bash
ecc-fe status --json | jq -r '.records[0].state'   # running / interrupted / failed / success / pending
```

`run` 在有步骤失败时返回 `1`，`check` 和 `doctor` 在必需项未通过时返回 `1`。

### 错误输出

错误记录是 `kind=error`，其中 `error` 一定是稳定的小写代码（如
`workspace_not_found`、`unknown_step`、`log_not_found`），不会是一句话；
细节在 `message`、`reason` 等字段里。

- 文本模式：错误写到 stderr，形如 `ecc-fe: error: <代码>` 加若干字段行；
  stdout 只有正常记录。
- `--json` / `--jsonl` / `--plain`：错误记录和其他记录一样写到 stdout，
  消费方只需要读 stdout。

### `run` 的输出

`run` 先为每个执行过的步骤输出一条 `step` 记录（`step`、`tool`、`state`、
`log`、`report`），最后输出 `run` 记录。步骤产物不再塞进 `run` 记录，
用 `ecc-fe report files` 查看。

## 兼容命令

桌面端使用的 workspace/RPC 接口不变：

```bash
ecc-fe workspace catalog-check --json
ecc-fe workspace load --directory ./frontend-demo --json
ecc-fe rpc --help
```

旧的直连参数形式（`ecc-fe --design demo --top top --rtl demo.v`）已移除：它在未指定
`--workspace` 时会把工作区建在安装目录里。现在这样调用会以状态码 2 退出并提示改用
`ecc-fe init` 加 `ecc-fe run`，不会创建任何文件。

### 第一次运行前核对输入

在通用 RTL 工程中运行 `ecc-fe project inspect`，或指定
`ecc-fe project inspect --project ./counter --json`。直接工作区可用
`--workspace`。此命令不创建运行，也不写入或修复工程。
`ecc fe project inspect` 使用相同的查询。

`files` 中的 `source` 按清单展开顺序列出，`origin` 记录引用文件的清单或参数。
`header` 是显式列出的头文件，`include` 和 `library_dir` 是搜索目录。
`missing`、`unsupported` 分别提示缺失输入和未处理选项。检查结果描述声明的输入，
不执行编译或验证模块。CPU 工程只返回基本信息和运行列表。

### 管理通用 RTL 工程的源文件

对于用 `--rtl` 选择文件的工程，`project inspect --json` 的 `selection.paths`
记录选择顺序，`selection.revision` 标识当前清单和配置。下面示例在工程根目录执行。
路径相对当前目录，位置从 1 开始。也可指定 `--project` 或 `--workspace`。

```sh
ecc-fe project add rtl/counter.sv
ecc-fe project move rtl/counter.sv --to 1
ecc-fe project new defs.svh
ecc-fe project replace rtl/counter.sv rtl/renamed_counter.sv
ecc-fe project remove include/defs.svh
```

`new` 在 `rtl/` 下新建源文件，在 `include/` 下新建头文件，不覆盖同名文件。`replace` 在原位置改引用，
可重新定位已移走的文件。`remove` 保留磁盘文件。保存会检查顶层模块和时钟，要求
清单及配置版本一致。工程修改影响新运行，已有运行的输入保持不变。直接工作区修改
自身的输入。命令不启动流程，支持 `--json`，也可通过 `ecc fe project` 调用。

`selection.reason` 表示只读原因。自备的文件清单、手工改过的生成清单、已保存运行
及内部模板不可直接改写。修改前请先保存编辑器草稿，并避免同时在外部编辑清单。

### 工程目录与原始文件

通用 RTL 工程和直接工作区通过 `--rtl` 选择外部文件时，ECC-FE 在 `rtl/` 和
`include/` 中建立单文件符号链接，尽量保留共同父目录以下的层次。已有文件留在
原处，重名时给新链接加编号。工程内的真实文件不搬动。路径中有空格时请加引号。

```sh
ecc-fe init demo --kind rtl --top counter --rtl ./src/counter.sv
ls -l demo/rtl/ demo/filelists/
ecc-fe project inspect --project demo --json
```

`filelists/design.f` 通过相对链接指向实际的生成清单。链接模式按原件路径编译，避免
改变相对头文件查找规则。文件夹名称或顺序不控制编译顺序。`.ecc-fe/files.json`
保存受管链接的对应关系。`selection.links` 给出从原件绝对路径到工程相对路径的映射，
`selection.missingLinks` 列出需要恢复的链接。检查旧工程不会自动改写目录。

- 通过链接原地编辑会改变原件。有些编辑器会把链接替换成普通文件。此时请先保留
  本地修改，核对原件再处理冲突。ECC-FE 拒绝覆盖已改指向的链接或普通文件。
- `project remove` 解除受管链接前，会把可用原件的磁盘内容复制到
  `archive/<UTC 时间>/` 下的对应目录，原件保留。移除本地文件的引用不删除该文件。
  外部原件已经丢失时无法归档，可用 `project replace` 重新定位。
- 直接从系统文件管理器删除链接不会触发归档或修改编译清单。重新打开工程并在
  Studio 保存可恢复缺失链接。转移工程时请保留符号链接，外部原件需另行携带。

在 Studio 新建 General RTL 工作区时，**Add Folders** 可以同时选择多个目录。
默认 **Link** 保持原件关联。**Copy** 将本次选中的外部文件复制进工程，编译清单
和工程配置都使用副本路径。请一并选择所需头文件。复制后能否按原路径找到显式
引用的头文件会在创建时检查，宏生成的引用仍需编译器验证。取消 **Keep folder
structure** 后，同类文件放在同一层，重名时会加数字后缀。后续在左栏 **Files**
中通过 **Add files** 新加的外部文件仍使用链接。

直接工作区的 `workspace.create` 请求在 `generic_rtl` 和 `rtl_list` 同时使用时，
可指定 `rtl_import_mode`（`link` 或 `copy`）和布尔值 `rtl_preserve_structure`
（默认为 `true`）。手写清单不接收这两项。
