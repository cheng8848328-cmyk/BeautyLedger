"use strict";

const byId = id => document.getElementById(id);
const setText = (id, value) => { byId(id).textContent = value; };
const padDay = day => String(day).padStart(2, "0");
const dayLabel = date => {
  const [, month, day] = date.split("-").map(Number);
  return `${month} 月 ${day} 日`;
};
const amountFormat = new Intl.NumberFormat("en-SG", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const formatAmount = cents => `SGD ${amountFormat.format(cents / 100)}`;

const menuButton = byId("menu-button");
const siteMenu = byId("site-menu");
const yearSelect = byId("year-select");
const monthSelect = byId("month-select");
const tableBody = byId("days");
const dayEntries = new Map();
let stores = [];
let viewer = null;
let periodLimits = null;
let currentRoute = null;
let selectedDay = null;
let routeVersion = 0;
let appMode = "TEST_ONLY";

const loginPage = byId("login-page");
const loginForm = byId("login-form");
const logoutButton = byId("logout-button");
const identityForm = byId("identity-form");
const replaceAuthenticator = byId("replace-authenticator");
const recoverAuthenticator = byId("recover-authenticator");
let identityStep = null;
const loadMessage = byId("load-message");

class ApiError extends Error {
  constructor(response, problem) {
    super(problem?.error?.code || "REQUEST_FAILED");
    this.status = response.status;
    this.requestId = response.headers.get("X-Request-ID");
    this.mode = problem?.mode;
  }
}

async function api(path, { method = "GET", body, signal } = {}) {
  const headers = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method, headers, signal, credentials: "same-origin",
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  if (response.status === 204) return null;
  const result = await response.json().catch(() => null);
  if (!response.ok || !["TEST_ONLY", "WORK_LEDGER"].includes(result?.mode)) {
    throw new ApiError(response, result);
  }
  return result;
}

function showStatus(message = "") {
  loadMessage.textContent = message;
  loadMessage.hidden = !message;
}

function withRequestId(message, error) {
  return error.requestId && appMode === "TEST_ONLY" ? message + " 请求编号 " + error.requestId : message;
}

function setMode(mode) {
  appMode = mode;
  const work = mode === "WORK_LEDGER";
  setText("environment-label", work ? "本机试用 · 合成数据" : "TEST_ONLY · 合成数据");
  setText("login-heading", work ? "员工登录" : "测试登录");
  setText("login-hint", work ? "请使用分配给你的个人账号。" : "使用合成测试账号 employee、manager 或 owner。");
  setText("password-label", work ? "密码" : "测试密码");
}

function defaultPeriod() {
  return String(periodLimits.default_year) + "-" + padDay(periodLimits.default_month);
}

function employeeApi(store, employee) {
  return "/api/stores/" + encodeURIComponent(store.id) + "/employees/" + encodeURIComponent(employee.id);
}


function addText(parent, tag, text, className) {
  const element = document.createElement(tag);
  element.textContent = text;
  if (className) element.className = className;
  parent.append(element);
  return element;
}

function addLink(parent, text, hash) {
  const link = addText(parent, "a", text, "local-link");
  link.href = hash;
  return link;
}

function storeHash(store) {
  return `#stores/${store.id}`;
}

function employeeHash(store, employee, period) {
  return `${storeHash(store)}/${employee.id}/${period}`;
}

function readRoute() {
  const hash = window.location.hash.slice(1);
  if (!hash) {
    const store = stores[0];
    return store ? { store, employee: store.employees[0], period: defaultPeriod() } : null;
  }
  if (hash === "management") return viewer.management ? { management: true } : null;

  const [page, storeId, employeeId, period, ...extra] = hash.split("/");
  const store = stores.find(item => item.id === storeId);
  if (page !== "stores" || !store || extra.length) return null;
  if (employeeId === undefined) return { store };

  const employee = store.employees.find(item => item.id === employeeId);
  if (!employee) return null;
  if (period === undefined) return { store, employee, period: defaultPeriod() };
  const year = Number(period.slice(0, 4));
  const validPeriod = /^\d{4}-(0[1-9]|1[0-2])$/.test(period) &&
    year >= periodLimits.first_year && year <= periodLimits.last_year;
  return validPeriod ? { store, employee, period } : null;
}

function setMenu(open) {
  siteMenu.hidden = !open;
  menuButton.setAttribute("aria-expanded", String(open));
}

function renderNavigation({ store, employee, period, management } = {}) {
  const storeNav = byId("store-nav");
  const employeeNav = byId("employee-nav");
  storeNav.replaceChildren();
  employeeNav.replaceChildren();
  for (const item of stores) {
    const link = addLink(addText(storeNav, "li", ""), item.name, storeHash(item));
    if (item === store) link.setAttribute("aria-current", employee ? "location" : "page");
  }

  const managementLink = byId("management-link");
  managementLink.removeAttribute("aria-current");
  byId("management-nav").hidden = !viewer.management;
  if (management) managementLink.setAttribute("aria-current", "page");
  byId("employee-nav-section").hidden = !store;
  setText("employee-nav-heading", store ? `${store.name} · 员工` : "");
  if (!store) return;

  for (const item of store.employees) {
    const link = addLink(addText(employeeNav, "li", ""), item.name, employeeHash(store, item, period || defaultPeriod()));
    if (item === employee) link.setAttribute("aria-current", "page");
  }
}

function renderDirectory(store) {
  const cards = byId("directory-cards");
  const heading = store ? store.name : "老板管理后台";
  setText("directory-heading", heading);
  setText("directory-description", store ? "本门店演示员工" : "三家门店演示概况");
  document.title = `BeautyLedger · ${heading}`;
  byId("management-notice").hidden = Boolean(store);
  cards.replaceChildren();

  if (store) {
    for (const employee of store.employees) {
      const card = addText(cards, "div", "", "metric");
      addLink(addText(card, "h2", ""), employee.name, employeeHash(store, employee, defaultPeriod()));
    }
    return;
  }

  for (const item of stores) {
    const card = addText(cards, "div", "", "metric");
    addLink(addText(card, "h2", ""), item.name, storeHash(item));
    addText(card, "p", `${item.employees.length} 位演示员工`, "muted");
  }
}

function resetDayDetail() {
  selectedDay = null;
  setText("selected-date", "");
  setText("selected-status", "");
  byId("selected-status").hidden = true;
  setText("selected-source", "请在左侧选择日期。");
  setText("selected-note", "");
  byId("selected-note").hidden = true;
  byId("selected-note-label").hidden = true;
}

function selectDay(date, focus) {
  const chosen = dayEntries.get(date);
  if (!chosen) return;
  if (selectedDay) {
    delete selectedDay.line.dataset.selected;
    selectedDay.button.setAttribute("aria-pressed", "false");
  }
  selectedDay = chosen;
  chosen.line.dataset.selected = "true";
  chosen.button.setAttribute("aria-pressed", "true");
  setText("selected-date", dayLabel(date));
  const record = chosen.record;
  setText("selected-status", record?.off ? "OFF · 类型待确认" : "");
  byId("selected-status").hidden = !record?.off;
  setText("selected-source", record ? recordSource(date, record, chosen.issues) : "此日期无原表来源定位");
  setText("selected-note", record ? record.notes ?? "原表备注栏空白" : "无备注记录");
  byId("selected-note").hidden = false;
  byId("selected-note-label").hidden = false;
  if (focus) {
    chosen.line.scrollIntoView({ block: "nearest", inline: "nearest" });
    chosen.button.focus({ preventScroll: true });
  }
}

function recordSource(date, record, issues) {
  const day = Number(date.slice(8));
  let source = `演示原表第 1 页 · 第 ${day + 1} 行 · 纸面日号 ${day}`;
  if (record.off) source += " · 金额格 c10 原文「off」";
  if (record.cents !== undefined) source += ` · 金额格 c10 原文「${(record.cents / 100).toFixed(2)}」`;
  if (issues.length) source += ` · 待核问题 ${issues.map(issue => issue.id).join("、")}`;
  return source;
}

function addDayRow(parent, date, record, issues) {
  const line = document.createElement("tr");
  line.dataset.date = date;
  line.dataset.tone = record?.off ? "off" : record?.duration === "待辨认" ? "unreadable" : "normal";
  const heading = addText(line, "th", "", "day-cell");
  heading.scope = "row";
  const button = addText(heading, "button", date.slice(8) + " 日");
  button.type = "button";
  button.setAttribute("aria-label", dayLabel(date));
  button.setAttribute("aria-controls", "day-detail");
  button.setAttribute("aria-pressed", "false");
  dayEntries.set(date, { record, issues, line, button });

  const status = record?.off ? "OFF · 类型待确认" : "—";
  let amount = "—";
  if (record?.off) amount = "OFF";
  if (record?.cents !== undefined) amount = formatAmount(record.cents);
  const values = {
    amount, people: record?.people, duration: record?.duration, appointments: record?.appointments,
    extra_time: record?.extra_time, status, notes: record?.notes
  };
  for (const [column, value] of Object.entries(values)) {
    const text = !record && column !== "status" ? "未记录" : String(value ?? "—");
    const cell = addText(line, "td", text);
    cell.dataset.column = column;
    if (column === "amount" || column === "people") cell.classList.add("align-right");
    if (text.startsWith("SGD ")) cell.classList.add("ledger-number");
    if (text === "未记录") cell.classList.add("unrecorded");
    if (text.startsWith("OFF") || text === "待辨认") cell.classList.add("flag");
  }
  parent.append(line);
}

function renderSupplemental(period, topups, issues) {
  const topupList = byId("topups");
  const issueList = byId("issues");
  topupList.replaceChildren();
  issueList.replaceChildren();
  setText("topup-count", `${topups.length} 笔`);
  setText("issue-count", `${issues.length} 项`);
  if (!topups.length) addText(topupList, "li", "本月无充值记录。", "muted");
  if (!issues.length) addText(issueList, "li", "本月无待核问题记录。", "muted");

  for (const item of topups) {
    const date = `${period}-${padDay(item.day)}`;
    const entry = addText(topupList, "li", "");
    const heading = addText(entry, "div", "", "entry-heading");
    const jump = addText(heading, "button", dayLabel(date), "date-link");
    jump.type = "button";
    jump.setAttribute("aria-controls", "day-detail");
    jump.addEventListener("click", () => selectDay(date, true));
    addText(heading, "strong", formatAmount(item.cents));
    addText(entry, "p", `原文「${item.original}」 · 演示原表第 1 页 · 第 ${item.day + 1} 行 · topup`, "source");
  }
  for (const issue of issues) {
    const entry = addText(issueList, "li", "");
    const date = `${period}-${padDay(issue.day)}`;
    addText(entry, "p", `${issue.id} · ${date.slice(5)} ${issue.title}`, "entry-title");
    addText(entry, "p", issue.detail, "source");
  }
}

function renderLedger({ store, employee, period }, ledger) {
  const [year, month] = period.split("-").map(Number);
  const { days, topups, issues, day_count: dayCount } = ledger;
  const records = Object.values(days);
  const amountRecords = records.filter(record => record.cents !== undefined);
  const peopleRecords = records.filter(record => record.people !== undefined);

  setText("month", `${year} 年 ${month} 月`);
  setText("store", store.name);
  byId("store").href = storeHash(store);
  setText("employee", employee.name);
  document.title = `BeautyLedger · ${store.name} · ${employee.name} · ${period}`;
  yearSelect.value = String(year);
  monthSelect.value = String(month);
  setText("amount-total", amountRecords.length ? formatAmount(amountRecords.reduce((sum, record) => sum + record.cents, 0)) : "—");
  setText("amount-days", amountRecords.length ? `${amountRecords.length} 天有业绩数值` : "无业绩数值");
  setText("people-total", peopleRecords.length ? `${peopleRecords.reduce((sum, record) => sum + record.people, 0)} 人次` : "—");
  setText("source-coverage", `${records.length} / ${dayCount} 天`);
  byId("empty-month").hidden = Boolean(records.length || topups.length || issues.length);

  resetDayDetail();
  dayEntries.clear();
  const rows = document.createDocumentFragment();
  for (let day = 1; day <= dayCount; day++) {
    addDayRow(rows, `${period}-${padDay(day)}`, days[day], issues.filter(issue => issue.day === day));
  }
  tableBody.replaceChildren(rows);
  renderSupplemental(period, topups, issues);
}

async function renderRoute() {
  if (!viewer) return;
  if (viewer.mode === "WORK_LEDGER") {
    await workLedger.navigate(viewer, stores);
    return;
  }
  const requested = ++routeVersion;
  const oldRoute = currentRoute;
  const route = readRoute();
  currentRoute = null;
  renderNavigation(route ?? {});
  byId("directory-page").hidden = true;
  byId("ledger").hidden = true;
  resetDayDetail();
  dayEntries.clear();

  if (!route) {
    showStatus("此测试账号无法查看该页面。请从绿色导航选择可用门店。");
    return;
  }

  try {
    if (route.employee) {
      showStatus("正在读取月度记工表…");
      const [year, month] = route.period.split("-").map(Number);
      const ledger = await api(employeeApi(route.store, route.employee) +
        "/ledger?year=" + year + "&month=" + month);
      if (requested !== routeVersion) return;
      renderLedger(route, ledger);
      byId("ledger").hidden = false;
      byId("table-scroll").scrollTo(0, 0);
    } else {
      renderDirectory(route.store);
      byId("directory-page").hidden = false;
    }
    currentRoute = route;
    showStatus();
    if (oldRoute && (oldRoute.store !== route.store || oldRoute.employee !== route.employee)) {
      byId(route.employee ? "ledger-heading" : "directory-heading").focus();
    }
  } catch (error) {
    if (requested !== routeVersion) return;
    if (error.status === 401) {
      showLogin("测试会话已结束，请重新登录。");
      return;
    }
    showStatus(withRequestId("无法读取记工表。请刷新页面重试。", error));
  }
}

function changePeriod() {
  const { store, employee } = currentRoute;
  const period = `${yearSelect.value}-${padDay(monthSelect.value)}`;
  window.location.hash = employeeHash(store, employee, period);
}

async function enter(profile) {
  clearIdentity();
  const directory = await api("/api/stores");
  if (profile.mode === "WORK_LEDGER") {
    replaceAuthenticator.hidden = profile.role !== "owner";
    setMode(profile.mode);
    viewer = profile;
    stores = directory.stores;
    loginPage.hidden = true;
    menuButton.hidden = false;
    logoutButton.hidden = false;
    await renderRoute();
    return;
  }
  const available = await Promise.all(directory.stores.map(async store => {
    const { employees } = await api("/api/stores/" + encodeURIComponent(store.id) + "/employees");
    return { id: store.id, name: store.name, employees };
  }));
  const firstStore = available.find(store => store.employees.length > 0);
  if (!firstStore) {
    throw new Error("Missing TEST_ONLY fixture grants");
  }
  const limits = await api(employeeApi(firstStore, firstStore.employees[0]) + "/periods");
  stores = available;
  periodLimits = limits;
  viewer = profile;
  yearSelect.replaceChildren();
  monthSelect.replaceChildren();
  for (let year = limits.first_year; year <= limits.last_year; year++) {
    addText(yearSelect, "option", year + " 年").value = String(year);
  }
  for (let month = 1; month <= 12; month++) {
    addText(monthSelect, "option", month + " 月").value = String(month);
  }
  loginPage.hidden = true;
  menuButton.hidden = false;
  logoutButton.hidden = false;
  await renderRoute();
}

function showLogin(message = "") {
  clearIdentity();
  replaceAuthenticator.hidden = true;
  recoverAuthenticator.hidden = appMode !== "WORK_LEDGER";
  byId("binding-code-label").hidden = true;
  byId("binding-code").value = "";
  routeVersion++;
  viewer = null;
  workLedger.clear();
  stores = [];
  periodLimits = null;
  currentRoute = null;
  setMenu(false);
  byId("store-nav").replaceChildren();
  byId("employee-nav").replaceChildren();
  byId("directory-cards").replaceChildren();
  resetDayDetail();
  dayEntries.clear();
  for (const id of ["days", "topups", "issues"]) byId(id).replaceChildren();
  for (const id of ["employee", "store", "month", "amount-total", "amount-days", "people-total",
                    "source-coverage", "issue-count", "topup-count", "directory-heading", "directory-description"]) {
    setText(id, "");
  }
  byId("store").removeAttribute("href");
  byId("selected-source").textContent = "";
  byId("directory-page").hidden = true;
  byId("ledger").hidden = true;
  menuButton.hidden = true;
  logoutButton.hidden = true;
  loginPage.hidden = false;
  document.title = appMode === "WORK_LEDGER" ? "BeautyLedger · 员工登录" : "BeautyLedger · TEST_ONLY";
  showStatus(message);
}

async function submitLogin(event) {
  event.preventDefault();
  const submit = loginForm.querySelector("button[type=submit]");
  const errorMessage = byId("login-error");
  if (submit.disabled) return;
  submit.disabled = true;
  recoverAuthenticator.disabled = true;
  errorMessage.hidden = true;
  showStatus();
  try {
    const body = {username:byId("username").value.trim(), password:byId("password").value};
    if (appMode === "WORK_LEDGER") {
      if (byId("binding-code").value) body.enrollment_code = byId("binding-code").value;
      if (event.submitter === recoverAuthenticator) body.recover_authenticator = true;
    }
    const profile = await api("/api/auth/login", {method:"POST",body});
    if (profile.auth_step === "enrollment_authorization_required") {
      showLogin("请向负责人领取一次性设置授权，再输入密码和设置授权。");
      byId("binding-code-label").hidden = false;
      byId("binding-code").focus();
    } else if (profile.auth_step) showIdentity(profile);
    else await enter(profile);
  } catch (error) {
    errorMessage.textContent = withRequestId(
      error.status === 401 ? (appMode === "WORK_LEDGER" ? "无法登录。请核对账号和密码，或联系负责人。" : "测试账号或密码不正确。")
        : error.status === 429 ? "尝试次数过多，请稍后再试。" : "登录未完成。请检查本地服务后重试。",
      error
    );
    errorMessage.hidden = false;
  } finally {
    byId("password").value = "";
    byId("binding-code").value = "";
    submit.disabled = false;
    recoverAuthenticator.disabled = false;
  }
}

function clearIdentity() {
  identityStep = null;
  identityForm.reset();
  byId("identity-key").value = "";
  byId("identity-code").value = "";
  byId("identity-recovery-codes").replaceChildren();
  byId("identity-error").textContent = "";
  identityForm.hidden = true;
  loginForm.hidden = false;
}

function showIdentity(result) {
  showLogin();
  identityStep = result.auth_step;
  loginForm.hidden = true;
  identityForm.hidden = false;
  const setup = identityStep === "setup";
  const saving = identityStep === "save_codes";
  const recovery = identityStep === "recover_replace";
  setText("identity-heading", setup ? "设置身份验证器" : saving ? "保存恢复代码" : recovery ? "更换验证器" : "身份验证");
  setText("identity-code-title", setup ? "6 位验证码" : recovery ? "恢复代码" : "验证码或恢复代码");
  const help = setup ? "打开验证器应用，使用设置密钥添加账号，然后输入 6 位验证码。"
    : saving ? "请将恢复代码保存在安全的地方。每条只能使用一次，离开本页后无法再次查看。"
      : recovery ? "输入一条尚未使用的恢复代码，继续设置新的验证器。"
        : "打开验证器应用并输入 6 位验证码。若验证器已丢失，请返回登录并选择更换验证器。";
  setText("identity-help", help);
  byId("identity-key-label").hidden = !setup;
  byId("identity-key").value = result.setup_key || "";
  const code = byId("identity-code");
  byId("identity-code-label").hidden = saving;
  code.required = !saving;
  code.inputMode = setup ? "numeric" : "text";
  byId("identity-saved-label").hidden = !saving;
  byId("identity-saved").required = saving;
  const list = byId("identity-recovery-codes");
  list.hidden = !saving;
  for (const value of result.recovery_codes || []) addText(list, "li", value);
  byId("identity-error").hidden = true;
  (saving ? byId("identity-saved") : code).focus();
}

async function submitIdentity(event) {
  event.preventDefault();
  const submit = identityForm.querySelector("button[type=submit]");
  const step = identityStep;
  if (!step || submit.disabled) return;
  const code = byId("identity-code");
  const path = step === "save_codes" ? "confirm" : step === "replace" ? "replace" : "verify";
  const body = step === "save_codes" ? {saved:byId("identity-saved").checked} : {code:code.value};
  const message = byId("identity-error");
  submit.disabled = true;
  byId("identity-cancel").disabled = true;
  message.hidden = true;
  try {
    const result = await api("/api/auth/mfa/" + path, {method:"POST",body});
    if (result.auth_step) showIdentity(result);
    else await enter(result);
  } catch (error) {
    message.textContent = error.status === 429 ? "尝试次数过多，请稍后再试。"
      : error.status === 401 ? "无法验证。请检查验证码或返回登录后重试。"
        : "身份验证未完成，请稍后重试。";
    message.hidden = false;
  } finally {
    code.value = "";
    submit.disabled = false;
    byId("identity-cancel").disabled = false;
  }
}

async function logout() {
  if (logoutButton.disabled) return;
  logoutButton.disabled = true;
  try {
    await api("/api/auth/logout", { method: "POST" });
    history.replaceState(null, "", location.pathname);
    loginForm.reset();
    byId("login-error").hidden = true;
    showLogin();
    byId("username").focus();
  } catch (error) {
    showStatus(withRequestId("退出未完成。请检查本地服务后重试。", error));
  } finally {
    logoutButton.disabled = false;
  }
}

function setup() {
  workLedger.setup();
  loginForm.addEventListener("submit", submitLogin);
  logoutButton.addEventListener("click", logout);
  identityForm.addEventListener("submit", submitIdentity);
  replaceAuthenticator.addEventListener("click", () => showIdentity({auth_step:"replace"}));
  byId("identity-cancel").addEventListener("click", logout);

  menuButton.addEventListener("click", () => setMenu(siteMenu.hidden));
  siteMenu.addEventListener("click", event => {
    if (event.target.closest("a")) {
      setMenu(false);
      menuButton.focus();
    }
  });
  document.addEventListener("click", event => {
    if (!byId("navigation").contains(event.target)) setMenu(false);
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && !siteMenu.hidden) {
      setMenu(false);
      menuButton.focus();
    }
  });
  tableBody.addEventListener("click", event => {
    const line = event.target.closest("tr[data-date]");
    if (line && (event.target.closest("button") || !window.getSelection()?.toString())) {
      selectDay(line.dataset.date, false);
    }
  });
  yearSelect.addEventListener("change", changePeriod);
  monthSelect.addEventListener("change", changePeriod);
  window.addEventListener("hashchange", () => {
    setMenu(false);
    renderRoute();
  });

}

setup();
api("/api/health").then(result => {
  setMode(result.mode);
  return api("/api/auth/session");
}).then(enter).catch(error => {
  if (error.mode) setMode(error.mode);
  showLogin(error.status === 401 ? "" : withRequestId("无法连接本地服务。请检查启动状态。", error));
});
