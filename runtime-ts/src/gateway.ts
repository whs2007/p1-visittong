/**
 * Python Runtime 网关客户端。
 *
 * 为什么工具执行要回落到 Python：策略判定、审批挂起、幂等账本、FSM 校验、
 * 审计留痕、输出治理全在那边 —— 在 TS 里重写一遍等于制造第二个真相。
 * 双轨要证明的是「同一机制两种技术栈实现」，不是「两份业务逻辑恰好一致」。
 */

export interface RuntimeManifest {
  contract_version: string;
  counts: { tools: number; skills: number };
  backend: Record<string, string>;
  agents: string[];
}

export interface ToolExecRequest {
  sessionId: string;
  tool: string;
  args: Record<string, unknown>;
  skill?: string;
}

export interface GatewayEvent {
  event: string;
  data: Record<string, unknown>;
}

export interface ToolExecResult {
  status: string;
  output: string;
  data: Record<string, unknown> | null;
  tool: string;
  skill: string;
  decision?: string;
  risk?: string;
  latency_ms?: number;
  turn_id: string;
  call_id: string;
  trace_id: string;
  events: GatewayEvent[];
}

export class RuntimeGateway {
  readonly baseUrl: string;
  private readonly token: string | null;

  constructor(baseUrl = process.env.VISITTONG_API ?? "http://127.0.0.1:8000", token?: string) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.token = token ?? process.env.VISITTONG_TOKEN ?? null;
  }

  private async request<T>(path: string, init?: RequestInit): Promise<T> {
    const headers: Record<string, string> = { "content-type": "application/json" };
    if (this.token) headers.authorization = `Bearer ${this.token}`;
    const res = await fetch(`${this.baseUrl}${path}`, { ...init, headers });
    const text = await res.text();
    if (!res.ok) {
      // 把后端的业务错误码原样带出来：双轨对拍要能区分「网关拒绝」与「工具失败」
      throw new Error(`Runtime ${path} 失败 [${res.status}]：${text.slice(0, 400)}`);
    }
    return JSON.parse(text) as T;
  }

  manifest(): Promise<RuntimeManifest> {
    return this.request<RuntimeManifest>("/api/runtime/manifest");
  }

  async createSession(title = "双轨会话"): Promise<{ session_id: string }> {
    return this.request<{ session_id: string }>("/api/sessions", {
      method: "POST",
      body: JSON.stringify({ title }),
    });
  }

  executeTool(req: ToolExecRequest): Promise<ToolExecResult> {
    return this.request<ToolExecResult>("/api/runtime/tool", {
      method: "POST",
      body: JSON.stringify({
        session_id: req.sessionId,
        tool: req.tool,
        args: req.args,
        skill: req.skill ?? null,
      }),
    });
  }
}
