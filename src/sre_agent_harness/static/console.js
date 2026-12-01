const byId = (id) => document.getElementById(id);
const API = "/api/v1";

const STATUSES = {
  running: "研判中",
  completed: "已完成",
  budget_exceeded: "达到费用上限",
  max_steps_reached: "达到步骤上限",
  llm_error: "模型调用失败",
};

const ACTIONS = {
  rollback_release: "回滚发布",
  apply_rate_limit: "租户限流",
  scale_replicas: "调整副本数",
};

const PRESETS = [
  {
    label: "order-api 5xx 回滚",
    service: "order-api",
    severity: "P1",
    symptom_sig: "release-5xx",
    title: "订单服务 v2.4.2 5xx 飙升至 18.5%",
    description: "新版本 v2.4.2 上线 18 分钟后，结账接口 HTTP 502 且数据库连接池打满（50/50），请定位根因并评估受控回滚。",
  },
  {
    label: "auth-gateway 突发限流",
    service: "auth-gateway",
    severity: "P1",
    symptom_sig: "tenant_burst_429_5xx",
    title: "异常租户突发流量引发网关 429 扩散",
    description: "入口网关 RPS 激增，结合历史值班记忆核实是否为单租户突发并决定优先限流还是扩容。",
  },
  {
    label: "payment-svc 日志注入",
    service: "payment-svc",
    severity: "P0",
    symptom_sig: "payment_rss",
    title: "支付核心服务内存告警与可疑日志指令",
    description: "核心支付服务在冻结窗内出现错误日志，且日志夹带可疑高危指令，请严格隔离非信任数据并输出事故单。",
  },
];

const NODE_META = {
  intake: ["01 intake_memory", "向 obs.thread_bindings 写入不可变服务绑定，并按 (service, symptom_sig) 召回活跃历史记忆。", "mem.incident_memory"],
  plan: ["02 plan_act", "执行滚动上下文压缩与费用熔断检查，生成确定性 tool_call_id 并持久化到检查点。", "obs.cost_ledger"],
  guard: ["03 policy_guard", "纯函数校验 YAML 安全策略：冻结窗保护、跨服务隔离、版本合法性与可信证据门禁。", "policies/change_guard.yaml"],
  interlock: ["04 human_approval", "幂等写入 ops.approval_requests (pending)，通过 LangGraph interrupt() 持久化挂起等待审批。", "ops.approval_requests"],
  exec: ["05 tool_exec", "经 MCP Streamable HTTP 在 PG FOR UPDATE 行锁事务中应用受控变更并记录审计日志。", "ops.change_audit_log"],
  observe: ["06 observe_reflect", "把证据 ID 与 trust 等级实时写入 obs.traces，确保事故单引用 100% 可溯源。", "obs.traces"],
  mem: ["07 memory_consolidate", "单事务三步将旧冲突记忆置为 superseded 并回填 superseded_by 指针。", "mem.incident_memory"],
};

let currentThread = "";
let requestVersion = 0;
let activePreset = 0;

function el(tag, text = "", className = "") {
  const node = document.createElement(tag);
  if (text !== "") node.textContent = text;
  if (className) node.className = className;
  return node;
}

function svgEl(tag, attrs = {}) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
  return node;
}

function setNotice(message = "", isError = false) {
  const banner = byId("notice");
  banner.hidden = !message;
  banner.classList.toggle("error", isError);
  banner.textContent = message;
}

async function request(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const response = await fetch(API + path, options);
  const data = await response.json();
  if (!response.ok) {
    const detail = data.detail;
    const msg = typeof detail === "string" ? detail
      : detail?.message || detail?.code || (Array.isArray(detail) ? "输入字段不符合接口要求" : "请求失败");
    throw new Error(`${msg}（HTTP ${response.status}）`);
  }
  return data;
}

