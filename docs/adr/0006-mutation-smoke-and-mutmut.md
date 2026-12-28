# ADR-0006: 变异测试冒烟（零依赖 mutation_smoke.py；mutmut 试跑失败记录）

- 日期：2026-12-28
- 状态：proposed（AI 起草；人工审阅后改 accepted）
- 参与者：AI 助手（ZCode）、仓库维护者（待审）
- 关联：`scripts/mutation_smoke.py`、`scripts/verify.mjs`（`--mutation`）、`evolution/test/conftest.py`

## 背景（Context）

`ai-code-governance-pack`（docs/03 §3.3）建议用**变异测试**检验测试质量：覆盖率是虚荣指标，"只执行不断言"的浅测试杀不死变异体。
2026-12-28 在本机（Windows 10/11 + Python 3.11）尝试用 **mutmut 3.10.0**（pip 安装成功）对 `evolution/lib/gate.py` 做变异：
`mutmut run --max-children 2` 与 `--max-children 1` 均报
`MutantGenerationWorkerDiedException: A worker process died unexpectedly`（Windows spawn 模式的 worker 崩溃，疑似环境问题，未深挖）。
另外本仓库测试的导入方式是 `sys.path.insert(0, EVO)`（`test_helpers` 顶层导入），pytest 从仓库根收集时会缺 `test_helpers`
（本次补了 `evolution/test/conftest.py`，pytest 也能跑；`unittest discover -t evolution/test` 本来就能跑）。

## 决策（Decision）

1. 新增 **零依赖**（仅标准库）的变异测试冒烟 `scripts/mutation_smoke.py`：
   - 8 个定点变异，针对 3 个安全阀模块（`gate.py` 3 个、`patch_apply.py` 3 个、`leak_check.py` 2 个）；
   - 每个变异：复制 `evolution/` 到临时目录 → 对目标文件做一处文本替换（old 必须恰好出现 1 次，否则报错）→
     在副本上运行针对性的 unittest 模块（`test_gate_v2` / `test_patch_apply` + `test_sop_guard` / `test_leak_check`）→
     测试失败 = KILLED，通过 = SURVIVED；
   - 先跑未变异副本的同一组测试作为基线（必须通过，避免把"测试本来就挂"误算成 KILLED）；
   - 全部 KILLED → exit 0；有 SURVIVED / ERROR → exit 1；支持 `--json <file>`。
2. `scripts/verify.mjs` 增加可选步骤 `--mutation`（默认不跑，保持 verify ~12s；开它约 17s）。CI 默认不启用。
3. 保留 mutmut 试跑记录（本 ADR）：Linux/macOS 上可继续用 mutmut；本脚本用于 Windows/内网离线复现。
4. 补 `evolution/test/conftest.py`（让 `pytest evolution/test` 也可运行；`unittest` 不受影响）。

## 备选方案（Alternatives）

| 方案 | 放弃原因 |
|---|---|
| 只用 mutmut 并把它写进 CI | 本机 worker 崩溃无法复现；CI windows runner 也未必稳定；依赖第三方 |
| 不补变异测试（只留覆盖率） | 安全阀测试需要验证"真的在断言"（如注入扫描、门限） |
| 追求高变异分数（全量） | 成本高；这里只做 8 个语义关键点的冒烟 |

## 结果（2026-12-28）

`python scripts/mutation_smoke.py` → **KILLED 8/8 · SURVIVED - · ERROR -**：
| id | 文件 | 变异 | 结果 |
|---|---|---|---|
| G1 | gate.py | `improved==0` 不再阻断 | KILLED |
| G2 | gate.py | 退化阈值放大到 -10 | KILLED |
| G3 | gate.py | 满意题修复增量门槛失效 | KILLED |
| P1 | patch_apply.py | SOP 注入扫描命中后仍放行 | KILLED |
| P2 | patch_apply.py | SOP 行数上限失效 | KILLED |
| P3 | patch_apply.py | domain_words 上限失效 | KILLED |
| L1 | leak_check.py | 括号注记不再归一 | KILLED |
| L2 | leak_check.py | 泄漏集合算成并集 | KILLED |

## 后果（Consequences）

- 正面：关键安全阀的测试有效性有可验证证据；任何平台离线可跑。
- 负面：8 个变异不是全量变异分数（仅冒烟）；mutmut 仍不可用于本机 Windows（原因未深挖）。

## 验证方式

`node scripts/verify.mjs --mutation` → 6/6 步通过（含 `mutation-smoke — KILLED 8/8`）。
