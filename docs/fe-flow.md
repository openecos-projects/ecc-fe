# FE 流程图与依赖

本文档描述 `ecc-fe` 的前端流程：有哪些步骤、每一步用什么工具、读什么、写什么。

流程由设计类型决定（`fecompiler/allflow/profile.py`）：

| 设计类型 | 步骤 |
| --- | --- |
| CPU（`cpu`） | prepare → review → elab → lint → sim（在 SoC 外壳上跑程序） |
| RTL（`rtl`），没有 testbench 或验证清单 | prepare → review → elab → lint |
| RTL（`rtl`），工程指定了 testbench 或验证清单 | prepare → review → elab → lint → sim（仿真和可选的形式验证） |

步骤本身只在 `fecompiler/allflow/steps.py` 定义一次，见文末的"Step 注册表"。

## 总览图

```mermaid
flowchart TD
    U[ecc-fe init / 创建请求] --> WS[create_workspace]
    WS --> HOME[home/parameters.json<br/>home/flow.json<br/>home/home.json]
    WS --> ENGINE[EngineFlow]

    ENGINE --> PREP[prepare_fe]
    PREP --> REVIEW[review_fe]
    REVIEW --> ELAB[elab_slang]
    ELAB --> LINT[lint_verilator]
    LINT --> SIM[sim_verilator<br/>CPU，或有 testbench 的 RTL 设计]

    PREP --> PREP_OUT[merged_rtl.f<br/>prepared_inputs.json]
    PREP_OUT --> REVIEW
    PREP_OUT --> ELAB
    PREP_OUT --> LINT
    PREP_OUT --> SIM

    REVIEW --> REVIEW_OUT[rtl_review.json]
    ELAB --> ELAB_OUT[elab_summary.json]
    LINT --> LINT_OUT[lint_summary.json]
    SIM --> SIM_OUT[仿真程序<br/>cases.json]

    REVIEW_OUT --> QOR[analysis/qor_*.json<br/>门禁与分数]
    ELAB_OUT --> QOR
    LINT_OUT --> QOR
    SIM_OUT --> QOR
```

RTL 源文件不复制进工作区：`parameters.json` 记录的是它们的路径，每次运行读到的都是
当前内容。

## 依赖关系图

```mermaid
flowchart LR
    subgraph Inputs[输入]
        CPU[CPU filelist 或单个 RTL 文件]
        SOC[SoC 外壳 filelist<br/>仅 CPU 工程]
        RTL[RTL 设计的 filelist 或文件]
        TB[testbench<br/>CPU：C++ 外壳；RTL：SystemVerilog]
        PARAMS[参数<br/>lint.* / elab.* / sim.* / testbench.*]
    end

    subgraph Prepare[prepare_fe<br/>fecompiler 自带的 filelist 解析器]
        P1[collect inputs] --> P2[merge filelist] --> P3[persist state] --> P4[report]
    end

    subgraph Review[review_fe<br/>源码检查 + 可选的 Yosys]
        R1[collect sources] --> R2[scan rtl] --> R3[analyze quality] --> R4[report]
    end

    subgraph Slang[elab_slang<br/>工具: slang]
        S1[slang --top ...<br/>完整 elaboration]
    end

    subgraph Lint[lint_verilator<br/>工具: verilator]
        V1[verilator --lint-only]
    end

    subgraph Sim[sim_verilator<br/>工具: verilator + C++ 编译器 + make]
        C1[compile]
        C2[simulate]
    end

    CPU --> P1
    SOC --> P1
    RTL --> P1
    P4 --> MANIFEST[prepared_inputs.json<br/>RTL 文件及归属 / incdirs / defines / 库目录]

    MANIFEST --> R1
    MANIFEST --> S1
    MANIFEST --> V1
    MANIFEST --> C1
    TB --> C1
    PARAMS --> V1
    PARAMS --> S1
    PARAMS --> C1
    C1 --> C2

    R4 --> RR[report/rtl_review.json<br/>report/rtl_review_summary.md]
    S1 --> SR[report/log.txt<br/>report/elab_summary.json]
    V1 --> LR[report/log.txt<br/>report/lint_summary.json]
    C2 --> CR[report/log.txt<br/>report/cases.json]
```

## Step 目录结构

