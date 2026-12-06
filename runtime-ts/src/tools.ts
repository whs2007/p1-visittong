/**
 * 把 Python 导出的工具契约装配成 Pi SDK 的 ToolDefinition。
 *
 * 关键设计：**schema 不手写**。`parameters` 直接来自 `contracts/tools.json`，
 * 经 `Type.Unsafe` 包成 Pi 认的 TSchema。手写 schema 是双轨漂移的头号来源：
 * 少一个 `required`、多一个 enum，模型调用就会变味，而两边都「能跑」。
 *
 * 执行体一律走网关（见 `gateway.ts` 里的理由）。工具结果同时给两份：
 * - `content`：模型看到的那句话（与 Python 侧喂给模型的一致）；
 * - `details`：结构化终态（status/card/decision），双轨对拍比对的是这一份。
 */
import { defineTool } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import type { ToolContract } from "./contracts.ts";
import type { RuntimeGateway, ToolExecResult } from "./gateway.ts";

export interface ToolDetails {
  status: string;
  card: string | null;
  skill: string;
  risk: string;
  decision?: string;
  data: Record<string, unknown> | null;
  turnId: string;
  callId: string;
  traceId: string;
  eventNames: string[];
}

export interface ToolBuildOptions {
  gateway: RuntimeGateway;
  sessionId: string;
  /**
   * 当前激活技能。**可变的运行期状态**，不是装配期常量：
   * router 每轮决定激活哪个技能，工具归属校验按「当前技能」走
   * （与 Python 侧每次 turn 传 `skill` 同口径）。用 getter 而不是传值，
   * 是因为工具定义只装配一次、但每轮都要读最新值。
   */
  skill: () => string | undefined;
}

function summarize(contract: ToolContract): string {
  const risk = contract.risk === "high" ? "（高危，需人工审批）" : "";
  return `${contract.label}${risk}：${contract.description}`;
}

export function buildTools(
  contracts: ToolContract[],
  options: ToolBuildOptions,
) {
  const { gateway, sessionId, skill } = options;

  return contracts.map((contract) =>
    defineTool({
      name: contract.name,
      label: contract.label,
      description: summarize(contract),
      promptSnippet: `${contract.name} — ${contract.description}`,
      // JSON Schema -> TSchema。Unsafe 只是跳过类型推导，运行期校验仍按原 schema 走。
      parameters: Type.Unsafe<Record<string, unknown>>(contract.parameters),
      execute: async (_toolCallId: string, params: unknown) => {
        const args = (params ?? {}) as Record<string, unknown>;
        const result: ToolExecResult = await gateway.executeTool({
          sessionId,
          tool: contract.name,
          args,
          skill: skill(),
        });

        // 审批挂起不是「工具执行失败」，但模型本轮确实没拿到结果：
        // 用 isError + terminate 让它停下来等，而不是把「等审批」当成功去写总结。
        const pending = result.status === "approval_required";

        const details: ToolDetails = {
          status: result.status,
          // 卡片名从结构化结果里取：Python 侧把它放在 data.card.card_name
          card: pickCard(result.data),
          skill: result.skill,
          risk: result.risk ?? contract.risk,
          decision: result.decision,
          data: result.data,
          turnId: result.turn_id,
          callId: result.call_id,
          traceId: result.trace_id,
          eventNames: result.events.map((e) => e.event),
        };

        // 不做文案改写：`output` 是两条轨共用的「给模型/调用方读的那句话」，
        // 各自改写会让「同一输入同一输出」失效。审批挂起的文案由网关给出。
        return {
          content: [{ type: "text" as const, text: result.output }],
          details,
          isError: pending || result.status === "error" || result.status === "denied",
          terminate: pending,
        };
      },
    }),
  );
}

function pickCard(data: Record<string, unknown> | null): string | null {
  const card = (data ?? {}).card as { card_name?: string } | undefined;
  return card?.card_name ?? null;
}
