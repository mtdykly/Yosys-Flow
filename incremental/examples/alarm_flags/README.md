# 跟着一条告警语句看首次增量综合

[旧 RTL](base.v) 和 [新 RTL](new.v) 都只有 7 行。第 3 行的 XOR 产生 `mismatch`，第 4 行的告警和第 5 行的日志共用它。新版只把第 4 行的 AND 改成 OR。例如 `a=b=0, armed=1` 时，旧版告警为 0，新版为 1；日志和健康指示的逻辑保持原样。

## 按这个顺序打开本次产物

下表指向 2026-12-03 实际运行的本地文件。[整个运行目录](../../../runs/alarm-flags-walkthrough-20261203/) 保留了脚本、日志、数据库以及验证用到的网表。运行目录由 Git 忽略。

| 步骤 | 打开文件 | 在这个例子里看什么 |
|---|---|---|
| 1. 读旧 RTL、默认综合 | [traced.ys](../../../runs/alarm-flags-walkthrough-20261203/base/traced.ys) · [frontend.il](../../../runs/alarm-flags-walkthrough-20261203/base/frontend.il) · [after.v](../../../runs/alarm-flags-walkthrough-20261203/base/after.v) | 看综合命令，前端表示中的 AND，以及 ABC 后驱动 alarm 的门。 |
| 2. 看实际变换记录 | [Yosys JSONL](../../../runs/alarm-flags-walkthrough-20261203/base/yosys.jsonl) · [ABC 内部 JSONL](../../../runs/alarm-flags-walkthrough-20261203/base/yosys.jsonl.abc_1.input.blif.flow.jsonl) | 每行一条记录，本次分别为 424 和 95 条。在 Yosys 日志中找第 4 行的 AST_ASSIGN（源码 ID 6）和 AST_BIT_AND（ID 8）。 |
| 3. 从日志建档 | [validation.json](../../../runs/alarm-flags-walkthrough-20261203/base/validation.json) · [SQLite 索引](../../../runs/alarm-flags-walkthrough-20261203/base/verified-index.sqlite3) · [旧设计证据报告](../../../runs/alarm-flags-walkthrough-20261203/proofs/report.json) | 重放校验通过。SQLite 保存源码位置、对象引用和转换边；证据报告指向函数库，并记录准备时没有提供新版或目标。 |
| 4. 按行查旧网表 | [第 4 行查询](../../../runs/alarm-flags-walkthrough-20261203/query-line-4.json) | 搜索 final_cells，其唯一结果是 native:cell_13@2，类型 $_AND_。这是事后导出的演示查询，增量命令没有传行号。 |
| 5. 自动比较新版 | [新版前端](../../../runs/alarm-flags-walkthrough-20261203/incremental/work/new.frontend.il) · [difference.json](../../../runs/alarm-flags-walkthrough-20261203/incremental/difference.json) · [statement-plan.json](../../../runs/alarm-flags-walkthrough-20261203/incremental/statement-plan.json) | seeds 给出自动找到的 alarm、top 实例和源码范围。选到 1 个旧门，没有扩区。 |
| 6. 确定边界、提取新版局部逻辑 | [replacement-plan.json](../../../runs/alarm-flags-walkthrough-20261203/incremental/replacement-plan.json) · [patch.il](../../../runs/alarm-flags-walkthrough-20261203/incremental/patch.il) · [patch.v](../../../runs/alarm-flags-walkthrough-20261203/incremental/patch.v) | 对照 boundary 和 patch：in_4 接 armed，in_8 接旧 XOR 输出 mismatch，out_9 接 alarm。patch 内只有 OR 运算。 |
| 7. 局部综合、拼回、整网验证 | [局部综合脚本](../../../runs/alarm-flags-walkthrough-20261203/incremental/replacement/work/local-synth.ys) · [局部门网表](../../../runs/alarm-flags-walkthrough-20261203/incremental/replacement/work/local.v) · [最终增量网表](../../../runs/alarm-flags-walkthrough-20261203/incremental/incremental.v) · [新版普通全量网表](../../../runs/alarm-flags-walkthrough-20261203/full/netlist.v) · [验证报告](../../../runs/alarm-flags-walkthrough-20261203/incremental/report.json) | splice 列出删除的 AND、复用的 3 个门、新增的 OR 和输出绑定 buffer，最终为 5 个 cell。checks 记录了全部顶层输出等价和复用区保持一致。 |

若用 SQLite 浏览器打开旧索引，可执行以下只读查询，查看旧 RTL 第 4 行的来源 ID，再与上面的查询 JSON 的 seeds 对照。

```sql
SELECT sid, first_line, last_line FROM positions
WHERE first_line <= 4 AND last_line >= 4 ORDER BY CAST(sid AS INTEGER);
```

## 这一次运行的耗时

单位为毫秒。子项取自程序内部计时，总墙钟还包括启动和收尾，各列举的子项不一定覆盖总计。[计时汇总](../../../runs/alarm-flags-walkthrough-20261203/summary.json) · [建档阶段明细](../../../runs/alarm-flags-walkthrough-20261203/base.progress.json)

| 旧版工作 | 毫秒 |
|---|---:|
| 旧版插桩综合及记录、网表写出 | 56.91 |
| 记录重放与核对（含捕获证明见证 19.46） | 42.31 |
| 普通旧版综合、旧版结构核对 | 52.07、8.98 |
| 来源索引建立（含按来源分组 0.44、建立驱动/使用关系 0.41、索引写入阶段 50.59） | 60.62 |
| 集成的旧设计证据准备（含旧版前端依赖图） | 326.32 |
| 完整建档命令墙钟，含上述工作、捕获绑定、哈希和进程开销 | **1569.87** |

| 新版工作 | 毫秒 |
|---|---:|
| 加载并检查旧归档 | 23.37 |
| 处理新版前端及检查支持范围 | 30.51 |
| 新旧 IR 差分 | 0.97 |
| 选区、核对契约和接线（其中必要旧区域证明 29.08） | 54.10 |
| 导出 patch | 10.50 |
| 接下来的局部综合到整网写出（其中局部 synth 51.89、绑定检查与拼接 0.53、候选写出 9.87） | 74.68 |
| **完整新版 RTL 到候选网表 P**，含必要在线证明 | **194.67** |
| 生成后验证（其中整网等价 1.37） | 114.29 |
| 新版增量及验证，程序内总计 | **314.35** |
| 单独的普通新版全量综合 F（命令墙钟，含写出） | **115.40** |

这次是真实首次查询，初始区域缓存和命中次数均为 0。示例便于观察每一步，四个旧门的耗时主要反映这次具体运行，小规模单次测量不宜外推性能收益。