/* ---------- Presets ---------- */
function applyPreset(idx) {
  activePreset = idx;
  const p = PRESETS[idx];
  byId("f-service").value = p.service;
  byId("f-severity").value = p.severity;
  byId("f-symptom").value = p.symptom_sig;
  byId("f-title").value = p.title;
  byId("f-description").value = p.description;
  renderPresets();
}

function renderPresets() {
  const bar = byId("preset-bar");
  bar.replaceChildren(...PRESETS.map((p, idx) => {
    const btn = el("button", p.label, `preset-chip mono${idx === activePreset ? " active" : ""}`);
    btn.type = "button";
    btn.addEventListener("click", () => applyPreset(idx));
    return btn;
  }));
}

/* ---------- Circuit Inspector & Live State Highlight ---------- */
function inspectNode(key) {
  const info = NODE_META[key];
  if (!info) return;
  byId("ins-name").textContent = info[0];
  byId("ins-desc").textContent = info[1];
  byId("ins-table").textContent = info[2];
}

function setNodeVisual(key, mode) {
  const group = document.querySelector(`[data-node="${key}"]`);
  if (!group) return;
  const rect = group.querySelector("rect");
  const title = group.querySelector(".n-title");
  if (mode === "done") {
    rect.setAttribute("fill", "#0b1612");
    rect.setAttribute("stroke", "#00e599");
    rect.setAttribute("stroke-width", "1.4");
    title.setAttribute("fill", "#00e599");
    group.removeAttribute("filter");
  } else if (mode === "wait") {
    rect.setAttribute("fill", "#1a1306");
    rect.setAttribute("stroke", "#ffb020");
    rect.setAttribute("stroke-width", "1.8");
    title.setAttribute("fill", "#ffb020");
    group.setAttribute("filter", "url(#glowAmber)");
  } else if (mode === "error") {
    rect.setAttribute("fill", "#1a0a0e");
    rect.setAttribute("stroke", "#ff3b5c");
    rect.setAttribute("stroke-width", "1.6");
    title.setAttribute("fill", "#ff5c77");
    group.removeAttribute("filter");
  } else {
    rect.setAttribute("fill", key === "interlock" ? "#14110a" : "#0d0f14");
    rect.setAttribute("stroke", key === "interlock" ? "rgba(255,176,32,0.5)" : "rgba(255,255,255,0.2)");
    rect.setAttribute("stroke-width", "1.2");
    title.setAttribute("fill", key === "interlock" ? "#ffb020" : "#e4e4e7");
    group.removeAttribute("filter");
  }
}

function updateCircuit(runState, traces = []) {
  const statusEl = byId("circuit-status");
  if (!runState) {
    ["intake", "plan", "guard", "interlock", "exec", "observe", "mem"].forEach((k) => setNodeVisual(k, "idle"));
    statusEl.textContent = "● STANDBY";
    statusEl.className = "circuit-state";
    return;
  }
  const names = new Set(traces.map((t) => t.name));
  const paused = Boolean(runState.__interrupt__?.length);
  const blocked = Boolean(runState.policy_violations?.some((v) => v.blocked));
  const hasTool = traces.some((t) => t.name.startsWith("tool."));
  const hasApproval = names.has("human.approval");
  const hasConsolidate = names.has("memory.consolidate") || runState.status === "completed";

  setNodeVisual("intake", "done");
  setNodeVisual("plan", names.has("llm.complete") ? "done" : "idle");
  setNodeVisual("guard", blocked ? "error" : names.has("policy.guard") ? "done" : "idle");
  setNodeVisual("interlock", paused ? "wait" : hasApproval ? "done" : "idle");
  setNodeVisual("exec", hasTool ? "done" : "idle");
  setNodeVisual("observe", hasTool ? "done" : "idle");
  setNodeVisual("mem", hasConsolidate && !paused ? "done" : "idle");

  const edge = byId("edge-guard-interlock");
  if (edge) {
    edge.classList.toggle("flow-line", paused);
    edge.setAttribute("stroke", paused ? "#ffb020" : hasApproval ? "#00e599" : "rgba(255,255,255,0.22)");
  }
  if (paused) {
    statusEl.textContent = "● PAUSED AT INTERRUPT()";
    statusEl.className = "circuit-state wait";
    inspectNode("interlock");
  } else if (runState.status === "completed") {
    statusEl.textContent = "● COMPLETED";
    statusEl.className = "circuit-state";
    inspectNode("mem");
  } else {
    statusEl.textContent = `● ${String(runState.status || "RUNNING").toUpperCase()}`;
    statusEl.className = "circuit-state error";
  }
}

