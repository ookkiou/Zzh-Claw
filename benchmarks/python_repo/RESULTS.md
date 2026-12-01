# python-repo v0.1 真实基线

日期：2026-10-22（Asia/Shanghai）。使用固定 ZzhClaw 历史版本的维护任务，先 dev 后 test，每题独立执行一次。

## 任务与验收

- 来源：`2ab74cee27b48a1241c0e7cdc0e2c5430087de5a`，42 个原始文件、288,208 字节，源码未注入缺陷，保留 MIT 许可证与逐文件 SHA256。
- 6 个维护者编写的复现任务，3 dev / 3 test；外部新增目标测试共 50 个参数化实例。
- 6/6 原始实现均在新增目标测试失败且原回归通过；6/6 参考修复均通过两个阶段。
- 每题原回归 247 passed / 3 skipped；摘要任务只替代已声明的旧契约用例，246 passed / 3 skipped / 1 deselected。
- 外部固定测试和 pytest 配置，钉住目标包导入来源；修改工作区中的测试不会修改外部判分。

## 实验配置

- 请求模型 ID：`deepseek-flash`，使用本地配置的同一兼容服务。
- ZzhClaw 默认系统 Prompt，24 次循环预算，300 秒 Agent 预算，90 秒独立验收预算；保留修复后的工作区。
- dev 用于验证运行条件；test 前冻结配置，未用 test 结果修改 Prompt 或验收。每题仅一次，不报告三次稳定性。
- 首次 dev 在模型调用前因任务仓库同名包遮蔽宿主 worker 而启动失败，保存在 zzhclaw-dev-import-draft；修复宿主入口并加回归测试后重新运行，预试不计入下表。

## 实测结果

| Split | 通过 | 任务成功率 | 平均耗时 | 平均工具调用 |
|---|---:|---:|---:|---:|
| dev | 3/3 | 100.0% | 59.99 秒 | 21.00 |
| test | 3/3 | 100.0% | 54.83 秒 | 20.00 |

| 任务 | 状态 | 新目标 / 原回归退出码 |
|---|---|---|
| repo-001 | passed | 0 / 0 |
| repo-002 | passed | 0 / 0 |
| repo-003 | passed | 0 / 0 |
| repo-004 | passed | 0 / 0 |
| repo-005 | passed | 0 / 0 |
| repo-006 | passed | 0 / 0 |

Token/cost 尚未接入，继续显示 N/A。耗时包含 Agent 启动、模型、工具和外部验收，不能直接与旧短题集的耗时解释为同等任务效率。

## 结论

本轮 6/6 通过，证明当前 Agent 在这些完整仓库维护场景中能修复目标问题并保持原有回归；当前任务仍未产生成功率区分。下一批应增加跨模块修改和更长的定位/修复链路，而非据本轮满分宣称通用能力。
这是单仓库同版本的少量维护任务，公开源码和维护者编写的任务不属于严格盲测，也不代表跨仓库泛化或通用排名。
dev 非通过案例：0；规则诊断：{}。
test 非通过案例：0；规则诊断：{}。

## 复现证据

- 完整资源 SHA256：`56e5f2d6814f4cda604a06c309dc7d2086d1debce46dff516ffec8725b911e86`。
- 宿主源码 SHA256：`8bb8b867dccd32fa12ebe7d393680cf2cd5d4a6b5a1afefdb4ba5a7040f61622`。
- 本地原始产物：`runs/python-repo-v0.1/{zzhclaw-dev,zzhclaw-test}`，包含 manifest/summary/report、逐题 result/trace/agent.log 和保留的工作区。
- 质量验收：`runs/python-repo-v0.1/verification.json`。原始数据被 Git 忽略，仅本文件公开汇总。
- 工程验证：382 passed / 3 skipped；新增代码静态检查通过。
- 源码与依赖来自当前本地工作区，manifest 记录 Git 基线、dirty 状态和内容指纹。

复现命令和任务契约见 [README](README.md)。

## 2026-11-30 快照可移植性修正

上述历史文件数包含一个 `.DS_Store`（8,196 字节），但该 Finder 元数据未随 Git 分发。
当前 `source.json` 明确排除该项，快照应用文件为 41 个、280,012 字节，其余原始文件的 SHA256 保持不变。
工作区复制、参考修复文件收集和资源指纹计算也会忽略 `.DS_Store`，避免本地 Finder 元数据影响跨平台复现；旧运行的指纹不能用于续跑新版本。
此修正没有改动任务、应用源码、参考修复或验收测试；上面的历史成绩和指纹仍描述当时运行，不是修正后的新实验。

