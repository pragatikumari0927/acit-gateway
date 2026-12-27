"use strict";

const $ = id => document.getElementById(id);
function el(tag, text = "", cls = "") {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = cls;
  return node;
}
function icon(name, color = "") {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const use = document.createElementNS(ns, "use");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("class", color);
  use.setAttribute("href", "#" + name);
  svg.append(use);
  return svg;
}

// Match the ordered fields and ASCII escaping of src/services/audit.py exactly.
// metadata_json is hashed as its original string, before any display formatting.
const fields = ["action", "agent_id", "entry_id", "mandate_id", "metadata_json", "outcome",
                "previous_hash", "request_hash", "response_hash", "timestamp"];
const required = ["action", "entry_id", "outcome", "previous_hash", "timestamp", "entry_hash"];
const encoder = new TextEncoder();
async function checkChain(entries) {
  if (!window.crypto?.subtle) throw Error("Open the downloaded HTML in a browser with Web Crypto support.");
  let previous = "0".repeat(64);
  for (const [index, row] of entries.entries()) {
    if (!row || Object.keys(row).length !== fields.length + 1 ||
        required.some(key => typeof row[key] !== "string") ||
        fields.some(key => typeof row[key] !== "string" && row[key] !== null)) {
      throw Error("Invalid audit fields in event " + (index + 1) + ".");
    }
    const payload = JSON.stringify(row, fields).replace(/[\u007f-\uffff]/g,
      ch => "\\u" + ch.charCodeAt(0).toString(16).padStart(4, "0"));
    const bytes = await crypto.subtle.digest("SHA-256", encoder.encode(previous + payload));
    const hash = Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, "0")).join("");
    if (row.previous_hash !== previous || row.entry_hash !== hash) return index + 1;
    previous = hash;
  }
  return 0;
}

const reasons = new Map([
  ["over_limit", "Spending limit exceeded"],
  ["idpi_detected", "Hidden instruction blocked"],
  ["order_already_requested", "Replay refused"],
  ["executor_failure", "Order response uncertain"],
  ["invalid_signature", "Signature rejected"],
  ["mandate_invalid", "Mandate rejected"],
]);
const statuses = {
  Captured: ["check", "green"], Failed: ["cross", "red"], Pending: ["clock", "amber"],
  Refused: ["stop", "red"], Review: ["find", "amber"], Preview: ["orders", "blue"],
};
const inr = new Intl.NumberFormat("en-IN", {style: "currency", currency: "INR"});
const money = amount => amount == null ? "—" : inr.format(amount / 100);
const time = row => row.timestamp.slice(11, 23);

function describe(row, meta) {
  if (row.outcome === "refusal") {
    return [reasons.get(meta.reason_code) || "Request refused", "stop", "red"];
  }
  if (row.action === "webhook.apply") {
    if (row.outcome === "captured") return ["Payment captured", "check", "green"];
    if (row.outcome === "failed") return ["Payment failed", "cross", "red"];
  }
  if (row.outcome === "ok") {
    if (["checkout.reconcile", "checkout.execute"].includes(row.action) &&
        !(typeof meta.order_id === "string" && meta.order_id)) {
      return ["Missing order ID", "find", "amber"];
    }
    if (row.action === "checkout.reconcile") return ["Order recovered", "recover", "blue"];
    if (row.action === "checkout.execute") return ["Order recorded", "orders", "blue"];
    if (row.action === "checkout.propose") return ["Proposal approved", "check", "blue"];
  }
  return [row.action, "orders", "blue"];
}

