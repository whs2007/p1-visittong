/**
 * 装配体检 CLI：`npm run info -- --skill todo_query`
 *
 * 不调模型、不需要 API Key，只证明「契约 + 技能 + 工具 + 会话」真的装配起来了。
 * 这是双轨演示的第一屏：能在终端看到 10 个工具、8 个技能、系统提示分几段。
 */
import { writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createVisittongRuntime, describeRuntime } from "./runtime.ts";

const here = fileURLToPath(new URL(".", import.meta.url));
const root = resolve(join(here, "..", ".."));

function arg(name: string, fallback?: string): string | undefined {
  const index = process.argv.indexOf(`--${name}`);
  if (index === -1) return fallback;
  return process.argv[index + 1];
}

const skill = arg("skill", "todo_query") ?? "todo_query";
const sessionId = arg("session", "local-preview") ?? "local-preview";
const apiBase = arg("api", process.env.VISITTONG_API ?? "http://127.0.0.1:8000") ?? "";
const out = arg("out");

const runtime = await createVisittongRuntime({ root, apiBase, sessionId, skill });
const info = {
  ...describeRuntime(runtime),
  // 供 claim registry 直接消费的稳定字段（不要靠解析人读的文本）
  contract_tools: runtime.contracts.tools.length,
  contract_skills: runtime.contracts.skills.length,
  system_prompt_has_preamble: runtime.systemPrompt.includes("拜访通"),
  system_prompt_active_skill: runtime.systemPrompt.includes(`[当前子 Skill: ${skill}]`),
};

if (out) {
  writeFileSync(out, JSON.stringify(info, null, 2) + "\n", "utf8");
}

console.log(JSON.stringify(info, null, 2));
if (!out) {
  console.log("\n--- 系统提示（前 40 行）---");
  console.log(runtime.systemPrompt.split("\n").slice(0, 40).join("\n"));
}