每一步由 `fecompiler/tools/fe/builder.py` 生成统一目录：

```text
<workspace>/<step>_<tool>/
├── config/
├── data/
├── output/
│   └── <design>_<step>.json
├── report/
│   └── <step>.rpt          # 该步骤的结果摘要（JSON 内容）
├── log/
│   └── log.txt
├── script/
├── analysis/
│   ├── qor_metrics.json    # 指标
│   ├── qor_summary.json    # 门禁、质量结论、分数
│   └── qor_hotspots.json   # 需要关注的位置
├── subflow.json            # 子步骤状态
└── checklist.json
```

各步骤在 `report/` 下的主要文件：

| 步骤目录 | 文件 |
| --- | --- |
| `prepare_fe` | `prepare.rpt`；另有 `output/merged_rtl.f`、`output/prepared_inputs.json` |
| `review_fe` | `rtl_review.json`、`rtl_review_summary.md` |
| `elab_slang` | `log.txt`、`elab_summary.json` |
| `lint_verilator` | `log.txt`、`lint_summary.json` |
| `sim_verilator` | `log.txt`、`cases.json`，见下 |

CPU 工程的 `sim_verilator`：

```text
sim_verilator/
├── obj_dir/                      # Verilator 的构建目录
├── output/
│   ├── <design>_sim              # 仿真程序
│   ├── <design>_sim.build.json   # 这个程序是用什么构建的
│   └── cases/<case>/
│       ├── <case>.soc.bin
│       ├── log.txt
│       └── wave.vcd
├── report/
│   ├── log.txt
│   ├── build_programs.log.txt
│   ├── cases.json
│   ├── cases/<case>/log.txt
│   ├── history.json
│   └── runs/<run_id>/
└── log/log.txt                   # 仿真程序的编译日志
```

RTL 工程单个 testbench 的 `sim_verilator` 包含 `obj_dir/`、`output/<testbench top>_sim`、`report/log.txt`、
`report/cases.json` 和 `log/log.txt`；仿真在 `output/` 目录里运行，testbench 自己写出的
波形文件也在那里。配置 `testbench.suite` 后，各组编译、每次仿真和形式验证的文件
分别在 `output/suite-*/` 下面的 `build-*`、`case-*`、`formal-*` 目录。
`report/cases.json` 记录结果和路径，`report/log.txt` 汇总所有用例。

## 各步骤明细

| 步骤 | 工具 | 主要输入 | 主要输出 | 子步骤 |
|---|---|---|---|---|
| `prepare_fe` | fecompiler 自带的 filelist 解析器 | CPU 工程：`cpu_filelist`（或单个 RTL 文件）和 `soc_filelist`；RTL 工程：`input_filelist` 或 RTL 文件列表 | `output/merged_rtl.f`、`output/prepared_inputs.json`、`report/prepare.rpt` | `collect inputs`、`merge filelist`、`persist state`、`report` |
| `review_fe` | 源码检查（Python）；Yosys 做结构预检查，没装时这部分不评估 | prepare 结果里用户自己的 RTL | `report/rtl_review.json`、`report/rtl_review_summary.md` | `collect sources`、`scan rtl`、`analyze quality`、`report` |
| `elab_slang` | `slang`（Resource Manager、`PATH` 或 `ECOS_SLANG`） | prepare 结果、`top_module`、`design.parameters`、`elab.extra_args` | `report/log.txt`、`report/elab_summary.json` | `elaborate`、`report` |
| `lint_verilator` | `verilator --lint-only`（Resource Manager、`PATH` 或 `ECOS_VERILATOR`） | prepare 结果、`top_module`、`lint.*` 参数（规则集、waiver、baseline） | `report/log.txt`、`report/lint_summary.json` | `lint`、`report` |
| `sim_verilator`（CPU） | `verilator --cc --exe --build`；SoC 的 `scripts/build_test.sh` 编译测试程序；可选 difftest 参考模型 | prepare 结果、C++ 外壳（`testbench`、`sim_cpp_sources`）、`sim_cflags`、`sim_ldflags`、`sim_run_args`、用例选择 | `output/<design>_sim`、`output/cases/<case>/`、`report/cases.json`、`report/runs/<run_id>/` | `compile`、`simulate`、`report` |
| `sim_verilator`（RTL） | `verilator --binary --timing --trace`、可选 `sby` | prepare 结果、`testbench.top`、`testbench.files` 及其余 `testbench.*` 参数 | `output/<testbench top>_sim`、`report/log.txt`、`report/cases.json`（`kind` 为 `testbench`，一个或多个用例） | `compile`、`simulate`、`report` |

