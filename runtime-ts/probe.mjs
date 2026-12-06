// P1-0 可行性探针：确认 Pi SDK 的 createAgentSession 能真实创建会话。
// 不调用模型、不发网络请求，只验证会话装配与工具注册。
import { createAgentSession, SessionManager } from '@earendil-works/pi-coding-agent';

const { session } = await createAgentSession({
  cwd: process.cwd(),
  noTools: 'all',
  sessionManager: SessionManager.inMemory(),
});

const tools = typeof session.getAllTools === 'function'
  ? await session.getAllTools()
  : session.agent?.state?.tools ?? [];

console.log(JSON.stringify({
  ok: true,
  sessionType: session.constructor?.name,
  sessionId: session.sessionId ?? null,
  toolCount: Array.isArray(tools) ? tools.length : Object.keys(tools ?? {}).length,
  hasPrompt: typeof session.prompt === 'function',
  hasAgent: Boolean(session.agent),
}, null, 2));
