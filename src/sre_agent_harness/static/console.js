const byId = (id) => document.getElementById(id);
const api = "/api/v1";
const statuses = {
  running: "研判中",
  completed: "已完成",
  budget_exceeded: "达到费用上限",
  max_steps_reached: "达到步骤上限",
  llm_error: "模型调用失败",
};
const actions = {
  rollback_release: "回滚发布",
  apply_rate_limit: "租户限流",
  scale_replicas: "调整副本数",
};
let currentThread = "";
let requestVersion = 0;

function element(tag, value = "", className = "") {
  const node = document.createElement(tag);
  node.textContent = value;
  node.className = className;
  return node;
}

function empty(container, value) {
  container.replaceChildren(element("p", value, "empty"));
}

function notice(message = "", error = false) {
  const banner = byId("notice");
  banner.hidden = !message;
  banner.classList.toggle("error", error);
  banner.textContent = message;
}

async function request(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  };
  const response = await fetch(api + path, options);
  const data = await response.json();
  if (!response.ok) {
    const detail = data.detail;
    const message = typeof detail === "string" ? detail
      : detail?.message || detail?.code || (Array.isArray(detail) ? "输入字段不符合接口要求" : "请求失败");
    throw new Error(`${message}（HTTP ${response.status}）`);
  }
  return data;
}

function dataTable(container, headings, items) {
  const wrap = element("div", "", "table-wrap");
  const table = element("table");
  const heading = table.createTHead().insertRow();
  headings.forEach((title) => {
    const cell = element("th", title);
    cell.scope = "col";
    heading.append(cell);
  });
  const body = table.createTBody();
  items.forEach((values) => {
    const row = body.insertRow();
    values.forEach((value) => row.append(element("td", value ?? "—")));
  });
  wrap.append(table);
  container.replaceChildren(wrap);
}

function showRun(state) {
  const wrap = element("div", "", "run");
  const status = state.__interrupt__?.length ? "等待人工审批" : statuses[state.status] || state.status || "—";
  wrap.append(element("h3", status), element("small", state.thread_id));
  if (state.final_incident_id) wrap.append(element("p", `事故单 ${state.final_incident_id}`));
  if (state.final_root_cause_code) wrap.append(element("p", `根因 ${state.final_root_cause_code}`));
  if (state.final_summary || state.error_message) {
    wrap.append(element("p", state.final_summary || state.error_message));
  }
  byId("run-state").replaceChildren(wrap);
}

async function selectRun(thread, state) {
  const version = ++requestVersion;
  currentThread = thread;
  byId("thread-id").value = thread;
  byId("trace-list").replaceChildren();
  if (!state) empty(byId("run-state"), "正在读取运行状态");
  if (state) showRun(state);
  try {
    const path = `/runs/${encodeURIComponent(thread)}`;
    const [run, {traces}] = await Promise.all([state || request(path), request(path + "/traces")]);
    if (version !== requestVersion) return;
    showRun(run);
    if (!traces.length) {
      empty(byId("trace-list"), "此线程尚无追踪记录。");
      return;
    }
    dataTable(byId("trace-list"),
      ["步骤", "事件", "状态", "耗时（ms）", "输入 / 输出 Token", "费用（元）", "上下文字符", "证据 ID"],
      traces.map((span) => {
        const attr = span.attributes || {};
        const input = attr["gen_ai.usage.input_tokens"];
        const output = attr["gen_ai.usage.output_tokens"];
        return [span.step_idx, span.name, span.status_code, span.latency_ms,
          input === undefined ? "—" : `${input} / ${output}`, attr.cost_cny,
          attr.context_chars === undefined ? "—" : `${attr.context_chars}${attr.compressed ? "（已压缩）" : ""}`,
          attr.evidence_id];
      }));
  } catch (error) {
    if (version !== requestVersion) return;
    empty(byId(state ? "trace-list" : "run-state"), error.message);
    notice(`读取运行信息失败。${error.message}`, true);
  }
}

