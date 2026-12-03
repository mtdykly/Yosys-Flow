# ISEDA 2024 文件级增量逻辑综合复现

本目录独立实现了 Xiangli Chen、Gang Chen 的 *A Topology-flattening-based Automated Incremental Synthesis Method*。OCaml 驱动原版 Yosys/ABC，输入是 RTL 文件和顶层模块，输出是完整的平坦门级 Verilog。复现依据为论文第 III、IV 节、算法 1 和表 I。作者的源码、综合脚本及逐次修改记录未随论文提供。[本地论文](../paper.pdf) · [DOI](https://doi.org/10.1109/ISEDA62518.2024.10618014)

## 直接运行

以下命令在 **Yosys-Flow 仓库根目录**执行。当前容器已有原生可执行文件 `iseda2024/build/topoflow`。这条命令会复制一份 OpenRISC 1200 访存单元 RTL，执行首次综合、两次叶模块修改、各版本的全量对照和整网等价检查。

```bash
python3 iseda2024/benchmark.py iseda2024/cases/or1200-lsu.json \
  --out iseda2024/runs/my-lsu
```

要与仓库现有的细粒度方法直接比较，可以运行下面的命令。它对两种方法的基版和新版分别核对每个输入分块的 SHA-256，调用各自的正常入口，最后直接比较两份交付的 Verilog。输出中的 `comparison.json` 记录生成时间及交付物之间的证明结果。

```bash
python3 iseda2024/compare_four_lanes.py --out iseda2024/runs/my-comparison
```

实验脚本的 `--out` 使用新目录。当前容器已完成的实测数据、计时边界和未证明的样本见[验证记录](VALIDATION.md)。

## 在自己的设计上使用

以 `top` 为顶层、三个 SystemVerilog 文件为输入时，用同一个工作目录承接每轮迭代。FS 是全量综合，IS 是首次建立项目库，ISS 是从上次成功发布的版本继续综合。

```bash
tool=./iseda2024/build/topoflow
opts=(--top top --work iseda2024/runs/my-design)
rtl=(src/top.sv src/decode.sv src/alu.sv)

"$tool" fs  "${opts[@]}" "${rtl[@]}"
"$tool" is  "${opts[@]}" "${rtl[@]}"

# 编辑原路径下的 RTL，例如 src/alu.sv
"$tool" iss "${opts[@]}" "${rtl[@]}"
```

| 产物 | 内容 |
|---|---|
| `my-design/full/netlist.v` | 最近一次 FS 的平坦门级 Verilog |
| `my-design/current/netlist.v`、`netlist.il` | 最近一次成功 IS 或 ISS 的完整 Verilog、RTLIL |
| `current/report.json` | 输入与时间戳、实际综合和复用的文件、模块依赖、展开顺序、分阶段耗时 |
| `current/stat.json` | 最终网表的单元总数和单元类型分布 |
| `current/block-*.il.gz`、`state.bin` | 按源文件保存的压缩门级网表、OCaml 项目信息库 |
| `run-*/` | 每次运行的脚本、Yosys 日志和产物。复用的对象通过硬链接共享 |

`-I DIR` 和 `-D NAME=VALUE` 均可重复，`--yosys PATH` 可指定综合器。前端使用 Yosys 支持的可综合 Verilog/SystemVerilog。每个输入文件是独立编译单元，共享定义通过头文件或 `-D` 提供。需要展开的宏单元须有 RTL 模型。常规 include 和 Yosys 报告的内存初始化文件会被记录，额外的外部输入可用 `--dep FILE` 声明。

同一次实验请保持文件路径稳定。修改判据按论文采用文件修改时间，Linux 下保留纳秒精度。`touch` 会触发重综合，更新源码时要让修改时间随之更新。IS 和 ISS 通过工作目录锁串行提交，脚本失败时仍可从上次成功的 `current` 重试。

## 方法与原文的对应

| 原文环节 | 本目录的实现 |
|---|---|
| 第 III 节，功能块组织 | 多文件工程沿用现有组织。单文件可按已有模块分组，也可在扁平模块内部提取具有真实端口的子模块 |
| 第 III 节，READ | 建立文件与模块的对应关系，记录 include 依赖，用 Yosys 解析位宽、位置端口、generate 和实际参数 |
| 图 1，黑盒综合 | 每个文件生成一份 Tcl 综合脚本。块内模块保留实现，所有被实例化的模块在调用处只暴露端口，包括同一文件中的子模块。Yosys 对这些实现做本地 `synth` 和 ABC 映射 |
| 图 2，项目库 | 每个文件的对象保存为 gzip 压缩的 RTLIL。库记录文件时间戳、参数特化、端口和实例关系。ISS 读取并复用未失效的旧对象 |
| 第 IV 节，算法 1 | 边为“子模块 → 父模块”。OCaml 计算入度，将叶节点入队，出队后更新父节点入度。同一子模块的多次实例化只形成一条排序依赖，每个实例都实际展开 |
| FLATTENING、WRITE | 依队列顺序让 Yosys 把已展开的子网表复制到父实例，绑定实际端口、按实例路径重命名信号，最后保留顶层并写出网表。拼接后直接导出，局部映射的结果得以保留 |

原文描述了参数替换，但没有公布参数化门级对象的表示。本实现让 Yosys 在局部映射前按实际参数生成特化，再在展开时选择对应的门级实现。例如，同一个加法器的 4 位和 8 位实例可以共用源文件，各自保留正确的电路宽度。算法 1 的 `Q.front()` 在实现中包含出队操作，按原文规定的子到父边更新父节点入度。[综合驱动](flow.ml) · [局部网表与拓扑算法](rtlil.ml)

接口稳定、可直接重读的修改只解析变化文件和旧端口声明。修改涉及已特化的模块体、新参数组合、接口或可达层次时，会重新解析项目层次以确定实际边界。此时仍按文件决定哪些门级对象需重建。例如，新实例首次要求 16 位特化，需要补建定义所在文件的对象。变更外部端口方向或宽度还可能影响调用文件。报告中的 `read_scope` 和 `synthesized_files` 分别记录这两项成本。无修改的 ISS 仍从对象执行拓扑链接。

## 单文件预分块

论文第 III 节（第 297 页）要求将功能集中在一个文件的工程拆成规模相近的文件。第 299 页将自动确定最优划分列为后续工作。作者没有给出切点、块数或文件大小阈值。本实现公开以下可复现的选择。[论文原文](../paper.pdf)

- `topoflow is/iss` 直接接受原始文件。首次 IS 默认以原始文件每 1 MiB 一块、向上取整估计块数。可用 `--blocks N` 指定，`--blocks 1` 可复测整文件基线。ISS 默认沿用 IS 的块数。多个独立源文件直接进入文件级综合。
- 已有足够多且规模合适的模块时，按模块源码长度分组。如果模块数量不足或有模块超过目标平均大小的两倍，Yosys 展开选定顶层、处理进程和内存，得到映射前的逻辑单元。工具按源位置排序，以单元数为权重把连续区域分给各块。能识别为同一条连续赋值的操作优先留在一起。Yosys `submod` 根据真实驱动和使用关系提取跨块端口，生成独立的 `block_000.v` 等子模块和连线顶层 `block_top.v`。顶层接口和寄存器初值保留。
- 首次分块只读取基版。后续按保存的赋值左值、实例或输出等标识保留已有单元的归属，新单元跟随邻近区域。跨块连接变化时会重新生成相应端口及连线。只有内容发生变化的生成文件才更新修改时间，文件级 ISS 据此决定重综合和复用。分块依据、各块的单元数和 SHA-256 均可审计。[预分块入口](partition.py) · [模块内切分](logic_partition.py)

若想单独检查生成的小文件，可以运行以下命令。用同一输出目录处理下一版 RTL 即可沿用划分。

```bash
python3 iseda2024/partition.py design.v --top top --blocks 3 --out iseda2024/runs/design-blocks
```

### 在真实 hyp 上测一次 IS 和 ISS

以下命令使用仓库现有的 EPFL `hyp` 基版和单行修改版。每次从新目录开始，两版使用同一源文件路径。CPU 0 与本次实测一致。

```bash
job=$(mktemp -d "$PWD/iseda2024/runs/hyp-XXXXXX")
fixture="$PWD/runs/hyp-incremental-20261109/fixture"
tool="$PWD/iseda2024/build/topoflow"
opts=(--top top --work "$job/flow" --blocks 10)

cp "$fixture/base.v" "$job/hyp.v"
taskset -c 0 "$tool" is "${opts[@]}" "$job/hyp.v" &&
  cp "$fixture/new.v" "$job/hyp.v" &&
  /usr/bin/time -f 'ISS wall %e s' taskset -c 0 "$tool" iss "${opts[@]}" "$job/hyp.v"
python3 -m json.tool "$job/flow/current/report.json"
```

`seconds.total` 包含工具版本检查、从新版原始文件重新分块、识别修改、局部综合、拓扑展开到输出最终网表和保存状态的时间。`seconds.prepartition` 单列准备时间，`seconds.after_prepartition` 等于内部总时间减去预分块时间，包含版本检查。`/usr/bin/time` 还覆盖进程启动、报告发布和退出。首次建库、两次 `cp` 和独立等价证明各自计时。要同时得到两版原始 RTL 的全量综合对照、单元数和证明，可使用 `python3 iseda2024/benchmark.py iseda2024/cases/hyp.json --out "$job/table" --proof-timeout 300`。[hyp 案例](cases/hyp.json)

## 编译与验证

编译需要 Linux、C 编译器、GNU make 和 OCaml 原生编译器。本次使用 OCaml 4.14.2、Yosys 0.67+24（`0e82bbefe`）及其配套 ABC。单文件预分块需要 Python 3.10+ 和 Icarus Verilog。EQY 证明使用 SBY 和 ABC PDR。组合 CEC 使用 Yosys 和 yosys-abc，端口编号顺序不同时用 aigtoaig 按名称及位号对齐。对比仓库现有方法还需根目录原有的来源记录工具链。

```bash
make -C iseda2024
make -C iseda2024 test
# 编译器位于自定义路径时
make -C iseda2024 OCAMLOPT=/path/to/ocamlopt
```

正式计数采用同一版本 Yosys 的默认 generic 门库。FS 运行 `synth -flatten`，IS/ISS 在黑盒边界内分别映射，最终均统计平坦顶层的实际门实例。工具对齐到完全展开的目标，会清除 `keep_hierarchy`；`$scopeinfo` 元数据从单元统计中移除。论文未给出具体 Yosys 版本、完整命令或映射库，这些是本复现的明确选项。

自定义实验可仿照案例 JSON 提供 `top`、源目录、相对文件列表及按顺序累积的修订。修订支持用另一份文件替换，也支持唯一匹配的文本替换。FS 始终读取同一修订的原始 RTL，IS/ISS 从原始 RTL 经过所选的分块流程。默认用 EQY 验证全部顶层输出，完全定义的组合电路可选 ABC CEC。各版原始结果保存在 `measurements.json`，所有修订均证明通过时才生成表 I 格式的 `table.csv`。[基准驱动](benchmark.py) · [等价检查](verify.py) · [实验案例](cases/)
