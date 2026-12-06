/**
 * Skill 装配：把 Python 的 SkillSpec 物化成 Pi 认的 skill 文件并加载。
 *
 * Pi 的 skill 是文件系统资源（`SKILL.md` + frontmatter），`ResourceLoader` 负责
 * 发现与校验，`formatSkillsForPrompt` 负责生成注入段。这里没有绕开 Pi 自己拼
 * 字符串 —— 用的是它的官方 `loadSkillsFromDir` / `formatSkillsForPrompt`，
 * 所以「同一份 Skill 定义被两个 runtime 消费」是字面成立的：
 * 正文来自同一个 `contracts/skills.json`，只是物化成了 Pi 需要的形态。
 *
 * 物化目录放在 `runtime-ts/.skills/`（已 gitignore）：它是导出物的派生，
 * 不该进仓库；每次装配重写，避免「改了导出物、加载的却是旧文件」。
 */
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import {
  createExtensionRuntime,
  formatSkillsForPrompt,
  loadSkillsFromDir,
  type ResourceLoader,
  type Skill,
} from "@earendil-works/pi-coding-agent";
import type { SkillContract } from "./contracts.ts";

/** 与 Python `app/agent/prompt.py` 的 PREAMBLE 同一份口径（角色 + 硬规则）。 */
export const PREAMBLE = `你是「拜访通」销售助手，帮助 BD 完成拜访计划、到店签到与拜访日志。
硬规则：
1. 只做当前技能范围内的事；跨技能需求先说明，让用户分多轮完成。
2. 客户、门店、时间、计划 ID 必须来自工具返回，不要编造。
3. 工具报错 / 被策略拦截 / 审批被拒时如实转述，不要尝试绕过。
4. 修改或取消计划前，先回显"要改哪个对象"。
5. 用户信息不全时只追问缺的槽位，不要重复确认已确认的信息。`;

/** Pi 用 `skill://name` 作为虚拟路径披露技能，便于模型按需读取。 */
export function skillPath(name: string): string {
  return `skill://${name}`;
}

export interface MaterializedSkills {
  dir: string;
  skills: Skill[];
  diagnostics: { path: string; error: string }[];
}

/**
 * 把技能契约写成 Pi 的 skill 目录结构：`<baseDir>/v<version>/<name>/SKILL.md`。
 *
 * 为什么目录带契约版本、且不做删除：宿主环境对批量删除有保护（Windows 上会
 * 命中 safe-delete guard），而「重建前清空目录」在这里本来也不是必需动作 ——
 * 带版本的目录天然隔离，旧版本留着只是占几十 KB。改名/删技能时若残留导致
 * 数量不符，下面的数量校验会**显式失败**并提示清理，不会静默加载到旧技能。
 *
 * frontmatter 只有 name / description：Pi 用它生成技能索引，正文（prompt）留在
 * 文件体里、由 loader 读入。正文不塞进 frontmatter 的原因是可读性
 * 与 YAML 转义风险 —— 提示词里有冒号、引号、换行。
 */
export function materializeSkills(
  skills: SkillContract[],
  baseDir: string,
  version: string,
): MaterializedSkills {
  const dir = join(baseDir, `v${version}`);
  mkdirSync(dir, { recursive: true });

  for (const skill of skills) {
    const target = join(dir, skill.name);
    mkdirSync(target, { recursive: true });
    const frontmatter = [
      "---",
      `name: ${skill.name}`,
      `description: ${yamlSafe(skill.description)}`,
      "---",
      "",
      skill.prompt.trim(),
      "",
    ].join("\n");
    writeFileSync(join(target, "SKILL.md"), frontmatter, "utf8");
  }

  const loaded = loadSkillsFromDir({ dir, source: "visittong-contracts" });
  if (loaded.skills.length !== skills.length) {
    // 少一个技能意味着某个 skill 的提示词永远不会被注入 —— 这种静默缺失
    // 只能靠数量对账发现，所以直接失败。
    throw new Error(
      `技能物化数量不符：契约 ${skills.length} 个，Pi 加载到 ${loaded.skills.length} 个`,
    );
  }
  return {
    dir,
    skills: loaded.skills,
    diagnostics: loaded.diagnostics.map((d) => ({
      path: String(d.path ?? ""),
      error: String(d.message ?? d.error ?? d),
    })),
  };
}

