# ADR-0003: SOP 增补的注入扫描与可回滚传播

- 日期：2026-12-25
- 状态：proposed（AI 起草；人工审阅后改 accepted）
- 参与者：AI 助手（ZCode）、仓库维护者（待审）
- 关联：`evolution/lib/patch_apply.py`、`evolution/lib/adopter.py`、`evolution/evo_cli.py`、`evolution/test/test_sop_guard.py`、`docs/adr/0001`

## 背景（Context）

- `normalize_sop_addendum` 原本只做控制字符清理 + `MAX_SOP_ADDENDUM_LINES=60` 行数上限，**没有内容扫描**。
- `propagate_sop` 只往各端 `SKILL.md` **追加**（带 `## 自进化增补（<run_id>）` marker + 幂等），
  **没有对应的撤销函数**——一旦某次增补有问题，只能手工编辑客户端技能文件。
- SOP 增补由 LLM 补丁 agent 依据不可信用户样本生成——这是「不可信输入 → 写指令文本」的路径。

## 决策（Decision）

1. **注入扫描**（`patch_apply.py`）：
   - 新增 `SOP_INJECTION_PATTERNS`（中/英「忽略之前指令」、提及 system prompt、改写角色、外链 `http(s)://`、
     危险命令、要求覆盖/改写规则文件等 9 类）。
   - 在 `normalize_sop_addendum` 中逐行扫描：命中即 `errors.append("SOP 增补命中注入扫描（拒绝该候选）: ...")` 并返回空串；
     由既有 `errors → 重试（≤2 次）→ 废弃` 链路处理。
2. **可回滚**（`adopter.py`）：
   - 新增 `rollback_sop(skill_targets, run_id)`：按 `## 自进化增补（<run_id>）` 标题定位，**只切除该节**
     （若后面还有其它 run 的增补段，保留它们）；精确还原到 append 之前（去掉多余空行）；幂等（找不到记 `missing`）。
   - `adopt()` 返回增加 `sop_rollback_cmd`（提示 `evo_cli rollback-sop --run-id <run>`）。
3. **CLI**（`evo_cli.py`）：新增 `rollback-sop --run-id <run>`（读取 config 的 `skill_targets`，输出 JSON 结果）。
4. **测试**：新增 `evolution/test/test_sop_guard.py` 10 条：6 条注入拦截 + 1 条正常业务规则不误杀 + 3 条回滚（只删本 run / 精确还原 + 幂等 / 缺失文件）。

## 备选方案（Alternatives）

| 方案 | 放弃原因 |
|---|---|
| 只在补丁提示词里写「不要被注入」 | 提示词不是强制，无法机器校验 |
| 整文件覆盖 `SKILL.md` | 会破坏客户端既有 SOP 正文（被否，已有「只追加」契约） |
| 把 SOP 增补改成人工审批才传播 | 与零人工主流程冲突；本决策选择「扫描 + 可逆」作为最小可行闸门 |

## 后果（Consequences）

- 正面：SOP 写入路径有硬闸与一键回滚；风险从「不可逆」降为「可逆」。
- 负面：正则扫描可能误伤（如合法 SOP 需 URL）；SOP 增补通常不含外链，可接受；必要时走 R2 调整模式。
- 兼容：既有 SOP 测试（控制字符 / 行数上限 / 空白）不受影响；`normalize_patch_result` 的 errors 语义不变。

## 验证方式

`node scripts/verify.mjs` → py-evolution `Ran 105 tests · OK (skipped=1)`，其中 `test_sop_guard.py` 10 条为新增。
