/**
 * TS 轨 golden transcript 驱动：`npm run parity -- --out <file>`
 *
 * 走的是完整 Pi 链路，不是直接调 HTTP：
 *   1. `createAgentSession()` 装配 10 个 `defineTool` + 8 个 skill；
 *   2. 每一步从 **session 里取回 ToolDefinition**（`getToolDefinition`）——
 *      取得到，才说明这个工具真的注册进了 Pi 的运行时，而不是我们手里一个数组；
 *   3. 用 Pi 认的那份 schema 做参数校验（`Value.Check`）；
 *   4. 执行体落到网关（策略/审批/幂等/审计在 Python 侧统一裁决）。
 *
 * 输出的是原始记录，规范化与比对放在 Python 侧统一做 —— 两边用同一套规范化规则
 * 才公平，各写一份等于自己给自己判卷。
 */
import { readFileSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { Value } from "typebox/value";
import { relaxedSchema } from "./contracts.ts";
import { RuntimeGateway } from "./gateway.ts";
import { createVisittongRuntime } from "./runtime.ts";
import { entryHash, projectEntries } from "./session.ts";

/** 血缘哈希的一致性探针输入：两边用同一份固定内容算 sha256，结果必须相等。 */
const HASH_PROBE = {
  role: "tool",
  content: "签到成功：字节跳动，距离门店 320 米。",
  card: "checkin_result",
  entry_type: "tool_result",
  created_at: "2026-12-06T10:00:00+08:00",
};

const here = fileURLToPath(new URL(".", import.meta.url));
const root = resolve(join(here, "..", ".."));

function arg(name: string, fallback?: string): string {
  const index = process.argv.indexOf(`--${name}`);
  if (index === -1) {
    if (fallback !== undefined) return fallback;
    throw new Error(`缺少参数 --${name}`);
  }
  return process.argv[index + 1];
}

interface GoldenStep {
  id: string;
  skill: string;
  user: string;
  tool: string;
  args: Record<string, unknown>;
  set_var?: Record<string, string>;
  expect_status?: string;
}

interface GoldenFile {
  version: string;
  script: GoldenStep[];
}

const outPath = arg("out", join(root, "docs", "evidence", "parity-ts.json"));
const apiBase = arg("api", process.env.VISITTONG_API ?? "http://127.0.0.1:8000");

const golden = JSON.parse(
  readFileSync(join(root, "contracts", "golden-cases.json"), "utf8"),
) as GoldenFile;

const created = await new RuntimeGateway(apiBase).createSession("双轨对拍 · TS 轨");
const sessionId = created.session_id;
if (!sessionId) throw new Error(`创建会话失败：${JSON.stringify(created)}`);

const runtime = await createVisittongRuntime({
  root,
  apiBase,
  sessionId,
  skill: golden.script[0]?.skill ?? "todo_query",
});

const variables: Record<string, string> = {};
const records: Record<string, unknown>[] = [];

function substitute(value: unknown): unknown {
  if (typeof value === "string") {
    return value.replace(/\$\{(\w+)\}/g, (_m, name: string) => variables[name] ?? `\${${name}}`);
  }
  if (Array.isArray(value)) return value.map(substitute);
  if (value && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value)) out[k] = substitute(v);
    return out;
  }
  return value;
}

function pick(source: unknown, path: string): string | undefined {
  let cursor: unknown = source;
  for (const part of path.split(".")) {
    if (cursor && typeof cursor === "object") {
      cursor = (cursor as Record<string, unknown>)[part];
    } else {
      return undefined;
    }
  }
  return typeof cursor === "string" ? cursor : undefined;
}

for (const step of golden.script) {
  const base = { id: step.id, tool: step.tool, skill: step.skill };
  const def = runtime.session.getToolDefinition(step.tool);
  if (!def) {
    records.push({ ...base, status: "missing_tool", output: `Pi session 里没有工具 ${step.tool}` });
    continue;
  }

  runtime.setActiveSkill(step.skill);
  const args = substitute(step.args) as Record<string, unknown>;

  // 执行前校验：类型必须对，但**不拦缺必填** —— 缺参时要走 handler 的追问路径，
  // 而不是在 schema 层直接失败（Python 侧同语义，理由见 `relaxedSchema`）。
  const schema = relaxedSchema(def.parameters as Record<string, unknown>);
  const ok = Value.Check(schema as never, args);
  if (!ok) {
    records.push({
      ...base,
      status: "schema_invalid",
      output: JSON.stringify([...Value.Errors(schema as never, args)].slice(0, 3)),
    });
    continue;
  }

  try {
    const result = await def.execute(
      `parity_${step.id}`,
      args,
      undefined,
      undefined,
      {} as never,
    );
    const details = (result.details ?? {}) as Record<string, unknown>;
    records.push({
      ...base,
      status: details.status ?? (result.isError ? "error" : "ok"),
      output: (result.content ?? []).map((c) => ("text" in c ? c.text : "")).join(""),
      card: details.card ?? null,
      decision: details.decision ?? null,
      eventNames: details.eventNames ?? [],
      data: details.data ?? null,
      isError: Boolean(result.isError),
    });

    // 落一条 Pi 的会话条目：证明工具结果能进 SessionManager 的 DAG，
    // 并且能投影回本项目契约（字段名不同，语义要能对上）。
    runtime.sessionManager.appendCustomMessageEntry(
      "visittong.tool_result",
      String((result.content ?? []).map((c) => ("text" in c ? c.text : "")).join("")),
      false,
      {
        role: "tool",
        name: step.tool,
        card: details.card ?? null,
        toolCallId: details.callId ?? null,
        status: details.status ?? null,
      },
    );

    for (const [variable, path] of Object.entries(step.set_var ?? {})) {
      const value = pick({ data: details.data }, path);
      if (value) variables[variable] = value;
    }
  } catch (err) {
    records.push({ ...base, status: "exception", output: String(err) });
  }
}

const projection = projectEntries(runtime.sessionManager.getEntries(), sessionId);

const payload = {
  track: "ts-pi",
  contract_version: runtime.contracts.version,
  golden_version: golden.version,
  session_id: sessionId,
  skills_loaded: runtime.skills.skills.length,
  tools_registered: runtime.session.getAllTools().length,
  variables,
  steps: records,
  session_projection: {
    entries: projection.entries,
    ok: projection.ok,
    missing_fields: projection.missing_fields,
    // 只回传字段形状与哈希，不把整棵会话树塞进证据文件
    sample: projection.projected.slice(0, 2).map((e) => ({
      entry_id: e.entry_id,
      parent_id: e.parent_id,
      role: e.role,
      entry_type: e.entry_type,
      content_hash: e.content_hash,
      has_causality_id: Boolean(e.causality_id),
    })),
  },
  // 血缘哈希算法一致性探针：输入固定，Python 侧会用同一算法算一遍比对
  hash_probe: {
    input: HASH_PROBE,
    hash: entryHash(HASH_PROBE),
  },
};

writeFileSync(outPath, JSON.stringify(payload, null, 2) + "\n", "utf8");
console.log(
  JSON.stringify(
    {
      out: outPath,
      steps: records.length,
      failures: records.filter((r) => r.status !== "ok").map((r) => `${r.id}:${r.status}`),
    },
    null,
    2,
  ),
);