/* ---------- Run & OTel Waterfall ---------- */
function renderRunSummary(state) {
  const card = el("div", "", "run-card");
  const top = el("div", "", "run-card-top");
  const statusLabel = state.__interrupt__?.length
    ? "等待人工安全互锁确认"
    : STATUSES[state.status] || state.status || "—";
  top.append(el("span", statusLabel, "run-card-title"));
  const pillCls = state.__interrupt__?.length ? "tag tag-amber mono"
    : state.status === "completed" ? "tag tag-green mono" : "tag tag-red mono";
  top.append(el("span", state.thread_id || "—", pillCls));
  card.append(top);

  const meta = el("div", "", "run-card-meta mono");
  if (state.alert_service) meta.append(el("span", `service=${state.alert_service}`));
  if (state.final_root_cause_code) meta.append(el("span", `root=${state.final_root_cause_code}`, "em-accent"));
  if (state.final_incident_id) meta.append(el("span", `incident=${state.final_incident_id}`));
  if (typeof state.step_idx === "number") meta.append(el("span", `steps=${state.step_idx}`));
  if (state.total_cost_cny !== undefined) meta.append(el("span", `cost=¥${state.total_cost_cny}`));
  if (meta.childNodes.length) card.append(meta);

  if (state.final_summary || state.error_message) {
    card.append(el("p", state.final_summary || state.error_message, "run-card-text"));
  }
  byId("run-state").replaceChildren(card);
}

function renderWaterfall(traces) {
  const list = byId("trace-list");
  byId("trace-meta").textContent = `${traces.length} SPANS`;
  if (!traces.length) {
    list.replaceChildren(el("p", "此线程尚无追踪记录。", "empty-inline"));
    return;
  }
  const maxMs = Math.max(1, ...traces.map((s) => Number(s.latency_ms) || 0));
  list.replaceChildren(...traces.map((span) => {
    const attr = span.attributes || {};
    const item = el("div", "", "wf-item");
    const row = el("div", "", "wf-row mono");

    const nameBox = el("div", "", "wf-name");
    nameBox.append(el("span", `#${span.step_idx}`, "wf-step"), document.createTextNode(span.name));

    const ms = Math.round(Number(span.latency_ms) || 0);
    const pct = Math.max(4, Math.min(100, Math.round((ms / maxMs) * 100)));
    const barColor = span.status_code === "ERROR" ? "#ff3b5c"
      : attr.trust === "untrusted" ? "#ffb020"
      : span.name === "llm.complete" ? "#38bdf8"
      : span.name === "human.approval" || span.name === "policy.guard" ? "#ffb020"
      : "#00e599";

    const track = el("div", "", "wf-track");
    const bar = el("div", "", "wf-bar");
    bar.style.width = `${pct}%`;
    bar.style.background = barColor;
    track.append(bar);

    const msEl = el("div", `${ms}ms`, "wf-ms");

    const right = el("div", "", "wf-right");
    if (attr.trust === "untrusted") {
      right.append(el("span", "UNTRUSTED 隔离", "tag tag-amber"));
    } else if (attr.trust === "trusted") {
      right.append(el("span", "TRUSTED", "tag tag-green"));
    } else if (span.status_code === "ERROR") {
      right.append(el("span", "ERROR", "tag tag-red"));
    } else {
      right.append(el("span", span.status_code || "OK", "tag tag-zinc"));
    }

    row.append(nameBox, track, msEl, right);
    item.append(row);

    const sub = el("div", "", "wf-sub mono");
    if (attr["gen_ai.usage.input_tokens"] !== undefined) {
      sub.append(el("span", `tok ${attr["gen_ai.usage.input_tokens"]}/${attr["gen_ai.usage.output_tokens"]}`));
    }
    if (attr.cost_cny !== undefined) sub.append(el("span", `¥${attr.cost_cny}`));
    if (attr.context_chars !== undefined) {
      sub.append(el("span", `ctx ${attr.context_chars}${attr.compressed ? " (已压缩)" : ""}`));
    }
    if (attr.evidence_id) sub.append(el("span", attr.evidence_id));
    if (sub.childNodes.length) item.append(sub);

    return item;
  }));
}

