---
name: gitnexus-deep-analysis
description: 【已建索引的代码项目必用】代码 bug 定位、调用链、影响面、跨分支合并审查时，先查本机证据服务 /evidence（代码图谱 + 中文检索双路）；含「大白话」通俗版规则与只读约束。
---

# GitNexus 深度剖析 SOP

> 由安装器（install/install.mjs）安装到你的 AI 客户端技能目录。SOP 的判定规则是通用的；第 0 节的占位符映射表需要替换成你自己的分支/工作区/别名（安装向导写入的 daemon/branches.json 就是这张表的机器可读版本，两边保持一致即可）。

## 0. 占位符映射（使用前先替换）

| 占位符 | 含义 | 示例位置 |
|---|---|---|
| `<BRANCH_A>` … `<BRANCH_G>` | 远端分支名 | 表格「分支」列 |
| `<WORKTREE_A>` … `<WORKTREE_G>` | 各分支专用索引工作区（只读） | 表格「索引工作区」列 |
| `<ALIAS_A>` … `<ALIAS_G>` | 索引别名（`/rag/*` 的 `repo` 参数） | 表格「索引别名」列 |
| `<PROJECT>` | 代码仓库名 | 描述与说明 |
| `<DAEMON_HOME>` | 证据服务安装目录 | 领域词典路径 |
| `<REA_SAMPLES_DIR>` | 产物分析白名单目录（`/artifact` `/binary` 可用的绝对路径根） | 第 4 节产物行 |

示例映射（按你的实际环境填写）：

```text
<BRANCH_A>   = feature/xxx-console
<WORKTREE_A> = D:\index-worktrees\xxx-console
<ALIAS_A>    = proj_xxx_console
```

---

## 1. 什么时候用

用户的问题涉及下面任一**已建索引**的项目/分支（说了分支名、路径、或提到对应业务概念）时，**必须**走本 SOP：

| 分支 | 索引工作区（取源码、算相对路径的根） | 索引别名（`/rag/*` 的 `repo`） |
|---|---|---|
| `<BRANCH_A>` | `<WORKTREE_A>` | `<ALIAS_A>` |
| `<BRANCH_B>` | `<WORKTREE_B>` | `<ALIAS_B>` |
| `<BRANCH_C>` | `<WORKTREE_C>` | `<ALIAS_C>` |
| `<BRANCH_D>` | `<WORKTREE_D>` | `<ALIAS_D>` |
| `<BRANCH_E>`（另一项目 `<PROJECT>`） | `<WORKTREE_E>` | `<ALIAS_E>` |
| `<BRANCH_F>`（`<PROJECT>` 另一功能分支） | `<WORKTREE_F>` | `<ALIAS_F>` |
| `<BRANCH_G>`（`<PROJECT>` 另一功能分支） | `<WORKTREE_G>` | `<ALIAS_G>` |

> 行数按你自己的分支数增减即可（本 SOP 参考部署为 7 个分支）。

- GitNexus MCP 的 `repo` 参数用第 2 列的绝对路径；`/rag/*` 的 `repo` 用第 3 列别名。
- **这些目录是守护进程维护的索引工作区**，只用来读和取证，**不要在里面改代码**：守护进程发现已跟踪文件被改会跳过同步，改动也不会进索引。用户让你改代码时，去他真正的开发目录做，改完让他自己提交推送，约 1 分钟后索引自动跟上。
- 用户没说分支、且从上下文也判断不出：**先问一句是哪个分支**，不要猜，也不要省略 `branch`（服务会直接 400，不会静默默认）。
- 不在表里的分支/项目（包括本地的临时合并 worktree）：如实告诉用户「这个分支还没建索引，查不到」，不要拿别的分支的行号顶替。

### 多子智能体（触发词）

- 仅当用户**本轮**消息里出现连续的四个字「多子智能体」时触发：分析任务必须 **fan-out 多个子智能体**，按轴并行分工（功能正确性 / 调用链与影响面 / 文档与中文检索 / 变更与边界 / 性能与安全，至少 3 轴），各自取证后汇总，**再派一轮 code-review 复核**（核对行号、证据链、结论与实现是否一致）。
- 没出现「多子智能体」四个字时，**不要**默认 fan-out 多子智能体，按单线程标准流程走（见第 4 节）。
- 子智能体只发 GET（对 9998 绝不发 POST/PUT），不读不打印密钥文件，不重启服务、不触发同步。

