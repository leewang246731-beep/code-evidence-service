# ADR-0002: 统一验证入口 `scripts/verify.mjs` 与测试入库

- 日期：2026-12-25
- 状态：proposed（AI 起草；人工审阅后改 accepted）
- 参与者：AI 助手（ZCode）、仓库维护者（待审）
- 关联：`scripts/verify.mjs`、`docs/ci/verify.workflow.yml`（CI 模板）、`README.md`、`README.zh-CN.md`、`service/test/`

## 背景（Context）

- `docs/ARCHITECTURE.zh-CN.md` §18.2 记录「JS 单元 + 集成 **216/216** 通过」，但 `git ls-files` 里**没有任何 JS 测试文件**
  与 `package.json`（全历史 `git log --all --name-only` 中也从未出现过）；README 里没有「怎么跑测试」的命令。
- Python 单测在仓库内（`evolution/test/` 10 文件、`service/rag/test_*.py` 3 文件），但没有统一入口；
  且 `evolution/test` 必须用 `-t evolution/test` 发现（`test_helpers` 是顶层导入），否则 2 个 ImportError。
- 外部贡献者 / 新一轮会话无法复现「测试通过」这一说法。

## 决策（Decision）

1. 新增**唯一总入口** `node scripts/verify.mjs`（零依赖，Node ESM）：
   1. `js-syntax`：全部 `.js/.mjs/.cjs` 的 `node --check`；
   2. `js-tests`：仓内 `*.test.{js,mjs,cjs}` → `node --test <files>`；
   3. `py-evolution`：`python -m unittest discover -s evolution/test -t evolution/test`；
   4. `py-rag`：`python -m unittest discover -s service/rag -t service/rag -p "test_*.py"`；
   5. `secret-scan`：`node scripts/secret-scan.mjs`。
   - 支持 `--out <file>`（存报告）、`--python <exe>` / 环境变量 `VERIFY_PYTHON`；
   - Python 解释器探测：Windows 依次 `py -3.11` → `py -3` → `python` → `python3`（探测 `-c "import sys;print(version)"` exit 0 才用，排除 Windows 应用商店占位符）。
2. 新增 **JS 冒烟测试** `service/test/queue.test.js`（并发上限 / 不丢任务 / 异常不阻塞 / 非法 concurrency）与
   `service/test/srcloc.test.js`（isSourceFile / scanDefs / verifySymbolLines 的 lineVerified + lineCorrected）共 6 条。
3. 新增 CI 模板 `docs/ci/verify.workflow.yml`（`windows-latest`，node 24，python 3.11；产物 `verify-report.txt`）——复制到 `.github/workflows/verify.yml` 即启用（本次推送所用 token 无 `workflow` scope，故以模板入库）。
4. README（英文 + 中文）加 **Verify / 验证** 小节；`AGENTS.md` §2 规定「只认 verify 一个总入口」。
5. 不改既有 Python 测试的发现语义。

## 备选方案（Alternatives）

| 方案 | 放弃原因 |
|---|---|
| 只写文档说明各人自己跑 | 不可机器门禁、仍不可复现 |
| 引入 Jest / 大型测试框架 | 与仓库「零运行时依赖」定位冲突；node:test 足够 |
| 把 216 条 JS 测试重写一遍 | 无从得知原测试内容；本次只补最小冒烟并如实标注缺口 |

## 后果（Consequences）

- 正面：一键可复现；CI 门禁可用；JS 层有最小回归网（6 条）。
- 负面：js-tests 仅 6 条，远少于 §18.2 声称的 216；§18.2 文档待同步（本次未改大文档，已在 HANDOFF 遗留）。

## 验证方式

`node scripts/verify.mjs` → 5/5 通过（见 `CHANGELOG.md` 2026-12-25 条）。