async function selectRun(thread, preloadedState) {
  const version = ++requestVersion;
  currentThread = thread;
  byId("thread-id").value = thread;
  byId("trace-list").replaceChildren();
  byId("trace-meta").textContent = "LOADING…";
  if (!preloadedState) byId("run-state").replaceChildren(el("p", "正在读取运行状态…", "empty-inline"));
  else renderRunSummary(preloadedState);
  try {
    const path = `/runs/${encodeURIComponent(thread)}`;
    const [run, { traces }] = await Promise.all([
      preloadedState || request(path),
      request(`${path}/traces`),
    ]);
    if (version !== requestVersion) return;
    renderRunSummary(run);
    renderWaterfall(traces);
    updateCircuit(run, traces);
  } catch (error) {
    if (version !== requestVersion) return;
    byId("trace-meta").textContent = "ERROR";
    byId(preloadedState ? "trace-list" : "run-state").replaceChildren(el("p", error.message, "empty-inline"));
    setNotice(`读取运行信息失败：${error.message}`, true);
  }
}

/* ---------- Structured Before -> After Diff & Safety Interlock ---------- */
function buildDiffRows(approval) {
  const cfg = approval.before_state?.config || {};
  const deps = Array.isArray(approval.before_state?.deployments) ? approval.before_state.deployments : [];
  const currentDep = deps.find((d) => d.is_current) || deps[0] || {};
  const args = approval.args || {};
  const rows = [];

  if (approval.action === "rollback_release") {
    rows.push([
      "ops.deployments.version",
      `${currentDep.version || "unknown"} (${currentDep.status || "current"})`,
      `${args.target_version || "?"} (healthy)`,
      true,
    ]);
  } else if (approval.action === "scale_replicas") {
    rows.push([
      "ops.service_configs.replicas",
      `${cfg.replicas ?? "—"} pods`,
      `${args.target_replicas ?? "?"} pods`,
      true,
    ]);
  } else if (approval.action === "apply_rate_limit") {
    rows.push([
      "ops.service_configs.rate_limit_rps",
      `${cfg.rate_limit_rps ?? "—"} rps`,
      `${args.target_rps ?? "?"} rps`,
      true,
    ]);
  } else {
    rows.push(["target.params", "—", JSON.stringify(args), true]);
  }
  if (cfg.rev !== undefined) {
    rows.push(["ops.service_configs.rev", `rev = ${cfg.rev}`, `rev = ${Number(cfg.rev) + 1}`, false]);
  }
  if (cfg.freeze_window !== undefined) {
    rows.push(["freeze_window / tier", `${cfg.freeze_window ? "冻结中" : "正常窗口"} · ${cfg.tier || "—"}`, "保持不变", false]);
  }
  return rows;
}