## 2. 铁律

1. **只读**。不得修改/提交/切换/推送/清理任何分支；不调用 `mcp__gitnexus__rename`；不运行 `gitnexus analyze`；不要调用 `POST /sync`、`POST /reindex`、`POST /rag/ingest`（索引由守护进程自动同步）；`/profile` 默认关闭，不要用。
2. **`branch` 必填**，每个请求都带。
3. **分析从 `GET /evidence?branch=<分支>&q=<查询词>` 开始**（`GET /status` 只是查状态，不算分析）。它一次返回两路证据：`code[]`（GitNexus 符号）、`docs[]`（RAG 命中的中文文档/注释，带 `file:line` 和 `kind`）、`deep[]`（前几个符号的**完整源码 + 调用方/被调方**，带行号）、`files[]`（按文件聚合）。不要跳过它直接只调 `/query` 或只调 `/rag/search`——只走一路就是丢证据。
4. **查询词要改写**。run id / 单据号（如 `run-8b1fc7586899`）不是代码检索键——直接查只会返回名字里含 run 的符号。改写成业务概念词（「轮次 测评阶段 门禁」「round evaluation gate」），**中文、英文各查一次**。结果为空或全是噪声时换词重试，最多 3 次，然后如实说明。业务里的生造词照原样写即可（「续跑」「执行闸」「去重」「自进化」这类分词器不认识的词，服务会回语料反查拼回整词）；维护者维护了一份领域词典 `<DAEMON_HOME>/rag/domain_words.txt`（加词/修正后重启检索服务生效），覆盖分词器拼不回来的情况。
5. **先看 `rag.status`，再解读 `docs[]`**。`ok` 且 `docs` 为空 = 语料里确实没有相关中文内容；`loading`（语料加载中）/ `unreachable`（检索服务没起）/ `error` 时 `docs` 为空**不代表没有**——等 1~2 分钟后**用同一条查询**重试，不要换词、不要下「没有」的结论。`rag.stale=true` = RAG 基线落后于分支 HEAD，最新提交里的中文注释/文档可能还没进库，回答里要说明。返回的 `docs` 已经过相关度过滤（只撞了通用词、或只靠低向量相似度的候选不会出现）；空结果带 `rag.note`：提示「查询词里没有可用于检索的词」→ 换成具体业务词（术语、功能名、报错文案、函数名）再查；提示「没有足够相关的结果」→ 通常就是语料里没有。
6. **行号可信，但要看标记**。返回的起始行都按磁盘源码核对过，结束行一律取自源码扫描（不是索引里的旧值）：
   - `lineVerified` = 起始行与源码一致；`lineCorrected` = 索引里的旧位置被修正过；
   - `lineAmbiguous` = 同一文件里同名定义不止一处（多个类都有 `run`），位置需人工确认；
   - `lineUnverified` = **这个位置没有核对过**：源码扫描没认出这种定义写法（或源码里找不到这个名字），行号原样来自索引——引用时要自己打开文件确认；
   - `lineFormFallback` = GitNexus 把它标成函数，但源码里是同名的常量（`computed(...)` / `ref(...)` 这类），已按常量所在行定位；
     索引行本来就对时标记是 `lineVerified` + `lineFormFallback`（`lineCorrected` 只在行号真的变了时才出现）。
   准确度：Python 的起止行按签名和缩进算，可靠；JS/TS 的结束行按「语句在哪里结束」判断，常见写法（箭头函数、链式调用、多行模板串）都处理过，个别少见写法仍可能有出入——**引用大段范围前先扫一眼文件**。
   `deep[].content` 直接读自磁盘源码（`contentSource=disk`，保留真实换行）；`contentTruncated=true` 表示被截断，精确引用请直接读文件的 `line-endLine`。`docs[].kind`：`comment`/`docstring`/`text` 行号是源码/文档的真实行；`pdf`/`docx` 的行号是文档内的抽取序号（引用时写「[第N页]」或「段落 N」）。
