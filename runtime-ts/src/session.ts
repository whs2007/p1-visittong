/**
 * 会话契约投影层。
 *
 * Pi 的 `SessionManager` 条目字段是 `{ type, id, parentId, timestamp, ... }`，
 * 本项目契约（`contracts/session-entry.schema.json`）是
 * `{ entry_id, parent_id, created_at, entry_type, role, content, content_hash, ... }`。
 * 字段名不同不是问题 —— 两套运行时各有各的存储格式本来就是常态；
 * 问题在于**能不能无损映射过去**。这一层就是回答那个问题的：
 * 映射出来的条目若缺字段、类型不对，投影会直接报出来，而不是「看着差不多」。
 *
 * `entryHash` 与 Python `app/sessions/tree.py::_entry_hash` **逐字节一致**
 * （同 key 顺序、无空格分隔、同样不转义中文）。这是刻意做的：两条轨必须能
 * 独立算出同一个血缘哈希，否则「压缩前的原话没被改写」这句话在 TS 侧无法举证。
 */
import { createHash } from "node:crypto";
import type { SessionEntry } from "@earendil-works/pi-coding-agent";

export interface ContractEntry {
  entry_id: string;
  session_id: string;
  parent_id: string | null;
  role: string;
  content: string;
  tool_calls: string | null;
  card: string | null;
  is_leaf: number;
  tool_call_id: string | null;
  name: string | null;
  created_at: string;
  entry_type: string;
  content_hash: string;
  causality_id: string;
}

/**
 * 与 Python 同算法：sha256(json({role, content, tool_calls, card, entry_type, created_at},
 * sort_keys=True, separators=(",", ":"), ensure_ascii=False))
 *
 * 注意 `JSON.stringify(null) === "null"`、`undefined` 会丢 key —— 所以先把
 * 可空字段归一成 `null`，否则两边算出来的串长度都不一样。
 */
export function entryHash(input: {
  role: string;
  content: string;
  tool_calls?: string | null;
  card?: string | null;
  entry_type: string;
  created_at: string;
}): string {
  const payload = {
    role: input.role,
    content: input.content,
    tool_calls: input.tool_calls ?? null,
    card: input.card ?? null,
    entry_type: input.entry_type,
    created_at: input.created_at,
  };
  // key 顺序必须与 Python 的 sort_keys 一致：card, content, created_at, entry_type,
  // role, tool_calls
  const ordered = {
    card: payload.card,
    content: payload.content,
    created_at: payload.created_at,
    entry_type: payload.entry_type,
    role: payload.role,
    tool_calls: payload.tool_calls,
  };
  return createHash("sha256").update(JSON.stringify(ordered), "utf8").digest("hex");
}

export interface ProjectionReport {
  entries: number;
  projected: ContractEntry[];
  missing_fields: { entry_id: string; missing: string[] }[];
  ok: boolean;
}

/** 把 Pi 的 custom message 条目投影到本项目契约，并回报字段缺失。 */
export function projectEntries(
  entries: SessionEntry[],
  sessionId: string,
): ProjectionReport {
  const required = [
    "entry_id", "session_id", "parent_id", "role", "content",
    "created_at", "entry_type", "content_hash",
  ] as const;

  const projected: ContractEntry[] = [];
  const missing: { entry_id: string; missing: string[] }[] = [];

  for (const entry of entries) {
    const custom = entry as unknown as {
      type: string;
      id: string;
      parentId: string | null;
      timestamp: string;
      customType?: string;
      content?: unknown;
      details?: Record<string, unknown>;
    };
    if (custom.type !== "custom_message") continue;

    const content = typeof custom.content === "string" ? custom.content : JSON.stringify(custom.content);
    const details = custom.details ?? {};
    const role = String(details.role ?? "tool");
    const card = (details.card as string | null) ?? null;
    const name = (details.name as string | null) ?? null;
    const toolCallId = (details.toolCallId as string | null) ?? null;
    const entryType = String(custom.customType ?? custom.type);

    const value: ContractEntry = {
      entry_id: custom.id,
      session_id: sessionId,
      parent_id: custom.parentId ?? null,
      role,
      content,
      tool_calls: null,
      card,
      is_leaf: 0,
      tool_call_id: toolCallId,
      name,
      created_at: custom.timestamp,
      entry_type: entryType,
      content_hash: entryHash({
        role,
        content,
        card,
        entry_type: entryType,
        created_at: custom.timestamp,
      }),
      // Pi 没有血缘 ID 概念：它的 DAG 就是 parentId 链。这里用 parentId 派生出
      // 稳定的因果标识，保证「同一父节点下的同一内容」得到同一 ID。
      causality_id: `pi:${custom.parentId ?? "root"}`,
    };

    const absent = required.filter((key) => !value[key] && value[key] !== 0);
    if (absent.length) missing.push({ entry_id: custom.id, missing: [...absent] });
    projected.push(value);
  }

  return { entries: projected.length, projected, missing_fields: missing, ok: missing.length === 0 };
}