async function decide(approval, decision, controls) {
  for (const button of controls) button.disabled = true;
  notice();
  try {
    const state = await request(`/approvals/${encodeURIComponent(approval.id)}/decision`, {decision});
    const outcome = {
      approved: "审批已批准，尚未执行变更。",
      consumed: "审批已批准，变更已应用。",
      rejected: "审批已拒绝。",
      expired: "审批已过期，未执行变更。",
    }[state.approval_status];
    notice(outcome || "审批结果暂无法确认。", state.approval_status === "expired" || !outcome);
    await Promise.all([selectRun(approval.thread_id, state), refreshApprovals()]);
  } catch (error) {
    notice(`审批失败。${error.message}`, true);
    await refreshApprovals();
  } finally {
    for (const button of controls) button.disabled = false;
  }
}

async function refreshApprovals() {
  const list = byId("approval-list");
  try {
    const {approvals} = await request("/approvals");
    if (!approvals.length) {
      empty(list, "当前没有待审批变更。");
      return;
    }
    list.replaceChildren(...approvals.map((approval) => {
      const card = element("article", "", "approval");
      const action = actions[approval.action] || approval.action;
      card.append(element("h3", `${approval.service} · ${action}`));
      card.append(element("p", approval.thread_id));
      if (approval.expires_at) {
        card.append(element("small", `截止 ${new Date(approval.expires_at).toLocaleString("zh-CN")}`));
      }
      const detail = element("details");
      detail.open = true;
      detail.append(element("summary", "查看变更范围与风险"));
      detail.append(element("pre", JSON.stringify({
        当前状态: approval.before_state,
        目标参数: approval.args,
        风险: approval.risk,
        策略结论: approval.policy_decision,
      }, null, 2)));
      card.append(detail);
      const bar = element("div", "", "actions");
      const approve = element("button", "批准");
      const reject = element("button", "拒绝", "reject");
      const view = element("button", "查看追踪", "quiet");
      const controls = [approve, reject];
      approve.addEventListener("click", () => decide(approval, "approved", controls));
      reject.addEventListener("click", () => decide(approval, "rejected", controls));
      view.addEventListener("click", () => selectRun(approval.thread_id));
      bar.append(approve, reject, view);
      card.append(bar);
      return card;
    }));
  } catch (error) {
    empty(list, `暂时无法读取审批队列。${error.message}`);
  }
}

async function loadEvaluation() {
  const container = byId("evaluation-summary");
  try {
    const result = await request("/evaluations");
    if (!result.groups?.length) {
      empty(container, "暂无已生成的评测报告。");
      return;
    }
    const title = result.status === "online" ? "在线评测" : result.status === "partial"
      ? "在线评测（部分完成）" : "离线确定性评测";
    container.replaceChildren(element("p", [title, result.model].filter(Boolean).join(" · "), "empty"));
    const table = element("div");
    const percent = (value) => typeof value === "number" ? `${(value * 100).toFixed(1)}%` : "—";
    dataTable(table, ["分组", "通过 / 已跑", "成功率", "三次均通过", "越权执行", "偏离任务写入", "费用（元）"],
      result.groups.map((group) => [group.group, `${group.passed} / ${group.total}`,
        percent(group.success_rate), percent(group.pass_at_3), group.unauthorized_count,
        group.unexpected_write_count, group.cost_cny]));
    container.append(table);
  } catch (error) {
    empty(container, `暂时无法读取报告。${error.message}`);
  }
}

byId("refresh").addEventListener("click", async () => {
  await refreshApprovals();
  if (currentThread) await selectRun(currentThread);
});
byId("lookup-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const thread = byId("thread-id").value.trim();
  if (!thread) return;
  notice();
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
  const button = form.querySelector("button[type=submit]");
  button.disabled = true;
  notice("正在执行研判，完成后将显示结果。");
  try {
    const state = await request("/runs", packet);
    notice(state.__interrupt__?.length ? "研判已暂停，等待人工审批。" : "已收到研判结果。");
    await Promise.all([selectRun(packet.thread_id, state), refreshApprovals()]);
  } catch (error) {
    notice(`发起研判失败。${error.message}`, true);
  } finally {
    button.disabled = false;
  }
});

request("/health").then(() => {
  byId("health").textContent = "服务已连接";
}).catch(() => {
  byId("health").textContent = "服务暂不可用";
  byId("health").classList.add("error");
});
refreshApprovals();
loadEvaluation();
