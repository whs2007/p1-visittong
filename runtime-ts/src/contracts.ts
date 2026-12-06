/**
 * 跨栈契约加载层。
 *
 * 唯一真源在 Python：`backend/scripts/export_contracts.py` 导出
 * `contracts/tools.json` / `contracts/skills.json`。TS 侧**只读导出物**，
 * 不 import Python、不需要 Python 环境就能启动 —— 这是「离线演示档」与
 * 「双轨对拍」都能成立的前提。
 *
 * 版本必须严格相等：工具 schema 漂移不会抛错，只会让模型调用参数悄悄变味，
 * 这种问题在演示里看不出来，所以启动时就 fail fast。
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";

export type Risk = "low" | "medium" | "high";

export interface ToolContract {
  name: string;
  label: string;
  description: string;
  //: 纯 JSON Schema（`contracts/tool.schema.json` 的 parameters 字段）
  parameters: Record<string, unknown>;
  risk: Risk;
  scope: "read" | "write";
  roles: string[];
  skill: string | null;
  enabled: boolean;
  slot_filling: boolean;
  card: string | null;
}

export interface SkillContract {
  name: string;
  label: string;
  description: string;
  prompt: string;
  //: 声明式白名单（提示词用），**不是**执行期授权集合
  tools: string[];
  //: 执行期授权集合：registry 里归属该 skill 且已启用的工具
  registered_tools: string[];
  card: string | null;
  status: string;
}

export interface Contracts {
  version: string;
  root: string;
  tools: ToolContract[];
  skills: SkillContract[];
}

const SUPPORTED = "0.2.0";

export function loadContracts(root: string): Contracts {
  const read = (name: string) =>
    JSON.parse(readFileSync(join(root, "contracts", name), "utf8")) as {
      contract_version: string;
      tools?: ToolContract[];
      skills?: SkillContract[];
    };

  const toolsFile = read("tools.json");
  const skillsFile = read("skills.json");
  const version = toolsFile.contract_version;

  if (version !== SUPPORTED) {
    throw new Error(
      `契约版本不匹配：TS 侧要求 ${SUPPORTED}，导出物是 ${version}。` +
        `重跑 backend/scripts/export_contracts.py 并同步 runtime-ts。`,
    );
  }
  if (skillsFile.contract_version !== version) {
    throw new Error(
      `tools.json(${version}) 与 skills.json(${skillsFile.contract_version}) 版本不一致，导出过程被打断过`,
    );
  }

  const tools = toolsFile.tools ?? [];
  const skills = skillsFile.skills ?? [];
  if (!tools.length || !skills.length) {
    throw new Error("契约导出物为空：工具或技能缺失，拒绝装配空 Agent");
  }

  // 交叉校验：技能声明的工具名必须都存在，否则技能正文会教模型调用不存在的工具
  const names = new Set(tools.map((t) => t.name));
  for (const skill of skills) {
    const missing = [...skill.tools, ...skill.registered_tools].filter((n) => !names.has(n));
    if (missing.length) {
      throw new Error(`技能 ${skill.name} 引用了未导出的工具：${missing.join(", ")}`);
    }
  }

  return { version, root, tools, skills };
}

/** 装配期授权集合：与 Python `authorized_tool_names()` 同一口径（按注册归属）。 */
export function toolsForSkill(contracts: Contracts, skill: string): ToolContract[] {
  return contracts.tools.filter((tool) => tool.skill === skill && tool.enabled);
}

/**
 * 执行前校验用的宽松 schema：去掉 `required`，保留属性类型。
 *
 * 为什么不是直接拿原 schema 硬校验：Python 侧的执行语义是「schema 是给模型的
 * 填参约束，执行期由 handler 兜底追问」—— `create_visit_plan` 缺 `planned_at`
 * 时返回 `need_input` 并给追问话术，而不是报错。Pi 的 schema 校验是硬的，
 * 直接拿带 required 的 schema 拦，会把「追问」这条正常业务路径整段砍掉，
 * 双轨对拍立刻就能看见（`create_plan_missing_slot` 那条）。
 *
 * 类型校验保留：`checkin.distance_m` 传字符串这种真错误，两边都该拦。
 * 缺必填字段不在这里判，交给 handler —— 它才知道该追问什么、怎么问。
 */
export function relaxedSchema(parameters: Record<string, unknown>): Record<string, unknown> {
  const clone = JSON.parse(JSON.stringify(parameters)) as Record<string, unknown>;
  delete clone.required;
  return clone;
}
