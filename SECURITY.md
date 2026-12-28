# Security Policy — Code Evidence Service

## 范围（Scope）

本仓库是**本地只读代码证据服务**：9999 守护进程（Node）+ 9998 RAG（Python）+ MCP 服务器 + 可选自进化内环（默认关闭）。

## 安全模型（摘要）

详见 `README.zh-CN.md` 「安全模型」一节。

- **严格只读**：git 白名单（fetch / rev-parse / merge --ff-only / checkout --detach / diff / grep），
  永不 push / reset / clean；工作区有本地改动会跳过同步（保护 WIP）。
- **只绑回环**：拒绝绑定非 `127.0.0.1`；DNS 重绑定 / 跨站 Origin 校验；写接口拒绝浏览器页面发起。
- **密钥不进配置**：配置文件只有 `${VAR}` 占位符；真实值在 `secrets.env`（已 git-ignore）；`/status` 只报来源不报值。
- **分支必须显式**：缺 `branch` → 400；未知 → 404；绝不静默选分支。
- **失败 ≠ 空**：409（索引构建中）/ 503（语料加载中）/ 502（上游故障）与 404（真没有）语义分明。
- **自进化（默认关闭）**：只动策略层（`rag_policy.json` / `domain_words.txt` / `sop_addendum`），引擎代码永不进进化范围；
  补丁走 schema 白名单 + 注入扫描 + 门禁 v2（holdout / 回归零容忍 / borderline 容忍带）；
  转正唯一入口（备份 → 替换 → 重启 → `/rag/health` 验收 → 失败自动回滚）；
  SOP 增补只追加、可回滚（`evo_cli rollback-sop --run-id <run>`）。

## 报告漏洞（Reporting a Vulnerability）

- **请不要**在公开 issue 中贴漏洞细节、密钥或利用代码。
- 优先使用 GitHub 的私密漏洞报告：仓库 **Security** 标签页 → **Report a vulnerability**（GitHub Security Advisories）。
- 报告请附：影响范围、复现步骤、受影响版本/commit、可能的修复方向（可选）。

## 密钥与凭据

- `node scripts/secret-scan.mjs` 在每次 `node scripts/verify.mjs` 中运行：禁止个人路径、内部名、内网地址、硬编码凭据入库。
- `service/secrets.env` / `config/*.env` 永不入库，只保留 `*.example` 占位符。
- 一旦密钥泄露：按「已泄露」处理——**立即轮换**，而不是只删 commit。

## 受保护路径

见 `CHANGE-POLICY.md` §1 的 R2 列表（自进化安全阀、策略、SKILL.md、安装器、门禁与测试等）。

## 依赖与供应链

- 外部依赖与许可边界见 `THIRD-PARTY-NOTICES.md`（例如 GitNexus 为 PolyForm Noncommercial）；
- 新增依赖属于 R2 变更（需在方案里写明来源、许可、版本锁定）。