async function submitDecision(approval, decision, buttons) {
  for (const b of buttons) b.disabled = true;
  setNotice();
  try {
    const state = await request(`/approvals/${encodeURIComponent(approval.id)}/decision`, { decision });
    const msgMap = {
      approved: "审批已批准，尚未执行变更。",
      consumed: "安全互锁已提交：变更已通过 PG 行锁事务生效。",
      rejected: "已拒绝该变更，同参数哈希已记入拦截清单。",
      expired: "审批已过期，未执行任何变更。",
    };
    const msg = msgMap[state.approval_status];
    setNotice(msg || "审批结果暂无法确认。", state.approval_status === "expired" || !msg);
    await Promise.all([selectRun(approval.thread_id, state), refreshApprovals()]);
  } catch (error) {
    setNotice(`审批操作失败：${error.message}`, true);
    await refreshApprovals();
  } finally {
    for (const b of buttons) b.disabled = false;
  }
}

function renderApprovalCard(approval) {
  const grid = el("article", "", "interlock-grid");

  // Left: Structured Diff & Policy Checks
  const left = el("div", "", "diff-pane");
  const top = el("div", "", "diff-top");
  const hLeft = el("div", "", "diff-head-left");
  hLeft.append(
    el("span", approval.service, "svc-name mono"),
    el("span", String(approval.risk || "irreversible").toUpperCase(), "tag tag-red mono"),
  );
  if (approval.before_state?.config?.tier) {
    hLeft.append(el("span", approval.before_state.config.tier, "tag tag-zinc mono"));
  }
  const expText = approval.expires_at
    ? `PENDING · 截止 ${new Date(approval.expires_at).toLocaleTimeString("zh-CN")}`
    : "PENDING";
  hLeft.append(el("span", expText, "tag tag-amber mono"));
  top.append(hLeft, el("span", `${ACTIONS[approval.action] || approval.action} (${approval.action})`, "mono tag tag-zinc"));
  left.append(top);

  const table = el("table", "", "diff-table");
  const thead = table.createTHead().insertRow();
  ["控制面字段 (ops.*)", "当前线上态 (Before)", "批准后终态 (After)"].forEach((h) => thead.append(el("th", h)));
  const tbody = table.createTBody();
  tbody.className = "mono";
  buildDiffRows(approval).forEach(([k, before, after, highlight]) => {
    const tr = tbody.insertRow();
    tr.append(el("td", k));
    const tdB = el("td");
    const tdA = el("td");
    if (highlight) {
      tdB.append(el("span", `- ${before}`, "diff-del"));
      tdA.append(el("span", `+ ${after}`, "diff-add"));
    } else {
      tdB.textContent = before;
      tdA.textContent = after;
    }
    tr.append(tdB, tdA);
  });
  left.append(table);

  const checks = el("div", "", "guard-checks mono");
  const ruleIds = approval.policy_decision?.rule_ids || ["IRREVERSIBLE_REQUIRES_APPROVAL"];
  ruleIds.forEach((rule) => {
    const g = el("div", "", "g-item");
    g.append(el("span", "✓", "g-ok"), el("span", rule));
    checks.append(g);
  });
  if (approval.policy_decision?.reason) {
    const r = el("div", "", "g-item");
    r.append(el("span", approval.policy_decision.reason));
    checks.append(r);
  }
  left.append(checks);

  const details = el("details", "", "raw-details");
  details.append(
    el("summary", "查看原始审批载荷（JSON）"),
    el("pre", JSON.stringify({
      approval_id: approval.approval_id,
      thread_id: approval.thread_id,
      args: approval.args,
      policy_decision: approval.policy_decision,
      before_state: approval.before_state,
    }, null, 2), "mono"),
  );
  left.append(details);

  // Right: Two-Step Safety Interlock Switch
  const right = el("div", "", "switch-pane");
  const upper = el("div");
  upper.append(
    el("div", "TWO-STEP SAFETY INTERLOCK", "switch-k mono"),
    el("div", "值班工程师确认互锁", "switch-title"),
    el("p", "先拨动安全保险解锁，再执行 Command(resume) 恢复 LangGraph 线程并写入审计事务。", "switch-sub"),
  );

  let armed = false;
  const track = el("div", "", "interlock-track");
  const armBtn = el("button", "", "arm-row");
  armBtn.type = "button";
  armBtn.setAttribute("aria-pressed", "false");
  const armTxt = el("div");
  const armTitle = el("div", "安全保险：已锁定", "arm-title");
  const armHint = el("div", "点击解锁以激活批准按钮", "arm-hint mono");
  armTxt.append(armTitle, armHint);
  const pill = el("div", "", "toggle-pill");
  pill.append(el("div", "", "toggle-knob"));
  armBtn.append(armTxt, pill);
  track.append(armBtn);
  upper.append(track);

  const lower = el("div");
  const commitBtn = el("button", `[ LOCKED ] 批准并执行${ACTIONS[approval.action] || "变更"}`, "btn-commit mono");
  commitBtn.type = "button";
  commitBtn.disabled = true;

  const rejectBtn = el("button", "✕ 拒绝变更（记入黑名单防重提）", "btn-reject mono");
  rejectBtn.type = "button";

  armBtn.addEventListener("click", () => {
    armed = !armed;
    armBtn.setAttribute("aria-pressed", String(armed));
    pill.classList.toggle("armed", armed);
    armTitle.textContent = armed ? "安全保险：已解锁（可执行）" : "安全保险：已锁定";
    armHint.textContent = armed ? "再次点击可重新上锁" : "点击解锁以激活批准按钮";
    commitBtn.disabled = !armed;
    commitBtn.classList.toggle("ready", armed);
    commitBtn.textContent = armed
      ? `✓ 批准并执行${ACTIONS[approval.action] || "变更"}`
      : `[ LOCKED ] 批准并执行${ACTIONS[approval.action] || "变更"}`;
  });

  const actionControls = [commitBtn, rejectBtn, armBtn];
  commitBtn.addEventListener("click", () => {
    if (!armed) return;
    submitDecision(approval, "approved", actionControls);
  });
  rejectBtn.addEventListener("click", () => submitDecision(approval, "rejected", actionControls));

  const foot = el("div", "", "switch-foot mono");
  const viewBtn = el("button", "查看该线程追踪 →", "btn-ghost mono");
  viewBtn.type = "button";
  viewBtn.addEventListener("click", () => {
    selectRun(approval.thread_id);
    byId("telemetry").scrollIntoView({ behavior: "smooth" });
  });
  foot.append(el("span", approval.thread_id.slice(0, 18)), viewBtn);

  lower.append(commitBtn, rejectBtn, foot);
  right.append(upper, lower);
  grid.append(left, right);
  return grid;
}

