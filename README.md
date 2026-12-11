# 拜访通 · BD 拜访 Agent

[![CI](https://github.com/whs2007/p1-visittong/actions/workflows/ci.yml/badge.svg)](https://github.com/whs2007/p1-visittong/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)

> 面向企业销售 / BD 的**拜访任务 Agent**：一句话完成「查待办 → 建计划 → 改约 / 取消（人工审批）→ 签到 → 签退 → 录音纪要 → 日志」。
> 底层是一套可拆插的 **Agent Runtime**：显式装配层（AgentSpec / ResourceLoader / AgentSession）、会话树与上下文压缩、分层 Skill 与混合意图路由、Tool Policy / HITL 审批 / 操作审计、Durable Execution（检查点、续跑、幂等）、全链路 Trace 与指标。
> v0.5 起，能力集由配置在**装配期**决定，同一套 Runtime 可装配出不同能力集的 Agent，能力白名单在**执行期**硬校验；检查点绑定能力指纹，跨装配续跑会被显式拒绝。
> v0.7 补的是「出事之后怎么自证」：不可变执行契约、版本化迁移、效果级幂等 + 真 `kill -9` 崩溃注入、审批等待态持久化、治理台账、结构化日志与 Prometheus、行为评测回归门禁，以及一条命令的发布门禁 `make verify`。
> v0.8 补的是「上下文与记忆从哪来、凭什么可信」：会话树分支与 `branch_summary`、`context_edit` 上下文修订、JSONL 会话文件往返、AGENTS.md 式分层记忆、可撤销的长期记忆（来源可追溯 + 投毒门禁），以及压缩摘要接真模型并保留确定性兜底。
> v0.9 做的是**拿能力清单反向核查**：工具输出治理（脱敏 / 裁剪 / 引用化）、审批一次性令牌防重放、评测多 Trial + 置信区间、知识同步的版本守卫 / 幂等 Upsert / 重试 / DLQ、成本落库与阈值告警。核查数据落在 `backend/evals/enterprise_evidence.json`，一条命令复现：`python backend/scripts/enterprise_evidence.py`。
> v0.10 做的是**把「说法」变成可复现的数字**：检索从 n-gram 哈希换成 IDF 覆盖度 + BM25 混合（Recall@1 91.1% → 96.7%，McNemar p=0.0156）、输出裁剪从「按字符」改成「按 token」（离散度 1.72× → 1.34×）、同步链路补真并发压测（8 线程 × 5 轮：naive 每轮 1~4/40 陈旧覆盖 → 守卫恒 0/40）、降级从静默改成台账 + 指标 + `STRICT_DEGRADE` fail-closed，并新增**文档一致性门禁**（把「文档数字与代码不一致」变成红灯）。各项结论可用 `retrieval_eval.py` / `token_governance.py` / `sync_stress.py` 复现，结果落在 `backend/evals/`，文档数字与实现的一致性由 `backend/scripts/verify_docs.py` 门禁守住。
> 边界先说清：内置两套声明是**同一套 Skill 的不同子集**（全能力 / 只读），不是两个不同领域；执行期 guard 只在**能力被收紧或被污染**的路径上才会真正拦截。

| 项 | 状态 |
|---|---|
| 版本 | v0.16 · 2026-12-11 |
| 运行 | ✅ 可运行；Mock 模式无需 API Key，Redis / MySQL 不可用时自动降级 |
| 测试 | `pytest` **296 条用例**（290 passed / 6 skipped——6 条依赖真 Milvus / 真 Kafka，本机显式跳过；覆盖 FSM、断点续跑与能力指纹、执行契约、幂等与崩溃对账、路由回退与会话卫生、会话分支与上下文修订、记忆分层/召回/投毒/撤销、输出脱敏/裁剪/引用化、审批一次性令牌、知识同步版本/重试/DLQ、权限治理、执行期能力边界、人工通道豁免、ASR、知识检索与混合排序、token 估算与裁剪、降级台账、SQL 方言、观测、双轨对拍与网关） |
| 评测门禁 | `run_eval.py --trials 5` 25 条用例 × 5 轮 = **125 次执行**，通过率 1.0、95% Wilson CI [0.9702, 1.0]；路由 1.0 / 审批覆盖 1.0 / 违规 0；1 条需真模型的用例显式跳过 |
| 企业级数据 | `enterprise_evidence.py` **6 组**实测（输出 −87.5% 字符 / PII 4 处 / 重放 5→1 / 并发 6→1 / 同步 stale 与 DLQ / token 与成本），结果落 `evals/enterprise_evidence.json` |
| 崩溃注入 | `chaos_resume.py` 真 `kill -9`，6/6 用例满足「副作用恰好一次」 |
| 会话与记忆 | `memory_evidence.py` 离线 8 组实证（分支/修订/往返/分层/投毒/召回/撤销/提示词注入），零依赖、不调模型 |
| 检索质量 | `retrieval_eval.py` 标注集 102 条查询 / 1140 篇语料：hybrid Recall@1 **96.7%** vs vector 91.1%，错绑定 0%，P50 延迟 6.44ms（−73.8%）；成对检验 p=0.0156 |
| token 治理 | `token_governance.py`：同样的预算下，按字符裁的真实 token 离散度 **1.72×** → 按 token 裁 **1.34×**；估算器对 tiktoken 的 MAE **5.7%** |
| 并发正确性 | `sync_stress.py`：8 线程 × 400 事件 × 5 轮，naive 先查后写每轮 **1~4/40** 文档被旧事件覆盖（概率性竞态，偶发某轮为 0），SQL 版本守卫 **5 轮全 0/40**（单线程两者都是 0） |
| 文档一致性 | `verify_docs.py` 把「文档里的数字」与「代码/用例/脚本里的真实数字」对一遍，不一致即红；当前 0 处不一致 |
| 演示 | `backend/scripts/smoke_scenarios.py` 7 组可复现场景（含双通道治理与能力快照），看板 100% 成功率 / 5 条种子 Trace |
| 工程化 | `verify_all.py` / `make verify` 共 **17** 步（lint + contracts + test + memory + eval + evidence + retrieval + token + sync + smoke + business + capacity + chaos + chaosdeps + twin + claims + docs）、双轨对拍（Python vs TS/Pi 15 步 0 差异）、Dockerfile（非 root + healthcheck）、docker-compose（app + redis）、GitHub Actions（逐步对应）、依赖哈希锁定 |
| 技术栈 | Python 3.11+ / FastAPI / SQLite（可选 MySQL、Redis）/ Vue3 / SSE / pytest / ruff |

---

## 1. 解决什么问题

销售 / BD 每天的工作是「跑店 + 拜访」，但信息散落在 CRM、日历、主管消息等四五个系统里：

| 现状 | 代价 |
|---|---|
| 待办分散在多个系统各一份 | 漏拜访、重复拜访 |
| 建计划要填 8 个字段，一单 3~5 分钟 | 销售抵触、数据不全 |
| 改约要重走表单，冲突靠人脑判断 | 撞单、放客户鸽子 |
| 签到靠定位截图，日志靠回工位回忆 | 过程无证据、无法核验 |
| 批量取消、误改他人计划没有拦截 | 数据事故 |

项目的思路是：把**多点选、多表单压缩成一句话**，把业务规则收敛进 **Skill + Tool Policy + 人工审批**，把整个过程沉淀为**可回放的 Trace**。面向三类角色——销售 / BD（少填表、不漏拜访）、销售主管（计划真实性、异常取消）、平台管理员（能力可控、问题可查）。

## 2. 能做什么

| 场景 | 输入 | 系统行为 |
|---|---|---|
| S1 今日待办 | 「查一下我今天的拜访待办」 | 路由到待办 Skill，返回聚合列表卡片 |
| S2 创建计划 | 「帮我约下周三上午拜访字节跳动」 | 槽位缺失最多追问 2 轮，冲突提示，返回计划卡片 |
| S3 修改计划 | 「把刚才那个改到下午」 | 从会话记忆消解指代，增量修改，回显变更前后 |
| S4 签到 | 「我到店了，签到」 | 定位校验；超范围触发人工审批 |
| S5 拜访日志 | 「客户对新产品感兴趣，下周寄样品」 | 结构化摘要并关联计划 |

扩展能力：**签退、提醒、计划取消、录音纪要**（分片上传 → 聚合 → ASR 多后端 → 结构化纪要 → 日志），以及原生表单降级通道（模型不可用时手工走同一套 FSM 与审计）。

最典型的演示是**双人审批**：销售发起「取消计划」后 Turn 挂起，主管在另一个标签页批准 / 拒绝，原页面通过 SSE 自动继续；审批有 120 秒超时、拒绝路径，且硬性禁止自我审批。

## 3. 快速开始

在本仓库根目录执行（Windows PowerShell）：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install --require-hashes -r backend\requirements.lock   # 首次也可先用 requirements.txt
Copy-Item .env.example .env                # 生产环境必须修改 AUTH_SECRET
python backend\run.py                     # http://127.0.0.1:8020
```

Linux / macOS：

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install --require-hashes -r backend/requirements.lock
cp .env.example .env
python backend/run.py
```

锁文件里每个包都带 `sha256`，安装时强制校验：依赖被投毒换包会直接失败，而不是悄悄装上一个同名不同内容的版本。

**接真模型（可选）**：默认 `LLM_MODE=mock`，不联网也能跑全流程。要切真模型就在 `.env` 里配三行：

```ini
LLM_MODE=live
LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1   # 阿里云百炼 OpenAI 兼容端点
LLM_MODEL=qwen-flash                                            # 实测最省的一档，支持 function calling
LLM_API_KEY=sk-...                                              # 只写本地 .env，已被 .gitignore 忽略
```

`.env`、`.env.*` 全部在忽略列表里（只保留 `.env.example`），密钥不会进仓库。切换后 `router_mode=hybrid` 会真的走一次模型分类，压缩摘要也会交给模型生成；调用失败/超时自动回退确定性摘要，不影响 Turn 完成。

切完跑一次自检确认链路通（不需要起服务）：

```bash
python backend/scripts/live_smoke.py      # 5/5：补全 / 工具调用 / 分类 / 摘要 / tool_calls 回传
```

> **这个自检不是摆设**：v0.8 接真模型时它暴露出一个 mock 永远发现不了的 bug——回传 assistant 的 `tool_calls` 时少了 `function` 包装层，DashScope 严格校验直接 500（`tool_calls.0.function Field required`）。修完才 5/5，并补了 `test_messages_normalize_tool_calls_for_openai` 钉住格式。

- **演示账号**：`sales-001`（销售）/ `manager-001`（主管），初始密码见 `.env.example` 的 `DEMO_PASSWORD`。这是本地演示专用口令，生产部署必须改成强密码并启用 `AUTH_MODE=strict`。
- 首次启动自动建库并写入种子数据（4 条待办 / 3 个计划 / 5 条历史 Trace）；重置：停服后删除 `data/` 再启动。
- `GET /api/health` 会给出 Redis 降级原因；`/api/config` 可查看当前运行配置与版本号。
- 跑测试：**在仓库根目录** `python -m pytest`（配置只有一份，在 `pyproject.toml`；不再需要 `cd backend`）。
- 一条命令验收：`make verify`（Linux / macOS / WSL）。Windows 没有 GNU make 时用等价的一条：`python backend\scripts\verify_all.py`。
  它依次跑 ruff → pytest → 评测门禁 → 冒烟（自带隔离服务）→ 崩溃注入；CI 的步骤与顺序和它一致。

安全默认（会拦住随手起服务，是故意的）：

| 场景 | 行为 | 绕过方式 |
|---|---|---|
| `AUTH_MODE=strict` 且 `AUTH_SECRET` 仍是默认值 | 拒绝启动并报错 | 生产必须设随机 `AUTH_SECRET`；仅本地/CI 可设 `AUTH_ALLOW_INSECURE_SECRET=1` |
| `AUTH_MODE=demo` 且监听非回环地址 | 拒绝启动 | demo 只允许 `127.0.0.1` 演示 |
| 多 worker | 每个 worker 都会跑启动对账，互相抢标记 | 设 `WEB_CONCURRENCY=n` 时同时设 `RECONCILE_ON_START=0`，由单独一次进程对账 |

## 4. 架构与目录

```text
p1-visittong/
├─ .github/workflows/ci.yml 同一套门禁（lock 安装 → 审计 → lint → test → eval → smoke → chaos）
├─ Dockerfile / docker-compose.yml   非 root 运行 + healthcheck；app + redis
├─ Makefile                 本地验收单一入口（make verify）
├─ pyproject.toml           ruff / pytest 唯一配置源
├─ backend/
│  ├─ run.py               启动入口（支持 WEB_CONCURRENCY 多 worker）
│  ├─ requirements*.txt    依赖区间 + 锁定版本
│  ├─ agents/              Agent 能力声明（JSON，启动期读取 / 可热更新）
│  ├─ evals/               行为评测用例（cases.jsonl）与已评审基线（baseline.json）
│  ├─ scripts/             Pi 对照实证、会话语义实证、端到端冒烟、行为评测、崩溃注入、备份、测试数据清理
│  ├─ tests/               单元 / 接口测试
│  └─ app/
│     ├─ agent/            事件包络、工具流水线、hooks、上下文压缩（含 LLM 摘要兜底）、纪要
│     ├─ runtime/          显式装配层：AgentSpec / ResourceLoader / AgentSession / ExecutionContract
│     ├─ orchestrator/     Turn 状态机 + 混合意图路由
│     ├─ domain/           db / fsm / tasks / migrations / idempotency / governance / audio / pipeline
│     ├─ adapters/         crm / poi / asr / notify / knowledge（可替换边界）
│     ├─ api/              auth / chat / visit / audio / knowledge / memory / obs / sse
│     ├─ obs/              结构化日志、request_id、登录限流中间件、Prometheus 指标
│     ├─ policy/           工具风险、角色、危险模式、最严决策合并
│     ├─ sessions/         会话树（entries + leaf + 分支 + context_edit + JSONL 往返）+ 分布式会话锁
│     ├─ memory/           分层记忆（AGENTS.md 就近覆盖）、长期记忆库、召回、投毒门禁
│     ├─ skills/           8 个 Skill / 11 个工具与注册表
│     ├─ llm/              mock + OpenAI 兼容客户端
│     └─ trace/            Trace 存储与种子数据
├─ memory/                 记忆文件：AGENTS.md（项目级）+ agents/<name>.md（Agent 级）
├─ contracts/              跨栈契约（单一真源）：tools / skills / golden-cases / 事件 / 会话 entry
├─ runtime-ts/             TypeScript 侧 runtime：Pi Agent SDK 装配（defineTool / skills / SessionManager）
├─ frontend/               Vue3 单页控制台（含登录、工作台、审批、看板、主数据、运维）
├─ scripts/                备份 / 恢复脚本
└─ data/                   运行时 SQLite（已忽略，不入库）
```

### 4.1 公开仓库的内容边界

这个仓库只发布可运行、可复现的项目本体：源码、配置、依赖锁定、契约、测试、评测脚本、结果文件和 README。以下几类只留在本地，被 `.gitignore` 挡在版本库之外（不删除本地文件）：真实密钥 `.env`、运行数据 `data/`、本地素材 `assets/`、学习与留痕文档 `docs/`、模型权重、测试产生的随机目录与日志。演示账号密码只用于本地 demo，任何非演示环境都必须替换。

已跟踪文件里没有 API Key、本机绝对路径、手机号或私人素材；`verify_claims.py --strict` 与 `verify_docs.py` 让 README 里的数字都能指回脚本和结果文件。外部服务地址与模型名只是配置示例，不代表已接入对应生产环境。

**双轨：同一套契约，两个 runtime。** 原系统用的是「Pi Agent SDK + TypeScript」，而业务语义（策略、审批、幂等、FSM、审计）在 Python 侧 —— 硬在 TS 里复刻一遍就是两个真相。所以做成两层：

- `backend/scripts/export_contracts.py` 把 11 个工具与 8 个技能的**唯一一份定义**导出到 `contracts/{tools,skills}.json`（`--check` 检测漂移）；
- `runtime-ts/src` 只读导出物装配：`defineTool()` × 10（schema 直接来自导出物，不手写）、`loadSkillsFromDir()` 装 8 个技能、`SessionManager` 存会话、`createAgentSession()` 一条调用组装完；
- TS 的 `defineTool.execute` 落到 `POST /api/runtime/tool`，走与 `/chat` **同一条** `ToolPipeline` —— 能力边界、策略、审批、幂等账本、FSM、审计、输出治理、会话 entry 全在同一处，**不双实现**；
- `backend/scripts/twin_parity.py` 起两个独立服务实例（各带一份同种子数据库），跑 15 步 golden 剧本比对 status / card / decision / 输出 / 事件序列 / 血缘哈希 / 会话投影。**实测 15 步 0 差异**。

对拍过程中抓到并修掉的真实缺陷（这些比「0 差异」更有价值）：`create_visit_plan` 撞同时段既有计划时被幂等判据误认作「崩溃重放」，返回「已创建 + 旧计划」；`send_notification` 归属写错导致 `reminder` 技能一个工具都调不动（测试全绿、演示时「说了提醒什么也没发生」）；`TraceStore.init()` 在 SQLite 档不跑列迁移，只有 `main` 启动流程补列。双轨对拍脚本见 `runtime-ts/src/parity.ts`，结果落在 `backend/evals/twin_parity.json`。

**一次对话怎么走**：HTTP/SSE 请求 → 鉴权与归属校验 → 混合路由（规则置信度 ≥0.9 直通，其余走 LLM Function Calling 分类，低置信或异常回退规则）→ 选中一个 Skill → 槽位填充 / 指代消解 → Tool Policy（读写 scope、角色、风险）→ 高危操作挂起审批 → 工具执行与检查点落盘 → 卡片 / 增量事件回流 → Trace 与指标。

**能力集在启动期装配，不在代码里写死**：`ResourceLoader` 读 `backend/agents/*.json` → 校验（未知 Skill / 未注册工具 / 孤儿工具直接 fail fast）→ `AgentSession` 持有本次运行的 Skill 白名单、工具白名单、提示词覆写 → `Orchestrator` 只通过它取能力。边界共四层：**装配期裁剪 → 路由期降级（越权 Skill 回落 `chat` 并写 `capability_denied` 事件）→ 执行期 `capability_guard` 硬校验（模型即便吐出白名单外的工具名也不会执行，且写审计）→ PolicyEngine 管角色与风险**。这样「少给模型看几个 schema」不等于「能力边界」，两者都有实现。

**guard 的生效条件（v0.7 修正，避免夸大）**：`AgentSession.authorized_tools()` 现在算的是**实际授权集**——当前技能声明的工具 ∩ Agent 白名单 ∩ 未停用，`allows_tool()` 就是「名字在不在这张表里」，不再有「`spec.tools is None` 就全放行」的隐式通道（那等于让未声明的工具自动获批）。guard 判三件事，任一不满足即拒：**技能已授权 ∧ 工具归属当前技能 ∧ 工具在授权集内且未停用**，拒绝原因落到 `skill_not_authorized / tool_not_registered / cross_skill_denied / not_in_agent_capability / tool_disabled`，可区分「越权」和「配错」。

它真正防的是**能力收紧 / 提示词注入 / 幂等回放污染**下的越权调用；正常全能力 `visit` 装配下 guard 不会误伤，因为那张表就是它该有的集合。回放与 `resume` 两条历史旁路已接回 guard：`ops_readonly` 收紧能力后，用旧检查点回放会在 `test_execution_contract.py` 里被断言拒绝。每次写检查点落 `agent_name` + `capability_fingerprint` + 能力快照，`reload` 后能力集不一致时 `POST /api/tasks/{id}/resume` 返回 `AGENT_CAPABILITY_CHANGED`，`GET /api/tasks/{id}` 的 `resume_compat` 可直接查原因。指纹只绑定**装配授权集**，不含运行期工具启停（否则关一个工具会让所有检查点失效），启停仍由策略引擎每次调用硬拦。

补一条容易踩的：PolicyEngine 现在**必经且取最严**（`deny > approval > allow`），扩展 hook 只能加严不能放宽。旧实现是 `if decision is None: policy.evaluate(...)`，任何一个扩展返回 allow 就能把整段策略判定跳过——角色、风险、距离全失效；`test_hook_cannot_override_policy_deny` 钉住这一点。

```bash
cd backend
python scripts/pi_evidence.py                   # 离线 7 组实证，无需服务 / 无需 API Key
python scripts/run_eval.py --verbose            # 行为评测（与 evals/baseline.json 比对）
python scripts/chaos_resume.py                  # 真 kill -9 崩溃注入，验证副作用恰好一次

AUTH_MODE=demo AUTH_ALLOW_INSECURE_SECRET=1 python run.py   # 默认 visit；AGENT_NAME=ops_readonly 切只读 Agent
# 另开一个终端（demo 模式用 X-User-Id，严格模式改 Bearer Token）：
curl -H "X-User-Id: manager-001" http://127.0.0.1:8020/api/agents
curl -H "X-User-Id: manager-001" http://127.0.0.1:8020/api/governance/manual-overrides
curl -X POST -H "X-User-Id: manager-001" http://127.0.0.1:8020/api/agents/reload
python scripts/smoke_scenarios.py                # 端到端 7 组（服务需保持运行）
```

内置两套声明：`visit`（全能力）与 `ops_readonly`（只装配 `todo_query` + 两个只读工具），用来证明**同一套 Runtime、不同能力集**。装配层实现见 `backend/app/runtime/`，实证见 `backend/scripts/pi_evidence.py`。

## 5. 关键机制

| 能力 | 实现落点 |
|---|---|
| 显式业务 FSM | `domain/fsm.py`：计划 `new→planned→checked_in→checked_out→done/cancelled`；会话 `idle→routing→executing→done/failed`；迁移写 `state_transitions`，`GET /api/plans/{id}` 可查 |
| 执行凭证 | `runtime/contract.py`：`ExecutionContract` 是 `frozen` 数据类，绑定 `turn_id / step / call_id / agent / 能力指纹 / 技能 / 工具 / 主体`；`idem_key = turn:step:call`。契约一旦签发不可改，工具想换工具只能 `with_tool()` 派生新契约——避免「执行到一半凭证被改」这类说不清的事故 |
| Durable Execution | `domain/tasks.py`：`task_runs` / `turn_checkpoints` / `tool_executions` 每步落检查点；`POST /api/tasks/{turn_id}/resume` 断点续跑；启动对账把遗留 `running` 标 `unknown`（不是删除、也不是当没发生），`attempt` 递增留痕 |
| 效果级幂等 | `domain/idempotency.py`：`idempotency_effects(idem_key, effect_type, state)` 先 `running` 后 `done`，重放直接返回同一输出；叠加「同时段唯一计划」这类业务自然唯一性 = **effectively-once**。语义边界见 §8 |
| 崩溃注入 | `scripts/chaos_resume.py`：子进程跑真实工具调用并在 `create_plan` 前后撑开窗口，父进程按 5/25/45/65/90/120ms 偏移 `TerminateProcess`（等同 `kill -9`），重启后同契约重放，断言「计划恰好 1 条、账本 1 行 ok」 |
| 审批等待态持久化 | `approvals.py` + `task_runs.pending_approval_*`：审批以 DB 为唯一事实源，本地 Event 只做加速、最多等一个轮询间隔；重启后 `resume` 能按 `pending_approval_id` 接回那一步，而不是重跑整个 ReAct |
| 混合意图路由 | `orchestrator/router.py`，`ROUTER_MODE=rules/hybrid/llm` 可切，含 LLM 异常回退测试；`awaiting_slots` 显式标记「上一轮是否问了问题」，避免历史槽位把闲聊劫持成业务动作 |
| 分层 Skill / 工具 | 8 个 Skill、11 个工具，注册即用；`ToolSpec.scope=read/write` + `roles` 拒绝越权调用 |
| 显式装配 / 能力边界 | `runtime/`：`AgentSpec`（JSON 能力声明）、`ResourceLoader`（校验 + reload + 渐进披露）、`AgentSession`（授权集 + 指纹 + guard）；`agent/pipeline.py` 执行期硬校验（含回放 / resume 路径）；`GET /api/agents`、`GET /api/agents/{name}/skills` 可查 |
| 人工降级通道 | `POST /api/plans/{id}/cancel` 仅 manager/admin，**显式豁免 Agent 审批**并写 `waiver_reason`；`GET /api/governance/manual-overrides` 拉豁免台账（主管），同一次豁免只计一条（`governance_events` 优先于 `audit_log` 历史记录）。仍走 FSM 与审计 |
| 治理与审计 | 两张表分工：`audit_log` 记「谁做了什么」，`governance_events` 只追加、记「治理状态为什么变了」（工具启停、Agent 热更新、审批豁免、Token 撤销）；`GET /api/audit`、`GET /api/governance/events`（主管）；写工具、审批决策、手工接口、知识同步、ASR 均留痕；`Idempotency-Key` 防重放 |
| 录音 → 纪要 | 分片上传 → Redis/内存聚合 → ASR（mock / faster_whisper / command）→ 结构化纪要；同意闸门、留存清理、核准版本链（`audio_minutes`）可举证 |
| 业务读模型 | `GET /api/business/stats`：计划 / 签到 / 有效拜访率 / 平均停留 / 待办核销 / 逾期 / 超距拦截。窗口按自然日、分母是「已判定」而非「计划数」；销售看自己、主管看全量 |
| 主数据维护 | `GET/POST /api/customers`、`GET/POST /api/stores`；创建/修改计划时校验**门店必须属于该客户**，避免「在 A 客户门店签到、记到 B 客户名下」 |
| 主数据生命周期 | `PATCH /api/customers/{id}`、`PATCH /api/stores/{id}`（编辑）、`POST .../disable|enable`（软删）；停用项默认不出现在列表、不能再建计划或挂门店，但历史报表仍可 `include_disabled=1` 查到；编辑字段走白名单（`customer_id/owner_id` 不可改） |
| 团队下钻 | `GET /api/business/stats` 主管视角额外返回 `by_owner`（分人计划/签到/有效拜访率）与 `by_customer`（Top N 客户）；分人排行之和与团队总量由基线脚本机器校验，防止两套口径打架 |
| 区域下钻 | 同一端点再返回 `by_region`（按门店 `region` 聚合）；`region` 为空归「未分组」，保证"各区域之和 = 团队总量"，导出 CSV 同步增加「区域」列 |
| 归属转移 | `GET /api/customers/{id}/transfer/preview`（影响面预检：门店/未完成计划/待办/已核准纪要 + 目标负载）、`POST /api/customers/{id}/transfer`（仅主管，事务内迁移未完成计划并逐条写 `plan_change_log`，已完成/已取消保留原负责人） |
| 批量导入 | `POST /api/import/customers.csv`、`POST /api/import/stores.csv`：multipart 上传、兼容 Excel BOM/GBK、逐行校验、同名跳过、返回 `created/skipped/failed + 行号明细`；单次上限 500 行 / 1MB |
| 纪要版本 diff | `GET /api/audio/{id}/minutes/diff?from_version=&to_version=`：字段级对比（标量 `changed`、列表按增删），状态流转单独返回，不混进内容变更 |
| 通知投递队列 | `GET /api/notifications?status=`、`POST /api/notifications/{id}/ack`：outbox 默认 `pending`（写入 ≠ 送达），回调后才变 `sent/failed`，`attempts` 累加、重复回调幂等、失败可重试 |
| 计划分页与团队视角 | `GET /api/plans?scope=team&limit=&offset=`：主管可看全量，销售请求团队视角返回 403；`has_more` 用 limit+1 判断，刚好整页不误报 |
| 归档候选 | `GET /api/maintenance/archive-candidates?days=90`：只读报告，列出停用超 N 天的客户/门店及关联历史数据量；系统不自动搬移或删除 |
| 待办闭环 | `GET /api/todos?status=open/done/overdue/all`（逾期是派生视图，不落库）、`PATCH /api/todos/{id}`、`POST /api/todos/batch-complete`（逐条返回成功/失败，不让一条越权回滚整批） |
| 报表导出 | `GET /api/export/visits.csv`：按日期区间导出计划+签到+有效性+日志摘要，带 BOM 可直接进 Excel；销售仅自己、主管全量 |
| 知识检索 | 可插拔 embedding 后端：`hash`（零依赖，默认）/ `local`（bge-base-zh ONNX，CPU 15ms/条）；检索为 IDF 覆盖度 + BM25 混合打分，Milvus 或 SQLite 两种索引；语义只在「字面完全对不上且语义明显第一」时兜底，不做重排（实测重排是负收益，见 `backend/evals/retrieval_eval.json`） |
| 数据管道 | `domain/pipeline.py` 用事件箱 + `drain()` 模拟 Hive → Kafka 同步 |
| schema 演进 | `domain/migrations.py`：版本化迁移（`schema_migrations` + `BEGIN IMMEDIATE` 单事务），不再散落 `PRAGMA` + `ALTER`；逐条执行而非 `executescript`（后者隐式 COMMIT，会把「要么全成」变成「成一半」） |
| 可观测 | `GET /api/metrics`、`/api/metrics/prometheus`（带 `# HELP` / `# TYPE`）、`/api/traces?status=&skill=`；日志为单行 JSON + `request_id` + `trace_id`，`X-Request-Id` 可跨端对齐 |
| 工具输出治理 | `agent/output_guard.py`：PII 掩码（手机/证件/卡号/邮箱）→ 超 1600 字符裁剪（首 70% + 尾 30%）→ 去敏全文落 `tool_outputs` 并给 `ref`；`GET /api/tool-outputs/{ref}` 回查（本人/主管），sha256 可校验。治理只在 `_execute` 返回处做一次，Trace / SSE / 上下文 / 幂等账本看到的是**同一份**文本 |
| 审批一次性令牌 | `approvals.decision_nonce` + `nonce_used_at`：决策 CAS 条件为 `status='pending' ∧ nonce 匹配 ∧ nonce_used_at IS NULL`，同一条 UPDATE 写入使用时间；重放 409、错令牌 403、缺令牌 400。令牌只走主管接口，不随发起人的 SSE 下发 |
| 知识增量同步 | `domain/knowledge_sync.py`：事件带 `op` + `version`；写入 SQL 带 `WHERE excluded.source_version > 当前版本`（版本比较与写入同一条语句，防并发乱序覆盖）；删除走软删墓碑；失败有界重试后进 `knowledge_dlq`，可重放（走完整链路，不做直接写库的捷径） |
| 成本与告警 | `traces.cost_usd` 落库；`GET /api/metrics/cost` 按 skill / 按天聚合 token 与成本（单价可配，未配置只报 token）；`/api/metrics` 带 `alerts`（Turn 失败率、审批超时率，需满足 `min_samples` 才报） |

### 5.1 会话与记忆（v0.8，对齐 Pi 的会话模型）

**先说清哪些是 Pi 的、哪些是本项目的**，这一节最容易被含糊过去：

- **Pi 原生语义（本项目复现）**：会话条目 `{type,id,parentId,timestamp}` + `leaf` 指针、只追加不删改、分支 = 在任意节点下新增子节点、`compaction` 摘要条目、`branch_summary`（被放弃分支的摘要）、`context_edit`（改上下文不改历史）、JSONL 会话文件、`AGENTS.md` 分层注入（越靠近工作区越优先）。
- **本项目扩展（Pi 没有）**：可撤销的长期记忆库、召回打分与「偏好常驻」通道、记忆投毒门禁与治理台账。原因很直接：Pi 的「记忆」是文件 + 会话树，没有跨会话事实存储，也没有「谁写进去的、怎么撤回」这套语义——而生产环境里这两件事都必须答得上来。

| Pi 概念 | 本项目落点 | 可跑的证明 | 对外接口 |
|---|---|---|---|
| 会话树只追加 + 分支 | `sessions/tree.py: append / set_leaf / fork` | `test_fork_keeps_old_branch_and_writes_summary`——新分支只有 2 条路径，但总条目只增不减 | `POST /api/sessions/{id}/fork` |
| `branch_summary` | `fork()` 在切换**之前**取被放弃分支并摘要 | `test_fork_summary_reaches_model_as_system_message`——摘要作为 system 消息进入新分支上下文 | 同上 |
| `context_edit` | `tree.context_edit()` + `messages()` 应用排除集 | `test_context_edit_hides_entry_without_deleting_it`——上下文里没有、JSONL 里还在 | `POST /api/sessions/{id}/context-edit` |
| tool 配对保护 | `messages()` 连带排除被删 assistant 的 tool 结果 | `test_context_edit_excludes_orphan_tool_results`（孤儿 tool 消息会让 provider 直接 400） | — |
| JSONL 会话文件 | `export_jsonl` / `import_jsonl`（旧 id 全部重映射） | `test_jsonl_roundtrip_rebuilds_parent_chain` | `GET .../export`、`POST .../import` |
| `AGENTS.md` 分层 | `memory/layers.py`：项目级 → Agent 级，同名小节后到覆盖 | `test_layers_nearest_wins_and_marks_source`——渲染结果里带 `← 覆盖 memory/AGENTS.md` | `GET /api/memory/layers` |
| compaction 摘要由模型生成 | `agent/summarize.py`，六段固定结构；超时/异常回退确定性摘要 | 摘要失败也必须有上下文可继续（否则「上下文将满时再叠一次故障」） | — |
| 长期记忆（扩展） | `memory/store.py`：`scope(project/agent/user)` + 来源 + 状态 | `test_memory_is_scoped_per_user`——A 的偏好不进 B 的上下文 | `POST/GET /api/memories` |
| 召回（扩展） | `memory/recall.py`：覆盖率优先的混合打分 + 命中片段 | `test_recall_hits_fact_and_skips_noise`——`matched=['店长']` 进 Trace，召回理由可查 | Trace 事件 `memory_recall` |
| 投毒门禁（扩展） | `memory/guard.py`：元指令 / 伪造角色行 / 特殊 token / 超长 / 作用域越权 | `test_poisoned_memory_is_rejected`（5 类参数化）、`test_memory_api_enforces_scope_and_records_governance` | `400 MEMORY_REJECTED[reason]` |

三个刻意的取舍，被问到可以直接讲：

1. **记忆分两路注入，而不是全塞进去**：`preference` 常驻（最多 3 条），`fact` 按当前输入召回。理由是实测出来的——「拜访尽量排在下午」在「帮我安排明天的拜访」这句话里一个关键词都对不上，但它恰恰最该在这时生效；纯相似度召回必然漏，所以偏好单独走常驻通道。
2. **记忆召回用字符二元组而不是 embedding**：项目要能离线跑（Mock 模式无 Key、无网络），召回必须可测试、可解释。代价是同义改写（「下午」vs「午后」）召不回，这是词汇级天花板，不假装是语义检索。
   > 注意区分：**记忆召回**（`memory/recall.py`）固定走词汇级；**知识检索**（`adapters/knowledge.py`）支持真 embedding，
   > 但实测在标注集上对 Recall@1 零提升（字面分已饱和），所以只当兜底用。两处口径不同，不要混着讲。
3. **记忆写入不许模型自己决定**：写记忆要过门禁、要有来源（`source_session_id` / `source_entry_id`）、要进治理台账。让模型「自己总结然后写库」，写进去的东西既无法归因也无法撤回，一句玩笑会被固化成永久偏好。

## 6. 鉴权与权限

| 能力 | 规则 |
|---|---|
| 登录 | `POST /api/auth/login` → Bearer Token（HMAC-SHA256，默认 8h，含 `jti`） |
| 登出 / 全端下线 | `POST /api/auth/logout` 按 `jti` 撤销单个 token；`POST /api/auth/revoke-all` 把用户 `token_epoch` +1，历史 token 全失效 |
| 匿名访问 | 除 `login` / `health` / `config` 外一律 401 |
| 会话 | 仅本人可读写，主管可查看 |
| 审批 | 仅 `manager/admin` 可查看 / 决策，**不能审批自己发起的操作**（`SELF_APPROVAL_FORBIDDEN`） |
| 审计 / 指标 / 知识同步 / 工具启停 | 仅 `manager/admin` |
| 登录限流 | 同账号 + IP 连续 5 次失败锁定 5 分钟；计数落 `login_attempts` 表（进程重启不清零） |
| 跨域 | CORS 只放行配置里的 `cors_origins`，**不再回落到 `*`**；未配置即不放行 |
| demo 模式 | `AUTH_MODE=demo` 额外允许 `X-User-Id`（仅本地回环地址，默认关闭） |
| 身份缺失 | 角色或用户为空一律 `deny`（`identity_unverified`）——fail-closed，不猜 |

## 7. 验证结果

全部可现场复现；命令就是 `make verify`（少了任何一环都不算过）。

| 环节 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `ruff check backend` | 0 告警（E/F/I 全开） |
| 单元 / 集成 | `python -m pytest` | **296 条用例**（290 passed / 6 skipped） |
| 行为评测 | `python backend/scripts/run_eval.py --trials 5` | 25 条 × 5 轮 = **125 次执行**：通过率 1.0（95% Wilson CI [0.9702, 1.0]）/ 路由 1.0 / 审批覆盖 1.0 / 禁调工具违规 0；1 条需真模型的用例显式跳过 |
| 企业级数据 | `python backend/scripts/enterprise_evidence.py` | **6 组**实测，见下表 |
| 端到端冒烟 | `python backend/scripts/smoke_scenarios.py` | **7/7**（含双通道治理、能力快照、断点续跑兼容） |
| 崩溃注入 | `python backend/scripts/chaos_resume.py` | **6/6** 满足「副作用恰好一次」 |
| Pi 架构对照 | `python backend/scripts/pi_evidence.py` | 7 组实证，指纹 `16e6fe692461…` 稳定 |
| 会话与记忆 | `python backend/scripts/memory_evidence.py` | **8 组**离线实证全通过（分支/修订/往返/分层/投毒/召回/撤销/提示词注入） |
| 检索 A/B | `python backend/scripts/retrieval_eval.py` | hybrid **Recall@1 96.7%** vs vector 91.1%（1140 篇）；p=0.0156；延迟 −73.8% |
| token 治理 | `python backend/scripts/token_governance.py` | 裁剪离散度 **1.72× → 1.34×**；估算器 MAE **5.7%** |
| 并发压测 | `python backend/scripts/sync_stress.py` | naive 每轮 **1~4/40** 陈旧覆盖（5 轮，偶发 0）→ 守卫 **5 轮全 0/40** |
| 契约单一真源 | `python backend/scripts/export_contracts.py --check` | **11** 个 Tool / **8** 个 Skill，版本 `0.2.0`；导出物与代码漂移即非 0 退出 |
| 双轨对拍 | `python backend/scripts/twin_parity.py` | 起两个服务实例各带一份同种子库，同一份 **15 步** golden 剧本：**0** 处差异；`content_hash` 两轨逐字节一致；Pi 会话投影字段无缺失 |
| 声明账本 | `python backend/scripts/verify_claims.py --strict` | **40** 条声明（文档数字 → 脚本 → 结果文件 → 期望）全部可读，**0 失败 / 0 过期**；过期即红 |
| 文档一致性 | `python backend/scripts/verify_docs.py` | **0** 处不一致（首次运行报出 5 处） |
| 真模型链路 | `python backend/scripts/live_smoke.py` | **5/5**（补全 / function calling / 意图分类 / 六段摘要 / tool_calls 回传格式），无密钥自动跳过、不进 CI |
| 业务结果基线 | `python backend/scripts/business_baseline.py` | **20/20** 次全链成功（建计划→签到→同意→转写→核准→待办→日志→签退→提醒→核销），含归属转移 / 批量导入 / 区域下钻 / 纪要 diff / 通知队列的真实读写校验 |
| 容量探针 | `python backend/scripts/capacity_probe.py` | 1/4/8 并发 × 2 端点全零错误；P50/P95/P99 与拐点写入 `backend/evals/capacity.json`（本机实测：看板端点 P95 从 c=1 的 ~79ms 到 c=8 的 ~221ms）；**延迟只报告不设阈值**，理由见下 |
| 依赖故障演练 | `python backend/scripts/chaos_dependencies.py` | 断 Redis → 内存锁降级且核心链路可用；`STRICT_DEGRADE=1` → 拒绝启动；DB 不可达 → `/api/health` 报 `degraded`，三场景全过 |

企业级数据（`enterprise_evidence.py` 的真实输出，不是估算）：

| 维度 | 实测 |
|---|---|
| 检索质量（v0.10） | 1140 篇语料：Recall@1 vector 91.1% → hybrid **96.7%**；错绑定 8.3% → **0%**；延迟 24.56 → **6.44ms** |
| 裁剪口径（v0.10） | 1600 字符上限的真实 token 517~888（**1.72×**）→ 900 token 预算 660~886（**1.34×**） |
| 并发正确性（v0.10） | 8 线程：naive **3~7/40**（3 次 `[5,5,3]`）、guarded **0/40**（3 次全 0）；单线程两者皆 0 |
| 上下文输出治理 | 12,829 字符 → **1,600 字符（−87.5%）**；PII 掩码 **4 处**；按 ref 回查 12,831 字符，sha256 校验 **True** |
| 审批一次性令牌 | 同一令牌重放 5 次 → **1 成功**；6 个并发 → **1 成功**；错令牌 `token_invalid`、缺令牌 `token_missing` |
| 评测可信度 | 25×5=125 次执行，1.0，**CI [0.9702, 1.0]**；P95 跨轮 1281–1572ms（+22.7%，故不作门禁） |
| 知识同步 | 重复 3 次 → **写 1 次**（stale 2）；乱序 v3→v2 → 内容仍为 v3；删除后旧事件 → 不复活；失败 2 次重试后成功；死信 1 条重放成功 |
| 成本 | 3 轮新对话：输入 1,970 / 输出 409 token，**297.4 token/轮**；示例单价下 $0.001488（单价由配置给，示例非报价） |
| 测试资产 | **296** 条用例（290 通过 / 6 跳过） |

崩溃注入的实际分布（这才是它有价值的地方，不是「全绿」两个字）：

| 击杀偏移 | 崩溃时业务表 | 崩溃时账本 | 恢复后 | 判定 |
|---|---|---|---|---|
| 5 / 25 / 45ms | 0 条（副作用未提交） | `running` | 建 1 条，账本 `ok` | 0+1 ✔ |
| 65 / 90 / 120ms | 1 条（已提交、账本未终态） | `running` | 认领已有那条，仍是 1 条 | 1+0 ✔ |

> **这组实验抓到了一个真 bug**：认领分支读 `conflict["customer_name"]`，而 `plan_conflict` 只 `SELECT` 了三列 → `KeyError`，副作用明明成功、恢复却报 `error`。修完才 6/6。写测试的价值就在这里，全绿之前先让测试把自己打疼。

> **评测 1.0 该怎么读**：用例与 mock 规则同源（mock LLM 只有关键词规则），1.0 说明的是「这套行为没被我改坏」，不说明线上语义理解力。它作为**回归门禁**有效——把用例改坏 / 把规则改坏都会红；它不能当作模型能力的证据。需要真模型才能判定的用例（如「见一下国贸的客户」这类语义泛化）已标 `requires: llm` 并显式跳过，不把 mock 的天花板记成系统退化。

> **p95 为什么不做门禁**：同一份代码在同一台机器连跑两次，P95 从 996ms 到 1439ms（+44%）。mock LLM 下的 P95 量的是测试进程调度抖动，不是产品性能。会随机变红的门禁最后一定被人关掉，那比没有门禁更糟——所以延迟只报告，卡性能请用专门的基准测试。

- 指标口径（演示集）：计划创建 4 轮内完成、平均对话轮次 ≤3、**Agent 自主通道**的高危动作 100% 进入审批、100% Turn 有 Trace。人工降级通道是登记在册的显式豁免，不计入该分母（见下）。

> **关于「100% 审批」的准确口径**：模型自主发起的高危动作（`cancel_visit_plan` 等）无例外进入 HITL；但系统保留一条**有意建模**的人工通道——主管在模型不可用时可直接取消计划，不经过 Agent 审批。这不是未声明的绕过：限定 manager/admin、销售本人不可替代操作、仍走显式 FSM 迁移表、仍写审计，且豁免理由 `explicit_human_action_by_manager` 与台账端点都可举证。设计权衡是：审批约束的是「模型自主发起的可能误判动作」，不是「有身份、有明确意图的人」；若主管不在时模型又不可用，把人工通道也锁进审批等于业务停摆。详见 `routes_visit.py:cancel_plan_manual` 与 `test_governance.py`。

## 7.1 面试官延伸提问：代码落点速查

简历上每条能力都可能被往下追一层。这张表把「问什么 → 去哪个文件看 → 跑哪条命令」写在一起，避免现场只会说概念。

| 追问 | 代码 / 数据落点 | 现场可跑的证据 |
|---|---|---|
| Agent 是不是套壳？工具调用循环怎么写？ | `app/orchestrator/loop.py`（`max_steps` / `stop_reason`）、`app/agent/pipeline.py`、`app/runtime/`（装配层） | `python -m pytest backend/tests/test_execution_contract.py` |
| 工具返回一大坨 JSON 怎么办？ | `app/agent/output_guard.py`：PII 掩码 → 按 token 裁剪 → 引用化 → `tool_outputs` 原文回查（sha256） | `python backend/scripts/enterprise_evidence.py` |
| 上下文压缩会不会丢信息？ | `app/agent/context.py`：结构化摘要 + LLM 摘要 + 确定性兜底；会话树 `branch_summary` / `context_edit` | `python backend/scripts/memory_evidence.py` |
| 审批怎么防重放 / 自我审批？ | `app/approvals.py`：`decision_nonce` CAS 条件更新；`server` 侧校验发起人 ≠ 决策人 | `python backend/scripts/enterprise_evidence.py`（重放 5→1、并发 6→1） |
| 越权怎么防？知道 ID 能不能改别人的？ | `ensure_owner_or_manager`、`_require_consent`、`_ensure_store_belongs`、`app/policy/engine.py` 最严合并 | `python -m pytest backend/tests/test_enterprise_hardening.py` |
| 幂等和「恰好一次」怎么做到的？ | `app/domain/idempotency.py` + `tasks.py` + `chaos_resume.py` 真 `kill -9` | `python backend/scripts/chaos_resume.py`（6/6） |
| 崩溃后状态怎么恢复？ | `task_runs` / `turn_checkpoints` / `tool_executions`，启动对账标 `unknown` 而非删除 | `python backend/scripts/chaos_resume.py` |
| 检索为什么不用纯向量？ | `app/adapters/knowledge.py`：IDF 覆盖度 + BM25 混合；标注集 102 查询 / 1140 语料 | `python backend/scripts/retrieval_eval.py` |
| 多 consumer 并发会覆盖吗？ | `app/domain/knowledge_sync.py`：`source_version > 当前版本` 写守卫（比较与写入同一条 SQL） | `python backend/scripts/sync_stress.py`（守卫 0/40） |
| 文档数字会不会编？ | `backend/evals/claims.json` 40 条声明 + `verify_claims.py --strict` + `verify_docs.py` | `python backend/scripts/verify_claims.py --strict` |
| 业务闭环真的跑通了吗？ | `backend/scripts/business_baseline.py` 20 次全链 + `business_baseline.json` | `python backend/scripts/business_baseline.py` |
| 能扛多少并发 / 出事怎么办？ | `scripts/capacity_probe.py`、`scripts/chaos_dependencies.py`；延迟只报告、错误率才卡门禁 | 两条脚本各一条命令，结果落 `backend/evals/` |
| 前端为什么不用工程化框架？ | `frontend/index.html` 只留模板（≈1.1k 行），`app.css` / `app.js` 分离，`/static` 直接挂载；零构建 = 零供应链 | `python backend/run.py` 后访问 `/`，三个静态资源均 200 |
| 为什么不直接用 LangChain？ | 执行契约 / 能力指纹 / 效果级幂等都要绑定自己的 `turn/step/call`，现成框架不暴露这些钩子 | `python -m pytest backend/tests/test_execution_contract.py backend/tests/test_idempotency.py` |

> 口径纪律：说「可复现的能力证据」而不是「生产系统」；mock 模式跑通不等于接了真模型；单机 SQLite 的容量数字不等于生产 QPS。演示时优先跑命令，不靠形容词。

## 8. 边界与已知限制

- 仅 Mock CRM / POI；ASR 默认 mock，真实转写需安装 `faster-whisper` 或配置 `ASR_COMMAND` 网关。
- 知识库为本地向量索引，Milvus 仅为接口占位；Kafka / Hive 为事件箱模拟。
- MySQL 只完成方言翻译与驱动接线，未在真实 MySQL 实例验证；默认仍是 SQLite 单机。**版本化迁移目前只对 SQLite 执行**（`migrations.apply(sqlite_path)`），走 MySQL 部署前需要补一套等价 DDL —— 这条没有做，不算已支持。
- **幂等是「有效一次」不是分布式事务**：`create_visit_plan / checkin / checkout / update_visit_plan` 有业务自然唯一键（同时段唯一计划、计划状态机），崩溃重放能认领已有结果；`save_visit_log` 没有自然唯一键，极端情况下（副作用已提交、账本未终态、进程死）重放可能留下重复日志。这是取舍，不是疏漏：给它编一个唯一键反而会把「同一计划写两条真实日志」这种合法场景挡掉。
- 多 worker 需显式设 `RECONCILE_ON_START=0`，并由一次单独进程做启动对账：`python -m app.maintenance reconcile`（或 `make reconcile`）。否则每个 worker 都会把别人的 `running` 记成 `unknown`。
- **输出治理已按 token 预算裁**：v0.10 起用估算器 + 900 token 预算，实测把离散度从 1.72× 降到 1.34×；估算器对 tiktoken 的 MAE 5.7%，没有把估算当精确计数。
- **通知是「可审计的投递意图」不是「已送达」**：outbox 有 `pending/sent/failed` 与 `attempts`，但没有接企微/短信 worker；真实触达需要外部渠道凭证，本项目没有做。
- **容量数字只代表单机 SQLite + mock LLM**：`capacity_probe.py` 的 P95 来自真 HTTP 但与部署机调度强相关，所以门禁只卡错误率、延迟只报告。要生产 QPS 需要在目标机器上换真实依赖重测。
- **多租户隔离没做**：归属校验做到「销售只看自己、主管看全量」，但没有 `tenant_id` 字段与租户级行过滤，不是 SaaS 多租户系统。
- **归档只出只读报告**：`archive-candidates` 列出停用超期的主数据与关联历史量，搬移/冷存/删除策略需产品决策，系统不自动执行。
- **客户归属转移是主管单点 + 审计留痕**：没有第二人复核流程；目标只能是有 `sales` 角色的用户，停用客户禁止转移。
- **知识同步的并发保护靠 SQLite 写锁**：版本守卫写在 SQL 里能防乱序覆盖，但没有做过真实多 consumer 压测；换 MySQL 时行锁语义不同，需要重新验证。
- **5 轮评测撑不起统计检验**：Wilson 区间能给「这批用例的通过率范围」，不能回答「新版本比旧版本好多少」——那需要 30+ 轮或配对设计。
- **成本单价是配置项、示例不是报价**：token 是真实计量的，钱是按配置单价换算的；没有接缓存命中价、阶梯价、推理 token 另计这些真实计费口径。
- 会话锁在 Redis 上（`SET NX` + owner token + Lua 校验删除）。Redis 不可用时降级为内存锁，**单机语义正确、多实例语义不成立**。
- 前端用 `localStorage` 保存登录态：双人审批演示时主管在第二个标签登录会覆盖共享存储，销售标签请勿刷新（token 仍在内存中）。
- `AUTH_ALLOW_INSECURE_SECRET=1` 只用于本地与 CI：它绕过「默认密钥拒绝启动」这条安全检查，任何非测试环境开启都等于自废鉴权。
- **记忆召回是词汇级不是语义级**：字符二元组 + 覆盖率打分，同义改写（「下午」vs「午后」）召不回。这是刻意的：离线可跑、可解释。**知识检索**另有一套可插拔 embedding（`EMBEDDING_BACKEND=auto|hash|local`），但实测对标注集 Recall@1 无提升，只用于字面完全对不上时的兜底——能力边界与证据见 `backend/evals/retrieval_eval.json` 及 `backend/scripts/retrieval_eval.py`。
- **长期记忆是本项目的扩展，不是 Pi 的能力**：Pi 的记忆就是 `AGENTS.md` + 会话树；可撤销记忆库、召回、投毒门禁都是为了补上「谁写进来的、怎么撤回」这两问。文档里始终分开写，不混成「Pi 原生」。
- **投毒门禁是启发式**：挡的是明显的元指令、伪造角色行、特殊 token 与超长内容，挡不住措辞隐蔽的偏好污染。真生产需要人工审核队列，本项目没有做。
- **记忆写入目前只有显式接口**（`POST /api/memories`），没有「从对话里自动抽取偏好」：自动抽取要么靠模型（不可归因、会写入幻觉），要么靠规则（召回率低），我选择先不做而不是做个半成品。

## 9. 本系列项目

三个仓库互相独立、不共享代码，只共享方法论（上下文分层注入、工具执行治理、状态可追溯）：

| 仓库 | 定位 | 形态 |
|---|---|---|
| **p1-visittong**（本仓库） | 业务侧 Agent Runtime：会话 / Skill / 审批 / Trace | Web 工作台 + 后台观测 |
| [p2-ai-native-platform](https://github.com/whs2007/p2-ai-native-platform) | 研发侧流程工程化：阶段 / 门控 / 产物 / Hooks | CLI + 本地 Web 控制台 |
| [p3-agentops](https://github.com/whs2007/p3-agentops) | 通用 Agent 管控原型（P1 后端由其演化） | Web 控制台 |