function group(entries) {
  const groups = new Map();
  for (const [index, row] of entries.entries()) {
    const key = row.mandate_id || Symbol();
    if (!groups.has(key)) groups.set(key, {id: row.mandate_id || "Unassigned", events: []});
    const item = groups.get(key);
    const meta = JSON.parse(row.metadata_json || "{}");
    if (!meta || typeof meta !== "object" || Array.isArray(meta)) throw Error("Invalid event metadata.");
    const event = {row, meta, index, display: describe(row, meta)};
    item.events.push(event);
    item.agent ||= row.agent_id;
    if (row.outcome === "ok" && ["checkout.execute", "checkout.reconcile"].includes(row.action)) {
      item.order = event;
    }
    if (row.action === "webhook.apply" && ["captured", "failed"].includes(row.outcome)) {
      item.payment = event;
    }
  }
  const items = [...groups.values()];
  for (const item of items) {
    const last = item.events.at(-1);
    const order = item.order?.meta;
    if (order && typeof order.order_id === "string" && order.order_id) {
      if (order.currency === "INR" && Number.isSafeInteger(order.amount_paise) && order.amount_paise > 0) {
        item.amount = order.amount_paise;
      }
      item.orderID = order.order_id;
      item.status = "Pending";
      if (item.payment) {
        item.status = item.payment.meta.order_id !== order.order_id ? "Review" :
          item.payment.row.outcome === "captured" ? "Captured" : "Failed";
      }
    } else if (item.order || item.payment || item.events.some(e =>
      ["executor_failure", "order_already_requested"].includes(e.meta.reason_code))) {
      item.status = "Review";
    } else if (last.row.outcome === "refusal") item.status = "Refused";
    else item.status = last.row.action === "checkout.propose" ? "Preview" : "Review";

    item.title = item.status === "Review" ? "Needs review" : last.display[0];
    if (item.status === "Captured" || item.status === "Failed") item.title = item.payment.display[0];
    if (item.status === "Pending") item.title = "Awaiting payment";
    if (item.status === "Captured") {
      if (item.order.row.action === "checkout.reconcile") item.title = "Order recovery";
      else if (item.events.some(e => e.meta.reason_code === "order_already_requested")) {
        item.title = "Replay protection";
      }
    }
    item.search = [item.id, item.agent, item.title, ...item.events.flatMap(e =>
      [e.row.action, e.meta.order_id, e.meta.payment_id, e.meta.reason_code])].join(" ").toLowerCase();
  }
  return items.sort((a, b) => b.events.at(-1).index - a.events.at(-1).index);
}

let snapshot, items, selected;
function badge(status) {
  const node = el("span", status, "badge " + statuses[status][1]);
  node.prepend(icon(statuses[status][0]));
  return node;
}

function inspect(item) {
  selected = item;
  const panel = $("detail");
  panel.replaceChildren();
  $("selected").textContent = item?.id || "";
  $("back").hidden = !item;
  if (!item) {
    panel.append(el("p", "Select a matching mandate to inspect its events.", "empty"));
    return;
  }
  const head = el("div", "", "record");
  head.append(el("strong", money(item.amount)), badge(item.status));
  const facts = el("dl");
  for (const [label, value] of [["Agent", item.agent], ["Order", item.orderID]]) {
    facts.append(el("dt", label), el("dd", value || "—"));
  }
  const events = el("ol");
  for (const {row, meta, display: [title, symbol, color], index} of item.events) {
    const li = el("li");
    const details = el("details");
    const label = el("summary");
    const words = el("div");
    words.append(el("strong", title), el("code", meta.reason_code || row.action));
    label.append(icon(symbol, color), words, el("time", time(row)), icon("chevron"));
    details.append(label, el("small", "Event " + (index + 1) + " · " + row.timestamp),
      el("pre", JSON.stringify({...row, metadata_json: meta}, null, 2)));
    li.append(details);
    events.append(li);
  }
  panel.append(head, facts, el("h3", "Event history"), events);
}

function render() {
  const query = $("query").value.trim().toLowerCase();
  const filter = $("filter").value;
  const matches = items.filter(x => (!filter || x.status === filter) && x.search.includes(query));
  $("count").textContent = matches.length === items.length ? items.length : matches.length + " of " + items.length;
  $("clear").hidden = !filter && !query;
  const rows = $("rows");
  rows.replaceChildren();
  if (!matches.length) rows.append(el("p", "No matching mandates", "empty"));
  inspect(matches.includes(selected) ? selected : matches[0]);
  for (const item of matches) {
    const row = el("button", "", "columns");
    row.setAttribute("aria-pressed", item === selected);
    row.setAttribute("aria-controls", "detail");
    const name = el("span");
    name.append(el("strong", item.title), el("code", item.id));
    row.append(name, el("span", money(item.amount), "amount"), badge(item.status), icon("chevron"));
    row.onclick = () => {
      rows.querySelector('[aria-pressed="true"]')?.setAttribute("aria-pressed", false);
      row.setAttribute("aria-pressed", true);
      inspect(item);
      $("trail-heading").focus({preventScroll: true});
      if (matchMedia("(max-width: 900px)").matches) $("detail").parentElement.scrollIntoView();
      else $("trail-heading").scrollIntoView({block: "nearest"});
    };
    rows.append(row);
  }
}

