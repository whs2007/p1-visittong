/* ============================================================
   * 拜访通 · BD 拜访 Agent — 单文件 Vue3 控制台（零构建）
   * 依赖：window.Vue（/static/vendor/vue.global.prod.js）
   * 接口契约：projects/p1-visittong/docs/04-数据模型与接口契约.md
   * ============================================================ */
  const { createApp } = Vue;
  const DEFAULT_USER_ID = 'sales-001';
  const DEBUG = new URLSearchParams(window.location.search).get('debug') === '1';
  function logError(...args) { if (DEBUG) console.warn('[VisitTong]', ...args); }

  const SKILL_LABELS = {
    todo_query: '待办查询', plan_create: '计划创建', plan_update: '计划修改',
    plan_cancel: '计划取消', checkin: '到店签到', visit_log: '拜访日志', chat: '通用对话'
  };
  const TOOL_LABELS = {
    query_customers: '查询客户', query_todos: '查询待办', query_plans: '查询计划',
    create_visit_plan: '创建计划', update_visit_plan: '修改计划', cancel_visit_plan: '取消计划',
    checkin: '到店签到', save_visit_log: '保存日志', transcribe_audio: '录音转写', send_notification: '发送通知'
  };
  const KNOWN_SKILLS = [
    { name: 'todo_query', label: '待办查询', description: '查询某天/今天的拜访待办与计划，返回列表卡片。', risk: 'low' },
    { name: 'plan_create', label: '计划创建', description: '用客户、门店、时间创建拜访计划；缺字段时追问。', risk: 'medium' },
    { name: 'plan_update', label: '计划修改', description: '修改已有拜访计划的时间/门店/主题，支持“刚才那个”。', risk: 'medium' },
    { name: 'plan_cancel', label: '计划取消', description: '取消拜访计划（高危，必须人工审批）。', risk: 'high' },
    { name: 'checkin', label: '到店签到', description: '校验定位距离，超范围触发审批或拒绝。', risk: 'medium' },
    { name: 'visit_log', label: '拜访日志', description: '把拜访内容整理成结构化日志并关联计划。', risk: 'low' }
  ];
  const PLAN_STATUS = { planned: '待拜访', checked_in: '已签到', checked_out: '已签退', done: '已完成', cancelled: '已取消' };
  const TODO_STATUS = { open: '待处理', done: '已完成', cancelled: '已取消' };
  const STATUS_TEXT = {
    success: '成功', failed: '失败', running: '运行中', ok: '成功', error: '异常',
    need_input: '待补充', rejected: '已拒绝', denied: '已拒绝', timeout: '已超时',
    pending: '待审批', approved: '已批准', cancelled: '已取消', planned: '待拜访',
    checked_in: '已签到', checked_out: '已签退', done: '已完成', open: '待处理',
    ENABLED: 'ENABLED', DISABLED: 'DISABLED', PROD: 'PROD', DEV: 'DEV'
  };
  const ICONS = {
    today: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="5" width="16" height="15" rx="3"></rect><path d="M8 3v4M16 3v4M4 10h16"></path></svg>',
    chat: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11.5a8 8 0 0 1-11.7 7.1L4 20l1.4-4.2A8 8 0 1 1 20 11.5Z"></path><path d="M8.5 10h7M8.5 13.5h4.5"></path></svg>',
    field: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 21s6-5.2 6-10a6 6 0 1 0-12 0c0 4.8 6 10 6 10Z"></path><circle cx="12" cy="11" r="2.2"></circle></svg>',
    admin: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><rect x="3.5" y="3.5" width="7" height="7" rx="2"></rect><rect x="13.5" y="3.5" width="7" height="7" rx="2"></rect><rect x="3.5" y="13.5" width="7" height="7" rx="2"></rect><rect x="13.5" y="13.5" width="7" height="7" rx="2"></rect></svg>',
    approvals: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 5 6v5.5c0 4.2 2.9 7.7 7 9.5 4.1-1.8 7-5.3 7-9.5V6l-7-3Z"></path><path d="m9 12 2 2 4-4"></path></svg>'
  };

  /* ---------- basic helpers ---------- */
  function pad2(n) { return n < 10 ? '0' + n : '' + n; }
  function num(v) { const n = Number(v); return Number.isFinite(n) ? n : 0; }
  function fmtMs(ms) {
    if (ms === null || ms === undefined || ms === '') return '—';
    const n = Number(ms);
    if (!Number.isFinite(n)) return '—';
    return n < 1000 ? Math.round(n) + ' ms' : (n / 1000).toFixed(1) + ' s';
  }
  function fmtClock(iso) {
    if (!iso) return '--:--';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '--:--';
    return pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }
  function fmtFull(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + ' ' + pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }
  function fmtRelative(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '—';
    const diff = Date.now() - d.getTime();
    if (diff >= 0 && diff < 60 * 1000) return '刚刚';
    if (diff >= 0 && diff < 60 * 60 * 1000) return Math.floor(diff / 60000) + ' 分钟前';
    const today = new Date();
    if (d.toDateString() === today.toDateString()) return '今天 ' + fmtClock(iso);
    return fmtFull(iso);
  }
  function todayLabelText() {
    const d = new Date();
    const week = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'][d.getDay()];
    return d.getFullYear() + '年' + (d.getMonth() + 1) + '月' + d.getDate() + '日 · ' + week;
  }
  function isToday(iso) {
    if (!iso) return false;
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return false;
    const n = new Date();
    return d.getFullYear() === n.getFullYear() && d.getMonth() === n.getMonth() && d.getDate() === n.getDate();
  }
  function jsonOneLine(v) {
    try { return JSON.stringify(v); } catch (err) { return String(v); }
  }
  function prettyJson(v) {
    try { return JSON.stringify(v, null, 2); } catch (err) { return String(v); }
  }
  function oneLine(v, max = 120) {
    if (v === null || v === undefined) return '';
    const s = (typeof v === 'string' ? v : jsonOneLine(v)).replace(/\s+/g, ' ').trim();
    return s.length > max ? s.slice(0, max) + '…' : s;
  }
  function parseMaybeJson(v) {
    if (typeof v !== 'string') return v;
    try { return JSON.parse(v); } catch (err) { return v; }
  }
  function statusText(s) { return STATUS_TEXT[s] || s || '—'; }
  function planStatusText(s) { return PLAN_STATUS[s] || s || '—'; }
  function planTone(s) { return badgeKind(s); }
  function todoStatusText(s) { return TODO_STATUS[s] || statusText(s); }
  function badgeKind(s) {
    const v = String(s || '').toLowerCase();
    if (['ok', 'success', 'approved', 'enabled', 'prod', 'done', 'checked_in', 'checked_out', 'active'].indexOf(v) >= 0) return 'ok';
    if (['error', 'failed', 'rejected', 'denied', 'timeout', 'cancelled'].indexOf(v) >= 0) return 'bad';
    if (['running', 'pending', 'need_input', 'planned', 'open', 'dev'].indexOf(v) >= 0) return 'warn';
    return 'muted';
  }
  function riskKind(r) { return r === 'high' ? 'risk-high' : r === 'medium' ? 'risk-med' : 'risk-low'; }
  function riskText(r) { return r === 'high' ? '高危' : r === 'medium' ? '中危' : '低危'; }
  function skillLabel(name) { return SKILL_LABELS[name] || name || '通用对话'; }
  function toolLabel(name) { return TOOL_LABELS[name] || name || '工具'; }
  function changeFieldLabel(field) {
    return ({ planned_at: '时间', store_id: '门店', topic: '主题', duration_min: '时长', status: '状态' })[field] || field || '字段';
  }
  function slotLabel(key) {
    return ({ customer: '客户', customer_id: '客户', planned_at: '时间', store: '门店', store_id: '门店', summary: '内容', plan_id: '计划', field: '修改项' })[key] || key;
  }
  function actionLabel(id) {
    return ({ reschedule: '改约', cancel: '取消', checkin: '签到', log: '写日志', save: '保存', select: '选择' })[id] || id || '操作';
  }
  function actionSkill(id, cardName) {
    if (String(id || '').indexOf('c_') === 0) return 'plan_create';
    if (cardName === 'customer_choice') return 'plan_create';
    return ({ reschedule: 'plan_update', cancel: 'plan_cancel', checkin: 'checkin', log: 'visit_log', save: 'visit_log' })[id] || 'chat';
  }
  const TITLE_STORE_KEY = 'visittong.session.titles';
  function loadLocalTitles() {
    try {
      const raw = window.localStorage.getItem(TITLE_STORE_KEY);
      const data = raw ? JSON.parse(raw) : {};
      return data && typeof data === 'object' ? data : {};
    } catch (err) { return {}; }
  }
  function saveLocalTitles(titles) {
    try { window.localStorage.setItem(TITLE_STORE_KEY, JSON.stringify(titles || {})); } catch (err) { /* ignore */ }
  }

  /* ---------- auth storage ---------- */
  const AUTH_KEY = 'visittong.auth';
  const AUTH_STORAGE_FALLBACK = { token: '', user: null, expires_at: 0 };
  function tokenExpired(expiresAt) {
    if (!expiresAt) return false;
    const ms = Number(expiresAt) < 100000000000 ? Number(expiresAt) * 1000 : Number(expiresAt);
    return Number.isFinite(ms) && ms > 0 && ms <= Date.now();
  }
  function loadAuthState() {
    try {
      const raw = window.localStorage.getItem(AUTH_KEY);
      const data = raw ? JSON.parse(raw) : null;
      if (!data || !data.token) return Object.assign({}, AUTH_STORAGE_FALLBACK);
      if (tokenExpired(data.expires_at)) {
        window.localStorage.removeItem(AUTH_KEY);
        return Object.assign({}, AUTH_STORAGE_FALLBACK);
      }
      return { token: data.token, user: data.user || null, expires_at: data.expires_at || 0 };
    } catch (err) { return Object.assign({}, AUTH_STORAGE_FALLBACK); }
  }
  function saveAuthState(token, user, expiresAt) {
    try {
      window.localStorage.setItem(AUTH_KEY, JSON.stringify({ token: token, user: user || null, expires_at: expiresAt || 0 }));
    } catch (err) { /* ignore */ }
  }
  function clearAuthState() {
    try { window.localStorage.removeItem(AUTH_KEY); } catch (err) { /* ignore */ }
  }
  const INITIAL_AUTH = loadAuthState();

  /* ---------- normalizers ---------- */
  function extractList(data, keys) {
    if (Array.isArray(data)) return data;
    if (!data || typeof data !== 'object') return [];
    for (const key of keys) if (Array.isArray(data[key])) return data[key];
    if (Array.isArray(data.items)) return data.items;
    if (Array.isArray(data.data)) return data.data;
    return [];
  }
  function normalizePlan(raw) {
    const p = raw || {};
    const customerObj = p.customer && typeof p.customer === 'object' ? p.customer : null;
    const storeObj = p.store && typeof p.store === 'object' ? p.store : null;
    return {
      plan_id: p.plan_id || p.id || '',
      customer_id: p.customer_id || (customerObj && customerObj.customer_id) || '',
      customer_name: p.customer_name || (typeof p.customer === 'string' ? p.customer : (customerObj && (customerObj.name || customerObj.customer_name))) || p.customer_alias || '',
      store_id: p.store_id || (storeObj && storeObj.store_id) || '',
      store_name: p.store_name || (typeof p.store === 'string' ? p.store : (storeObj && (storeObj.name || storeObj.store_name))) || '',
      store_address: p.store_address || (storeObj && storeObj.address) || '',
      planned_at: p.planned_at || p.time || p.scheduled_at || '',
      duration_min: p.duration_min === undefined ? 60 : p.duration_min,
      topic: p.topic || p.title || '客户拜访',
      status: p.status || 'planned',
      version: p.version === undefined ? 1 : p.version,
      owner_id: p.owner_id || '',
      created_at: p.created_at || '',
      updated_at: p.updated_at || '',
      lng: p.lng, lat: p.lat,
      customer: customerObj, store: storeObj,
      raw: p
    };
  }
  function normalizeTodo(raw) {
    const t = raw || {};
    return {
      todo_id: t.todo_id || t.id || '',
      title: t.title || t.content || '待办事项',
      due_at: t.due_at || '',
      status: t.status || 'open',
      plan_id: t.plan_id || '',
      planned_at: t.planned_at || '',
      plan_status: t.plan_status || '',
      customer_name: t.customer_name || '',
      raw: t
    };
  }
  function normalizeSession(raw) {
    const s = raw || {};
    return {
      session_id: s.session_id || s.id || '',
      title: s.title || '新会话',
      updated_at: s.updated_at || s.created_at || '',
      created_at: s.created_at || '',
      status: s.status || 'idle',
      message_count: num(s.message_count),
      raw: s
    };
  }
  function normalizeCard(raw) {
    let c = parseMaybeJson(raw);
    if (!c || typeof c !== 'object') return null;
    if (c.card && typeof c.card === 'object' && !c.card_name) c = c.card;
    return {
      card_name: c.card_name || c.name || 'card',
      data: (c.data && typeof c.data === 'object') ? c.data : {},
      actions: Array.isArray(c.actions) ? c.actions : []
    };
  }
  function normalizeMessage(raw) {
    const m = raw || {};
    let cards = [];
    const single = normalizeCard(m.card);
    if (single) cards.push(single);
    if (Array.isArray(m.cards)) cards = cards.concat(m.cards.map(normalizeCard).filter(Boolean));
    return {
      id: 0,
      role: m.role === 'user' ? 'user' : 'assistant',
      content: m.content || '',
      ts: m.ts || m.created_at || '',
      action: false,
      route: null,
      hints: [],
      tools: [],
      cards: cards,
      footer: null,
      error: null,
      pending: false
    };
  }
  function buildHistoryMessages(rawList, startId) {
    const out = [];
    let seq = startId || 0;
    let lastAssistant = null;
    (rawList || []).forEach(raw => {
      const m = raw || {};
      if (m.role === 'user') {
        let content = m.content || '';
        if (content.indexOf('[卡片]') === 0) content = '▶ 卡片操作：' + content.slice(4).trim();
        const msg = normalizeMessage({ role: 'user', content: content, ts: m.ts || m.created_at });
        msg.id = ++seq;
        out.push(msg);
        lastAssistant = null;
      } else if (m.role === 'assistant') {
        const msg = normalizeMessage({ role: 'assistant', content: m.content, card: m.card, ts: m.ts || m.created_at });
        msg.id = ++seq;
        out.push(msg);
        lastAssistant = msg;
      } else if (m.role === 'tool') {
        const card = normalizeCard(m.card);
        if (!card) return;
        if (!lastAssistant) {
          lastAssistant = normalizeMessage({ role: 'assistant', content: '', ts: m.ts || m.created_at });
          lastAssistant.id = ++seq;
          out.push(lastAssistant);
        }
        lastAssistant.cards.push(card);
      }
    });
    const merged = [];
    out.forEach(m => {
      const prev = merged.length ? merged[merged.length - 1] : null;
      if (m.role === 'assistant' && prev && prev.role === 'assistant') {
        prev.cards = prev.cards.concat(m.cards || []);
        if (m.content) prev.content = prev.content ? prev.content + '\n' + m.content : m.content;
        return;
      }
      merged.push(m);
    });
    return merged.filter(m => !(m.role === 'assistant' && !m.content && (!m.cards || !m.cards.length)));
  }
  function normalizeApproval(raw) {
    const a = raw || {};
    return {
      approval_id: a.approval_id || a.id || '',
      trace_id: a.trace_id || '',
      session_id: a.session_id || '',
      tool: a.tool || 'unknown',
      label: a.label || toolLabel(a.tool),
      args: typeof a.args === 'string' ? parseMaybeJson(a.args) : (a.args || {}),
      risk: a.risk || 'high',
      reason: a.reason || '',
      status: a.status || 'pending',
      created_at: a.created_at || '',
      expires_at: a.expires_at || '',
      decided_at: a.decided_at || '',
      decision_reason: a.decision_reason || '',
      // 一次性决策令牌：服务端生成、随单下发、用后即废（重放返回 409）
      decision_nonce: a.decision_nonce || ''
    };
  }
  function normalizeTraceSummary(raw) {
    const t = raw || {};
    return {
      trace_id: t.trace_id || t.id || '',
      session_id: t.session_id || '',
      input: t.input || '',
      status: t.status || 'running',
      latency_ms: num(t.latency_ms),
      tool_calls: num(t.tool_calls),
      tokens_in: num(t.tokens_in),
      tokens_out: num(t.tokens_out),
      skill: t.skill || '',
      error: t.error || '',
      created_at: t.created_at || '',
      raw: t
    };
  }
  function normalizeStatRow(name, raw) {
    const s = raw || {};
    return {
      name: name || s.name || '',
      label: s.label || (name ? toolLabel(name) : ''),
      calls: num(s.calls),
      failed: num(s.failed),
      avg_ms: num(s.avg_ms),
      status: s.status || '',
      skill: s.skill || ''
    };
  }
  function emptyStats() {
    return {
      summary: { success_rate: 0, success: 0, failed: 0, total: 0, running: 0 },
      latency: { p50: 0, p95: 0, p99: 0, avg: 0 },
      calls: { skill: 0, tool: 0 },
      skills: [], tools: [], recent: []
    };
  }
  function normalizeStats(data) {
    const d = data || {};
    const sr = d.summary || {};
    const summary = {
      success: num(sr.success), failed: num(sr.failed), total: num(sr.total),
      running: num(sr.running), success_rate: num(sr.success_rate)
    };
    if (!summary.success_rate && summary.total) summary.success_rate = Math.round(summary.success / summary.total * 100);
    const lr = d.latency || {};
    const latency = { p50: num(lr.p50), p95: num(lr.p95), p99: num(lr.p99), avg: num(lr.avg) };
    const calls = { skill: num((d.calls || {}).skill), tool: num((d.calls || {}).tool) };
    let skills = Array.isArray(d.skills) ? d.skills.map(s => normalizeStatRow(s.name, s)) : [];
    let tools = Array.isArray(d.tools) ? d.tools.map(t => normalizeStatRow(t.name, t)) : [];
    if (!tools.length && d.tool_stats && typeof d.tool_stats === 'object') {
      tools = Object.keys(d.tool_stats).map(name => normalizeStatRow(name, d.tool_stats[name]));
    }
    if (!skills.length && d.skill_stats && typeof d.skill_stats === 'object') {
      skills = Object.keys(d.skill_stats).map(name => {
        const row = normalizeStatRow(name, d.skill_stats[name]);
        row.label = skillLabel(name);
        return row;
      });
    }
    if (!skills.length && tools.length) {
      const grouped = {};
      tools.forEach(t => {
        const key = t.skill || 'other';
        if (!grouped[key]) grouped[key] = { name: key, label: skillLabel(key), calls: 0, failed: 0, avg_ms: 0, status: '' };
        grouped[key].calls += t.calls;
        grouped[key].failed += t.failed;
        grouped[key].avg_ms += t.avg_ms * t.calls;
      });
      skills = Object.keys(grouped).map(k => {
        const g = grouped[k];
        g.avg_ms = g.calls ? Math.round(g.avg_ms / g.calls) : 0;
        return g;
      });
    }
    const recent = extractList(d, ['recent', 'traces', 'recent_traces']).map(normalizeTraceSummary);
    return { summary, latency, calls, skills, tools, recent };
  }
  function normalizeCatalog(data) {
    const root = data && data.catalog ? data.catalog : (data || {});
    let rawTools = extractList(root, ['tools', 'items', 'data']);
    if (!rawTools.length && Array.isArray(data)) rawTools = data;
    let rawSkills = extractList(root, ['skills']);
    if (!rawSkills.length) rawSkills = rawTools.filter(t => t && t.kind === 'skill');
    const toolRows = rawTools.filter(t => t && t.name && t.kind !== 'skill').map(t => ({
      name: t.name,
      label: t.label || toolLabel(t.name),
      description: t.description || '',
      risk: t.risk || 'low',
      enabled: t.enabled !== false,
      status: t.status || (t.enabled === false ? 'DISABLED' : 'ENABLED'),
      skill: t.skill || '',
      params_schema: t.params_schema || t.parameters || {},
      raw: t
    }));
    const map = {};
    KNOWN_SKILLS.forEach(s => { map[s.name] = Object.assign({}, s, { status: 'PROD', enabled: true, tools: [] }); });
    rawSkills.forEach(raw => {
      const name = raw.name || raw.skill || '';
      if (!name) return;
      const base = map[name] || { name, label: skillLabel(name), description: '', risk: 'low', status: 'PROD', enabled: true, tools: [] };
      map[name] = Object.assign({}, base, raw, {
        name, label: raw.label || base.label, description: raw.description || base.description,
        risk: raw.risk || base.risk, status: raw.status || base.status || 'PROD', enabled: raw.enabled !== false,
        tools: Array.isArray(raw.tools) ? raw.tools : base.tools
      });
    });
    toolRows.forEach(t => {
      if (t.skill && !map[t.skill]) map[t.skill] = { name: t.skill, label: skillLabel(t.skill), description: '', risk: 'low', status: 'PROD', enabled: true, tools: [] };
    });
    const skills = Object.keys(map).map(name => {
      const s = map[name];
      return Object.assign({}, s, { tools: (s.tools && s.tools.length) ? s.tools : toolRows.filter(t => t.skill === name).map(t => t.name) });
    });
    return { skills, tools: toolRows };
  }
  function normalizeTraceDetail(data) {
    const d = data || {};
    const trace = normalizeTraceSummary(d.trace || d);
    let events = Array.isArray(d.events) ? d.events : [];
    events = events.map((e, i) => ({
      seq: e.seq === undefined ? i + 1 : e.seq,
      type: e.type || 'event',
      name: e.name || e.type || '事件',
      status: e.status || 'ok',
      latency_ms: num(e.latency_ms),
      ts: e.ts || '',
      payload: typeof e.payload === 'string' ? parseMaybeJson(e.payload) : (e.payload || {})
    }));
    return { trace, events };
  }

  /* ---------- Trace timeline ---------- */
  const TraceTimeline = {
    props: { events: { type: Array, default: () => [] } },
    methods: {
      fmtMs, fmtFull,
      statusText, skillLabel,
      jsonText(payload) { return prettyJson(payload); },
      badgeOf(s) { return badgeKind(s); },
      toneOf(ev) {
        const s = String(ev.status || '').toLowerCase();
        if (ev.type === 'error' || ['failed', 'error', 'rejected', 'timeout'].indexOf(s) >= 0) return 'bad';
        if (['running', 'pending', 'need_input'].indexOf(s) >= 0) return 'warn';
        if (ev.type === 'approval_required' || ev.type === 'slot_fill') return 'warn';
        if (ev.type === 'approval_result') return ev.payload && ev.payload.decision === 'rejected' ? 'bad' : 'ok';
        if (['route', 'skill_select', 'llm_call', 'card'].indexOf(ev.type) >= 0) return 'info';
        if (ev.type === 'tool_call' || ev.type === 'tool_result') return ev.status === 'error' ? 'bad' : 'ok';
        return 'muted';
      },
      summaryOf(ev) {
        const p = ev.payload || {};
        return oneLine(p.text || p.output || p.question || p.reason || p.skill || '', 90);
      },
      hasPayload(p) { return !!p && typeof p === 'object' && Object.keys(p).length > 0; }
    },
    template: `
      <div class="timeline" v-if="events.length">
        <div class="tl-item" v-for="(ev, i) in events" :key="i">
          <div class="tl-rail"><span class="tl-dot" :class="'tone-' + toneOf(ev)"></span></div>
          <div class="tl-card">
            <div class="tl-head">
              <span class="tl-name">{{ ev.name || ev.type }}</span>
              <span class="badge tiny" :class="badgeOf(ev.status)" v-if="ev.status">{{ statusText(ev.status) }}</span>
              <span class="tl-lat" v-if="ev.latency_ms">{{ fmtMs(ev.latency_ms) }}</span>
              <span class="tl-ts">{{ fmtFull(ev.ts) }}</span>
            </div>
            <div class="tl-sub"><code>{{ ev.type }}</code><span v-if="summaryOf(ev)">{{ summaryOf(ev) }}</span><span v-if="ev.payload && ev.payload.skill">{{ skillLabel(ev.payload.skill) }}</span></div>
            <details class="tl-json" v-if="hasPayload(ev.payload)">
              <summary>payload</summary>
              <pre>{{ jsonText(ev.payload) }}</pre>
            </details>
          </div>
        </div>
      </div>
      <div class="tl-empty" v-else>暂无事件</div>
    `
  };

  /* ---------- business card component ---------- */
  const BizCard = {
    props: { card: { type: Object, required: true }, disabled: { type: Boolean, default: false } },
    emits: ['action', 'open-plan', 'choice'],
    computed: {
      name() { return this.card.card_name || 'card'; },
      data() { return (this.card && this.card.data) || {}; },
      title() {
        return ({
          visit_plan: '拜访计划', todo_list: '拜访待办', plan_list: '拜访计划',
          customer_choice: '选择客户', checkin_result: '签到结果', visit_log: '拜访日志'
        })[this.name] || '业务卡片';
      },
      icon() {
        const map = {
          visit_plan: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><rect x="4" y="5" width="16" height="15" rx="3"></rect><path d="M8 3v4M16 3v4M4 10h16"></path></svg>',
          todo_list: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M5 6.5h14M5 12h14M5 17.5h9"></path></svg>',
          customer_choice: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="12" cy="8.5" r="3"></circle><path d="M5.5 20a6.5 6.5 0 0 1 13 0"></path></svg>',
          checkin_result: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 21s6-5.2 6-10a6 6 0 1 0-12 0c0 4.8 6 10 6 10Z"></path><circle cx="12" cy="11" r="2.2"></circle></svg>',
          visit_log: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M6 3.5h9l3.5 3.5v13.5H6z"></path><path d="M9 9h6M9 12.5h6M9 16h4"></path></svg>'
        };
        return map[this.name] || '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="4" y="4" width="16" height="16" rx="3"></rect></svg>';
      },
      plan() { return normalizePlan(this.data); },
      candidates() {
        const d = this.data;
        return (d.candidates || d.customers || d.options || d.matches || []).filter(c => c && (c.name || c.customer_id));
      },
      listRows() {
        const rows = [];
        const todos = this.data.todos || (/todo_list/.test(this.name) ? (Array.isArray(this.data) ? this.data : []) : []);
        (todos || []).forEach(t => {
          const todo = normalizeTodo(t);
          rows.push({
            key: 'todo-' + todo.todo_id + '-' + rows.length,
            time: fmtClock(todo.due_at),
            title: todo.title,
            sub: [todo.customer_name, todo.plan_status ? planStatusText(todo.plan_status) : ''].filter(Boolean).join(' · '),
            statusText: todoStatusText(todo.status),
            tone: badgeKind(todo.status),
            plan_id: todo.plan_id
          });
        });
        const plans = this.data.plans || (/plan_list/.test(this.name) ? (Array.isArray(this.data) ? this.data : []) : []);
        (plans || []).forEach(p => {
          const plan = normalizePlan(p);
          rows.push({
            key: 'plan-' + plan.plan_id + '-' + rows.length,
            time: fmtClock(plan.planned_at),
            title: [plan.customer_name || '客户', plan.topic || '客户拜访'].join(' · '),
            sub: plan.store_name || '未指定门店',
            statusText: planStatusText(plan.status),
            tone: planTone(plan.status),
            plan_id: plan.plan_id
          });
        });
        return rows;
      },
      diffRows() {
        const d = this.data;
        const rows = [];
        const changes = d.changes || d.change_log || d.diff;
        if (Array.isArray(changes)) {
          changes.forEach(c => {
            const field = c.field || c.name || '';
            const oldv = c.old_value !== undefined ? c.old_value : c.old;
            const newv = c.new_value !== undefined ? c.new_value : c.new;
            if (oldv !== undefined || newv !== undefined) rows.push({ field, label: changeFieldLabel(field), old: String(oldv === undefined ? '—' : oldv), new: String(newv === undefined ? '—' : newv) });
          });
        } else if (d.before && d.after && typeof d.before === 'object' && typeof d.after === 'object') {
          Object.keys(d.after).forEach(field => {
            if (String(d.before[field]) !== String(d.after[field])) rows.push({ field, label: changeFieldLabel(field), old: String(d.before[field] === undefined ? '—' : d.before[field]), new: String(d.after[field] === undefined ? '—' : d.after[field]) });
          });
        }
        return rows;
      },
      statusText() {
        if (this.name === 'visit_plan') return planStatusText(this.plan.status);
        if (this.name === 'checkin_result') return '已签到';
        if (this.name === 'visit_log') return '已记录';
        if (this.data.status) return statusText(this.data.status);
        return '';
      },
      statusTone() {
        if (this.name === 'visit_plan') return planTone(this.plan.status);
        if (this.name === 'checkin_result' || this.name === 'visit_log') return 'ok';
        return badgeKind(this.data.status);
      },
      idText() { return this.name === 'visit_plan' ? this.plan.plan_id : (this.name === 'visit_log' ? (this.data.log_id || '') : ''); },
      cardActions() {
        let actions = Array.isArray(this.card.actions) ? this.card.actions.slice() : [];
        if (!actions.length && this.name === 'visit_plan') {
          actions = [
            { action_id: 'reschedule', label: '改约', skill_name: 'plan_update' },
            { action_id: 'checkin', label: '签到', skill_name: 'checkin' },
            { action_id: 'cancel', label: '取消', skill_name: 'plan_cancel' }
          ];
        }
        if (this.name === 'visit_plan' || this.name === 'checkin_result') {
          actions = actions.filter(a => a && a.action_id !== 'log');
        }
        return actions;
      },
      genericFields() {
        const out = [];
        Object.keys(this.data || {}).forEach(key => {
          const v = this.data[key];
          if (v === null || v === undefined || typeof v === 'object') return;
          out.push({ key, value: String(v) });
        });
        return out.slice(0, 8);
      }
    },
    methods: {
      fmtClock, fmtFull, planStatusText, planTone, todoStatusText, badgeKind, actionLabel,
      act(action) {
        this.$emit('action', { card: this.card, action: action, payload: this.payloadFor(action) });
      },
      payloadFor(action) {
        const payload = Object.assign({}, action.payload || {});
        const d = this.data || {};
        ['plan_id', 'customer_id', 'store_id', 'todo_id', 'log_id'].forEach(k => {
          if (d[k] !== undefined && d[k] !== null && payload[k] === undefined) payload[k] = d[k];
        });
        if (this.name === 'customer_choice') {
          const c = this.candidates.find(x => x.customer_id === action.action_id || x.id === action.action_id);
          if (c) {
            payload.customer_id = c.customer_id || c.id || action.action_id;
            payload.customer = c.name || '';
          } else if (String(action.action_id || '').indexOf('c_') === 0) {
            payload.customer_id = action.action_id;
          }
        }
        return payload;
      },
      openRow(row) { if (row.plan_id) this.$emit('open-plan', row.plan_id); },
      choose(candidate) { this.$emit('choice', { card: this.card, candidate: candidate }); }
    },
    template: `
      <div class="biz-card" :class="'biz-' + name">
        <div class="biz-head">
          <span class="biz-ico" v-html="icon"></span>
          <span class="biz-title">{{ title }}</span>
          <span class="badge" :class="statusTone" v-if="statusText">{{ statusText }}</span>
          <span class="biz-id" v-if="idText">{{ idText }}</span>
        </div>

        <template v-if="name === 'visit_plan'">
          <div class="biz-grid">
            <div class="biz-field"><span>客户</span><b>{{ plan.customer_name || '未指定' }}</b></div>
            <div class="biz-field"><span>门店</span><b>{{ plan.store_name || '未指定门店' }}</b></div>
            <div class="biz-field"><span>时间</span><b>{{ fmtFull(plan.planned_at) }}</b></div>
            <div class="biz-field"><span>主题</span><b>{{ plan.topic || '客户拜访' }}</b></div>
          </div>
          <div class="biz-diff" v-if="diffRows.length">
            <div class="biz-section-label">变更内容</div>
            <div class="diff-row" v-for="d in diffRows" :key="d.field">
              <span class="muted">{{ d.label }}</span><span class="old">{{ d.old }}</span><span class="arrow">→</span><span class="new">{{ d.new }}</span>
            </div>
          </div>
          <div class="biz-actions" v-if="cardActions.length">
            <button v-for="a in cardActions" :key="a.action_id" class="btn mini" :class="{ primary: a.action_id === 'checkin' }" :disabled="disabled" @click="act(a)">{{ a.label || actionLabel(a.action_id) }}</button>
          </div>
        </template>

        <template v-else-if="name === 'todo_list' || name === 'plan_list'">
          <div class="biz-day" v-if="data.day">日期：{{ data.day }}</div>
          <div class="biz-list">
            <button v-for="row in listRows" :key="row.key" class="biz-row" :disabled="disabled || !row.plan_id" @click="openRow(row)">
              <span class="biz-row-time">{{ row.time }}</span>
              <span class="biz-row-main"><b>{{ row.title }}</b><em>{{ row.sub }}</em></span>
              <span class="badge" :class="row.tone">{{ row.statusText }}</span>
            </button>
            <div class="biz-empty" v-if="!listRows.length">暂无记录</div>
          </div>
        </template>

        <template v-else-if="name === 'customer_choice'">
          <div class="biz-candidates">
            <button v-for="c in candidates" :key="c.customer_id || c.name" class="candidate" :disabled="disabled" @click="choose(c)">
              <span class="candidate-avatar">{{ (c.name || '客').slice(0, 1) }}</span>
              <span class="candidate-main"><b>{{ c.name }}</b><em>{{ c.brand || c.alias || '' }}<template v-if="c.customer_id"> · {{ c.customer_id }}</template></em></span>
              <span class="candidate-arrow">选择 →</span>
            </button>
          </div>
        </template>

        <template v-else-if="name === 'checkin_result'">
          <div class="biz-grid">
            <div class="biz-field"><span>客户</span><b>{{ data.customer || '—' }}</b></div>
            <div class="biz-field"><span>距离门店</span><b>{{ data.distance_m != null ? data.distance_m + ' 米' : '—' }}</b></div>
            <div class="biz-field" style="grid-column: span 2;"><span>签到时间</span><b>{{ fmtFull(data.checked_at) }}</b></div>
          </div>
          <div class="biz-actions" v-if="cardActions.length">
            <button v-for="a in cardActions" :key="a.action_id" class="btn mini" :disabled="disabled" @click="act(a)">{{ a.label || actionLabel(a.action_id) }}</button>
          </div>
        </template>

        <template v-else-if="name === 'visit_log'">
          <div class="biz-log">{{ data.summary || '日志已记录' }}</div>
          <div class="biz-grid">
            <div class="biz-field" v-if="data.next_action"><span>下一步</span><b>{{ data.next_action }}</b></div>
            <div class="biz-field" v-if="data.follow_up_at"><span>跟进时间</span><b>{{ fmtFull(data.follow_up_at) }}</b></div>
          </div>
          <div class="biz-actions" v-if="cardActions.length">
            <button v-for="a in cardActions" :key="a.action_id" class="btn mini" :disabled="disabled" @click="act(a)">{{ a.label || actionLabel(a.action_id) }}</button>
          </div>
        </template>

        <template v-else>
          <div class="biz-generic">
            <div class="biz-field" v-for="f in genericFields" :key="f.key"><span>{{ f.key }}</span><b>{{ f.value }}</b></div>
          </div>
          <div class="biz-actions" v-if="cardActions.length">
            <button v-for="a in cardActions" :key="a.action_id" class="btn mini" :disabled="disabled" @click="act(a)">{{ a.label || actionLabel(a.action_id) }}</button>
          </div>
        </template>
      </div>
    `
  };

  /* ---------- assistant stream bubble component ---------- */
  const StreamBubble = {
    components: { BizCard },
    props: { message: { type: Object, required: true }, phaseText: { type: String, default: '' }, disabled: { type: Boolean, default: false } },
    emits: ['action', 'open-plan', 'choice'],
    methods: {
      fmtMs, statusText, skillLabel, toolLabel, badgeKind, riskKind, riskText, slotLabel,
      oneLine, jsonOneLine,
      hasArgs(args) { return !!args && typeof args === 'object' && Object.keys(args).length > 0; },
      confidenceText(route) {
        if (!route || route.confidence === undefined || route.confidence === null) return '';
        return '置信度 ' + Math.round(Number(route.confidence) * 100) + '%';
      }
    },
    template: `
      <div class="bubble assistant-bubble">
        <div class="stream-status" v-if="phaseText"><span class="dot"></span>{{ phaseText }}</div>

        <div class="route-line" v-if="message.route">
          <span class="route-chip">路由到 {{ skillLabel(message.route.skill) }}</span>
          <span class="route-meta" v-if="confidenceText(message.route)">{{ confidenceText(message.route) }}</span>
          <span class="route-meta" v-if="message.route.source">{{ message.route.source === 'card' ? '卡片直达' : '文本路由' }}</span>
        </div>

        <div class="hints" v-if="message.hints && message.hints.length">
          <div v-for="h in message.hints" :key="h.id" class="hint" :class="h.kind">
            <span class="hint-ico">{{ h.kind === 'approval' ? '⚠' : '✦' }}</span>
            <div>
              <b>{{ h.title }}</b><span>{{ h.text }}</span>
              <div class="missing" v-if="h.missing && h.missing.length"><span v-for="m in h.missing" :key="m">{{ slotLabel(m) }}</span></div>
            </div>
          </div>
        </div>

        <div class="tools" v-if="message.tools && message.tools.length">
          <div v-for="t in message.tools" :key="t.call_id" class="tool-card" :class="'risk-' + (t.risk || 'low')">
            <div class="tool-top">
              <span class="tool-ico">⚙</span>
              <span class="tool-label">{{ t.label || toolLabel(t.name) }}</span>
              <span class="tool-name">{{ t.name }}</span>
              <span class="badge" :class="badgeKind(t.status)">{{ t.status === 'running' ? '执行中' : statusText(t.status) }}</span>
              <span class="muted xsmall" v-if="t.latency_ms !== null && t.latency_ms !== undefined">{{ fmtMs(t.latency_ms) }}</span>
              <span class="badge" :class="riskKind(t.risk)" v-if="t.risk">{{ riskText(t.risk) }}</span>
            </div>
            <div class="tool-args" v-if="hasArgs(t.args)"><span>args</span>{{ jsonOneLine(t.args) }}</div>
            <div class="tool-out" v-if="t.output">↳ {{ oneLine(t.output) }}</div>
          </div>
        </div>

        <div class="biz-cards" v-if="message.cards && message.cards.length">
          <biz-card v-for="(c, i) in message.cards" :key="i" :card="c" :disabled="disabled"
                    @action="$emit('action', $event)" @open-plan="$emit('open-plan', $event)" @choice="$emit('choice', $event)"></biz-card>
        </div>

        <div class="msg-text" v-if="message.content">{{ message.content }}</div>
        <div class="typing" v-if="message.pending && !message.content && (!message.cards || !message.cards.length)"><span></span><span></span><span></span></div>
        <div class="msg-error" v-if="message.error">{{ message.error }}</div>

        <div class="msg-footer" v-if="message.footer">
          <span v-if="message.footer.latency_ms != null">{{ fmtMs(message.footer.latency_ms) }}</span>
          <span v-if="message.footer.skill">Skill {{ skillLabel(message.footer.skill) }}</span>
          <span v-if="message.footer.tool_calls != null">Tool {{ message.footer.tool_calls }}</span>
          <span v-if="message.footer.tokens">Tokens {{ message.footer.tokens.in }} → {{ message.footer.tokens.out }}</span>
          <span v-if="message.footer.cost_usd">Cost \${{ message.footer.cost_usd.toFixed(6) }}</span>
        </div>
      </div>
    `
  };

  /* ---------- root app ---------- */
  createApp({
    components: { BizCard, StreamBubble, TraceTimeline },
    data() {
      return {
        view: 'today',
        adminTab: 'dashboard',
        bizStats: null,
        mdCustomers: [],
        mdSearch: '',
        mdStores: [],
        mdSelected: null,
        mdForm: { name: '', brand: '' },
        mdStoreForm: { name: '', address: '', lng: '', lat: '', region: '' },
        // 编辑态：一次只编辑一行，字段与后端 PATCH 白名单一一对应。
        // 不把整张表变成"全字段可改"——归属与状态有独立入口（转移 / 停用）。
        mdEditCustomer: null,
        mdEditStore: null,
        mdUsers: [],
        mdImporting: '',
        mdImportResult: null,
        mdTransfer: { open: false, customerId: '', name: '', fromOwnerId: '', toOwnerId: '', reason: '', preview: null, loading: false },
        opsNotifications: [],
        opsArchive: { days: 90, customers: [], note: '' },
        fieldTab: 'checkin',
        token: INITIAL_AUTH.token,
        tokenExpiresAt: INITIAL_AUTH.expires_at || 0,
        authUser: INITIAL_AUTH.user,
        loginForm: { user_id: DEFAULT_USER_ID, password: '123456' },
        loginLoading: false,
        loginError: '',
        me: Object.assign({ user_id: DEFAULT_USER_ID, name: '张伟', role: 'sales', region: '北京' }, INITIAL_AUTH.user || {}),
        health: { online: false, llm_mode: 'mock', db: 'sqlite', redis: 'memory' },
        plans: [],
        allPlans: [],
        todos: [],
        plansLoading: false,
        allPlansLoading: false,
        todayLabel: todayLabelText(),
        todayDay: '',
        sessions: [],
        localTitles: loadLocalTitles(),
        currentSessionId: '',
        sessionTitle: '',
        messages: [],
        chatInput: '',
        chatLoading: false,
        creatingSession: false,
        sending: false,
        streaming: false,
        streamStatus: { active: false, phase: '', text: '' },
        activeMsg: null,
        streamSeq: 0,
        abortCtrl: null,
        currentTraceId: '',
        msgSeq: 0,
        signinMessages: [],
        logMessages: [],
        checkinForm: { plan_id: '', location: 'inside' },
        logForm: { plan_id: '', summary: '', feedback: '', next_action: '', follow_up_at: '' },
        audioFile: null,
        audioUploading: false,
        audioResult: null,
        audioDiff: null,
        audioDiffText: '',
        metrics: null,
        auditRows: [],
        locationOptions: [
          { key: 'inside', label: '门店内 · 320m', desc: '500m 内直接通过', distance_m: 320 },
          { key: 'near', label: '附近 · 1.2km', desc: '500m~2km 触发审批', distance_m: 1200 },
          { key: 'far', label: '远处 · 3km', desc: '超过 2km 直接拒绝', distance_m: 3000 }
        ],
        pendingApprovals: [],
        pendingLoading: false,
        catalog: { skills: [], tools: [] },
        catalogLoading: false,
        stats: emptyStats(),
        statsLoading: false,
        statsPromise: null,
        selectedTraceId: '',
        traceDetail: null,
        traceLoading: false,
        drawerOpen: false,
        drawerPlanId: '',
        drawerPlan: null,
        drawerChanges: [],
        drawerLoading: false,
        approval: null,
        approvalTimer: null,
        decidingId: '',
        toggling: {},
        banner: null,
        toast: null,
        toastTimer: null,
        nowTick: Date.now(),
        nowTimer: null,
        promptChips: [
          '查一下我今天的拜访待办',
          '帮我约下周三上午拜访字节跳动',
          '把刚才那个计划改到下午 3 点',
          '把下周三的拜访取消掉',
          '我到店了，签到',
          '帮我记一下：客户对新产品感兴趣'
        ]
      };
    },
    computed: {
      navItems() {
        const items = [
          { key: 'today', label: '今日待办', icon: ICONS.today, count: this.todayPlans.length },
          { key: 'chat', label: '对话工作台', icon: ICONS.chat, count: this.sessions.length },
          { key: 'field', label: '签到 / 日志', icon: ICONS.field, count: this.todayMetrics.planned },
          { key: 'admin', label: '管理后台', icon: ICONS.admin, count: 0, alert: this.isManager && this.pendingApprovals.length > 0 }
        ];
        if (this.isManager) {
          items.push({ key: 'approvals', label: '审批中心', icon: ICONS.approvals, count: this.pendingApprovals.length, alert: this.pendingApprovals.length > 0 });
        }
        return items;
      },
      viewTitle() {
        return { today: '今日待办', chat: '对话工作台', field: '签到 / 日志', admin: '管理后台' }[this.view] || '今日待办';
      },
      viewSub() {
        return {
          today: '今天的拜访计划与待办，一句话开始协作',
          chat: 'SSE 流式对话 · 路由 / 工具 / 审批全链路可见',
          field: '定位校验签到 · 结构化拜访日志',
          admin: this.isManager ? '看板 / Trace / Skill · Tool / 审批中心' : '看板 / Trace / Skill · Tool'
        }[this.view] || '';
      },
      currentUser() { return this.authUser || this.me || {}; },
      isManager() { return ['manager', 'admin'].indexOf(this.currentUser.role) >= 0; },
      userInitial() { return (this.currentUser.name || '?').slice(0, 1); },
      roleText() {
        return ({ sales: '销售 / BD', manager: '销售主管', admin: '平台管理员' })[this.currentUser.role] || '销售 / BD';
      },
      roleBadgeText() {
        return ({ sales: '销售', manager: '主管', admin: '管理员' })[this.currentUser.role] || '销售';
      },
      todayPlans() {
        const day = this.todayDay;
        return this.plans.filter(p => day ? String(p.planned_at).slice(0, 10) === day : isToday(p.planned_at))
          .sort((a, b) => String(a.planned_at).localeCompare(String(b.planned_at)));
      },
      todayTodos() {
        const day = this.todayDay;
        return this.todos.filter(t => day ? (!t.due_at || String(t.due_at).slice(0, 10) === day) : (!t.due_at || isToday(t.due_at)))
          .sort((a, b) => String(a.due_at).localeCompare(String(b.due_at)));
      },
      todayMetrics() {
        const list = this.todayPlans;
        return {
          total: list.length,
          planned: list.filter(p => p.status === 'planned').length,
          checked_in: list.filter(p => p.status === 'checked_in').length,
          done: list.filter(p => p.status === 'done' || p.status === 'checked_out').length,
          cancelled: list.filter(p => p.status === 'cancelled').length
        };
      },
      planOptions() {
        const source = (this.view === 'field' && this.allPlans.length) ? this.allPlans : (this.todayPlans.length ? this.todayPlans : this.plans);
        return source.slice().sort((a, b) => String(a.planned_at).localeCompare(String(b.planned_at)));
      },
      selectedCheckinPlan() {
        return this.allPlans.find(p => p.plan_id === this.checkinForm.plan_id) || this.plans.find(p => p.plan_id === this.checkinForm.plan_id) || null;
      },
      selectedLogPlan() {
        return this.allPlans.find(p => p.plan_id === this.logForm.plan_id) || this.plans.find(p => p.plan_id === this.logForm.plan_id) || null;
      },
      checkinLocation() {
        return this.locationOptions.find(l => l.key === this.checkinForm.location) || this.locationOptions[0];
      },
      checkinPolicy() {
        const d = this.checkinLocation.distance_m;
        if (d <= 500) return { tone: 'ok', icon: '✓', text: '当前距离 ' + d + ' 米：范围内，签到将直接通过并生成签到记录。' };
        if (d <= 2000) return { tone: 'warn', icon: '⚠', text: '当前距离 ' + d + ' 米：超出 500 米，将触发人工审批；批准后继续签到。' };
        return { tone: 'bad', icon: '⛔', text: '当前距离 ' + d + ' 米：超过 2 公里，服务端会拒绝本次签到。' };
      },
      currentSessionTitle() {
        if (this.sessionTitle && this.sessionTitle !== '新会话') return this.sessionTitle;
        const local = this.localTitles[this.currentSessionId];
        if (local) return local;
        if (this.sessionTitle) return this.sessionTitle;
        const s = this.sessions.find(x => x.session_id === this.currentSessionId);
        return this.sessionTitleOf(s || {});
      },
      summary() {
        const s = this.stats.summary || {};
        const success = num(s.success), failed = num(s.failed), total = num(s.total) || (success + failed);
        return { success, failed, total, running: num(s.running), success_rate: num(s.success_rate) };
      },
      latency() {
        const l = this.stats.latency || {};
        return { p50: num(l.p50), p95: num(l.p95), p99: num(l.p99), avg: num(l.avg) };
      },
      successRate() {
        if (this.summary.total > 0) return Math.round(this.summary.success / this.summary.total * 100);
        return Math.round(this.summary.success_rate || 0);
      },
      donutStyle() {
        const s = Math.max(0, Math.min(100, this.successRate));
        const failedPct = this.summary.total ? this.summary.failed / this.summary.total * 100 : 0;
        const end = Math.min(100, s + failedPct);
        return { background: 'conic-gradient(#0f766e 0 ' + s + '%, #dc2626 ' + s + '% ' + end + '%, #e9eaee ' + end + '% 100%)' };
      },
      latencyBars() {
        const items = [
          { label: 'P50', value: this.latency.p50, color: '#94a3b8' },
          { label: 'P95', value: this.latency.p95, color: '#4f46e5' },
          { label: 'P99', value: this.latency.p99, color: '#0f766e' }
        ];
        const max = Math.max(items[0].value, items[1].value, items[2].value, 1);
        return items.map(i => ({ label: i.label, value: i.value, color: i.color, h: Math.max(6, Math.round(i.value / max * 100)) }));
      },
      callRows() {
        const s = num((this.stats.calls || {}).skill), t = num((this.stats.calls || {}).tool);
        const max = Math.max(s, t, 1);
        return [
          { label: 'Skill 调用', value: s, pct: Math.max(s ? 4 : 0, Math.round(s / max * 100)), color: '#4f46e5' },
          { label: 'Tool 调用', value: t, pct: Math.max(t ? 4 : 0, Math.round(t / max * 100)), color: '#0f766e' }
        ];
      },
      statsSkills() { return this.stats.skills || []; },
      statsTools() { return this.stats.tools || []; },
      recentTraces() { return this.stats.recent || []; },
      approvalCountdown() {
        const s = Math.max(0, this.approval ? this.approval.remaining : 0);
        return pad2(Math.floor(s / 60)) + ':' + pad2(s % 60);
      },
      busy() {
        const l = this.plansLoading || this.allPlansLoading || this.pendingLoading || this.catalogLoading || this.statsLoading || this.traceLoading || this.chatLoading || this.drawerLoading;
        return !!l;
      }
    },
    watch: {
      view(next) {
        this.stopNowTimer();
        if (next === 'today') this.loadToday();
        if (next === 'chat') { this.loadSessions(); this.loadPendingApprovals(true); this.focusChat(); }
        if (next === 'field') { this.loadToday(); this.loadAllPlans(); if (this.isManager) this.loadUsers(); this.loadPendingApprovals(true); }
        if (next === 'admin') this.ensureAdmin();
      },
      adminTab(next) {
        this.stopNowTimer();
        if (next === 'dashboard') this.loadStats();
        if (next === 'trace') this.ensureTrace();
        if (next === 'skills') this.loadCatalog();
        if (next === 'approvals') {
          if (!this.isManager) { this.adminTab = 'dashboard'; return; }
          this.loadPendingApprovals();
          this.startNowTimer();
        }
      }
    },
    methods: {
      /* ---------- formatting in template ---------- */
      fmtMs, fmtClock, fmtFull, fmtRelative, statusText, planStatusText, planTone, todoStatusText,
      skillLabel, toolLabel, prettyJson, badgeClass(s) { return badgeKind(s); },
      riskClass(r) { return riskKind(r); },
      riskText(r) { return riskText(r); },
      changeFieldLabel,
      skillTools(skill) {
        if (Array.isArray(skill.tools) && skill.tools.length) return skill.tools;
        return this.catalog.tools.filter(t => t.skill === skill.name).map(t => t.name);
      },
      remainingSeconds(iso) {
        if (!iso) return 0;
        const d = new Date(iso);
        if (Number.isNaN(d.getTime())) return 0;
        return Math.max(0, Math.floor((d.getTime() - this.nowTick) / 1000));
      },
      remainingText(iso) {
        const s = this.remainingSeconds(iso);
        if (!iso) return '未知过期时间';
        return s > 0 ? '剩余 ' + pad2(Math.floor(s / 60)) + ':' + pad2(s % 60) : '已超时';
      },

      /* ---------- api ---------- */
      headers(extra) {
        const headers = Object.assign({ 'Accept': 'application/json' }, extra || {});
        if (this.token) headers.Authorization = 'Bearer ' + this.token;
        return headers;
      },
      async api(path, options) {
        const opts = Object.assign({ method: 'GET' }, options || {});
        opts.headers = this.headers(opts.headers);
        if (opts.body !== undefined && opts.body !== null) {
          opts.headers = Object.assign({}, opts.headers, { 'Content-Type': 'application/json' });
          if (typeof opts.body !== 'string') opts.body = JSON.stringify(opts.body);
        }
        const res = await fetch(path, opts);
        const text = await res.text();
        let data = null;
        try { data = text ? JSON.parse(text) : null; } catch (err) { data = text; }
        if (res.status === 401) {
          this.handleUnauthorized(data && data.detail);
          const authError = new Error((data && data.detail) || '登录已过期');
          authError.status = 401;
          authError.code = (data && data.code) || 'UNAUTHORIZED';
          throw authError;
        }
        if (!res.ok) {
          const detail = data && data.detail ? data.detail : ('HTTP ' + res.status);
          const error = new Error(detail);
          error.status = res.status;
          error.code = data && data.code ? data.code : '';
          throw error;
        }
        return data;
      },
      fail(err, path) {
        logError(path, err);
        if (!this.token) return;
        this.banner = {
          title: '后端未启动或接口异常',
          detail: path + (err && err.status ? ' · HTTP ' + err.status : '') + (err && err.code ? ' · ' + err.code : '') + (err && err.message ? ' · ' + err.message : '')
        };
      },
      toastText(text) {
        this.toast = text;
        window.clearTimeout(this.toastTimer);
        this.toastTimer = window.setTimeout(() => { this.toast = null; }, 2600);
      },

      /* ---------- auth ---------- */
      applyAuth(token, user, expiresAt) {
        this.token = token;
        this.authUser = user || { user_id: this.loginForm.user_id, name: this.loginForm.user_id, role: 'sales' };
        this.tokenExpiresAt = expiresAt || 0;
        this.me = Object.assign({ user_id: this.loginForm.user_id, name: this.loginForm.user_id, role: 'sales', region: '' }, this.authUser);
        saveAuthState(token, this.authUser, this.tokenExpiresAt);
      },
      clearAuth(message) {
        this.streamSeq += 1;
        const ctrl = this.abortCtrl;
        this.abortCtrl = null;
        if (ctrl) { try { ctrl.abort(); } catch (err) { logError('abort', err); } }
        this.streaming = false;
        this.streamStatus = { active: false, phase: '', text: '' };
        this.closeApproval();
        this.stopNowTimer();
        this.token = '';
        this.authUser = null;
        this.tokenExpiresAt = 0;
        clearAuthState();
        this.resetWorkspace();
        this.me = { user_id: '', name: '', role: '', region: '' };
        this.loginError = message || '';
        this.$nextTick(() => {
          const el = this.$refs.loginUser;
          if (el) el.focus();
        });
      },
      handleUnauthorized(detail) {
        if (!this.token) return;
        this.clearAuth(detail || '登录已过期，请重新登录');
      },
      logout() {
        this.clearAuth('已退出登录');
      },
      resetWorkspace() {
        this.view = 'today';
        this.adminTab = 'dashboard';
        this.fieldTab = 'checkin';
        this.plans = [];
        this.allPlans = [];
        this.todos = [];
        this.sessions = [];
        this.currentSessionId = '';
        this.sessionTitle = '';
        this.messages = [];
        this.chatInput = '';
        this.signinMessages = [];
        this.logMessages = [];
        this.pendingApprovals = [];
        this.catalog = { skills: [], tools: [] };
        this.stats = emptyStats();
        this.selectedTraceId = '';
        this.traceDetail = null;
        this.drawerOpen = false;
        this.drawerPlanId = '';
        this.drawerPlan = null;
        this.drawerChanges = [];
        this.approval = null;
        this.banner = null;
        this.toast = null;
        this.plansLoading = false;
        this.allPlansLoading = false;
        this.pendingLoading = false;
        this.catalogLoading = false;
        this.statsLoading = false;
        this.statsPromise = null;
        this.traceLoading = false;
        this.chatLoading = false;
        this.drawerLoading = false;
        this.checkinForm = { plan_id: '', location: 'inside' };
        this.logForm = { plan_id: '', summary: '', feedback: '', next_action: '', follow_up_at: '' };
        this.activeMsg = null;
        this.currentTraceId = '';
      },
      async login() {
        if (this.loginLoading) return;
        const userId = String(this.loginForm.user_id || '').trim();
        const password = String(this.loginForm.password || '');
        if (!userId || !password) { this.loginError = '请输入账号和密码'; return; }
        this.loginLoading = true;
        this.loginError = '';
        try {
          const res = await fetch('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
            body: JSON.stringify({ user_id: userId, password: password })
          });
          const text = await res.text();
          let data = null;
          try { data = text ? JSON.parse(text) : null; } catch (err) { data = text; }
          if (!res.ok) {
            const error = new Error((data && data.detail) || (res.status === 401 ? '用户名或密码错误' : '登录失败'));
            error.status = res.status;
            error.code = (data && data.code) || '';
            throw error;
          }
          if (!data || !data.token) throw new Error('登录响应缺少 token');
          this.resetWorkspace();
          this.applyAuth(data.token, data.user || { user_id: userId, name: userId, role: 'sales' }, data.expires_at);
          this.loginForm.password = '';
          await this.bootstrap();
        } catch (err) {
          this.loginLoading = false;
          if (err && err.status === 401) this.loginError = (err.message || '用户名或密码错误');
          else this.loginError = '登录失败：' + (err && err.message ? err.message : '无法连接后端');
          return;
        }
        this.loginLoading = false;
      },

      /* ---------- bootstrap / loads ---------- */
      async bootstrap() {
        if (!this.token) return;
        await Promise.allSettled([
          this.loadMe(),
          this.loadHealth(),
          this.loadToday(),
          this.loadSessions(),
          this.loadPendingApprovals(true)
        ]);
      },
      async loadMe() {
        try {
          const data = await this.api('/api/me');
          const user = data && data.user ? data.user : data;
          if (user && (user.name || user.user_id)) {
            this.me = Object.assign({}, this.me, user);
            this.authUser = Object.assign({}, this.authUser || {}, user);
            saveAuthState(this.token, this.authUser, this.tokenExpiresAt);
          }
        } catch (err) { logError('/api/me', err); }
      },
      async loadHealth() {
        try {
          const data = await this.api('/api/health');
          if (data) this.health = Object.assign({}, this.health, data, { online: true });
        } catch (err) { logError('/api/health', err); this.health.online = false; }
      },
      async loadToday() {
        if (this.plansLoading) return;
        this.plansLoading = true;
        const results = await Promise.allSettled([
          this.api('/api/plans?date=today'),
          this.api('/api/todos?date=today')
        ]);
        const plansRes = results[0], todosRes = results[1];
        if (plansRes.status === 'fulfilled') {
          const data = plansRes.value;
          const list = extractList(data, ['plans', 'items']);
          this.plans = list.filter(p => p && (p.plan_id || p.id)).map(normalizePlan).sort((a, b) => String(a.planned_at).localeCompare(String(b.planned_at)));
          this.ensurePlanSelections();
        } else {
          this.fail(plansRes.reason, '/api/plans?date=today');
        }
        if (todosRes.status === 'fulfilled') {
          const data = todosRes.value;
          const list = extractList(data, ['todos', 'items']);
          this.todos = list.filter(t => t && (t.todo_id || t.id)).map(normalizeTodo);
          if (data && data.day) this.todayDay = data.day;
        } else {
          this.fail(todosRes.reason, '/api/todos?date=today');
        }
        this.plansLoading = false;
      },
      async loadAllPlans() {
        if (this.allPlansLoading) return;
        this.allPlansLoading = true;
        try {
          const data = await this.api(this.isManager ? '/api/plans?scope=team' : '/api/plans');
          const list = extractList(data, ['plans', 'items']);
          this.allPlans = list.filter(p => p && (p.plan_id || p.id)).map(normalizePlan).sort((a, b) => String(a.planned_at).localeCompare(String(b.planned_at)));
          this.ensurePlanSelections();
        } catch (err) {
          this.fail(err, '/api/plans');
        } finally {
          this.allPlansLoading = false;
        }
      },
      ensurePlanSelections() {
        const plans = this.planOptions;
        if (!plans.length) return;
        if (!this.checkinForm.plan_id || !plans.some(p => p.plan_id === this.checkinForm.plan_id)) {
          const planned = this.todayPlans.find(p => p.status === 'planned') || this.plans.find(p => p.status === 'planned') || plans[0];
          this.checkinForm.plan_id = planned ? planned.plan_id : '';
        }
        if (!this.logForm.plan_id || !plans.some(p => p.plan_id === this.logForm.plan_id)) {
          const checked = this.todayPlans.find(p => p.status === 'checked_in') || this.plans.find(p => p.status === 'checked_in');
          const target = checked || this.todayPlans.find(p => p.status === 'planned') || plans[0];
          this.logForm.plan_id = target ? target.plan_id : '';
        }
      },
      async loadSessions() {
        try {
          const data = await this.api('/api/sessions?limit=20');
          const list = extractList(data, ['sessions', 'items']);
          this.sessions = list.filter(s => s && (s.session_id || s.id)).map(normalizeSession).sort((a, b) => String(b.updated_at).localeCompare(String(a.updated_at)));
          if (this.currentSessionId) {
            const cur = this.sessions.find(s => s.session_id === this.currentSessionId);
            if (cur && cur.title) this.sessionTitle = cur.title;
          }
        } catch (err) { this.fail(err, '/api/sessions'); }
      },
      async loadPendingApprovals(quiet) {
        if (!this.isManager) { this.pendingApprovals = []; return; }
        if (this.pendingLoading) return;
        this.pendingLoading = true;
        try {
          const data = await this.api('/api/approvals?status=pending');
          this.pendingApprovals = extractList(data, ['approvals', 'items']).map(normalizeApproval);
        } catch (err) {
          if (quiet) logError('/api/approvals', err);
          else this.fail(err, '/api/approvals');
        } finally { this.pendingLoading = false; }
      },
      async loadBizStats() {
        try {
          this.bizStats = await this.api('/api/business/stats');
        } catch (err) {
          logError('/api/business/stats', err);
        }
      },
      async loadStats() {
        if (this.statsLoading) return this.statsPromise;
        this.statsLoading = true;
        this.statsPromise = (async () => {
          try {
            const data = await this.api('/api/dashboard/stats');
            this.stats = normalizeStats(data);
            await this.loadBizStats();
          } catch (err) {
            this.fail(err, '/api/dashboard/stats');
          } finally {
            this.statsLoading = false;
            this.statsPromise = null;
          }
        })();
        return this.statsPromise;
      },
      async loadCatalog() {
        if (this.catalogLoading) return;
        this.catalogLoading = true;
        try {
          const data = await this.api('/api/skills');
          this.catalog = normalizeCatalog(data);
        } catch (err) { this.fail(err, '/api/skills'); }
        finally { this.catalogLoading = false; }
      },
      async loadTrace(traceId) {
        if (!traceId) return;
        this.traceLoading = true;
        try {
          const data = await this.api('/api/traces/' + encodeURIComponent(traceId));
          this.traceDetail = normalizeTraceDetail(data);
          this.selectedTraceId = traceId;
        } catch (err) { this.traceDetail = null; this.fail(err, '/api/traces/' + traceId); }
        finally { this.traceLoading = false; }
      },
      async loadPlanDetail(planId) {
        if (!planId) return;
        this.drawerLoading = true;
        try {
          const data = await this.api('/api/plans/' + encodeURIComponent(planId));
          const planRaw = data && data.plan ? data.plan : data;
          const normalized = normalizePlan(planRaw || {});
          const base = this.allPlans.find(p => p.plan_id === planId) || this.plans.find(p => p.plan_id === planId);
          if (base) {
            ['customer_name', 'store_name', 'store_address'].forEach(k => { if (!normalized[k] && base[k]) normalized[k] = base[k]; });
          }
          this.drawerPlan = normalized;
          this.drawerChanges = (data && (data.changes || data.change_log)) || (planRaw && planRaw.changes) || [];
        } catch (err) {
          this.fail(err, '/api/plans/' + planId);
          if (!this.drawerPlan) this.drawerPlan = this.allPlans.find(p => p.plan_id === planId) || this.plans.find(p => p.plan_id === planId) || null;
        } finally { this.drawerLoading = false; }
      },

      /* ---------- navigation ---------- */
      isNavActive(item) {
        if (item.key === 'approvals') return this.view === 'admin' && this.adminTab === 'approvals';
        if (item.key === 'admin') return this.view === 'admin' && this.adminTab !== 'approvals';
        return this.view === item.key;
      },
      switchView(key) {
        if (key === 'approvals') {
          if (!this.isManager) return;
          this.view = 'admin';
          this.adminTab = 'approvals';
          return;
        }
        if (this.view === key) { this.refreshCurrent(); return; }
        this.view = key;
      },
      goField(tab) {
        this.fieldTab = tab;
        if (this.view !== 'field') this.view = 'field';
        this.loadAllPlans();
        this.loadToday();
      },
      goAdmin(tab) {
        this.adminTab = (tab === 'approvals' && !this.isManager) ? 'dashboard' : (tab || 'dashboard');
        this.view = 'admin';
        this.ensureAdmin();
      },
      goApprovals() {
        if (!this.isManager) return;
        this.goAdmin('approvals');
      },
      ensureAdmin() {
        if (this.adminTab === 'approvals' && !this.isManager) this.adminTab = 'dashboard';
        if (this.adminTab === 'ops' && !this.isManager) this.adminTab = 'dashboard';
        if (this.adminTab !== 'trace') this.loadStats();
        this.loadPendingApprovals(true);
        if (this.adminTab === 'skills') this.loadCatalog();
        if (this.adminTab === 'trace') this.ensureTrace();
        if (this.adminTab === 'masterdata') { this.loadMasterData(); this.loadUsers(); }
        if (this.adminTab === 'ops') this.loadOps();
        if (this.adminTab === 'approvals') { this.loadPendingApprovals(); this.startNowTimer(); }
      },
      setAdminTab(tab) {
        if (tab === 'approvals' && !this.isManager) return;
        this.adminTab = tab;
        if (tab === 'governance') this.loadGovernance();
        if (tab === 'masterdata') this.loadMasterData();
      },

      /* ---------- 主数据（客户 / 门店） ---------- */
      userName(userId) {
        if (!userId) return '—';
        const hit = (this.mdUsers || []).find((u) => u.user_id === userId);
        return hit ? (hit.name || hit.user_id) : userId;
      },
      async loadUsers() {
        try {
          const data = await this.api('/api/users');
          this.mdUsers = (data && data.users) || [];
        } catch (err) {
          // 用户列表只服务"转移给谁"和姓名展示，失败不该让整个主数据页不可用
          this.mdUsers = [];
        }
      },
      startEditCustomer(customer) {
        this.mdEditStore = null;
        this.mdEditCustomer = {
          customer_id: customer.customer_id,
          name: customer.name || '',
          alias: customer.alias || '',
          brand: customer.brand || '',
          saving: false,
        };
      },
      async saveCustomer() {
        const edit = this.mdEditCustomer;
        if (!edit || !edit.name.trim()) return;
        edit.saving = true;
        try {
          // 只发白名单字段：归属/状态有独立入口（转移 / 停用），
          // 混进编辑表单等于给"改归属"开了一条没有审计的后门
          await this.api('/api/customers/' + encodeURIComponent(edit.customer_id), {
            method: 'PATCH',
            body: JSON.stringify({
              name: edit.name.trim(),
              alias: edit.alias.trim(),
              brand: edit.brand.trim(),
            }),
          });
          this.mdEditCustomer = null;
          await this.loadMasterData();
          this.toastText('客户已更新');
        } catch (err) {
          edit.saving = false;
          this.fail(err, '保存客户');
        }
      },
      startEditStore(store) {
        this.mdEditCustomer = null;
        this.mdEditStore = {
          store_id: store.store_id,
          name: store.name || '',
          address: store.address || '',
          region: store.region || '',
          lng: store.lng == null ? '' : String(store.lng),
          lat: store.lat == null ? '' : String(store.lat),
          saving: false,
        };
      },
      async saveStore() {
        const edit = this.mdEditStore;
        if (!edit || !edit.name.trim()) return;
        edit.saving = true;
        try {
          const body = {
            name: edit.name.trim(),
            address: edit.address.trim(),
            region: edit.region.trim(),
          };
          // 坐标成对清空/成对填写；只填一个时后端会拒绝（距离算不出来）
          if (edit.lng === '' && edit.lat === '') {
            body.lng = null;
            body.lat = null;
          } else {
            body.lng = Number(edit.lng);
            body.lat = Number(edit.lat);
          }
          await this.api('/api/stores/' + encodeURIComponent(edit.store_id), {
            method: 'PATCH',
            body: JSON.stringify(body),
          });
          this.mdEditStore = null;
          await this.loadStores(this.mdSelected);
          this.toastText('门店已更新');
        } catch (err) {
          edit.saving = false;
          this.fail(err, '保存门店');
        }
      },
      async importCsv(kind, event) {
        const file = event && event.target && event.target.files ? event.target.files[0] : null;
        if (!file) return;
        this.mdImporting = kind;
        this.mdImportResult = null;
        try {
          const form = new FormData();
          form.append('file', file);
          const res = await fetch('/api/import/' + kind + '.csv', {
            method: 'POST',
            headers: this.headers(),
            body: form,
          });
          if (!res.ok) {
            // 413/400 也要把后端的 code 带出来，否则用户只看到"导入失败"
            throw new Error('导入失败：HTTP ' + res.status);
          }
          const result = await res.json();
          this.mdImportResult = { kind, ...result };
          if (kind === 'customers') await this.loadMasterData();
          else await this.loadStores(this.mdSelected);
          this.toastText(
            '导入完成：新建 ' + result.created + '、跳过 ' + result.skipped + '、失败 ' + result.failed
          );
        } catch (err) {
          this.fail(err, '批量导入');
        } finally {
          this.mdImporting = '';
          if (event && event.target) event.target.value = '';
        }
      },
      async openTransfer(customer) {
        await this.loadUsers();
        this.mdTransfer = {
          open: true,
          customerId: customer.customer_id,
          name: customer.name,
          fromOwnerId: customer.owner_id,
          toOwnerId: '',
          reason: '',
          preview: null,
          loading: false,
        };
      },
      async previewTransfer() {
        const t = this.mdTransfer;
        t.preview = null;
        if (!t.toOwnerId) return;
        try {
          t.preview = await this.api(
            '/api/customers/' + encodeURIComponent(t.customerId) +
            '/transfer/preview?to_owner_id=' + encodeURIComponent(t.toOwnerId)
          );
        } catch (err) {
          this.fail(err, '转移预检');
        }
      },
      async submitTransfer() {
        const t = this.mdTransfer;
        if (!t.toOwnerId || t.loading) return;
        t.loading = true;
        try {
          const result = await this.api(
            '/api/customers/' + encodeURIComponent(t.customerId) + '/transfer',
            {
              method: 'POST',
              body: JSON.stringify({
                to_owner_id: t.toOwnerId,
                reason: t.reason.trim(),
              }),
            }
          );
          this.mdTransfer.open = false;
          await this.loadMasterData();
          await this.loadUsers();
          this.toastText(
            '已转移给 ' + (result.target ? result.target.name : t.toOwnerId) +
            '，未完成计划 ' + (result.moved_count || 0) + ' 条随之迁移'
          );
        } catch (err) {
          this.fail(err, '转移客户');
        } finally {
          this.mdTransfer.loading = false;
        }
      },
      /* ---------- 运维（通知队列 / 归档候选） ---------- */
      async loadOps() {
        if (!this.isManager) return;
        try {
          // pending 与 failed 都要取：只列 pending 的话，"标记失败"之后那条
          // 就从界面上消失了，看起来像被系统吞了。失败项必须留在视野里可重试。
          const [pending, failed, archive] = await Promise.all([
            this.api('/api/notifications?status=pending&limit=50'),
            this.api('/api/notifications?status=failed&limit=50'),
            this.api('/api/maintenance/archive-candidates?days=90'),
          ]);
          this.opsNotifications = [
            ...((pending && pending.notifications) || []),
            ...((failed && failed.notifications) || []),
          ];
          this.opsArchive = archive || this.opsArchive;
        } catch (err) {
          this.fail(err, '运维数据');
        }
      },
      async ackNotification(outboxId, delivered) {
        try {
          await this.api('/api/notifications/' + outboxId + '/ack', {
            method: 'POST',
            body: JSON.stringify({ delivered: delivered }),
          });
          await this.loadOps();
          this.toastText(delivered ? '已标记送达' : '已标记失败');
        } catch (err) {
          this.fail(err, '回写通知结果');
        }
      },
      async loadMasterData() {
        try {
          if (!this.mdUsers.length) this.loadUsers();
          // include_disabled=1：维护页要能看到已停用项，否则停用后就"消失"了，
          // 用户既没法确认停用成功，也没法再启用回来。
          const data = await this.api('/api/customers?include_disabled=1' +
            (this.mdSearch && this.mdSearch.trim() ? '&q=' + encodeURIComponent(this.mdSearch.trim()) : ''));
          this.mdCustomers = (data && data.customers) || [];
          if (this.mdSelected) await this.loadStores(this.mdSelected);
        } catch (err) {
          this.fail(err, '主数据');
        }
      },
      async loadStores(customerId) {
        const data = await this.api('/api/stores?customer_id=' + encodeURIComponent(customerId) + '&include_disabled=1');
        this.mdStores = (data && data.stores) || [];
      },
      async selectCustomer(customerId) {
        this.mdSelected = customerId;
        try {
          await this.loadStores(customerId);
        } catch (err) {
          this.fail(err, '门店列表');
        }
      },
      async createCustomer() {
        const name = this.mdForm.name.trim();
        if (!name) return;
        try {
          await this.api('/api/customers', {
            method: 'POST',
            body: JSON.stringify({ name, brand: this.mdForm.brand.trim() }),
          });
          this.mdForm = { name: '', brand: '' };
          await this.loadMasterData();
        } catch (err) {
          this.fail(err, '新建客户');
        }
      },
      async toggleCustomer(customer) {
        const action = customer.status === 'disabled' ? 'enable' : 'disable';
        try {
          await this.api('/api/customers/' + encodeURIComponent(customer.customer_id) + '/' + action, { method: 'POST' });
          await this.loadMasterData();
        } catch (err) {
          this.fail(err, '切换客户状态');
        }
      },
      async createStore() {
        if (!this.mdSelected || !this.mdStoreForm.name.trim()) return;
        const body = {
          customer_id: this.mdSelected,
          name: this.mdStoreForm.name.trim(),
          address: this.mdStoreForm.address.trim(),
          region: this.mdStoreForm.region.trim(),
        };
        // 空字符串会被后端当成 None，这里显式只在填了才传，避免"清空坐标"被误判成 0
        if (this.mdStoreForm.lng !== '') body.lng = Number(this.mdStoreForm.lng);
        if (this.mdStoreForm.lat !== '') body.lat = Number(this.mdStoreForm.lat);
        try {
          await this.api('/api/stores', { method: 'POST', body: JSON.stringify(body) });
          this.mdStoreForm = { name: '', address: '', lng: '', lat: '', region: '' };
          await this.loadStores(this.mdSelected);
          await this.loadMasterData();
        } catch (err) {
          this.fail(err, '新建门店');
        }
      },
      async toggleStore(store) {
        const action = store.status === 'disabled' ? 'enable' : 'disable';
        try {
          await this.api('/api/stores/' + encodeURIComponent(store.store_id) + '/' + action, { method: 'POST' });
          await this.loadStores(this.mdSelected);
          await this.loadMasterData();
        } catch (err) {
          this.fail(err, '切换门店状态');
        }
      },
      async loadGovernance() {
        if (!this.isManager) return;
        try {
          const audit = await this.api('/api/audit?limit=50');
          this.auditRows = (audit && audit.audit) || [];
          this.metrics = await this.api('/api/metrics');
        } catch (err) {
          this.fail(err, '审计/指标');
        }
      },
      setFieldTab(tab) { this.fieldTab = tab; },
      onAudioFile(event) {
        const file = event && event.target && event.target.files ? event.target.files[0] : null;
        this.audioFile = file || null;
        this.audioResult = null;
      },
      async uploadAudio() {
        if (!this.audioFile || this.audioUploading) return;
        this.audioUploading = true;
        const uploadId = 'up_' + Date.now().toString(36);
        try {
          const chunkSize = 1024 * 1024;
          let seq = 0;
          for (let offset = 0; offset < this.audioFile.size; offset += chunkSize) {
            const blob = this.audioFile.slice(offset, offset + chunkSize);
            const form = new FormData();
            form.append('seq', String(seq));
            form.append('file', blob, (this.audioFile.name || 'audio') + '.part' + seq);
            const res = await fetch('/api/audio/' + encodeURIComponent(uploadId) + '/chunk', {
              method: 'POST', headers: this.headers(), body: form
            });
            if (!res.ok) throw new Error('分片上传失败：HTTP ' + res.status);
            seq += 1;
          }
          const result = await this.api('/api/audio/' + encodeURIComponent(uploadId) + '/complete', {
            method: 'POST', body: { save_log: true }
          });
          this.audioResult = result;
          this.audioDiff = null;
          this.audioDiffText = '';
          this.toastText('录音已转写并生成纪要');
        } catch (err) {
          this.fail(err, '录音处理');
        } finally {
          this.audioUploading = false;
        }
      },
      async loadMinutesDiff() {
        const result = this.audioResult;
        if (!result) return;
        const toVersion = result.minutes_version;
        const fromVersion = Math.max(1, toVersion - 1);
        try {
          const diff = await this.api(
            '/api/audio/' + encodeURIComponent(result.upload_id) +
            '/minutes/diff?from_version=' + fromVersion + '&to_version=' + toVersion
          );
          this.audioDiff = diff;
          const lines = [];
          for (const item of diff.changes || []) {
            if (item.kind === 'list') {
              if (item.added) lines.push('+ ' + item.field + '：' + item.added.join(' / '));
              if (item.removed) lines.push('- ' + item.field + '：' + item.removed.join(' / '));
            } else if (item.kind === 'changed') {
              lines.push('~ ' + item.field + '：' + (item.before == null ? '—' : item.before) +
                ' → ' + (item.after == null ? '—' : item.after));
            } else if (item.kind === 'added') {
              lines.push('+ ' + item.field + '：' + (item.after == null ? '—' : item.after));
            } else {
              lines.push('- ' + item.field + '：' + (item.before == null ? '—' : item.before));
            }
          }
          this.audioDiffText = lines.length
            ? 'v' + fromVersion + ' → v' + toVersion + '\n' + lines.join('\n')
            : '两版内容一致（仅状态变化）';
        } catch (err) {
          this.fail(err, '纪要对比');
        }
      },
      refreshCurrent() {
        if (this.view === 'today') this.loadToday();
        else if (this.view === 'chat') { this.loadSessions(); this.loadPendingApprovals(true); }
        else if (this.view === 'field') { this.loadToday(); this.loadAllPlans(); }
        else if (this.view === 'admin') {
          this.loadStats();
          if (this.adminTab === 'skills') this.loadCatalog();
          if (this.adminTab === 'approvals') this.loadPendingApprovals();
          if (this.adminTab === 'masterdata') { this.loadMasterData(); this.loadUsers(); }
          if (this.adminTab === 'ops') this.loadOps();
          if (this.adminTab === 'trace' && this.selectedTraceId) this.loadTrace(this.selectedTraceId);
        }
      },
      async ensureTrace() {
        if (!this.recentTraces.length) await this.loadStats();
        if (!this.recentTraces.length) return;
        const exists = this.selectedTraceId && this.recentTraces.some(t => t.trace_id === this.selectedTraceId);
        if (!exists) await this.loadTrace(this.recentTraces[0].trace_id);
        else if (!this.traceDetail || this.traceDetail.trace.trace_id !== this.selectedTraceId) await this.loadTrace(this.selectedTraceId);
      },
      openTrace(traceId) {
        if (!traceId) return;
        this.selectedTraceId = traceId;
        this.view = 'admin';
        this.adminTab = 'trace';
        this.loadTrace(traceId);
      },
      openPlan(planId) {
        if (!planId) return;
        this.drawerOpen = true;
        this.drawerPlanId = planId;
        this.drawerPlan = this.allPlans.find(p => p.plan_id === planId) || this.plans.find(p => p.plan_id === planId) || null;
        this.drawerChanges = [];
        this.loadPlanDetail(planId);
      },
      closeDrawer() { this.drawerOpen = false; this.drawerPlanId = ''; this.drawerPlan = null; this.drawerChanges = []; },
      startNewPlan() {
        this.view = 'chat';
        this.chatInput = '帮我约下周三上午拜访字节跳动';
        this.$nextTick(() => this.focusChat());
      },
      usePrompt(text) { this.chatInput = text; this.focusChat(); },
      focusChat() { this.$nextTick(() => { const el = this.$refs.chatInput; if (el) el.focus(); }); },
      sessionTitleOf(session) {
        if (!session) return '新会话';
        if (session.title && session.title !== '新会话') return session.title;
        return this.localTitles[session.session_id] || session.title || '新会话';
      },
      rememberSessionTitle(sessionId, text) {
        const title = String(text || '').replace(/\s+/g, ' ').trim().slice(0, 24);
        if (!sessionId || !title) return;
        this.localTitles = Object.assign({}, this.localTitles, { [sessionId]: title });
        saveLocalTitles(this.localTitles);
        this.sessionTitle = title;
        const s = this.sessions.find(x => x.session_id === sessionId);
        if (s && (!s.title || s.title === '新会话')) s.title = title;
      },

      /* ---------- sessions & chat ---------- */
      async createSession() {
        if (this.creatingSession) return '';
        this.creatingSession = true;
        try {
          const data = await this.api('/api/sessions', { method: 'POST', body: {} });
          const session = normalizeSession(data);
          this.currentSessionId = session.session_id;
          this.sessionTitle = session.title || '新会话';
          this.messages = [];
          this.activeMsg = null;
          this.loadSessions();
          return this.currentSessionId;
        } catch (err) {
          this.fail(err, '/api/sessions');
          return '';
        } finally { this.creatingSession = false; }
      },
      async ensureSession() {
        if (this.currentSessionId) return this.currentSessionId;
        return await this.createSession();
      },
      async newSession() {
        if (this.streaming) { this.toastText('当前对话处理中，请稍候'); return; }
        const sid = await this.createSession();
        if (sid) { this.view = 'chat'; this.focusChat(); }
      },
      async selectSession(session) {
        if (!session || this.streaming) return;
        this.currentSessionId = session.session_id;
        this.sessionTitle = session.title || '新会话';
        this.messages = [];
        this.activeMsg = null;
        this.view = 'chat';
        this.chatLoading = true;
        try {
          const data = await this.api('/api/sessions/' + encodeURIComponent(session.session_id) + '/messages');
          const list = extractList(data, ['messages', 'entries', 'items']);
          this.messages = buildHistoryMessages(list, 0);
          this.messages.forEach(m => { m.id = ++this.msgSeq; });
          this.scrollChat(true);
        } catch (err) { this.fail(err, '/api/sessions/' + session.session_id + '/messages'); }
        finally { this.chatLoading = false; }
      },
      onChatEnter(e) {
        if (e.shiftKey || e.isComposing || e.keyCode === 229) return;
        e.preventDefault();
        this.sendMessage();
      },
      async sendMessage(forcedText) {
        if (this.streaming || this.sending) return;
        const text = String(forcedText === undefined ? this.chatInput : forcedText).trim();
        if (!text) return;
        this.sending = true;
        try {
          const sid = await this.ensureSession();
          if (!sid) return;
          if (!this.messages.length) this.rememberSessionTitle(sid, text);
          const userMsg = { id: ++this.msgSeq, role: 'user', content: text, action: false, ts: '' };
          this.messages.push(userMsg);
          this.chatInput = '';
          this.scrollChat(true);
          await this.runStream('/api/chat/stream', { session_id: sid, message: text }, { list: this.messages, key: 'chat' });
        } finally { this.sending = false; }
      },
      scrollChat(force) {
        this.$nextTick(() => {
          const el = this.$refs.chatScroll;
          if (!el) return;
          const near = el.scrollHeight - el.scrollTop - el.clientHeight < 180;
          if (force || near) el.scrollTop = el.scrollHeight;
        });
      },
      scrollResult() {
        this.$nextTick(() => {
          const el = this.$refs.resultScroll;
          if (el) el.scrollTop = el.scrollHeight;
        });
      },

      /* ---------- SSE stream ---------- */
      async runStream(path, body, context) {
        if (this.streaming) return;
        this.streamSeq += 1;
        const token = this.streamSeq;
        this.streaming = true;
        this.streamStatus = { active: true, phase: 'connect', text: '正在连接 Agent…' };

        const assistant = {
          id: ++this.msgSeq, role: 'assistant', content: '', ts: '',
          action: false, route: null, hints: [], tools: [], cards: [], footer: null, error: null, pending: true
        };
        context.list.push(assistant);
        this.activeMsg = context.list[context.list.length - 1];
        if (context.key === 'chat') this.scrollChat(true);
        if (context.key === 'signin' || context.key === 'log') this.scrollResult();

        const ctrl = new AbortController();
        this.abortCtrl = ctrl;
        let buffer = '';
        try {
          const res = await fetch(path, {
            method: 'POST',
            headers: this.headers({ 'Content-Type': 'application/json', 'Accept': 'text/event-stream' }),
            body: JSON.stringify(body),
            signal: ctrl.signal
          });
          if (res.status === 401) {
            this.handleUnauthorized();
            return;
          }
          if (!res.ok) {
            let detail = 'HTTP ' + res.status;
            let code = '';
            try {
              const errBody = await res.json();
              detail = (errBody && errBody.detail) || detail;
              code = (errBody && errBody.code) || '';
            } catch (err) { logError('stream error body', err); }
            const error = new Error(detail);
            error.status = res.status;
            error.code = code;
            throw error;
          }
          if (!res.body) throw new Error('当前浏览器不支持流式响应');
          const reader = res.body.getReader();
          const decoder = new TextDecoder();
          while (true) {
            const chunk = await reader.read();
            if (token !== this.streamSeq) { try { await reader.cancel(); } catch (err) { logError('cancel reader', err); } break; }
            if (chunk.done) break;
            buffer += decoder.decode(chunk.value, { stream: true });
            buffer = buffer.replace(/\r\n/g, '\n');
            let idx;
            while ((idx = buffer.indexOf('\n\n')) >= 0) {
              const block = buffer.slice(0, idx);
              buffer = buffer.slice(idx + 2);
              this.handleSseBlock(block, token);
            }
          }
          buffer += decoder.decode();
          if (buffer.trim() && token === this.streamSeq) this.handleSseBlock(buffer, token);
        } catch (err) {
          if (token !== this.streamSeq) return;
          if (err && err.name === 'AbortError') {
            const msg = this.activeMsg;
            if (msg) { msg.pending = false; if (!msg.error) msg.error = '已中断当前请求'; }
          } else {
            this.fail(err, path);
            const msg = this.activeMsg;
            if (msg) {
              msg.error = '请求失败：' + (err && err.message ? err.message : '未知错误') + (err && err.code ? '（' + err.code + '）' : '');
              msg.pending = false;
            }
          }
        } finally {
          if (token !== this.streamSeq) return;
          this.streaming = false;
          this.streamStatus = { active: false, phase: '', text: '' };
          this.abortCtrl = null;
          const msg = this.activeMsg;
          if (msg) msg.pending = false;
          this.afterStream();
          this.focusChat();
        }
      },
      handleSseBlock(raw, token) {
        if (token !== this.streamSeq) return;
        const lines = raw.replace(/\r/g, '').split('\n');
        let event = 'message';
        const dataLines = [];
        for (const line of lines) {
          if (!line || line.charAt(0) === ':') continue;
          if (line.indexOf('event:') === 0) event = line.slice(6).trim();
          else if (line.indexOf('data:') === 0) dataLines.push(line.slice(5).trimStart());
        }
        if (!dataLines.length) return;
        let data = null;
        try { data = JSON.parse(dataLines.join('\n')); } catch (err) {
          logError('bad sse data', event, dataLines.join('\n'));
          return;
        }
        this.applyEvent(event, data);
      },
      applyEvent(name, data) {
        const msg = this.activeMsg;
        switch (name) {
          case 'start':
            if (data.session_id) {
              this.currentSessionId = data.session_id;
              const s = this.sessions.find(x => x.session_id === data.session_id);
              if (s && s.title) this.sessionTitle = s.title;
            }
            if (data.trace_id) this.currentTraceId = data.trace_id;
            this.streamStatus = { active: true, phase: 'route', text: '已连接 Agent，正在路由…' };
            break;
          case 'status':
            this.streamStatus = { active: true, phase: data.phase || '', text: data.text || this.phaseText(data.phase) };
            break;
          case 'route':
            if (msg) msg.route = { skill: data.skill || 'chat', confidence: data.confidence, source: data.source || 'text' };
            this.streamStatus = { active: true, phase: 'route', text: '路由到 ' + skillLabel(data.skill) + (data.source === 'card' ? '（卡片直达）' : '') };
            break;
          case 'slot_fill':
            if (msg) {
              msg.hints.push({
                id: 'h' + (++this.msgSeq), kind: 'slot', title: '需要补充信息',
                text: data.question || ('缺少：' + ((data.missing || []).map(slotLabel).join('、') || '参数')),
                missing: data.missing || []
              });
            }
            this.streamStatus = { active: true, phase: 'slot', text: '等待补充信息…' };
            break;
          case 'tool_call':
            if (msg) {
              msg.tools.push({
                call_id: data.call_id, name: data.name || 'tool', label: data.label || toolLabel(data.name),
                args: data.args || {}, risk: data.risk || 'low', status: 'running', latency_ms: null, output: ''
              });
            }
            this.streamStatus = { active: true, phase: 'tool', text: '正在调用 ' + (data.label || toolLabel(data.name)) };
            if (this.activeMsg) this.scrollChat();
            break;
          case 'tool_result': {
            if (!msg) break;
            let tool = msg.tools.find(t => t.call_id === data.call_id);
            if (!tool) {
              tool = { call_id: data.call_id, name: data.name || 'tool', label: data.label || toolLabel(data.name), args: {}, risk: data.risk || 'low', status: 'running', latency_ms: null, output: '' };
              msg.tools.push(tool);
            }
            tool.status = data.status || tool.status;
            tool.output = data.output || '';
            if (data.latency_ms !== null && data.latency_ms !== undefined) tool.latency_ms = data.latency_ms;
            if (data.risk) tool.risk = data.risk;
            if (data.label) tool.label = data.label;
            break;
          }
          case 'approval_required':
            this.openApproval(data);
            if (msg) {
              const pendingTool = msg.tools.find(t => t.call_id === data.call_id);
              if (pendingTool) {
                if (data.risk) pendingTool.risk = data.risk;
                if (data.label) pendingTool.label = data.label;
              }
              msg.hints.push({
                id: 'h' + (++this.msgSeq), kind: 'approval', title: '已触发人工审批',
                text: toolLabel(data.tool) + ' · ' + (data.reason || '高危操作')
              });
            }
            if (!this.pendingApprovals.some(a => a.approval_id === data.approval_id)) {
              this.pendingApprovals.push(normalizeApproval({
                approval_id: data.approval_id, tool: data.tool, args: data.args, risk: data.risk, reason: data.reason,
                status: 'pending', expires_at: new Date(Date.now() + Math.max(0, num(data.expires_in) || 120) * 1000).toISOString()
              }));
            }
            this.streamStatus = { active: true, phase: 'approval', text: '等待人工审批…' };
            break;
          case 'approval_result':
            this.pendingApprovals = this.pendingApprovals.filter(a => a.approval_id !== data.approval_id);
            this.closeApproval();
            this.loadPendingApprovals(true);
            if (data.decision === 'approved') this.toastText('审批通过，Agent 继续执行');
            else if (data.decision === 'rejected') this.toastText('审批已拒绝，计划保持不变');
            else this.toastText('审批超时，操作已取消');
            this.streamStatus = { active: true, phase: 'tool', text: data.decision === 'approved' ? '审批通过，继续执行…' : '正在处理审批结果…' };
            break;
          case 'card':
            if (msg) {
              const card = normalizeCard(data);
              if (card) msg.cards.push(card);
            }
            break;
          case 'delta':
            if (msg) msg.content += (data.text || '');
            this.streamStatus = { active: true, phase: 'final', text: '正在生成回答…' };
            if (this.activeMsg) this.scrollChat();
            break;
          case 'done': {
            const tokensRaw = data.tokens || {};
            const tokens = {
              in: num(tokensRaw.in !== undefined ? tokensRaw.in : tokensRaw.prompt_tokens),
              out: num(tokensRaw.out !== undefined ? tokensRaw.out : tokensRaw.completion_tokens)
            };
            if (msg) {
              msg.footer = { latency_ms: data.latency_ms, skill: data.skill || (msg.route && msg.route.skill) || '', tool_calls: data.tool_calls, tokens: tokens, cost_usd: data.cost_usd != null ? num(data.cost_usd) : null };
              msg.pending = false;
            }
            if (data.trace_id) this.currentTraceId = data.trace_id;
            if (this.approval) this.closeApproval();
            this.streaming = false;
            this.streamStatus = { active: false, phase: '', text: '' };
            break;
          }
          case 'error':
            if (data.code === 'UNAUTHORIZED' || data.code === 'TOKEN_INVALID') { this.handleUnauthorized(data.message); return; }
            if (msg) { msg.error = (data.message || '执行失败') + (data.code ? '（' + data.code + '）' : ''); msg.pending = false; }
            if (this.approval) this.closeApproval();
            this.streaming = false;
            this.streamStatus = { active: false, phase: '', text: '' };
            break;
          case 'compaction':
            this.streamStatus = { active: true, phase: 'final', text: '已压缩历史上下文（折叠 ' + (data.folded || 0) + ' 条，约 ' + (data.tokens_before || 0) + '→' + (data.tokens_after || 0) + ' tokens）' };
            break;
          default:
            logError('unknown sse event', name, data);
        }
      },
      phaseText(phase) {
        return ({ route: '正在路由意图…', slot: '正在检查槽位…', tool: '正在执行工具…', final: '正在生成回答…' })[phase] || '处理中…';
      },
      afterStream() {
        this.loadSessions();
        this.loadPendingApprovals(true);
        this.loadToday();
        if (this.view === 'field') this.loadAllPlans();
        if (this.view === 'admin' && this.adminTab === 'dashboard') this.loadStats();
        if (this.drawerOpen && this.drawerPlanId) this.loadPlanDetail(this.drawerPlanId);
      },

      /* ---------- card actions ---------- */
      async onCardAction(event) {
        if (!event || !event.card || !event.action || this.streaming) return;
        const card = event.card;
        const action = event.action;
        const skill = action.skill_name || actionSkill(action.action_id, card.card_name);
        const body = {
          card_name: card.card_name,
          action_id: action.action_id,
          skill_name: skill,
          payload: event.payload || {}
        };
        await this.startCardAction(body, action.label || actionLabel(action.action_id), card);
      },
      async onCustomerChoice(event) {
        if (!event || !event.card || !event.candidate || this.streaming) return;
        const candidate = event.candidate;
        const customerId = candidate.customer_id || candidate.id;
        if (!customerId) { this.toastText('候选客户缺少 customer_id'); return; }
        await this.startCardAction({
          card_name: 'customer_choice',
          action_id: customerId,
          skill_name: 'plan_create',
          payload: { customer_id: customerId, customer: candidate.name || '' }
        }, '选择客户：' + (candidate.name || customerId), event.card);
      },
      async startCardAction(body, label, card) {
        if (this.streaming) { this.toastText('当前有任务处理中'); return; }
        const sid = await this.ensureSession();
        if (!sid) return;
        if (!this.messages.length) this.rememberSessionTitle(sid, label);
        this.view = 'chat';
        const data = card && card.data ? card.data : {};
        const subject = data.customer || data.customer_name || data.plan_id || body.payload && (body.payload.customer || body.payload.plan_id) || '';
        const userMsg = {
          id: ++this.msgSeq, role: 'user', action: true, ts: '',
          content: '▶ ' + label + (subject ? ' · ' + subject : '')
        };
        this.messages.push(userMsg);
        this.scrollChat(true);
        await this.runStream('/api/cards/action', Object.assign({ session_id: sid }, body), { list: this.messages, key: 'chat' });
      },
      async runFieldAction(body, list, key) {
        if (this.streaming) { this.toastText('当前有任务处理中'); return; }
        const sid = await this.ensureSession();
        if (!sid) return;
        if (!this.messages.length) this.rememberSessionTitle(sid, actionLabel(body.action_id));
        list.splice(0);
        await this.runStream('/api/cards/action', Object.assign({ session_id: sid }, body), { list: list, key: key });
      },
      async runFieldText(message, list, key) {
        if (this.streaming) { this.toastText('当前有任务处理中'); return; }
        const sid = await this.ensureSession();
        if (!sid) return;
        if (!this.messages.length) this.rememberSessionTitle(sid, message);
        list.splice(0);
        await this.runStream('/api/chat/stream', { session_id: sid, message: message }, { list: list, key: key });
      },
      async submitCheckin() {
        const plan = this.selectedCheckinPlan;
        if (!plan || this.streaming) return;
        if (plan.status !== 'planned') { this.toastText('该计划当前不可签到'); return; }
        await this.runFieldAction({
          card_name: 'visit_plan',
          action_id: 'checkin',
          skill_name: 'checkin',
          payload: { plan_id: plan.plan_id, distance_m: this.checkinLocation.distance_m }
        }, this.signinMessages, 'signin');
      },
      async submitLog() {
        if (this.streaming) return;
        const summary = this.logForm.summary.trim();
        if (!summary) { this.toastText('请填写拜访摘要 summary'); return; }
        let followUp = '';
        if (this.logForm.follow_up_at) {
          const d = new Date(this.logForm.follow_up_at);
          if (!Number.isNaN(d.getTime())) followUp = fmtFull(d.toISOString());
        }
        const plan = this.selectedLogPlan;
        const bits = [];
        if (plan && plan.customer_name) bits.push('客户：' + plan.customer_name);
        bits.push('摘要：' + summary);
        if (this.logForm.feedback.trim()) bits.push('客户反馈：' + this.logForm.feedback.trim());
        if (this.logForm.next_action.trim()) bits.push('下一步：' + this.logForm.next_action.trim());
        if (followUp) bits.push('跟进时间：' + followUp);
        const message = '帮我记一下这次拜访日志。' + bits.join('；');
        await this.runFieldText(message, this.logMessages, 'log');
      },
      generateLogViaChat() {
        if (this.streaming) return;
        const plan = this.selectedLogPlan;
        const bits = [];
        if (this.logForm.summary.trim()) bits.push(this.logForm.summary.trim());
        if (this.logForm.feedback.trim()) bits.push('客户反馈：' + this.logForm.feedback.trim());
        if (this.logForm.next_action.trim()) bits.push('下一步：' + this.logForm.next_action.trim());
        if (this.logForm.follow_up_at) bits.push('跟进时间：' + this.logForm.follow_up_at.replace('T', ' '));
        const prefix = plan ? ('帮我记一下今天拜访' + (plan.customer_name || '客户') + '的日志：') : '帮我记一下：';
        const text = prefix + (bits.length ? bits.join('；') : '本次拜访情况');
        this.view = 'chat';
        this.$nextTick(() => this.sendMessage(text));
      },
      drawerCheckin() {
        if (!this.drawerPlan) return;
        this.checkinForm.plan_id = this.drawerPlan.plan_id;
        this.closeDrawer();
        this.goField('checkin');
      },
      drawerLog() {
        if (!this.drawerPlan) return;
        this.logForm.plan_id = this.drawerPlan.plan_id;
        this.closeDrawer();
        this.goField('log');
      },
      async drawerAction(actionId, skill) {
        if (!this.drawerPlan || this.streaming) return;
        const plan = this.drawerPlan;
        this.closeDrawer();
        const card = { card_name: 'visit_plan', data: { plan_id: plan.plan_id, customer: plan.customer_name, store: plan.store_name, planned_at: plan.planned_at, status: plan.status }, actions: [] };
        await this.startCardAction({ card_name: 'visit_plan', action_id: actionId, skill_name: skill, payload: { plan_id: plan.plan_id } }, actionId === 'cancel' ? '取消计划' : '改约', card);
      },

      /* ---------- approvals ---------- */
      openApproval(data) {
        if (!data || !data.approval_id) return;
        if (this.approval && this.approval.approval_id === data.approval_id) return;
        const raw = data.expires_in === undefined || data.expires_in === null ? 120 : Number(data.expires_in);
        const seconds = Number.isFinite(raw) ? Math.max(0, Math.floor(raw)) : 120;
        this.approval = {
          approval_id: data.approval_id,
          tool: data.tool || 'tool',
          label: data.label || toolLabel(data.tool),
          args: data.args || {},
          risk: data.risk || 'high',
          reason: data.reason || '命中高风险工具策略',
          remaining: seconds,
          submitting: '',
          waiting: false,
          error: ''
        };
        this.startApprovalTimer();
      },
      startApprovalTimer() {
        this.clearApprovalTimer();
        this.approvalTimer = window.setInterval(() => {
          if (!this.approval) { this.clearApprovalTimer(); return; }
          if (this.approval.remaining > 0) this.approval.remaining -= 1;
          else this.clearApprovalTimer();
        }, 1000);
      },
      clearApprovalTimer() {
        if (this.approvalTimer) { window.clearInterval(this.approvalTimer); this.approvalTimer = null; }
      },
      closeApproval() { this.clearApprovalTimer(); this.approval = null; },
      dismissApproval() {
        this.closeApproval();
        this.toastText('已收起审批，可在审批中心或对话顶部重新处理');
        this.loadPendingApprovals(true);
      },
      async ensureApprovalNonce(ap) {
        if (ap.decision_nonce) return ap.decision_nonce;
        // 从 SSE 打开的审批面板不带令牌，回列表补一次：令牌只走主管接口，
        // 不随发起人的事件流下发。
        await this.loadPendingApprovals(true);
        const found = (this.pendingApprovals || []).find(x => x.approval_id === ap.approval_id);
        if (found && found.decision_nonce) ap.decision_nonce = found.decision_nonce;
        return ap.decision_nonce || '';
      },
      async submitApproval(decision) {
        const approval = this.approval;
        if (!approval || approval.submitting || approval.waiting) return;
        if (!this.isManager) { this.toastText('当前账号无审批权限，请用主管账号处理'); return; }
        approval.error = '';
        approval.submitting = decision;
        try {
          const nonce = await this.ensureApprovalNonce(approval);
          if (!nonce) {
            approval.submitting = '';
            approval.error = '审批单已失效，请在审批中心刷新后重试';
            this.loadPendingApprovals(true);
            return;
          }
          await this.api('/api/approvals/' + encodeURIComponent(approval.approval_id), {
            method: 'POST',
            body: { decision: decision, reason: decision === 'approved' ? '演示放行' : '人工拒绝', nonce: nonce }
          });
          if (this.approval !== approval) return;
          approval.submitting = '';
          approval.waiting = true;
          this.toastText(decision === 'approved' ? '已提交批准，等待 Agent 继续…' : '已提交拒绝，等待 Agent 收尾…');
          this.loadPendingApprovals(true);
        } catch (err) {
          approval.submitting = '';
          if (err && err.status === 403) {
            approval.error = '审批被拒绝：' + (err.message || '主管不能审批自己发起的操作');
            this.loadPendingApprovals(true);
          } else if (err && (err.status === 409 || err.status === 404)) {
            approval.error = err.message || '该审批已被处理或已过期';
            this.loadPendingApprovals(true);
          } else {
            approval.error = '审批提交失败：' + (err && err.message ? err.message : '未知错误');
            this.fail(err, '/api/approvals/' + approval.approval_id);
          }
        }
      },
      async decideApprovalInline(ap, decision) {
        if (!ap || this.decidingId) return;
        if (!this.isManager) { this.toastText('当前账号无审批权限'); return; }
        this.decidingId = ap.approval_id;
        try {
          const nonce = await this.ensureApprovalNonce(ap);
          if (!nonce) { this.toastText('审批单已失效，请刷新'); await this.loadPendingApprovals(true); return; }
          await this.api('/api/approvals/' + encodeURIComponent(ap.approval_id), {
            method: 'POST',
            body: { decision: decision, reason: decision === 'approved' ? '审批中心放行' : '审批中心拒绝', nonce: nonce }
          });
          this.toastText(decision === 'approved' ? '已批准该操作' : '已拒绝该操作');
          if (this.approval && this.approval.approval_id === ap.approval_id) this.approval.waiting = true;
          await this.loadPendingApprovals();
        } catch (err) {
          this.toastText(err && err.message ? err.message : '审批提交失败');
          if (!err || [403, 404, 409].indexOf(err.status) < 0) this.fail(err, '/api/approvals/' + ap.approval_id);
          this.loadPendingApprovals(true);
        } finally { this.decidingId = ''; }
      },

      /* ---------- tools ---------- */
      async toggleTool(name) {
        const key = 'tool:' + name;
        if (this.toggling[key]) return;
        const tool = this.catalog.tools.find(t => t.name === name);
        if (!tool) return;
        const next = !tool.enabled;
        const prevStatus = tool.status;
        tool.enabled = next;
        tool.status = next ? 'ENABLED' : 'DISABLED';
        this.toggling[key] = true;
        try {
          await this.api('/api/tools/' + encodeURIComponent(name), { method: 'PATCH', body: { enabled: next } });
          this.toastText((tool.label || toolLabel(name)) + (next ? ' 已启用' : ' 已禁用'));
        } catch (err) {
          tool.enabled = !next;
          tool.status = prevStatus;
          this.fail(err, '/api/tools/' + name);
        } finally { this.toggling[key] = false; }
      },

      /* ---------- timers ---------- */
      startNowTimer() {
        this.stopNowTimer();
        this.nowTimer = window.setInterval(() => { this.nowTick = Date.now(); }, 1000);
      },
      stopNowTimer() {
        if (this.nowTimer) { window.clearInterval(this.nowTimer); this.nowTimer = null; }
      }
    },
    async mounted() {
      if (this.token && !tokenExpired(this.tokenExpiresAt)) {
        if (this.authUser) this.me = Object.assign({}, this.me, this.authUser);
        await this.bootstrap();
      } else {
        if (this.token) this.loginError = '登录已过期，请重新登录';
        this.token = '';
        this.authUser = null;
        this.tokenExpiresAt = 0;
        clearAuthState();
        this.$nextTick(() => {
          const el = this.$refs.loginUser;
          if (el) el.focus();
        });
      }
    },
    beforeUnmount() {
      this.clearApprovalTimer();
      this.stopNowTimer();
      window.clearTimeout(this.toastTimer);
      if (this.abortCtrl) { try { this.abortCtrl.abort(); } catch (err) { logError('abort', err); } }
    }
  }).mount('#app');