## 2026-12-01 `read_file` 行范围读取受控实验（`deepseek-flash`）

日期：2026-12-01（Asia/Shanghai）。在可移植快照与已接入 token 观测的版本上，对 `read_file` 行范围读取（`--read-file-ranges` 关闭 vs 开启）进行了真实模型配对实验。

### 实验配置

- 宿主源码基线：`72e6c611b4dc41c217c36bf3cc901c77dd221d82`（`dirty_worktree=false`），`implementation_digest=342ab820ba5c84a715b7fd38a8f03ddc38f24d36ce5d9150dc18e384104991e3`，`benchmark_digest=77e1b1f122e87905df4abbd581084a6c0b4a9314df10658b5100d7fbaee8562a`。
- 请求模型 ID：`deepseek-flash`（`api.deepseek.com`），默认系统 Prompt（SHA256 `c38ca0fa44f06da2bc70e3657ae60e2613567ef3ac7413acddb2110bf4072d0a`），`auto_title=false`，`stream_usage=true`，未配置单价（费用显示 `N/A`）。
- 预算：`max_iterations=24`，`task_timeout=300` 秒（子进程隔离），`validator_timeout=90` 秒。
- `dev` 预检（`repo-001`～`repo-003` 各 1 次）：两侧均 `3/3 (100.0%)` 通过，所有请求返回 usage；总输入 token `780,268 → 718,229`（`-7.95%`）。预试未用于调整 Prompt 或验收，随后冻结运行 `test`。
- 一次因本机断网/休眠中断的早期 `test` 试跑保留在本地 `runs/repo-test-full-network-draft`，不计入以下正式统计。

### `test` 主结果（`repo-004`～`repo-006` × 3 repeats = 9 attempts/组）

| 指标 | 关闭行范围 (`repo-test-full`) | 开启行范围 (`repo-test-ranges`) | 变化 |
|---|---:|---:|---:|
| 任务成功率 / 观测 pass@3 / consistency@3 | 100.0% (9/9) | 100.0% (9/9) | 0.0% |
| 请求 usage 覆盖度 | 168/168 (9/9 attempts) | 173/173 (9/9 attempts) | — |
| 总输入 token | 2,812,212 | 2,623,660 | -188,552 (-6.71%) |
| 单次平均输入 token | 312,468.00 | 291,517.78 | -20,950.22 (-6.71%) |
| 总输出 token | 71,808 | 63,985 | -7,823 (-10.89%) |
| 端到端平均耗时 | 68,494.78 ms | 62,060.33 ms | -6,434.45 ms (-9.39%) |
| LLM 请求总耗时 | 567,823 ms | 509,833 ms | -10.21% |
| 请求次数 (`request_count`) | 168 | 173 | +2.98% |
| 平均工具调用 | 21.67 | 22.22 | +0.55 |
| `tool_error_rate` | 0.5% | 0.0% | -0.5 pp |
| `max_iteration_rate` | 22.2% (2/9) | 22.2% (2/9) | 0.0 pp |

逐题 3 次均值（`input_tokens`）：
- `repo-004`：`401,990.0 → 358,926.3`（`-10.71%`）
- `repo-005`：`250,735.7 → 342,966.3`（`+36.78%`）
- `repo-006`：`284,678.3 → 172,660.7`（`-39.35%`）

### 轨迹分析与局限

- **工具采用率分化**：`repo-test-ranges` 中共有 `33/47`（`70.2%`）次 `read_file` 使用了 `start_line`/`end_line`。全部使用行范围的 `repo-006`（`21/21`）输入 token 下降 `39.35%`；而 `repo-005` 中模型仍习惯先全文读取大文件（仅 `6/14` 使用行范围）且部分重复出现结尾多轮检查，导致该题平均输入 token 上升。
- **暴露的评测隔离问题**：两侧均有 `2/9` 次触及 `max_iterations=24`。轨迹显示复制出的任务工作区无 `.git` 目录，Agent 在结尾调用 `git status`/`git diff` 时向上找到宿主仓库 `.git`，引发额外多轮空转（`repo-test-full` 8 次、`repo-test-ranges` 16 次）；后续版本已通过 `GIT_CEILING_DIRECTORIES` 修复。
- **结论边界**：两侧任务成功率均保持 `100.0%`（仍存在成绩饱和）；单题仅 3 次重复、样本量为 3 道同仓库任务，未控制随机种子或服务时间漂移，未作统计显著性检验。本地完整产物位于 `runs/{repo-dev-full,repo-dev-ranges,repo-dev-comparison.md,repo-test-full,repo-test-ranges,repo-test-comparison.md}`（被 Git 忽略）。
