"use strict";
const el = id => document.getElementById(id);
let key = "", historyTurns = [], sending = false;
function reset() {
  historyTurns = [];
  el("messages").replaceChildren();
  el("welcome").hidden = false;
  el("error").textContent = el("question").value = "";
}
function connected(on) {
  el("access").hidden = on;
  for (const id of ["conversation","clear","lock"]) el(id).hidden = !on;
  if (on) el("question").focus();
  else {
    key = "";
    reset();
    el("tick").textContent = "SHADOW / READ ONLY";
    el("key").focus();
  }
}
el("lock").onclick = () => connected(false);
el("clear").onclick = () => {reset(); el("question").focus()};
el("copy").onclick = async () => {
  try {
    await navigator.clipboard.writeText(el("command").textContent);
    el("copy").textContent = "Copied";
  } catch {el("copy").textContent = "Select and copy the command above"}
};
async function request(path, body) {
  const response = await fetch(path,{
    headers: {"X-Team-Key":key,"Content-Type":"application/json"},
    method:body ? "POST":"GET", body:body && JSON.stringify(body),
    cache:"no-store",redirect:"error",signal:AbortSignal.timeout(95000)
  });
  if (response.status === 401) connected(false);
  const value = await response.json();
  if (!response.ok) throw new Error(typeof value.detail === "string" ? value.detail : "Unable to process that request.");
  el("tick").textContent = "SHADOW / TICK " + value.tick;
  return value;
}
el("connect").onsubmit = async event => {
  event.preventDefault();
  const button = el("connect").querySelector("button");
  button.disabled = true;
  el("loginError").textContent = "";
  key = el("key").value.trim();
  el("key").value = "";
  try {
    await request("/team/decisions?limit=1");
    connected(true);
  } catch(e) {
    key = "";
    el("loginError").textContent = e.message;
  } finally {button.disabled = false}
};
function message(label,text,style) {
  const row = document.createElement("article"), meta = document.createElement("small");
  row.className = style;
  meta.textContent = label;
  row.append(meta);
  // Only support bold spans. Ledger and model text must never become HTML.
  for (const [i, part] of text.split(/\*\*([^*\n]+)\*\*/g).entries()) {
    const node = i % 2 ? document.createElement("strong") : document.createTextNode("");
    node.textContent = part;
    row.append(node);
  }
  el("messages").append(row);
  return row;
}
el("question").onkeydown = event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!sending) el("compose").requestSubmit();
  }
};
for (const button of el("suggestions").children) button.onclick = () => {
  el("question").value = button.lastChild.textContent;
  el("compose").requestSubmit();
};
el("compose").onsubmit = async event => {
  event.preventDefault();
  const q = el("question"), question = q.value.trim();
  if (!question || sending) return;
  sending = true;
  el("welcome").hidden = true;
  const row = message("YOU",question,"me");
  const controls = [q,el("compose").querySelector("button"),el("lock"),el("clear")];
  controls.forEach(c => c.disabled = true);
  el("progress").textContent = "Checking the recorder with Claude…";
  el("error").textContent = q.value = "";
  window.scrollTo(0,document.body.scrollHeight);
  try {
    const result = await request("/chat",{question,history:historyTurns});
    message("CLAUDE / TICK "+result.tick,result.answer,"reply");
    historyTurns.push({question,answer:result.answer.slice(0,2000)});
    historyTurns = historyTurns.slice(-4);
  } catch(e) {
    row.remove();
    if (key) q.value = question;
    el(key ? "error":"loginError").textContent = e.message;
  } finally {
    sending = false;
    controls.forEach(c => c.disabled = false);
    el("progress").textContent = "";
    if (key) q.focus();
    window.scrollTo(0,document.body.scrollHeight);
  }
};
window.addEventListener("pagehide",()=>connected(false));
