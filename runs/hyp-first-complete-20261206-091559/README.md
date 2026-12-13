# EPFL hyp 首次增量综合 · 2026-12-06

这次从旧 RTL 开始建档。旧设计证据准备期间没有提供新版 RTL 或修改位置。工具随后比较完整的新旧设计，在第 239742 行找到 `n214713` 的 AND → OR 修改，选中旧网表中的 6 个门，提取 5 个输入、2 个输出的局部电路。拼接后的增量网表与新版全量综合网表在全部顶层输出上等价。[运行汇总](summary.json) · [旧版证据准备](proofs/report.json) · [整网验证报告](incremental/replacement/work/whole-equivalence/report.json)

## 按流程查看

| 步骤 | 文件 |
| --- | --- |
| 旧 RTL 插桩综合 | [旧 RTL](inputs/base.v) · [Yosys 脚本](base/traced.ys) · [ABC 脚本](base/yosys.jsonl.abc_1.script) · [旧网表](base/after.v) |
| 重放、建索引、准备证据 | [阶段计时](base.progress.json) · [重放核对](base/validation.json) · [来源归档清单](base/manifest.json) · [函数库清单](proofs/manifest.json) |
| 新 RTL 差分与选区 | [新 RTL](inputs/new.v) · [前端脚本](incremental/work/new-frontend.ys) · [差分](incremental/difference.json) · [语句选区](incremental/statement-plan.json) · [替换计划](incremental/replacement-plan.json) |
| 局部综合与拼接 | [端口绑定](incremental/bindings.json) · [patch.il](incremental/patch.il) · [patch.v](incremental/patch.v) · [局部综合脚本](incremental/replacement/work/local-synth.ys) · [局部门网表](incremental/replacement/work/local.v) |
| 结果对照 | [增量网表](incremental/incremental.v) · [新版全量脚本](full.ys) · [新版全量网表](full/netlist.v) · [增量报告](incremental/report.json) · [ABC 等价结论](incremental/replacement/work/whole-equivalence/residual-concrete-cec.log) |

新版 RTL 到候选网表用时 **348.80 秒**，包含在线旧区域证明。新版普通全量综合用时 **505.81 秒**。生成后的验证另耗时 **1183.70 秒**。旧版建档耗时 7675.01 秒，其中插桩综合及写出占 997.95 秒，追加旧版证据准备另耗时 708.58 秒。[分项计时与实际命令](summary.json)

旧 RTL 来自 [EPFL arithmetic/hyp.v](https://github.com/lsils/benchmarks/blob/82d8cc6910419298e713a46644ed59fd3df53038/arithmetic/hyp.v)。新版是本实验构造的局部修改。原始脚本保留运行时的绝对路径和临时路径，复现时请使用新的输出目录。[实验说明](../../experiments/docs/hyp.md)

## 恢复完整运行目录

Git 收录 73 份原始文件。完整快照共 205 份原始文件，合计 21,142,351,924 字节，包括原始 Yosys 和 ABC 日志、前端表示、来源索引、各代函数证据库和验证中间文件。完整快照也包含 Git 收录的 73 份文件。

从同一份 GitHub Release 下载下列六个附件和两份校验清单到一个空目录。所有附件均以 `hyp-first-complete-20261206-091559-` 开头。

| 文件名后缀 | 内容 | 原始文件数 |
| --- | --- | ---: |
| `01-base.tar.xz` | 旧设计综合、原始日志、对照和重放结果 | 21 |
| `02-index.tar.xz.part-00` 和 `02-index.tar.xz.part-01` | SQLite 来源索引，依次拼接两卷后解压 | 1 |
| `03-proofs.tar.xz` | 证据库及检查点 | 73 |
| `04-incremental.tar.xz` | 增量生成、拼接及全部验证文件 | 89 |
| `05-inputs-full-reports.tar.xz` | 两版 RTL、新版全量综合网表及运行汇总 | 21 |

在下载目录中用 Bash 执行以下命令。解压需要约 20 GiB 空闲空间。先用 [RELEASE.SHA256SUMS](RELEASE.SHA256SUMS) 核对六个下载文件，再用 [SHA256SUMS](SHA256SUMS) 核对每一份原始文件。

```bash
set -euo pipefail
run=hyp-first-complete-20261206-091559
sha256sum -c RELEASE.SHA256SUMS
mkdir restored
for part in 01-base 03-proofs 04-incremental 05-inputs-full-reports; do
  tar -xJf "$run-$part.tar.xz" -C restored
done
cat "$run-02-index.tar.xz.part-00" "$run-02-index.tar.xz.part-01" |
  tar -xJf - -C restored
cd "restored/runs/$run"
sha256sum -c ../../../SHA256SUMS
```
