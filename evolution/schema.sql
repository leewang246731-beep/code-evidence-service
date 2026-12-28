-- ============================================================================
-- Code Evidence Service · 自进化系统数据表（只存映射关系，大文件在存储目录）
-- 账本层：本文件所有表都不存会话正文/产物内容——它们在 storage_root 目录里，
-- 由 manifest.json 清单 + sha256 寻址，evo_sample/evo_run 只登记指针与状态。
-- 两层不一致的处置只有一种：废弃移入 trash，重新累计（见 reconciler.py）。
-- ============================================================================

CREATE TABLE IF NOT EXISTS evo_sample (
  sample_id            VARCHAR(64)  PRIMARY KEY,          -- smp-<hash12>
  dir_rel              VARCHAR(512) NOT NULL,             -- 相对 storage_root 的目录
  manifest_sha256      CHAR(64)     NOT NULL,             -- manifest.json 字节哈希（内容寻址绑定）
  status               ENUM('pending','accepted','discarded') NOT NULL DEFAULT 'pending',
  task_segment_id      VARCHAR(128) NULL,                 -- 任务段标识（切分器产出）
  branch               VARCHAR(255) NULL,                 -- 涉及的分支（可空）
  dissatisfaction_level TINYINT NOT NULL DEFAULT 0,      -- 0=无 1=S2纠正性追问 2=S1显式否定
  consent              TINYINT(1) NOT NULL DEFAULT 0,     -- 用户同意入池
  created_at           DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at           DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  KEY idx_status_time (status, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS evo_run (
  run_id               VARCHAR(64)  PRIMARY KEY,          -- run-<hash12>
  dir_rel              VARCHAR(512) NOT NULL,
  snapshot_sha256      CHAR(64)     NOT NULL,             -- 冻结快照哈希（题库/策略指纹/预算）
  status               ENUM('created','running','completed','failed','cancelled') NOT NULL,
  rounds_used          INT NOT NULL DEFAULT 0,
  max_rounds           INT NOT NULL,
  stop_reason          VARCHAR(255) NULL,                 -- no_improvement_streak/budget/root_pool_exhausted/user_cancel/gate_rejected_max
  -- 审计字段（2026-12-28 增补；已有旧库请执行 evolution/migrations/2026-12-28-evo_run-audit.sql）
  baseline_sha256      CHAR(64)     NULL,                 -- 转正前基线策略指纹（evo_baseline.pointer_sha256）
  candidate_sha256     CHAR(64)     NULL,                 -- 本 run 转正采用的候选策略指纹（= evo_baseline.pointer_sha256）
  sop_sha256           CHAR(64)     NULL,                 -- SOP 增补文件哈希（无则 NULL）
  gate_verdict         VARCHAR(32)  NULL,                 -- 最近一次门禁结论（PASS / FAIL_* / INCONCLUSIVE）
  judge_mode           VARCHAR(16)  NULL,                 -- client / api（本轮判官执行方式快照）
  judge_model          VARCHAR(128) NULL,                 -- api 模式为模型名；client 模式记 client
  adopted_version      INT          NULL,                 -- 本 run 转正产生的 evo_baseline.version
  adopted_by           VARCHAR(16)  NULL,                 -- auto / human
  adopted_at           DATETIME     NULL,                 -- 转正时间（UTC）
  created_at           DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at           DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS evo_run_case (
  id                   BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  run_id               VARCHAR(64)  NOT NULL,
  round_no             INT NOT NULL,
  sample_id            VARCHAR(64)  NOT NULL,            -- 题目 = 样本（同源双保险：考场裸答+硬指标兜底）
  verdict              ENUM('improved','regressed','unchanged','invalid','not_evaluated') NOT NULL,
  baseline_score       DOUBLE NULL,
  candidate_score      DOUBLE NULL,
  dims_json            JSON NULL,                         -- 逐维度分 {dim:{score,rationale,hard:bool}}
  baseline_reply_rel   VARCHAR(512) NULL,                 -- 基线回复文件（相对 run 目录）
  candidate_reply_rel  VARCHAR(512) NULL,
  created_at           DATETIME DEFAULT CURRENT_TIMESTAMP,
  KEY idx_run_round (run_id, round_no),
  KEY idx_sample (sample_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS evo_baseline (
  id                   BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  version              INT NOT NULL,                      -- 基线版本号 v(n)
  policy_dir_rel       VARCHAR(512) NOT NULL,             -- 该版本策略四件套所在目录
  pointer_sha256       CHAR(64)     NOT NULL,             -- 四件套内容哈希（转正指纹）
  run_id               VARCHAR(64)  NULL,                 -- 由哪次 run 产出（v0 为 NULL=出厂）
  note                 VARCHAR(255) NULL,
  applied_at           DATETIME DEFAULT CURRENT_TIMESTAMP,
  KEY idx_version (version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS evo_rootcause (
  rc_id                VARCHAR(64)  PRIMARY KEY,          -- rc-<hash12>
  run_id               VARCHAR(64)  NOT NULL,
  cluster_id           VARCHAR(64)  NOT NULL,             -- 一个簇一个补丁
  category             VARCHAR(128) NOT NULL,             -- 根因类别（如 retrieval:oov_missing）
  summary              TEXT NOT NULL,
  priority             INT NOT NULL DEFAULT 100,          -- 数字越小越优先；每轮只取前 TOP5
  status               ENUM('queued','patched','exhausted','discarded') NOT NULL DEFAULT 'queued',
  sample_refs_json     JSON NULL,                         -- 支持样本映射（哪几条样本支持这条根因）
  created_at           DATETIME DEFAULT CURRENT_TIMESTAMP,
  KEY idx_run_prio (run_id, priority)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS evo_discard (
  id                   BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  kind                 ENUM('sample','run','orphan_dir','policy') NOT NULL,
  ref_id               VARCHAR(128) NULL,
  path_rel             VARCHAR(512) NULL,
  reason               VARCHAR(512) NOT NULL,
  discarded_at         DATETIME DEFAULT CURRENT_TIMESTAMP,
  KEY idx_time (discarded_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
