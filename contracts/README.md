# 双轨契约（Python 核心 ↔ TS/Pi 适配层）

这里的文件是两套实现的**唯一共同语言**。任何一侧改动字段，必须先改契约，再改实现，最后跑双轨对拍。

## 1. Schema（字段形状）

| 契约 | 文件 | Python 事实源 | TS 消费者 |
|---|---|---|---|
| 工具定义 | `tool.schema.json` | `app/skills/registry.py::ToolSpec` + `app/skills/tools.py` | Pi `defineTool` 的 `parameters` |
| 事件流 | `event.schema.json` | `app/agent/events.py::EventFactory` | 网关联调返回的 `events` |
| 会话条目 | `session-entry.schema.json` | `app/sessions/tree.py::export_jsonl` | `runtime-ts/src/session.ts` 投影 |

## 2. 导出物（真实内容，不是 schema）

| 文件 | 内容 | 生成方式 |
|---|---|---|
| `tools.json` | 10 个工具：name / label / description / **JSON Schema** / risk / scope / skill / card | `python backend/scripts/export_contracts.py` |
| `skills.json` | 8 个技能：name / label / description / **正文 prompt** / 声明式白名单 / **执行期授权集** | 同上 |
| `golden-cases.json` | 15 步双轨对拍剧本（覆盖追问 / 冲突 / 距离拒绝 / 审批 / 跨技能） | 手写，改动后跑对拍 |
| `version.json` | 契约版本与阶段 | 手写 |

TS 侧**只读导出物**，不 import Python、不需要 Python 环境即可装配（离线演示档）。
`export_contracts.py --check` 在导出物与代码不一致时返回非零 —— 可以挂 CI。

## 3. 铁律

1. **工具名不变**：10 个原子工具名与 `ToolSpec.name` 完全一致；TS 侧不得另起别名。
2. **schema 不手写**：TS 侧 `parameters` 必须来自 `tools.json`。手写一份是双轨漂移的头号来源（少一个 `required`、多一个 enum，模型调用就变味，而两边都「能跑」）。
3. **事件信封不变**：`{event, data}`，`data` 内含 `seq / ts / elapsed_ms`，两侧同源。
4. **会话必填字段**：`entry_id / parent_id / role / created_at / entry_type`；P1-1 起再加 `content_hash`（64 位 hex）与 `causality_id`。
5. **执行凭证随调用传递**：`ExecutionContract.describe()` 的 10 个字段进入每次工具调用上下文。
6. **契约版本先比，行为后比**：TS 侧 `loadContracts()` 版本不等直接拒绝启动。

## 4. 验收（都是真实存在的命令）

```bash
# 导出/校验导出物与代码是否一致（不一致退出码 1）
.venv-ci/Scripts/python.exe backend/scripts/export_contracts.py --check

# 双轨对拍：起两个服务实例 + 两份同种子库，跑 15 步剧本比对
.venv-ci/Scripts/python.exe backend/scripts/twin_parity.py

# TS 侧装配体检（10 工具 / 8 技能 / 系统提示分段），不调模型
cd runtime-ts && npm run info -- --skill todo_query

# 文档数字与结果文件对账
.venv-ci/Scripts/python.exe backend/scripts/verify_claims.py
```

对拍结果落在 `backend/evals/twin_parity.json`（随仓库提交，`verify_claims.py` 直接读它；`docs/evidence/` 另存一份给人翻）。设计与实测见 `docs/14-双轨一致性.md`。