7. **每条结论都写位置**：`<分支> 的 <相对路径>:<行>`（多行写 `<起>-<止>`）。路径用项目根相对路径 + 正斜杠；不给机器绝对路径，不只给文件名。
8. **运行时事实不在代码索引里**。代码能回答「按逻辑有哪些情况会跳过某阶段」，不能回答「这一次具体停在哪」。要后者，请用户给日志，或对截图走第 4 节的图片流程。
9. 不确定就明说，`未找到` 也是有效结论。

## 3. 两种回答形式

- **默认（全面有深度）**：完整、结构化、带证据链与影响面。
- **通俗版**：仅当用户**本轮**消息里出现连续的三个字「大白话」时触发（「不要大白话」不触发；多轮对话不延续，除非本轮再次出现；既要求大白话又要求详细 → 先大白话再详细）。
- **两种都必须带位置**。通俗版可以用一句话解释这个位置是干嘛的，但「分支 + 相对路径:行号」不能省。

## 4. 工具（都是 `http://127.0.0.1:9999` 上的只读 HTTP）

调用方式：`curl -s -G --data-urlencode "branch=<分支>" --data-urlencode "q=<词>" http://127.0.0.1:9999/evidence`（中文参数用 `--data-urlencode`；`/evidence` 可能要 5~30 秒，超时给够）。

