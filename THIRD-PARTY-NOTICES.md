# Third-Party Notices / 第三方组件声明

本仓库自身代码以 **AGPL-3.0-or-later** 发布（见 [LICENSE](./LICENSE)）。
本仓库**不包含、不分发、不修改**下列任何第三方项目的代码——它们全部由使用者从各自官方渠道自行安装，遵循其自身许可证。

## 运行时依赖的外部程序

| 组件 | 许可证 | 获取方式 | 与本仓库的关系 |
|---|---|---|---|
| **GitNexus CLI** (`npm:gitnexus@1.6.12`) | **PolyForm Noncommercial 1.0.0** | 用户自行 `npm install -g gitnexus` | 以**独立子进程**方式调用的外部工具。本仓库不含其任何代码；仓库声明的关系仅为「通过其 CLI 接口与 MCP 接口调用」。**PolyForm Noncommercial 仅允许非商业用途；如需商业用途，须取得 GitNexus 作者（abhigyanpatwari/GitNexus）授权，或替换为你自有许可的同类引擎**（守护进程只依赖其 CLI 子进程接口，可替换） |
| rea（npm `rea-agents`，可选） | MIT | 用户自行 npm 安装 | 产物侧证据 provider（可选端点 `/artifact` `/binary` 的后端） |
| Ghidra（可选，rea 的后端） | Apache-2.0 | 用户自行下载 | 同上，独立外部程序 |
| Node.js / Python / Git / MySQL | 各自的开源许可 | 各官方渠道 | 运行环境 |

## Python 依赖（`service/rag/requirements.txt`，pip 从公网安装）

| 包 | 许可证 |
|---|---|
| jieba | MIT |
| rank-bm25 | MIT |
| chromadb | Apache-2.0 |
| pymysql | MIT |
| pypdf | BSD-3-Clause |
| python-docx | MIT |
| numpy | BSD-3-Clause |

## 合规要点

1. **本仓库 = 集成层**：守护进程（`daemon.js` + `lib/`）、RAG 检索服务（`rag/`）、Skill SOP、MCP 封装、安装器——全部为本仓库原创代码，AGPL-3.0。
2. **外部依赖零内嵌**：GitNexus / rea / Ghidra 的代码不在本仓库、不在发布产物中；安装器只是把官方安装命令代跑一遍。
3. **整体商用提示**：本仓库 AGPL 允许商用，但整条链路里的 GitNexus 是 PolyForm Noncommercial——**非商业复刻与学习完全自由；若整栈商用，需向 GitNexus 作者获取授权，或按 `docs/ARCHITECTURE.zh-CN.md` §3.3 的接口说明替换引擎**。
4. 各第三方项目的许可证以**其官方仓库当前版本**为准，本文件仅为参考摘要。