两种仿真的实现分别在 `fecompiler/tools/verilator/runner.py`（CPU）和
`fecompiler/tools/verilator/testbench.py`（RTL），`fecompiler/tools/verilator/sim.py`
按设计选择其中一个。

工具约定上的差别：lint 和 elab 定义宏 `SYNTHESIS`，仿真不定义；所以 `` `ifdef SYNTHESIS ``
里的代码，被检查的和被仿真的不是同一份。

## 数据如何流动

1. `ecc-fe init` 创建工作区（工程模式下是 `.ecc-fe/template`，每个 run 从它复制而来）。
2. `home/parameters.json` 保存参数和 RTL 的路径，`home/flow.json` 保存每一步的状态。
3. `prepare_fe` 解析 filelist（格式见下一节），写出 `prepared_inputs.json`：RTL 文件及其
   归属（用户的、SoC 外壳的、第三方的）、include 目录、宏定义、库目录。
4. 之后的步骤都从 `prepared_inputs.json` 读取输入。输入变了，prepare 会先自动重跑。
5. 每一步结束后，`analysis/` 下生成门禁、质量结论和分数
   （规则见 `docs/specification/quality-scoring.md`）。
6. 每一步的结果带有签名：执行代码、参数、输入内容、工具任何一项变了，结果就标为过期，
   `ecc-fe run --resume` 会重跑它。
   对字面量头文件引用，运行签名会逐层跟踪源码旁的文件和包含目录中第一个匹配项，
   同时覆盖 Slang 和 Verilator 的搜索顺序。两个位置命中不同文件时，交接会要求消除歧义。
   宏指定文件名时，运行签名和质量报告会保守扫描搜索目录，覆盖无扩展名文件以及
   `.v`、`.sv`、`.vh`、`.svh`、`.inc`、`.h` 和 `.orig` 文件。
   宏引用其他扩展名或搜索范围外的文件时，请在修改后用 `ecc-fe run --rerun` 重新验证。
7. CPU 的 `sim_verilator` 先编译仿真程序，再按用例运行：
   - 显式镜像：`sim_images`。
   - 扫描镜像：`sim_all_tests` + `sim_tests_dir`。
   - 先编译程序再运行：`sim_build_all_programs`、`sim_program_names`、
     `sim_program_sources`、`sim_programs_dir`。

   仿真程序的构建记录 `<design>_sim.build.json` 包含构建命令、工具标识、本次解析的
   输入列表和编译依赖的文件摘要。

   - 每次编译前重新查找头文件和 `-y` 库目录中的候选文件。即使上次编译使用的文件
     全部没变，搜索顺序靠前的目录里也可能新增同名文件。解析的输入列表、工具或
     构建命令变化时，从空的 `obj_dir` 重新构建。缺少输入列表的旧记录也会重建一次。
   - 只有现有输入内容变化且修改时间晚于上次构建时，才允许增量编译这些改动。
     并行数（`sim.build_jobs`）不算构建命令的一部分。
   - 要求复用已有程序时（`sim_reuse_binary`，只能由直接调用引擎的代码设置），只有记录
     与当前输入完全一致才复用，否则重新构建，并在编译日志的第一行说明原因。

   测试程序也各带一份构建记录（`<程序名>.soc.bin.build.json`）：程序自己的源文件、
   SoC 的 `tests/common`、`tests/include`、`tests/benchmarks` 下的全部文件、构建脚本、
   脚本从环境里读的设置、它会选中的编译器，以及生成的镜像。全部没变的程序不再重编，
   构建日志里记为 `up to date`。构建脚本不在 SoC 的标准目录结构里时无法知道它读了
   什么，这种情况每次都重编。

   `run --clean` 让这两种记录都不被采信：`obj_dir` 清空后重新构建，所有测试程序重编
   （`fecompiler/tools/common/build_policy.py`）。

   需要编译的测试程序各自独立编译，`sim.build_jobs` 个同时进行；用例默认一个一个跑，
   `sim.case_jobs` 可以让多个用例同时跑。`report/runs/` 只保留最近
   `sim.history_limit` 次运行。

## CPU 工程的仿真链路

```mermaid
sequenceDiagram
    participant User as User/API
    participant WS as Workspace
    participant Prep as prepare_fe
    participant Review as review_fe
    participant Slang as elab_slang
    participant Lint as lint_verilator
    participant Sim as sim_verilator
    participant SoC as SoC scripts/build_test.sh

    User->>WS: CPU filelist + SoC 外壳 + 仿真参数
    WS->>Prep: 参数与输入路径
    Prep->>Prep: 解析 CPU 和 SoC 的 filelist
    Prep-->>WS: merged_rtl.f + prepared_inputs.json
    WS->>Review: CPU 自己的 RTL
    Review-->>WS: rtl_review.json
    WS->>Slang: 全部 RTL + top_module
    Slang-->>WS: elab_summary.json
    WS->>Lint: 全部 RTL + top_module
    Lint-->>WS: lint_summary.json
    WS->>Sim: 全部 RTL + C++ 外壳 + 仿真参数
    Sim->>SoC: 按需编译选中的测试程序
    SoC-->>Sim: *.soc.bin
    Sim->>Sim: 每个用例运行一次仿真程序
    Sim-->>WS: output/cases/<case>/log.txt、wave.vcd、cases.json