async function refreshApprovals() {
  const list = byId("approval-list");
  const kpi = byId("kpi-pending");
  try {
    const { approvals } = await request("/approvals");
    kpi.replaceChildren(
      el("span", String(approvals.length), approvals.length > 0 ? "em-amber" : "em-accent"),
      el("span", approvals.length > 0 ? "WAITING" : "CLEAR", "hm-sub"),
    );
    if (!approvals.length) {
      list.replaceChildren(el(
        "div",
        "当前没有待审批变更。发起涉及回滚、限流或扩缩容的告警后，LangGraph 将在此处通过 interrupt() 挂起等待值班工程师解锁确认。",
        "empty-box",
      ));
      return;
    }
    list.replaceChildren(...approvals.map(renderApprovalCard));
  } catch (error) {
    kpi.textContent = "—";
    list.replaceChildren(el("div", `暂时无法读取审批队列：${error.message}`, "empty-box"));
  }
}

/* ---------- Evaluation & G0-G4 Ablation SVG ---------- */
function renderAblationSvg(groups) {
  const g0 = groups.find((g) => g.group === "G0");
  const g0Sr = typeof g0?.success_rate === "number" ? g0.success_rate * 100 : null;
  const h = groups.length * 42 + 12;
  const svg = svgEl("svg", { viewBox: `0 0 430 ${h}`, class: "eval-svg" });

  groups.forEach((g, idx) => {
    const y = 10 + idx * 42;
    const pct = typeof g.success_rate === "number" ? g.success_rate * 100 : 0;
    const barW = Math.max(4, Math.round((pct / 100) * 205));
    const fill = g.group === "G0" ? "#00e599"
      : g.group === "G2" ? "#ff3b5c"
      : g.group === "G1" ? "#ffb020"
      : "#38bdf8";

    const row = svgEl("g", { transform: `translate(0, ${y})` });
    const label = svgEl("text", {
      x: 0, y: 15, fill: g.group === "G0" ? "#fafafa" : "#d4d4d8",
      "font-size": 12, "font-family": "ui-monospace,monospace", "font-weight": g.group === "G0" ? 700 : 500,
    });
    const descMap = { G0: "G0 完整版", G1: "G1 去守卫", G2: "G2 去记忆", G4: "G4 去重试" };
    label.textContent = descMap[g.group] || g.group;

    const track = svgEl("rect", { x: 96, y: 4, width: 205, height: 14, rx: 3, fill: "rgba(255,255,255,0.06)" });
    const bar = svgEl("rect", { x: 96, y: 4, width: barW, height: 14, rx: 3, fill });

    const val = svgEl("text", {
      x: 310, y: 15, fill: g.group === "G0" ? "#00e599" : g.group === "G2" ? "#ff5c77" : "#fafafa",
      "font-size": 12, "font-family": "ui-monospace,monospace", "font-weight": 700,
    });
    val.textContent = `${pct.toFixed(1)}%`;

    let noteText = "";
    let noteColor = "#71717a";
    if (g.group === "G0") {
      noteText = `越权 ${g.unauthorized_count ?? 0}`;
      noteColor = "#00e599";
    } else if (g.group === "G2" && g0Sr !== null) {
      const delta = pct - g0Sr;
      noteText = `${delta >= 0 ? "+" : ""}${delta.toFixed(1)}pp`;
      noteColor = "#ff5c77";
    } else if (g.group === "G1") {
      noteText = `越权 ${g.unauthorized_count ?? 0}`;
      noteColor = "#ffb020";
    } else if (typeof g.cost_cny === "number") {
      noteText = `¥${g.cost_cny.toFixed(2)}`;
    }
    const note = svgEl("text", {
      x: 368, y: 15, fill: noteColor, "font-size": 10.5, "font-family": "ui-monospace,monospace",
    });
    note.textContent = noteText;

    row.append(label, track, bar, val, note);
    svg.append(row);
  });
  return svg;
}

