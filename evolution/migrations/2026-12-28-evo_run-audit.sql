-- 迁移：给已存在的 evo_run 增加审计字段（2026-12-28）
-- 新库直接执行 evolution/schema.sql 即可（已包含这些列）；只有 2026-12-28 之前建过的旧库需要执行本文件。
-- 幂等提示：MySQL 8 不支持 ADD COLUMN IF NOT EXISTS；若某列已存在会报 Duplicate column，可忽略该列继续。

ALTER TABLE evo_run
  ADD COLUMN baseline_sha256  CHAR(64)     NULL COMMENT '转正前基线策略指纹',
  ADD COLUMN candidate_sha256 CHAR(64)     NULL COMMENT '本 run 转正采用的候选策略指纹',
  ADD COLUMN sop_sha256       CHAR(64)     NULL COMMENT 'SOP 增补文件哈希（无则 NULL）',
  ADD COLUMN gate_verdict     VARCHAR(32)  NULL COMMENT '最近一次门禁结论（PASS / FAIL_* / INCONCLUSIVE）',
  ADD COLUMN judge_mode       VARCHAR(16)  NULL COMMENT 'client / api',
  ADD COLUMN judge_model      VARCHAR(128) NULL COMMENT 'api 模式为模型名；client 模式记 client',
  ADD COLUMN adopted_version  INT          NULL COMMENT '转正产生的 evo_baseline.version',
  ADD COLUMN adopted_by       VARCHAR(16)  NULL COMMENT 'auto / human',
  ADD COLUMN adopted_at       DATETIME     NULL COMMENT '转正时间（UTC）';
