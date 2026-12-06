/**
 * 装配入口：一条 `createAgentSession()` 把契约、工具、技能、会话一次性接起来。
 *
 * 与 `backend/app/runtime/loader.py` 的对应关系（这是 P1-3 要证明的东西）：
 *
 * | 职责        | Python（自研 runtime）      | TS（Pi Agent SDK）                    |
 * |-------------|-----------------------------|---------------------------------------|
 * | 能力声明    | `ResourceLoader.reload()`   | `loadContracts()` + fail fast 校验     |
 * | 工具装配    | `ToolRegistry` 装饰器注册    | `defineTool()` × N                     |
 * | 技能注入    | `build_system_prompt()`     | `loadSkillsFromDir()` + loader 段装配   |
 * | 会话树      | `SessionTree`（SQLite DAG） | `SessionManager`（JSONL DAG）           |
 * | 能力边界    | `AgentSession.guard_tool()` | Python 侧 gate 统一裁决（网关）          |
 *
 * 最后一行是本阶段最重要的一条设计判断：**能力边界不重复实现**。TS 侧如果自己
 * 再判一次「这个技能能不能调这个工具」，就是两个真相 —— 两处判据迟早不一致，
 * 而不一致时没有任何测试会红。所以 guard 只留在 Python，TS 通过网关继承它。
 */
import { join } from "node:path";
import { createAgentSession, SessionManager } from "@earendil-works/pi-coding-agent";
import { loadContracts, type Contracts } from "./contracts.ts";
import { RuntimeGateway } from "./gateway.ts";
import { buildTools } from "./tools.ts";
import { createVisittongLoader, materializeSkills, type MaterializedSkills } from "./skills.ts";
import { entryHash } from "./session.ts";

export interface RuntimeOptions {
  /** 仓库根（含 contracts/ 与 backend/） */
  root: string;
  /** Python API 地址 */
  apiBase?: string;
  bearer?: string;
  /** 当前激活技能；单轮只注入一个技能正文 */
  skill: string;
  /** 业务会话 ID（Python 侧主键）；双轨对拍时两条轨用同一个 */
  sessionId: string;
  /** 只激活指定工具；缺省为契约里全部已启用工具 */
  activeTools?: string[];
  memoryBlock?: string;
  runtimeState?: string[];
  /** 会话落盘目录；缺省纯内存（对拍不需要留下会话文件） */
  sessionDir?: string;
}

export interface VisittongRuntime {
  contracts: Contracts;
  gateway: RuntimeGateway;
  session: Awaited<ReturnType<typeof createAgentSession>>["session"];
  /** Pi 的会话树（JSONL DAG）；对拍时用来落工具结果条目。 */
  sessionManager: SessionManager;
  skills: MaterializedSkills;
  toolNames: string[];
  systemPrompt: string;
  /** 切换激活技能（路由层每轮调用一次）。 */
  setActiveSkill(name: string): void;
  /** 当前激活技能。 */
  activeSkill(): string;
}

export async function createVisittongRuntime(
  options: RuntimeOptions,
): Promise<VisittongRuntime> {
  const contracts = loadContracts(options.root);
  const known = new Set(contracts.skills.map((s) => s.name));
  if (!known.has(options.skill)) {
    throw new Error(
      `未知技能：${options.skill}（可选：${[...known].sort().join(", ")}）`,
    );
  }

  const skills = materializeSkills(
    contracts.skills,
    join(options.root, "runtime-ts", ".skills"),
    contracts.version,
  );

  // 只装配归属当前技能的工具？不。Python 侧是「Agent 级授权 + 技能级归属校验」
  // 两层：工具在 Agent 里注册着，但执行时要求归属当前技能。TS 侧保持同样形状，
  // 否则「跨技能调用被拒」这条路径在双轨上根本走不到，对拍就成了假绿。
  const enabled = contracts.tools.filter((t) => t.enabled);
  const toolNames = options.activeTools ?? enabled.map((t) => t.name);

  const gateway = new RuntimeGateway(options.apiBase, options.bearer);
  // 激活技能是运行期状态：一次装配、每轮切换（与 Python 侧 router 每轮传 skill 同口径）。
  const activeSkill = { current: options.skill };
  const tools = buildTools(enabled, {
    gateway,
    sessionId: options.sessionId,
    skill: () => activeSkill.current,
  });

  const toolNamesForPrompt = contracts.tools
    .filter((t) => t.skill === options.skill && t.enabled)
    .map((t) => t.name);

  const activeContract = contracts.skills.find((s) => s.name === options.skill);
  const loader = createVisittongLoader({
    cwd: options.root,
    skills: skills.skills,
    activeSkill: options.skill,
    activePrompt: activeContract?.prompt ?? "",
    activeLabel: activeContract?.label ?? options.skill,
    toolNames: toolNamesForPrompt,
    memoryBlock: options.memoryBlock,
    runtimeState: options.runtimeState ?? [`- 当前时间：${new Date().toISOString()}`],
  });

  const sessionManager = options.sessionDir
    ? SessionManager.create(options.root, join(options.root, options.sessionDir))
    : SessionManager.inMemory(options.root);

  const { session } = await createAgentSession({
    cwd: options.root,
    noTools: "all",
    tools: toolNames,
    customTools: tools,
    resourceLoader: loader,
    sessionManager,
  });

  return {
    contracts,
    gateway,
    session,
    sessionManager,
    skills,
    toolNames,
    systemPrompt: loader.getSystemPrompt() ?? "",
    setActiveSkill: (name: string) => {
      if (!known.has(name)) throw new Error(`未知技能：${name}`);
      activeSkill.current = name;
    },
    activeSkill: () => activeSkill.current,
  };
}

/** 装配体检：给 CLI 与对拍脚本共用的可打印摘要。 */
export function describeRuntime(runtime: VisittongRuntime) {
  const all = runtime.session.getAllTools();
  return {
    contract_version: runtime.contracts.version,
    skills_loaded: runtime.skills.skills.length,
    skills_dir: runtime.skills.dir,
    tools_registered: all.length,
    tools_active: runtime.toolNames.length,
    tool_names: all.map((t) => t.name).sort(),
    has_session: Boolean(runtime.session),
    session_id: runtime.session.getSessionId?.() ?? null,
    system_prompt_chars: runtime.systemPrompt.length,
  };
}
