# 复现验证与对照

## 原论文的实验边界

论文第 V 节使用第三期“一生一芯”的十个 RISC CPU，实验环境为 Ubuntu 20.04、32 GB 内存。表 I 分别报告全量综合耗时（FS）、首次增量综合耗时（IS）、多次迭代中的最长耗时（ISS），以及 FS、IS 对应的逻辑单元数。原表的十行数值已按秒转录，百分比保留原文取值。[原表数据](paper-table-I.csv) · [本地原文](../paper.pdf)

项目编号可以在第三期名单中核对。本次没有取得作者实际使用的十组 RTL 版本、每个项目的文件分块和每轮编辑；论文也未列出 Yosys/ABC 版本、技术库及完整综合脚本。具备这些输入后，可把真实修订填入同一实验驱动。下面的数值均来自当前容器中的独立实验。[YSYX 第三期官方名单](https://ysyx.oscc.cc/docs/2205/soc/soc.2.html)

## 扁平单文件 hyp

2026-12-01 测试了仓库已有的 EPFL `hyp`。基版和改版都是一个 `top` 模块，顶层有 256 个输入位、128 个输出位。改版只将驱动 `n214713` 的一个 AND 改为 OR。首次 IS 从原始基版自动确定 10 个逻辑块，额外生成 1 个连线顶层。切分使用映射前的源位置及逻辑单元数，初始各块含 48,367 至 48,370 个 Yosys 单元。两次独立实验都固定 CPU 0，各自使用新的工作目录。[输入和修改](cases/hyp.json) · [复跑命令](README.md#在真实-hyp-上测一次-is-和-iss)

| 从原始 RTL 启动到命令退出 | 第一次（秒） | 最终构建复测（秒） |
|---|---:|---:|
| 首次建库 IS | 247.70 | 247.44 |
| 单行修改 ISS，含预分块 | 78.01 | 78.13 |
| 其中，修订版预分块 | 54.03 | 54.17 |
| 其中，扣除预分块的生成时间 | 23.97 | 23.95 |

最终复测时，仅 `block_009.v` 重新综合。其余 9 个逻辑块和顶层的 10 份门级对象逐个核对为基版对象的硬链接。23.95 秒包括文件判定与读取 4.06 秒、局部综合 16.83 秒、链接导出和状态保存 3.05 秒。首次建库、源文件复制和独立形式证明各自计时。两次实验生成的每个分块和两版最终网表的 SHA-256 均相符。[第一次计时](runs/hyp-split-af9660gb/timings.json) · [最终计时与哈希](runs/hyp-final-jxfy0p_x/timings.json) · [ISS 文件及阶段报告](runs/hyp-final-jxfy0p_x/flow/run-ISS-1796100214915968-2156144/report.json)

对基版和改版各做了两项组合等价证明。第一项将原始单文件 RTL 与生成的 11 个 Verilog 文件比较，检验切点和跨块接线。第二项直接将同一份原始 RTL 与最终交付的平坦门级 Verilog 比较，覆盖分块、局部映射、缓存和拓扑链接。四项均为 PASS，绑定全部 256 个输入位并证明 128 个输出位，证明文件记录每份输入的 SHA-256。[基版分块](runs/hyp-final-jxfy0p_x/proof-blocks-base/result.json) · [改版分块](runs/hyp-final-jxfy0p_x/proof-blocks-new/result.json) · [基版最终网表](runs/hyp-final-jxfy0p_x/proof-final-base/result.json) · [改版最终网表](runs/hyp-final-jxfy0p_x/proof-final-new/result.json)

此前未分块的同一修改实测为 1,153.71 秒，输出有 163,756 个 generic 单元。分块后的新版网表有 165,435 个单元，增加约 1.03%。两者都是本地文件级流程在各自输入组织下的结果。[未分块用时](runs/hyp-NJ16Ov/iss.time) · [未分块单元数](runs/hyp-NJ16Ov/flow/current/stat.json) · [分块后单元数](runs/hyp-final-jxfy0p_x/flow/run-ISS-1796100214915968-2156144/stat.json)

## 本机的三个已验证案例

环境为 Linux x86-64、Ubuntu 22.04、OCaml 4.14.2、原版 Yosys 0.67+24（`0e82bbefe`）及配套 ABC。以下三组历史测量从空缓存开始。表中秒数是当时从已准备好的文件启动综合命令的墙钟，包括前端、ABC、缓存、链接和网表导出。预分块在计时前完成。当前入口直接接收原始 RTL，并将预分块计入 `seconds.total`。两种口径都单独计量形式验证。

| 输入 | 修改轮数 | 基版 FS（秒） | IS（秒） | 最长 ISS（秒） | FS 单元数 | IS 单元数 | 单元数变化 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 仓库 four_lanes | 1 | 0.191 | 0.523 | 0.616 | 152 | 152 | 0.00% |
| 参数化三级时序样例 | 2 | 0.189 | 0.587 | 0.364 | 61 | 80 | +31.15% |
| OpenRISC 1200 访存单元 | 2 | 0.320 | 0.729 | 0.319 | 493 | 504 | +2.23% |

三个基版和五个修订版共八份增量交付，均与**同一版本**的独立 FS 导出 Verilog 通过 EQY/SBY 证明。检查覆盖顶层全部输出，采用 EQY 的 gold 未定义值语义。单元数为 generic 门实例数。各案例只有一次完整测量，其中前两个案例的局部综合进程开销已经超过了可节省的全量综合时间。

OpenRISC 案例使用仓库固定的 ANUBIS 源码。两次实验编辑分别交换读出数据的两个低字节、写入数据的两个高字节；这是为复现实验定义的功能修改。三个文件中每轮重综合一个，另两个复用原二进制对象。参数化样例的两次修改也均重综合一个文件、复用两个。可在每次运行的 `report.json` 中逐一核对。[OpenRISC 案例](cases/or1200-lsu.json) · [ANUBIS 来源与锁文件](../benchmarks/anubis/README.md) · [参数化样例](cases/hierarchy/case.json)

## 与本项目细粒度方法直接比较

使用本仓库已有的 `four_lanes/base.v` 和 `new.v`。初始版本有三个模块；改版增加两个模块，并将顶层的一个实例接到新的模块实现。冻结原分组、将新增模块分给较小的组以后，三个分块的字节均发生变化，因此本例的论文基线重综合三个文件。对比脚本逐块核对两种方法收到的基版和新版字节，并直接验证了两种方法导出的新版网表。[原版 RTL](../incremental/examples/four_lanes/base.v) · [新版 RTL](../incremental/examples/four_lanes/new.v) · [对比入口](compare_four_lanes.py)

| 同一次对比 | 生成新版网表（秒） | 获取数值的位置 |
|---|---:|---|
| 论文文件级 ISS | 0.597 | OCaml 驱动的 `seconds.total`，包括文件判定、局部综合、链接、交付网表和保存项目库 |
| 本项目细粒度增量 | 0.809 | 现有 `incremental auto --selection-mode fine` 的 `timings.netlist_generation_seconds`，包括自动选区、局部综合、拼接和交付导出 |

表中两项时间都排除了后续整网形式验证。文件级 ISS 的外部进程墙钟为 0.616 秒，额外覆盖命令启动及报告发布。相互比较的两份 Verilog 已通过独立 EQY 检查。该结果仅描述这个三分块设计和这一次修改；评估其他设计时应固定分块、逐轮修改和相同计时范围。

本机原始记录位于以下路径。

- 同输入对比及每版的分块哈希：[comparison.json](runs/comparison/comparison.json)。
- 两份最终网表的直接证明：[EQY 日志](runs/comparison/between-flows/console.log)。
- 逐轮 FS、IS、ISS、重综合文件和证明状态：[four_lanes](runs/comparison/paper/measurements.json)、[参数化时序样例](runs/validated/hierarchy/measurements.json)、[OpenRISC LSU](runs/validated/openrisc-lsu/measurements.json)。

## 完整 DLX CPU 的验证状态

另用 ANUBIS 的十文件 DLX CPU 运行了 FS、IS 和一次 ISS。基版文件级综合生成 9,260 个单元；打开已有的 `ANUBIS_LOCAL_1` ALU 变体后，重新综合 `alu.v`，复用另外九个文件，得到 9,105 个单元。该 CPU 同时使用时钟正负边沿。对两个版本分别采用 `clk2fflogic` 建模并检查全部顶层输出，两次 ABC PDR 都达到 30 秒的求解时限，整机等价状态为 **UNPROVEN**。探索性的内部状态切点也没有给出整机证明。驱动保存两轮记录，未发布有效性能表。[案例与修改](cases/dlx-cpu.json) · [原始测量](runs/dlx-cpu-check/measurements.json) · [修订版证明日志](runs/dlx-cpu-check/check-1/console.log)

## 重跑

```bash
make -C iseda2024 test
python3 iseda2024/compare_four_lanes.py --out iseda2024/runs/repeat-comparison
python3 iseda2024/benchmark.py iseda2024/cases/hierarchy/case.json \
  --out iseda2024/runs/repeat-hierarchy
python3 iseda2024/benchmark.py iseda2024/cases/or1200-lsu.json \
  --out iseda2024/runs/repeat-lsu
python3 iseda2024/benchmark.py iseda2024/cases/dlx-cpu.json \
  --out iseda2024/runs/repeat-dlx --proof-timeout 30
```

独立回归共 14 项，全部通过。涵盖单模块内切分、默认大文件切分、生成名称冲突、寄存器初值、参数化内存镜像、跨块接口变化、分块与对象复用，以及原有的层次、参数、时间戳和失败恢复。时序与组合样例都使用同一修订的原始 RTL 做全量对照。反例覆盖旧网表误用及端口次序变化时的逻辑错误。既有 `four_lanes` 双流程也已重跑，两种方法收到的分块逐个哈希相同，两份最终导出通过等价证明。[回归代码](tests/test_flow.py) · [重新对比结果](runs/split-comparison-ozlz5m1j/comparison.json)