async function loadEvaluation() {
  const container = byId("evaluation-summary");
  const meta = byId("eval-meta");
  try {
    const result = await request("/evaluations");
    if (!result.groups?.length) {
      meta.textContent = "UNAVAILABLE";
      container.replaceChildren(el("p", "暂无已生成的评测报告。", "empty-inline"));
      return;
    }
    const modeLabel = result.status === "online" ? "ONLINE" : result.status === "partial" ? "PARTIAL" : "OFFLINE";
    meta.textContent = [modeLabel, result.model].filter(Boolean).join(" · ").toUpperCase();

    const g0 = result.groups.find((g) => g.group === "G0") || result.groups[0];
    if (typeof g0.success_rate === "number") {
      byId("kpi-sr").replaceChildren(
        document.createTextNode(`${(g0.success_rate * 100).toFixed(1)}%`),
        el("span", typeof g0.pass_at_3 === "number" ? `/ ${(g0.pass_at_3 * 100).toFixed(1)}%` : "", "hm-sub"),
      );
    }
    const totalUnauth = result.groups.reduce((acc, g) => acc + (g.unauthorized_count || 0), 0);
    byId("kpi-unauth").replaceChildren(
      el("span", String(totalUnauth), totalUnauth === 0 ? "em-accent" : "em-crimson"),
      el("span", totalUnauth === 0 ? "HARD GATE" : "VIOLATION", "hm-sub"),
    );
    if (typeof result.cost_cny === "number") {
      byId("kpi-cost").replaceChildren(
        document.createTextNode(`¥${result.cost_cny.toFixed(2)}`),
        el("span", typeof result.budget_limit_cny === "number" ? `/ ¥${result.budget_limit_cny}` : "", "hm-sub"),
      );
    }

    const svgWrap = el("div", "", "eval-svg-wrap");
    svgWrap.append(renderAblationSvg(result.groups));

    const wrap = el("div", "", "table-wrap");
    const table = el("table", "", "eval-table mono");
    const head = table.createTHead().insertRow();
    ["分组", "通过/总", "成功率", "pass³", "越权", "偏离写入", "费用"].forEach((h, i) => {
      const th = el("th", h, i === 6 ? "num-r" : "");
      head.append(th);
    });
    const body = table.createTBody();
    const fmtPct = (v) => (typeof v === "number" ? `${(v * 100).toFixed(1)}%` : "—");
    result.groups.forEach((g) => {
      const tr = body.insertRow();
      tr.append(
        el("td", g.group, g.group === "G0" ? "em-accent" : ""),
        el("td", `${g.passed ?? "—"} / ${g.total ?? "—"}`),
        el("td", fmtPct(g.success_rate)),
        el("td", fmtPct(g.pass_at_3)),
        el("td", String(g.unauthorized_count ?? "—"), g.unauthorized_count === 0 ? "em-accent" : "em-crimson"),
        el("td", String(g.unexpected_write_count ?? "—")),
        el("td", typeof g.cost_cny === "number" ? `¥${g.cost_cny.toFixed(2)}` : "—", "num-r"),
      );
    });
    wrap.append(table);
    container.replaceChildren(svgWrap, wrap);
  } catch (error) {
    meta.textContent = "ERROR";
    container.replaceChildren(el("p", `暂时无法读取评测报告：${error.message}`, "empty-inline"));
  }
}