```

## filelist 格式

所有读取 filelist 的地方（prepare、review、目录校验、源码指纹、工作区创建）都使用
`fecompiler/tools/common/filelist.py` 这一个解析器，规则只有一份：

| 写法 | 含义 |
| --- | --- |
| `a.v b.sv` | 一行可以写多个文件；后缀不分大小写（`.V`、`.SV` 也认） |
| `-f X`、`-F X`、`-fX`、`-FX` | 嵌套 filelist，相对路径以写出它的那个 filelist 所在目录为基准 |
| `+incdir+a+b`、`-I a`、`-Ia`、`-incdir a` | include 目录 |
| `+define+A+B=1`、`-D A`、`-DA=1` | 宏定义 |
| `-v lib.v` | 库文件，当作普通 RTL 文件读入 |
| `x.vh`、`x.svh` | 头文件：不单独编译，它所在的目录会自动加入 include 目录 |
| `$VAR`、`${VAR}`、`$(VAR)` | 环境变量，出现在任何路径里都会展开 |
| `#`、`//` 开头，或行内 `#`、`//` 之后 | 注释 |

不会有东西被静默丢掉：

- 文件不存在，或路径里用了未定义的环境变量：prepare 失败，错误里写明是哪一项。
- include 目录不存在：仍然传给工具，同时记到 `prepare.rpt` 的 `input_notes`
  （`kind=missing_incdir`）。
- `-y dir` 和 `+libext+.v+.sv`：库目录和库文件后缀，会传给 review、elab、lint 和
  仿真编译。
- 解析器不处理的条目（其他后缀的文件、工具自己的选项）：记到 `input_notes`
  （`kind=unsupported_entry`）。这些不会传给任何工具；工具参数请用 `lint.extra_args`、
  `elab.extra_args`。

### top 模块的识别

prepare 要求 top 模块恰好定义一次。识别时：