function yamlSafe(text: string): string {
  // 含冒号/引号/井号时用双引号包裹并转义，避免 frontmatter 解析出意外字段
  if (!/[:#"'\n]/.test(text)) return text;
  return JSON.stringify(text);
}

export interface VisittongLoaderOptions {
  cwd: string;
  /** Pi 加载到的技能索引（只有 name/description/filePath，不含正文） */
  skills: Skill[];
  /** 当前激活技能名；单轮只注入一个技能的正文（对齐 Python 的渐进披露）。 */
  activeSkill: string;
  /** 当前技能正文（来自契约导出物，不是文件读回 —— 单一真源）。 */
  activePrompt: string;
  /** 当前技能展示名。 */
  activeLabel: string;
  /** 当前技能真实暴露的工具名；空数组表示纯对话。 */
  toolNames: string[];
  /** 可注入的记忆块（分层记忆的 user/project 段）。 */
  memoryBlock?: string;
  /** 运行时状态行（时间 / 槽位），由调用方提供以便测试固定时间。 */
  runtimeState?: string[];
}

/**
 * 一个最小的 `ResourceLoader` 实现。
 *
 * 不用 `DefaultResourceLoader` 的原因：它会去读 `~/.pi/agent` 的配置、按 settings
 * 装 npm 包、加载项目 AGENTS.md —— 那是「开发者本机 CLI」的语义。双轨要证明的
 * 是「装配动作可复现」，所以装配来源必须是显式的契约导出物，不能依赖开发者
 * 本机有什么。技能发现与索引格式仍用 Pi 的官方函数。
 */
export function createVisittongLoader(options: VisittongLoaderOptions): ResourceLoader {
  const { cwd, skills, activeSkill, toolNames } = options;

  const active = skills.find((s) => s.name === activeSkill);
  const index = skills
    .map((s) => {
      const mark = s.name === activeSkill ? " ← 当前" : "";
      return `- ${s.name}（${skillPath(s.name)}）：${s.description}${mark}`;
    })
    .join("\n");

  const sections: string[] = [
    PREAMBLE,
    "",
    "# 技能索引（单轮只激活一个）",
    index,
  ];

  if (active) {
    // 单轮只注入一个技能的正文：8 份提示词同时在场会互相干扰，也会把
    // 「当前该做什么」稀释掉（Python 侧同口径）。
    sections.push(
      "",
      `# 当前技能：${options.activeLabel}（${options.activeSkill}）`,
      options.activePrompt.trim(),
    );
  }

  // Pi 的标准技能索引段（Agent Skills 规范的 XML 形态）。放在正文之后：
  // 它是「还有哪些技能」的提示，不该插在「当前做什么」中间。
  // 追加一句说明的原因：本 runtime 没有 read 工具，模型的技能正文已经内联，
  // 若照原文「Load a skill's file」，模型会去读一个它够不到的路径。
  const piIndex = formatSkillsForPrompt(active ? [active] : skills, "indirect");
  if (piIndex) {
    sections.push(piIndex, "（技能正文已内联注入，无需读取文件。）");
  }
  sections.push(`可用工具：${toolNames.length ? toolNames.join(", ") : "无（纯对话）"}`);
  if (options.memoryBlock) sections.push("", options.memoryBlock);
  if (options.runtimeState?.length) {
    sections.push("", "# 运行时状态", ...options.runtimeState);
  }
  sections.push(`[当前子 Skill: ${activeSkill}]`);

  const systemPrompt = sections.join("\n");
  const empty = () => ({ extensions: [], errors: [] as { path: string; error: string }[] });

  return {
    getExtensions: () => ({ ...empty(), runtime: createExtensionRuntime() }),
    getSkills: () => ({ skills, diagnostics: [] }),
    getPrompts: () => ({ prompts: [], diagnostics: [] }),
    getThemes: () => ({ themes: [], diagnostics: [] }),
    getAgentsFiles: () => ({ agentsFiles: [] }),
    getSystemPrompt: () => systemPrompt,
    getSystemPromptSource: () => ({ path: "visittong://system-prompt" }),
    getAppendSystemPrompt: () => [],
    getAppendSystemPromptSources: () => [],
    extendResources: () => undefined,
    reload: async () => undefined,
  } as ResourceLoader;
}