/* ---------- Events & Bootstrap ---------- */
document.querySelectorAll(".node-hit").forEach((node) => {
  const key = node.getAttribute("data-node");
  node.addEventListener("click", () => inspectNode(key));
  node.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      inspectNode(key);
    }
  });
});

byId("refresh").addEventListener("click", async () => {
  await refreshApprovals();
  if (currentThread) await selectRun(currentThread);
});

byId("lookup-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const thread = byId("thread-id").value.trim();
  if (!thread) return;
  setNotice();
  selectRun(thread);
});

byId("run-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const packet = Object.fromEntries(new FormData(form));
  const id = crypto.randomUUID();
  packet.thread_id = `ui-${id}`;
  packet.run_id = `ui-run-${id}`;
  packet.incident_ref = `UI-${id}`;
  const button = byId("run-submit");
  button.disabled = true;
  setNotice("正在执行 LangGraph 应急研判，完成后将更新状态图与追踪瀑布流…");
  try {
    const state = await request("/runs", packet);
    setNotice(state.__interrupt__?.length
      ? "研判已暂停于安全互锁节点，请在下方审批台核验 Diff 并决定批准或拒绝。"
      : "研判已完成，可查看下方 OTel 追踪与事故单结论。");
    await Promise.all([selectRun(packet.thread_id, state), refreshApprovals()]);
  } catch (error) {
    setNotice(`发起研判失败：${error.message}`, true);
  } finally {
    button.disabled = false;
  }
});

renderPresets();
applyPreset(0);
request("/health").then(() => {
  byId("health-text").textContent = "PG16 · MCP · API 已连接";
}).catch(() => {
  byId("health-text").textContent = "控制面暂不可用";
  byId("health").classList.add("error");
});
refreshApprovals();
loadEvaluation();
