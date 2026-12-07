const bridge = window.AstrBotPluginView;
const get = id => document.getElementById(id);
const active = new Set(["preparing", "waiting", "scanned", "verifying"]);
const labels = {idle:"", preparing:"正在联系学校认证服务", waiting:"等待扫码", scanned:"已扫码，请在微信中确认",
  verifying:"正在验证考试查询", success:"扫码成功，已完成首次查询", expired:"二维码已过期，请重新获取",
  failed:"登录未完成", cancelled:"已取消扫码"};
const changeNames = {added:"新增",time_changed:"时间变更",location_changed:"考场变更",fields_changed:"信息变更",
  missing:"暂时查不到，待确认",reappeared:"重新查到"};
const bindNames = {bound:"已绑定",unbound:"尚未绑定",expired:"认证已失效，请重新扫码"};
const form = get("settings");
let dirty = false, busy = false, timer, confirmation, pendingAction;

function list(id, values) {
  get(id).replaceChildren(...(values.length ? values : ["暂无记录"]).map(text => {
    const line = document.createElement("div");
    line.className = "entry";
    line.textContent = text;
    return line;
  }));
}
function entry(data) {
  const date = data.exam_date || "";
  const times = [data.start_time, data.end_time].filter(Boolean).join(" - ");
  return [data.course_name, [date,times].filter(Boolean).join(" "), data.location].filter(Boolean).join(" · ");
}
function authInfo(info) {
  get("auth-established").textContent = info.established_at || "—";
  get("auth-verified").textContent = info.last_verified_at || "—";
}
function render(data) {
  if (data.preview) {
    get("preview").hidden = false;
    get("preview-message").textContent = data.message;
    get("binding").textContent = "新版认证待启用";
    for (const control of document.querySelectorAll("button, input, select")) control.disabled = true;
    for (const listId of ["exams", "events", "history"]) list(listId, []);
    return;
  }
  if (data.developer_backup) {
    get("auth-backup").hidden = false;
    authInfo(data.developer_backup);
  }
  const settings = data.settings;
  const running = active.has(data.state);
  get("binding").textContent = bindNames[data.binding] || "当前状态未知";
  get("status").textContent = [labels[data.state], data.message,
    data.refresh ? (data.refresh.state === "success" ? "同步完成" : data.refresh.reason || "同步未完成") : ""].filter(Boolean).join("。");
  const qr = get("qr");
  const src = data.qr ? "data:image/png;base64," + data.qr : "";
  if (src && qr.getAttribute("src") !== src) qr.setAttribute("src", src);
  if (!src) qr.removeAttribute("src");
  get("qr-box").hidden = !src;
  get("cancel").hidden = !running;
  get("logout").hidden = data.binding === "unbound";
  get("start").textContent = running || data.state === "expired" ? "重新获取二维码" :
    data.binding === "bound" ? "重新认证" : "获取登录二维码";
  get("start").disabled = false;
  get("sync").disabled = running || data.binding !== "bound";
  const rows = [["最近成功", data.last_success_at], ["最近尝试", data.last_attempt_at], ["下次计划", settings.next_at],
    ["当前考试", data.record_count + " 门"], ["最近错误", data.last_failure?.summary]];
  get("overview").replaceChildren(...rows.flatMap(([label,value]) => {
    const dt = document.createElement("dt"), dd = document.createElement("dd");
    dt.textContent = label; dd.textContent = value || "—"; return [dt, dd];
  }));
  if (!dirty) {
    for (const key of ["enabled","notify_changes","notify_auth"]) form.elements[key].checked = settings[key];
    for (const key of ["hours","owner_uid","platform_id"]) form.elements[key].value = settings[key];
    form.elements.notify.checked = Boolean(settings.notify_session);
  }
  list("exams", data.current_exams.map(entry));
  list("events", [...data.events].slice(-20).reverse().map(row => [changeNames[row.type],
    (row.exam || row.after || {}).course_name, row.discovered_at].filter(Boolean).join(" · ")));
  list("history", data.history.map(row => [row.at, row.result === "success" ? "成功" : "失败",
    Number.isInteger(row.count) ? row.count + " 条" : row.error].filter(Boolean).join(" · ")));
  clearTimeout(timer);
  timer = setTimeout(() => update(), running ? 1800 : 15000);
}
async function api(path, body) {
  const value = body === undefined ? await bridge.apiGet(path) : await bridge.apiPost(path, body);
  const result = value?.data || value;
  if (!result || result.error || value.status === "error") throw Error(result?.error || "操作未完成，请核对 HTTPS 与管理权限。");
  return result;
}
async function backupAction(action) {
  const file = get("backup-file"), password = get("backup-password");
  const buttons = get("auth-backup").querySelectorAll("button");
  for (const button of buttons) button.disabled = true;
  try {
    const body = action === "verify" ? {} : {password: password.value};
    if (action === "import") {
      if (!file.files.length || file.files[0].size > 90000) throw Error("请选择有效的 .imauauth 备份文件。");
      body.backup = (await file.files[0].text()).trim();
    }
    const data = await api("auth-" + action, body);
    authInfo(data.authentication);
    if (action === "export") {
      const url = URL.createObjectURL(new Blob([data.backup], {type:"application/octet-stream"}));
      const link = document.createElement("a");
      link.href = url;
      link.download = "imau-exam-auth.imauauth";
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1500);
    }
    get("backup-status").textContent = "已通过学校考试接口验证。";
    void update();
  } catch (error) {
    get("backup-status").textContent = error.message || "认证备份操作未完成。";
  } finally {
    password.value = "";
    file.value = "";
    for (const button of buttons) button.disabled = false;
  }
}
for (const action of ["verify", "export", "import"]) {
  get(action + "-auth").addEventListener("click", () => backupAction(action));
}
async function update(operation, body = {}) {
  if (busy) {
    if (operation) pendingAction = {operation, body};
    return;
  }
  busy = true;
  clearTimeout(timer);
  try {
    const value = await api(operation || "status", operation ? body : undefined);
    if (operation === "settings") {dirty = false; get("saved").textContent = "设置已保存";}
    render(value);
  } catch (error) {
    get("status").textContent = error.message || "管理操作未完成。";
    get("qr-box").hidden = true;
    get("qr").removeAttribute("src");
    timer = setTimeout(() => update(), 5000);
  } finally {
    busy = false;
    if (pendingAction) {
      const next = pendingAction;
      pendingAction = undefined;
      void update(next.operation, next.body);
    }
  }
}
for (const name of ["start","cancel","logout","sync"]) get(name).addEventListener("click", () => update(name));
form.addEventListener("input", () => {dirty = true;});
form.addEventListener("submit", event => {
  event.preventDefault();
  const fields = form.elements;
  const owner_uid = fields.owner_uid.value.trim(), platform_id = fields.platform_id.value.trim();
  update("settings", {owner_uid, platform_id, hours:Number(fields.hours.value), enabled:fields.enabled.checked,
    notify_changes:fields.notify_changes.checked,notify_auth:fields.notify_auth.checked,
    notify_session:fields.notify.checked ? platform_id + ":FriendMessage:" + owner_uid : ""});
});
get("clear").addEventListener("click", async () => {
  try {confirmation = (await api("clear-challenge", {})).confirmation; get("confirm").hidden = false;}
  catch (error) {get("status").textContent = error.message;}
});
get("abort-clear").addEventListener("click", () => {confirmation = null; get("confirm").hidden = true;});
get("confirm-clear").addEventListener("click", () => {
  get("confirm").hidden = true; update("clear", {confirmation}); confirmation = null;
});
await bridge.ready();
await update();