| 端点 | 用途 | 关键参数 / 返回 |
|---|---|---|
| `GET /status` | 各分支的索引新鲜度（`remoteCommit`/`worktreeHead`/`indexedCommit`、`needsSync`、`analyzing`、`syncing`）+ `rag.repos[]`（每个分支的 RAG `baseline`/`head`/`stale`/`chunks`）+ `queue`（`current`/`running`/`concurrency`/`pending`，看分析队列是否忙/堵）+ `providers.rea`（产物分析通道是否可用）+ `config`（向量模型/维度、密钥来源 `env`/`file`，不带值）。**判断 RAG 是否跟上分支看 `stale` / `baseline` / `head`**；`ingest.status` 只在守护进程启动后发生过摄取时才有值，是 `null` 不代表有问题 | — |
| `GET /evidence` | **首选入口**：GitNexus + RAG 双路 + 源码下钻 | `branch`、`q`；返回 `code`/`docs`/`deep`/`files`/`rag`（`status`/`baseline`/`head`/`stale`/`note`）/**`provenance`**（`indexedCommit`/`worktreeHead`/`ragBaseline`/`ragStale`/`indexBuiltAt`，引用结论时带上 `indexedCommit`）/`notes`；`code.definitions[]` 和经符号下钻的 `deep[]` 项带 `uid`（`processSymbols` / `viaDoc` 项不带）；`deep[]` 每项带 `callers`/`callees`（各带 `isTest`，`callersTotal`/`calleesTotal` 是完整条数，超 8 条只列前 8）、`importers`/`importersTotal`（谁 import 了它，非调用方）、`viaDoc`（由 docs 命中文件下钻的所在定义） |
| `GET /context` | 单符号下钻：完整源码 + 调用方/被调方（带行号） | `branch`、`name`、可选 `file`（同名歧义时指定文件；相对 / 绝对路径 / 只写文件名都行）；`name` 支持「类名.成员名」点号写法（如 `EvolutionRoundWorkflow.run`，自动解析成 类 → 成员 uid 再精确查，命中带 `resolvedVia=class-method`/`className`，解析失败带 `className`/`methodName` 的对症 404）；带 `file` 却返回了别的文件里的同名符号时，响应里有 `fileHintIgnored: true`——使用前核对 `filePath` |
| `GET /query` | 混合检索（中文自动走 RAG，英文走 GitNexus） | `branch`、`q` |
| `GET /grep` | **逐字精确检索代码文本**（报错文案、枚举值、日志格式串都在代码里，符号检索和文档检索都覆盖不到） | `branch`、`q`、可选 `path`（限定目录） |
| `POST /runtime` | 日志/堆栈的「文件:行号」→ 精确函数 + 该文件近期提交 | body `{branch, log}`；只认带「文件:行号」的帧，最多 20 帧（超出带 `framesTruncated`）；超过 5MB 回 413 |
| `GET /impact` | 两个提交间的 diff 变更行 → 被改的函数 | `branch`、`base`（不给默认 `origin/dev`；给 `origin/<目标分支>` 看合并影响）、`offset`/`limit`（分页）；返回里带 `head`（结果对应的提交）、`totalSymbols`（完整去重总数，翻页到 offset≥totalSymbols 即拿全，不设符号总数上限） |
| `GET /coupling` | 历史上总一起改的文件 / 热点 / 作者 | `branch`、可选 `file` |
| `GET /layering` | 分层违规（规则只对已配置的项目有意义） | `branch` |
| `GET /merge-risk` | **跨分支合并风险评估**：两个已索引分支的改动交集 + 冲突预判 + `merge-tree` 真实冲突 + 冲突符号的调用方（只读 git，不碰分支） | `branch`、`branch2`（须同一仓库）；返回 `mergeBase`、`bases[]`（merge-base + `origin/dev` 两个基准都分析）、`mergeTree.conflicts`（git 权威冲突清单）、`conflictDetails[]`（每项带 `aRanges`/`bRanges` 两侧改动行号区间 + `aDiff`/`bDiff` 两侧改动文本 + `conflictBlock` 模拟合并的冲突块 `<<<<<<<` 标记 + `symbols` 冲突符号） |
| `GET /private-leak` | 私有符号反向依赖：`_` 前缀符号被**别的文件**调用（`__all__` 白名单豁免） | `branch`；返回 `violations[]`（privateSymbol/definedIn/callers[]，带 isTest 分类 realLeaks/testOnlyCallers/definedInTest，每条带 `profile`）、`byProfile`（按 `app/profiles/<名字>` 聚合，其余 core）、`exempted` |
| `GET /hotspots` | 疑似性能热点（文件级，churn×体积，只是「猜」） | `branch` |
| `POST /review` | 审查证据包：diff + 变更行命中的符号（**不调用模型**，由你审） | body `{branch, base?}`；返回里带 `head` |
| `POST /review/validate` | **写完结论后复核行号**：逐条核对 findings 的 file/line 是否落在真实变更行上，不对的给出最近的变更行 | body `{branch, base?, head, findings[]}`；带上 `/review` 返回的 `head`，分支被快进后回 409 |
| `GET /rag/search` | 中文文档/注释/PDF/DOCX 检索 | `repo`=别名、`q`、`top_k`、`mode=hybrid\|exact`；返回 `terms`（实际用的检索词）、`freshness`，每条的 `matchedTerms`/`exact`；空结果看 `note` |
| `GET /rag/state` | RAG 每个仓库的增量基线与摄取状态 | — |
| `GET /glossary` / `POST /glossary` | 业务术语表（查 / 回写） | `q` / body `{term, aliases, anchors[]}` |
| `GET /artifact` | **产物侧证据**（静态）：dist/安装包/目录的逐文件 sha256、大小、类型、`evidenceId` | `branch`、`path`（相对工作区，或 `<REA_SAMPLES_DIR>` 白名单内绝对路径）；约 2–3 秒，按 mtime 缓存 |
| `POST /binary` | **产物侧证据**（Ghidra）：`action=overview\|procedures\|decompile\|xrefs`，`procedure` 为函数名或地址 | body `{branch,path,action,procedure?}`；约 20 秒/次，缓存 10 分钟；返回 `evidenceId` + provider 版本。深度反编译需要部署 Ghidra 12.x（见 DEPLOY.md §8a），未部署时静态类工具仍可用 |

**状态码**（错误响应体都有 `error` 字段，先看它再下结论）：400 参数错 · 404 分支/符号不存在（`/context` 的 404 才是「符号真没有」）· 409 还没有索引 / **正在重建索引** / **分支工作区正在更新** / 复核时 HEAD 已前进（都是「稍后用同一条请求重试」，不用你做任何事）· 413 请求体超过 5MB · 502 GitNexus 或 RAG **调用失败——不是「没查到」**，稍后重试 · 503 RAG 语料正在加载（等 1~2 分钟重试同一条查询）· 504 RAG 超时。

## 5. 标准流程（一条主线）

1. `GET /status` → 确认分支的 `indexedCommit` 与 `worktreeHead` 一致；`analyzing=true` 就等会再查；顺带看 `rag.repos[]` 里该分支是否 `stale`。
2. `GET /evidence`（查询词按铁律 4 改写，中英各一次）→ 先看 `rag.status`（铁律 5），再看 `deep[]`（源码 + 调用链）和 `files[]`（同一文件既有 `code` 又有 `docs` 的最值得先看）。
3. 按问题类型继续：
   - **有堆栈/日志行** → `POST /runtime`，拿精确函数，再 `GET /context` 看调用方。日志超过 5MB 时只贴报错附近的片段（最后几百行 + 第一处 Traceback）。
   - **要源码/调用链** → `GET /context?name=`；返回 `status=ambiguous` 时带 `file=` 或把 `candidates[].uid` 当 `name`；404 = 确实没有这个符号；502 = 索引暂时查不了，稍后重试。
   - **这次改了什么 / 合并影响** → `GET /impact?base=origin/<目标分支>`；`symbolsTruncated=true`（被改函数超过上限）或 `filesSkipped>0`（有文件超出扫描上限）时，说明结果不全，改用 GitNexus MCP 的 `detect_changes`（`scope=compare`、`base_ref=origin/<目标分支>`、`repo=<索引工作区绝对路径>`）。
   - **是否漏改 / 哪些文件要一起改** → `GET /coupling?file=`；耦合文件没跟着改 = 疑似漏改。
   - **是否越界** → `GET /layering`。
   - **慢** → `GET /hotspots` 只能给「疑似」，要真证据需用户自己 profile。
   - **合并前审查** → `POST /review` 拿证据包，**你用自己的模型审** diff，输出 `findings[]`（severity/category/file/line/symbol/issue/suggestion）；每条 finding 的 `file` 必须在证据包的 `files` 里、`line` 必须是该文件真实的变更行（在 `changedLines[file]` 里；`changedSymbols` 是用来对照「这行改在哪个函数里」的），编出来的行号一律丢弃；`diffTruncated=true` 时说明有文件没看全。**写完后 `POST /review/validate` 复核**（带上证据包返回的 `head`）：返回 `ok: false` 的条目必须丢弃或按 `nearestChangedLines` 改对，才能写进结论；回 409 说明分支在这期间被更新了，重新 `/review` 取证据再复核。
   - **找精确文案** → 代码里的报错文案 / 枚举值 / 日志串用 `GET /grep?branch=<分支>&q=<原文>`（逐字匹配，返回 `相对路径:行号:该行内容`）；文档/注释里的原文用 `GET /rag/search?repo=<别名>&q=<原文>&mode=exact`。RAG 返回 `count: 0` 且 `rag.status=ok` 时，就是语料里确实没有——不要拿低分结果凑答案。
   - **业务术语 → 代码** → `GET /glossary?q=`；命中就用 `anchors` 再 `GET /context` 展开；术语表为空时先用 `/evidence` 找到，**经用户确认后**再 `POST /glossary` 回写。
   - **跨分支对比** → 在两个分支上各跑一次 `/evidence`，分别引用各自的行号，**不要跨分支混用行号**。
   - **图片/截图** → 先用你的视觉模型把图转成文字；图里是堆栈就走 `/runtime`，是业务描述/报错文案就走 `/evidence`（或 `mode=exact`）。**转完必须继续检索，不能停在转文字。**
   - **仓库里的 PDF/DOCX** → 已进 RAG（`kind=pdf/docx`），`/evidence` 能直接命中；要上下文再自己读文件。
   - **仓库里的 xlsx/pptx、图片** → 没进 RAG（不解析），直接用对应工具读文件。
   - **用户投喂的文件**（md/txt/pdf/docx/日志，不在仓库里）→ 直接读文件；里面有堆栈就走 `/runtime`，有业务描述就提炼关键词走 `/evidence`。引用时写清来源：用户文件写「<文件名>:<行/段>」，代码写「分支 + 相对路径:行号」。
4. 回答前把每条位置对一遍标记（铁律 6），再按第 6 节输出。

**不要用**：`mcp__gitnexus__explain`、`mcp__gitnexus__pdg_query`（这类索引没有 PDG 层，调用只会得到「no PDG layer」并提示你去重建索引——不要照做）。

## 6. 输出格式

**深度版（默认）**——每一行结论/证据/影响/建议都带「分支 + 相对路径:行号」：

```
【结论】<一句话根因/答案>（位置：<分支> 的 <相对路径>:<行>）
【证据】
  - [图]   <分支> 的 <相对路径>:<起>-<止>  符号 <名>  ← 调用方 <名>（<相对路径>:<行>）
  - [文档] <分支> 的 <相对路径>:<行>  （<kind>：<comment|docstring|text|pdf|docx>）
  - [运行] <分支> 的 <相对路径>:<行>  函数 <名>
  - [变更] <commit> <日期> <作者> <标题>（<相对路径>:<行>）
  - [架构]/[性能]/[审查] …同样带位置
【影响面】受影响的调用方/上游，最多 5 个，每个带 <分支> + <相对路径>:<行>
【建议】最小改动方案（要改的 <分支> + <相对路径>:<行>）；是否触碰架构边界
【置信度】高/中/低 + 还缺什么证据（如：缺运行日志，无法确定具体是哪一轮）
```

**通俗版（触发「大白话」时）**：

```
【一句话】这事到底怎么了（大白话）
【为什么】用生活化的比喻讲根因
【位置】<分支> 的 <相对路径>:<行>（用一句大白话说明这里是干嘛的）
【影响】会影响谁、多严重（涉及的其他位置也写 <分支> + <相对路径>:<行>）
【怎么办】建议怎么修（一句话能懂 + 要改的 <分支> + <相对路径>:<行>）
```

**禁止**：只给文件名不给行号；只给建议不给证据；用绝对路径代替项目相对路径；跨分支引用行号；把「未找到」或「服务暂时不可用」说成「应该是」；编造行号。

## 7. 已知边界

- 索引只含**已推送到 origin 的提交**：本地未提交/未推送的改动查不到，回答时要说明。
- `/evidence` 一次要跑多个子进程，可能 5~30 秒；RAG 正在增量重建时更慢。
- 纯英文的文档/注释不进 RAG（走 GitNexus）；中文走 RAG。
- GitNexus 对中文检索弱（分词限制），所以中文一律由 `/evidence` 的 `docs[]` 或 `/rag/search` 提供。
- 行号的可靠程度：Python 的起止行可靠；JS/TS 的起始行可靠、结束行按「语句在哪里结束」判断（箭头函数、链式调用、多行模板串都处理过），少见写法可能有出入——带 `lineUnverified` / `lineFormFallback` / `lineAmbiguous` 标记的位置，引用前自己打开文件确认。
- `deep[].callers` 是静态索引里的**直接调用边**（带 `isTest`）；经 Temporal / DI / 消息队列等框架**动态派发**的调用方不会出现在这条边里——找「生产代码里谁真正触发它」要看 `processes` 或运行时日志，不要因为 callers 为空就判定「没人用」。`importers` 是「谁 import 了它」，不是调用方。
- 分层规则、术语表是全局配置，不分分支。
- **目标不是源码时本服务查不到**：`.exe/.dll/.so`、`.apk`、`.wasm`、`.pyc`、`.asar`、min.js、安装包、固件、线上站点等产物，改用产物取证 skill（rea MCP，`mcp__rea__*`）做产物取证；产物与源码交汇时两边都查（rea 定位产物里的符号/接口，9999 找源码实现），形成「二进制 ↔ 源码」双证据链。发布前自检用发布安检 skill（`/artifact` `/binary` 端点是同一 rea 后端的 HTTP 封装）。