function clearFilters() {
  $("query").value = $("filter").value = "";
  render();
}

async function load(file) {
  $("app").hidden = $("error").hidden = true;
  $("rows").replaceChildren();
  $("detail").replaceChildren();
  snapshot = selected = null;
  items = [];
  $("save-file").disabled = $("open-file").disabled = $("reset").disabled = true;
  $("date").textContent = "";
  $("source").textContent = "Checking file";
  $("description").textContent = "Checking every event in the full audit export on this device.";
  $("reset").hidden = !file;
  try {
    if (file?.size > 5 * 1024 * 1024) throw Error("Choose a JSON export smaller than 5 MiB.");
    const data = JSON.parse(file ? await file.text() : $("snapshot").textContent);
    if (!data || data.chain_ok !== true || !Array.isArray(data.entries) || !data.entries.length ||
        data.entries.length > 5000 || Object.keys(data).length !== 2) {
      throw Error("Expected a full audit export with 1–5,000 events.");
    }
    const bad = await checkChain(data.entries);
    if (bad) throw Error("Verification failed at event " + bad + ". Check the original export.");
    items = group(data.entries);
    snapshot = data;
    selected = null;
    $("source").textContent = file ? "Local export" : "Offline demo";
    $("description").textContent = file ? "Read-only audit export loaded from this device." :
      "Signed checkout decisions with simulated Razorpay orders and payment events.";
    $("date").textContent = "Last event  ·  " + data.entries.at(-1).timestamp.slice(0, 19).replace("T", " ") + " UTC";
    const captured = items.filter(x => x.payment?.row.outcome === "captured");
    const total = captured.reduce((sum, x) => sum + x.amount, 0);
    const complete = captured.every(x => x.status === "Captured") && Number.isSafeInteger(total);
    $("total").textContent = complete ? money(total) : "—";
    $("orders-count").textContent = items.filter(x => x.orderID).length;
    $("refusals").textContent = data.entries.filter(e => e.outcome === "refusal").length;
    $("chain-text").textContent = data.entries.length + " events · SHA-256";
    const links = $("links");
    links.replaceChildren();
    for (const event of data.entries.slice(-16)) {
      links.append(el("i", "", event.outcome === "refusal" ? "refusal" : ""));
    }
    $("filter").length = 1;
    for (const status of Object.keys(statuses)) {
      if (items.some(x => x.status === status)) $("filter").add(new Option(status, status));
    }
    clearFilters();
    $("app").hidden = $("save-file").disabled = false;
  } catch (error) {
    $("source").textContent = "Unverified";
    $("description").textContent = "This snapshot could not be verified. No records are displayed.";
    $("error").textContent = error instanceof SyntaxError ? "Invalid JSON. Choose a full audit export." : error.message;
    $("error").hidden = false;
  } finally {
    $("open-file").disabled = $("reset").disabled = false;
  }
}

$("query").oninput = $("filter").onchange = render;
$("clear").onclick = () => { clearFilters(); $("query").focus(); };
$("back").onclick = () => $("rows").querySelector('[aria-pressed="true"]').focus();
$("reset").onclick = () => load();
$("open-file").onclick = () => $("upload").click();
$("upload").onchange = () => {
  const file = $("upload").files[0];
  if (file) load(file);
  $("upload").value = "";
};
$("save-file").onclick = () => {
  const link = el("a");
  link.href = URL.createObjectURL(new Blob([JSON.stringify(snapshot, null, 2)], {type: "application/json"}));
  link.download = "acit-audit.json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
};
$("integrity").onclick = () => {
  $("tail").textContent = snapshot.entries.at(-1).entry_hash;
  $("result").textContent = snapshot.entries.length + " events verified in this browser.";
  $("modal").showModal();
};
$("change").onclick = async () => {
  const copy = {...snapshot.entries[0], outcome: snapshot.entries[0].outcome + "!"};
  const bad = await checkChain([copy]);
  $("result").textContent = bad ? "Change detected at event 1 in the copy. The original is unchanged." :
    "The altered copy unexpectedly passed.";
};
load();