- 认 `module top`、`macromodule top`、`module automatic top`、`module static top`。
- 注释先去掉；`// see /*` 是行注释，不会吞掉后面的代码；字符串里的 `//` 不算注释。
- 先按 filelist 里的宏定义选择 `` `ifdef `` 分支，所以"每个分支各写一次 top"算一次定义。
  如果这样一个也选不出来（宏可能来自被 include 的头文件，解析器不跟进 include），
  退回到不看分支的统计。

CPU 模式下的端口契约检查同样带上 filelist 里的宏定义。接口之外多出的输出端口
放行，记在 `cpu_top` 契约的 `unconnected_outputs` 里，不算作多余端口（准备度评分
不因此扣分）；多出的输入端口仍然判为不匹配。端口位宽里的参数按模块
参数的默认值求值（支持 `+ - * / % **`、括号和 `$clog2`）；求不出来的位宽不判为
不匹配，留给 elab 检查。

## review 的判断规则

review 看用户的设计（CPU 工程的 CPU 部分，RTL 工程的整个设计），源文件、include
目录、库目录和宏定义都取自 prepare 的结果；只有 prepare 结果不是最新时才用同一个解析器
自己读 filelist。

- 读的是设计的全部源文件，只去掉 SoC 外壳，不论文件归属是 `cpu`、`third_party`
  还是 `adapter`：Yosys 要从 top 往下把层次读全。哪些问题算用户的，之后再按归属判断。
- 库目录（`-y`）和后缀（`+libext+`）按库目录传给 Yosys，与 elab 一致：`read_slang`
  用 `-y`/`-Y`；没有 slang 插件、用 `read_verilog` 时由 `hierarchy -libdir` 查找
  `<模块名>.v`。不会再按文件名到源文件旁边的目录里猜着补文件。
- top 用工程配置的那个：RTL 设计的 top；CPU 是自定义 CPU 指定的顶层，否则是
  catalog CPU 的包装模块，也就是 prepare 检查、handoff 交出去的那个模块。
  源文件里没有它时由 Yosys 报出来，不会改用别的模块。
- catalog 里的 CPU 可以列出 Yosys 读不了的纯仿真文件（`review_skip_files`，按文件名），
  例如 cva6 的 `instr_tracer.sv`、`instr_tracer_if.sv`。只有结构预检查跳过它们，
  elab 和 lint 照常读。

源码启发式检查先去掉注释再逐行看，所以注释掉的代码不会被报告。它们给出的都是
`warning` 或 `info`，不会是 `error`：

| 检查 | 不再误报的情况 |
| --- | --- |
| 由逻辑生成的时钟 | `assign clk_o = clk_i;` 这类改名；`clk_en`、`clk_sel`、`clk_cnt`、`*_valid` 等不是时钟的名字 |
| 条件里用了时钟 | 只是名字里含 `clk` 字样的信号或参数（如 `MUL_CLKGATE`） |
| 异步复位 | 每个文件只给一条 `info`，带上出现的块数，不再每个 `always` 一条警告 |
| 组合逻辑 `if` 缺 `else` | 认 `always @*`、`always @(*)`、`always_comb`；块开头已赋默认值的不报；不会读到下一个块里去 |
| `case` 缺 `default` | `unique` / `priority case` 不报；只看到自己的 `endcase` 为止 |
| 一行里运算符过多 | 行尾注释里的 `/`、`-` 不计入 |

### 问题指纹和 waiver

每个问题有一个指纹，`review_waivers` 按指纹豁免。指纹包含检查项、文件相对路径、
该行代码本身和同样的行里第几次出现。自动生成 filelist 时以工程或工作区为基准，
手写 filelist 时以其所在目录为基准。Clockcross 问题还区分发送域、接收域和严重程度。

- 在问题上方增删代码，指纹不变，waiver 继续生效；
- 换一个目录检出同一份代码，指纹不变；
- 改了该行代码或所检查的跨域关系时，请重新核对指纹。

旧指纹（含行号）仅在唯一匹配且来源不是 Clockcross 时继续生效。旧的 Clockcross
豁免和原先仅用文件名匹配的外部源文件豁免需要复核，使用最新报告中的 `fingerprint`。

### Yosys 结构预检查不再拦住合法设计

- 没有 yosys-slang 插件时，Yosys 只能用自带的解析器读 SystemVerilog，它拒绝的写法可能
  完全合法。这种情况下预检查的错误记为工具限制，review 不会失败，由 elab 把关。
- 源文件或 include 路径里有空格时（Yosys 脚本表达不了），预检查跳过并说明原因，
  结构指标不可用，其余检查照常。
- 预检查默认最多跑 45 秒，超时后记为未完成，不让 review 失败。大设计需要更久
  （cva6 实测约 7 分半），可以用 `ECOS_FE_TIMEOUT_REVIEW` 设秒数，`0` 表示不限。

### 结构指标只记录，不评判

预检查从 Yosys 网表量出最大扇出、最大扇入和组合深度，记在 `rtl_review.json` 的
`metrics.structural` 里，也是 QoR 指标（`max_fanout`、`max_fanin`、
`max_combinational_depth`），`ecc-fe report compare` 能看出两次运行之间的变化。
它们不产生警告，也不计入 review 的分数，因为网表只做了 `proc` 和简单清理，还是按整个字处理的：

- 一个 `case` 是一个单元，扇入是它所有输入位的总数；
- 深度数的是字级单元的级数，不是门的级数；
- 同步复位展开成选择器的选择端后，会算进扇出。

这些数的绝对值不对应综合后的电路，一个固定的上限也不可能同时适合小核和大核。
`high_fanout_nets`、`high_fanin_cells`、`deep_comb_paths` 列出的是各自最大的几项
（每个模块最多 8 个，整个设计最多 20 个），不论大小，用来找到它们在源码里的位置。

### Yosys 的发现放在哪里、算谁的

- 锁存器从网表里的锁存器单元找，源码里每一处报一条警告，位置就是那一行，
  `metrics.structural.latch_cells` 是总数。不看日志文字：`read_verilog` 会给组合块里
  每个没有锁存的信号打一行 "No latch inferred"，`read_slang` 推断出锁存器时日志里
  什么也不写。
- `check` 报的组合环、多驱动、无驱动，按日志里写的模块和信号找到源码位置。
- 字级网表上的"组合环候选"是提示（`info`），每个模块一条，位置是模块定义处。
- 同一模块的几种参数化落在源码同一处时，只报一次。
- 网表里的源码路径一律换成绝对路径。`read_slang` 写的是相对 Yosys 运行目录的路径，
  不换的话既打不开，也判断不了归属。
- 有了位置，问题按所在文件的归属判断算谁的：内置核心（`third_party`）和适配层
  （`adapter`）里的问题不计入用户的错误和警告。找不到位置，或者所在文件不知道归谁
  （比如从库目录找到的模块）时，仍算用户的。
- 源码检查里针对整个设计的统计（复位、时钟的引用次数，组合块和时序块的比例，
  被大量引用的信号）没有具体位置，只在用户自己的源文件上统计。内置 CPU 没有用户
  自己的源文件，就不出这几条。

## Step 注册表

每个步骤在 `fecompiler/allflow/steps.py` 里有且只有一条 `StepDefinition`，记录：

| 字段 | 含义 |
|---|---|
| `name` / `tool` | 步骤名与工具名，目录名固定为 `<name>_<tool>` |
| `handler` | 执行该步骤的 `BaseStep` 子类（`模块:类名`，运行时才导入） |
| `qor_report` | QoR 分析读取的 `report/` 下的文件 |
| `config_fields` / `config_prefixes` | 变化后会让成功结果失效的 workspace 参数 |
| `config_files` | 值是文件路径的参数：文件内容变了，结果同样失效（lint 的 waiver 和 baseline、testbench 文件） |
| `source_files` / `executables` | 计入溯源指纹的 runner 源码与外部工具 |
| `doctor_checks` | `ecc-fe doctor --step <name>` 检查的环境项 |

流程 profile、引擎、溯源、CLI 的步骤校验和目录定位都从注册表读取，不再各自维护
步骤名表。应用层里和具体步骤相关的逻辑也各自成表，而不是散落的 `if step == ...`：

| 表 | 位置 | 内容 |
|---|---|---|
| `_STEP_DETAILS` | `application/step_detail.py` | 每个步骤往详情和摘要里添加的字段 |
| `_STEP_ARTIFACTS` | `application/step_detail.py` | 步骤额外列出的产物文件 |
| `_STEP_RUN_SETUP` | `application/sim_config.py` | 步骤运行前要做的配置（目前只有 sim 选择测试集） |

注册表里 `prepares_inputs` 标出产生"已准备输入"的那一步（prepare），其余步骤在输入
过期时会先自动重跑它。
新增一个步骤需要：在注册表加一条定义，在 `allflow/profile.py` 把它列入
相应 profile，在 `analysis/qor/<步骤名>.py` 提供对应的 QoR 构建函数（并登记到
`analysis/qor/store.py` 的 `_STEP_BUILDERS`），并把它的处理模块写进
`ecc-fe.spec` 的 `HIDDENIMPORTS`（处理模块按名字导入，打包时不会被自动发现；
`test/test_packaging_handlers.py` 会检查这一点）。

## 关键代码位置

| 功能 | 文件 |
|---|---|
| Step 注册表（步骤的唯一定义处） | `fecompiler/allflow/steps.py` |
| 各设计类型运行哪些步骤 | `fecompiler/allflow/profile.py` |
| Workspace 创建/读取 | `fecompiler/data/workspace.py` |
| 应用层操作（create/load/run-flow/run-step 等，CLI 与 RPC 共用） | `fecompiler/application/workspace_service.py` |
| 创建请求的规范化与校验 | `fecompiler/application/create_request.py` |
| 仿真配置（SoC 运行参数、测试集、CoreMark、difftest） | `fecompiler/application/sim_config.py` |
| 各步骤的详情、报告与失败信息 | `fecompiler/application/step_detail.py` |
| 应用层结果类型与进度事件 | `fecompiler/application/result.py`、`events.py` |
| Flow 编排与状态维护 | `fecompiler/engine/flow.py` |
| Step 目录结构 | `fecompiler/tools/fe/builder.py` |
| Prepare 实现 | `fecompiler/tools/prepare/runner.py` |
| Slang elaboration | `fecompiler/tools/slang/runner.py` |
| Verilator lint（设置、诊断解析、baseline 门禁） | `fecompiler/tools/verilator/lint.py` |
| sim 步骤的入口（按设计选择下面两种之一） | `fecompiler/tools/verilator/sim.py` |
| CPU 仿真步骤（编译仿真程序、调度测试程序构建和用例运行、写报告） | `fecompiler/tools/verilator/runner.py` |
| CPU 仿真的配置（外壳源文件、编译链接参数、运行参数、SoC 根目录、difftest 策略） | `fecompiler/tools/verilator/sim_settings.py` |
| 测试程序的构建和镜像查找 | `fecompiler/tools/verilator/programs.py` |
| 用例规划和单个用例的结果判定 | `fecompiler/tools/verilator/cases.py` |
| CoreMark 的构建设置和结果解析 | `fecompiler/tools/verilator/coremark.py` |
| 与上一次运行的回归对比、运行历史 | `fecompiler/tools/verilator/regression.py` |
| 并行执行（测试程序构建、用例运行） | `fecompiler/tools/verilator/parallel.py` |
| 仿真程序的构建记录与复用判断 | `fecompiler/tools/verilator/build_stamp.py` |
| 测试程序的构建记录（没变就不重编） | `fecompiler/tools/verilator/program_build.py` |
| 覆盖率数据的合并与汇总（`sim.coverage` / `testbench.coverage`） | `fecompiler/tools/verilator/coverage.py` |
| RTL 设计用自己的 testbench 仿真 | `fecompiler/tools/verilator/testbench.py` |
| review（步骤入口、源码检查、Yosys 结构预检查的调度） | `fecompiler/tools/review/runner.py`、`analyzer.py`、`structural_probe.py` |
| 结构预检查：查找 Yosys 及其能力 | `fecompiler/tools/review/yosys_env.py` |
| 结构预检查：收集输入（源文件、宏定义、top） | `fecompiler/tools/review/probe_inputs.py` |
| 结构预检查：生成 Yosys 脚本 | `fecompiler/tools/review/probe_script.py` |
| 结构预检查：网表度量（单元数、扇出、扇入、逻辑深度） | `fecompiler/tools/review/netlist_graph.py` |
| 结构预检查：日志诊断 | `fecompiler/tools/review/probe_diagnostics.py` |
| 结构预检查：风险、质量结论、review 问题，以及判定阈值 | `fecompiler/tools/review/probe_risks.py`、`probe_common.py` |
| 门禁、质量结论、分数 | `fecompiler/analysis/qor/`（每个步骤一个模块，另有 `common.py`、`store.py`）、`scoring.py`、`scoring_policy.json` |
| 结果的可比性指纹（编译链接参数、C++ 依赖、输入的规范化） | `fecompiler/analysis/qor/fingerprint.py` |
| 结果签名与过期判断 | `fecompiler/engine/provenance.py` |
| 交接清单 | `fecompiler/cli/handlers/handoff.py` |
| 各工具的设置读取 | `fecompiler/tools/common/tool_config.py` |
| RTL 输入共享解析 | `fecompiler/tools/common/rtl_inputs.py` |
| filelist 解析（`-f/-F`、`+incdir+`、`+define+`、缺失文件报告） | `fecompiler/tools/common/filelist.py` |
