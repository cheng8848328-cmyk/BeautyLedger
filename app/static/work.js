"use strict";

const workLedger = (() => {
  let state = null;
  let navigation = 0;
  const accessEnded = "当前无法继续使用。请重新登录，或联系负责人。";
  const reviewRequired = "记工内容已保留，请联系负责人核对原任职和提交结果。";
  const form = () => byId("work-form");
  const money = number => {
    const digits = String(number).padStart(3, "0");
    return digits.slice(0, -2) + "." + digits.slice(-2);
  };
  const cents = value => {
    const match = /^([0-9]{1,7})(?:\.([0-9]{1,2}))?$/.exec(value.trim());
    if (!match) throw new Error("请输入有效的金额，最多两位小数。");
    return Number(match[1]) * 100 + Number((match[2] || "").padEnd(2, "0"));
  };
  const title = record => record.status === "draft" ? "未提交" : "等待审核";
  const today = () => new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Singapore", year: "numeric", month: "2-digit", day: "2-digit",
  }).format(new Date());

  function notice(text = "") {
    setText("work-message", text);
    byId("work-message").hidden = !text;
  }

  function errorText(error) {
    if (error.status === 409) return "记录状态已变化，请重新打开最新记录。";
    if (error.status === 422) return "请检查日期、金额、服务及员工选项。";
    if ([403, 404].includes(error.status)) return "此账号当前无法操作这条记录或门店。";
    return "暂时无法读取或保存记工数据，请稍后重试。";
  }

  function button(parent, text, action) {
    const item = addText(parent, "button", text, "local-link");
    item.type = "button";
    item.addEventListener("click", action);
    return item;
  }

  function clear() {
    navigation++;
    state = null;
    byId("work-page").hidden = true;
    byId("work-records").replaceChildren();
    byId("work-memberships").replaceChildren();
    byId("work-recovery-items").replaceChildren();
    byId("work-recovery").hidden = true;
    byId("work-recovery").open = false;
    form().reset();
    form().hidden = true;
  }

  function fill(record) {
    state.editing = record;
    state.draftAssignment = state.options.assignment_id;
    state.dirty = false;
    const fields = form().elements;
    form().reset();
    fields.business_date.value = record?.business_date || byId("work-day").value;
    if (record && !Array.from(fields.service_id.options).some(option => option.value === record.service_id)) {
      fields.service_id.add(new Option(record.service_name, record.service_id));
    }
    fields.service_id.value = record?.service_id || state.options.services[0]?.id || "";
    fields.amount.value = record ? money(record.amount_cents) : money(state.options.services[0]?.list_price_cents || 0);
    fields.discount.value = record?.discount_cents == null ? "" : money(record.discount_cents);
    for (const name of ["second_employee_id", "gift_reason", "booking_reference", "note"]) fields[name].value = record?.[name] || "";
    form().querySelector("details").open = ["second_employee_id", "gift_reason", "booking_reference", "note", "discount"]
      .some(name => fields[name].value);
    setText("work-entry-heading", record ? "编辑草稿" : "新增服务");
    byId("work-submit").hidden = !record;
    form().hidden = false;
    controls();
  }

  function controls() {
    const locked = state.busy || Boolean(state.pending);
    const canRecord = Boolean(state.options?.assignment_id);
    byId("work-fields").disabled = locked || !canRecord;
    byId("work-save").disabled = locked || !canRecord;
    byId("work-submit").disabled = locked || !canRecord || state.dirty;
    byId("work-add").disabled = locked || !canRecord;
    byId("work-retry").hidden = state.busy || !state.pending;
  }

  function body() {
    const fields = form().elements;
    const values = { business_date: fields.business_date.value, service_id: fields.service_id.value,
      amount_cents: cents(fields.amount.value) };
    if (fields.discount.value.trim()) values.discount_cents = cents(fields.discount.value);
    for (const name of ["second_employee_id", "gift_reason", "booking_reference", "note"]) {
      if (fields[name].value.trim()) values[name] = fields[name].value.trim();
    }
    return values;
  }

  function loadPending(current) {
    if (!current.key) return;
    const raw = sessionStorage.getItem(current.key);
    if (!raw) return;
    try {
      const item = JSON.parse(raw);
      if (["create", "edit", "submit"].includes(item?.action) && /^[a-f0-9]{32}$/.test(item.payload?.request_key)
          && item.payload.expected_assignment_id === current.options.assignment_id
          && (item.action === "create" || /^[a-f0-9]{32}$/.test(item.id))) current.pending = item;
    } catch {
      // Keep unreadable content available for manual review.
    }
  }

  function showRecovery(current) {
    const items = byId("work-recovery-items");
    items.replaceChildren();
    function appendSnapshots(storage, pendingKey) {
      for (let index = 0; index < storage.length; index++) {
        const key = storage.key(index);
        if (!key?.startsWith(current.storagePrefix) || key === pendingKey) continue;
        const entry = addText(items, "details", "");
        addText(entry, "summary", key.slice(current.storagePrefix.length).split(":")[0]);
        const original = addText(entry, "textarea", "");
        original.readOnly = true;
        original.value = storage.getItem(key);
      }
    }
    appendSnapshots(sessionStorage, current.pending ? current.key : null);
    try {
      // Imported legacy browser data is visible for review only, even if it looks current.
      appendSnapshots(localStorage, null);
    } catch {
      // Browsers may disable persistent storage while allowing session storage.
    }
    byId("work-recovery").hidden = !items.childElementCount;
  }

  function finishPending(current, pending, preserve = false) {
    const original = JSON.stringify(pending);
    if (sessionStorage.getItem(current.key) !== original) return;
    if (preserve) {
      const recoveryKey = `${current.storagePrefix}${current.store.id}:review:${pending.payload.request_key}`;
      const existing = sessionStorage.getItem(recoveryKey);
      if (existing !== null && existing !== original) return;
      sessionStorage.setItem(recoveryKey, original);
    }
    sessionStorage.removeItem(current.key);
  }

  async function send() {
    const current = state;
    if (!current?.pending || current.busy) return;
    const pending = current.pending;
    const { action, payload, id } = pending;
    const url = current.base + "/records" + (action === "create" ? "" : `/${id}/${action}`);
    current.busy = true;
    controls();
    try {
      const { record } = await api(url, { method:"POST", body:payload, signal: AbortSignal.timeout(15000) });
      finishPending(current, pending);
      current.pending = null;
      if (state !== current) return;
      if (action === "submit") {
        form().hidden = true;
        current.editing = null;
        notice("已成功提交 1 条服务记录，等待审核。");
      } else {
        fill(record);
        notice("已保存 1 条草稿。");
      }
      byId("work-day").value = record.business_date;
      await refresh();
    } catch (error) {
      if (state !== current) return;
      if ([400,403,404,409,415,422,428].includes(error.status)) {
        try {
          finishPending(current, pending, true);
        } catch {
          // The original pending value remains if the recovery copy could not be saved.
        }
        current.pending = null;
        showRecovery(current);
        const assignmentChanged = error.status === 428 || error.message === "CURRENT_ASSIGNMENT_CHANGED";
        notice(assignmentChanged ? reviewRequired : errorText(error));
      } else if (error.status === 401) {
        showLogin(accessEnded);
      } else {
        notice(current.pending ? "尚未确认操作结果。可重试上次操作，系统不会重复记工。" : errorText(error));
      }
    } finally {
      current.busy = false;
      if (state === current) controls();
    }
  }

  function command(action, values, id) {
    if (state.busy || state.pending) return;
    if (!state.draftAssignment || state.draftAssignment !== state.options?.assignment_id) {
      notice(reviewRequired);
      return;
    }
    const request_key = crypto.randomUUID().replaceAll("-", "");
    const snapshot = { action, id, payload: {...values,request_key,expected_assignment_id:state.draftAssignment} };
    try {
      if (sessionStorage.getItem(state.key) !== null) {
        notice(reviewRequired);
        return;
      }
      sessionStorage.setItem(state.key, JSON.stringify(snapshot));
    } catch {
      notice("浏览器无法暂存此操作。本次没有发送。");
      return;
    }
    state.pending = snapshot;
    void send();
  }

  function showRecord(details, record) {
    addText(details, "p", `创建人 ${record.created_by} · ${localTime(record.created_at)}`);
    if (record.submitted_at) addText(details, "p", `提交时间 ${localTime(record.submitted_at)}`);
    addText(details, "p", `原价 SGD ${money(record.original_price_cents)}`);
    if (record.discount_cents != null) addText(details, "p", `折扣 SGD ${money(record.discount_cents)}`);
    for (const [label,key] of [["第二位员工","second_employee_name"],["赠送原因","gift_reason"],
      ["关联预约","booking_reference"],["备注","note"]]) {
      if (record[key]) addText(details,"p",`${label} · ${record[key]}`);
    }
  }

  const localTime = date => new Intl.DateTimeFormat("zh-SG", {
    timeZone: "Asia/Singapore", dateStyle:"short",timeStyle:"short",
  }).format(new Date(date));

  async function refresh() {
    const current = state;
    if (!current) return;
    const day = byId("work-day").value;
    if (!day) return;
    try {
      let { records } = await api(current.base + "/records?day=" + encodeURIComponent(day));
      if (current !== state || day !== byId("work-day").value) return;
      if (byId("work-issues").checked && current.role !== "employee") records = records.filter(record => record.needs_check);
      const list = byId("work-records");
      list.replaceChildren();
      if (!records.length) addText(list,"p","该日期暂无记录。","muted");
      for (const record of records) {
        const card = addText(list,"article","","work-record");
        addText(card,"h3",record.service_name);
        addText(card,"p",`${record.employee_name} · SGD ${money(record.amount_cents)} · ${title(record)}`);
        if (record.needs_check) addText(card,"p","金额待核对","pill alert");
        if (record.status === "draft") {
          button(card,"编辑草稿", () => { if (!state.busy && !state.pending) fill(record); });
        } else {
          const detail = addText(card,"details","");
          addText(detail,"summary","查看详情");
          showRecord(detail,record);
        }
      }
    } catch (error) {
      if (current !== state) return;
      if (error.status === 401) showLogin(accessEnded);
      else notice(errorText(error));
    }
  }

  function employmentControls(line, current, member) {
    const path = `${current.base}/memberships/${member.id}`;
    const history = addText(line, "details", "");
    addText(history, "summary", "任职历史");
    const entries = addText(history, "ul", "");
    history.addEventListener("toggle", async () => {
      if (!history.open || state !== current) return;
      entries.replaceChildren();
      try {
        const result = await api(path + "/employment-history");
        if (state !== current) return;
        for (const assignment of result.assignments) {
          const start = assignment.effective_from ? localTime(assignment.effective_from) : "开始时间待核";
          const end = assignment.effective_to ? localTime(assignment.effective_to) : "当前任职";
          addText(entries, "li", `${assignment.store_name} · ${start} 至 ${end}`);
        }
        if (!result.assignments.length) addText(entries, "li", "暂无已确认的任职。");
        for (const event of result.events.filter(item => item.operation === "employment_transfer")) {
          addText(entries, "li", `${localTime(event.new_values.effective_from)} · 调店原因：${event.reason}`);
        }
      } catch (error) {
        if (state !== current) return;
        if (error.status === 401) showLogin(accessEnded);
        else addText(entries, "li", errorText(error));
      }
    });
    const targets = current.stores.filter(store => store.id !== current.store.id);
    if (!member.current_assignment_id || !member.account_enabled || !targets.length) return;
    const placement = addText(line, "details", "");
    addText(placement, "summary", "调店");
    const transferForm = addText(placement, "form", "");
    const label = addText(transferForm, "label", "目标门店 ");
    const select = addText(label, "select", "");
    select.required = true;
    select.append(new Option("请选择", ""), ...targets.map(store => new Option(store.name, store.id)));
    const reason = addText(addText(transferForm, "label", "调店原因 "), "input", "");
    reason.required = true;
    reason.maxLength = 240;
    let pending;
    const transfer = addText(transferForm, "button", "确认调店", "local-link");
    transfer.type = "submit";
    transferForm.addEventListener("submit", async event => {
      event.preventDefault();
      if (state !== current) return;
      const target = targets.find(store => store.id === select.value);
      if (!target || !reason.value.trim()) {
        notice("请选择目标门店并填写原因。");
        (target ? reason : select).focus();
        return;
      }
      const explanation = reason.value.trim();
      if (!window.confirm(`${current.store.name} → ${target.name}。确认即生效，员工需要重新登录。继续？`)) return;
      if (pending?.target_store_id !== target.id || pending?.reason !== explanation) {
        pending = {target_store_id:target.id, reason:explanation,
                   expected_assignment_id:member.current_assignment_id, request_key:crypto.randomUUID().replaceAll("-", "")};
      }
      transfer.disabled = true;
      try {
        await api(path + "/transfer", {method:"POST", body:pending});
        if (state !== current) return;
        await loadPermissions();
        if (state === current) notice(`${current.store.name} → ${target.name}。员工现有登录已失效，需要重新登录。`);
      } catch (error) {
        if (state !== current) return;
        if (error.status === 401) showLogin(accessEnded);
        else if (error.message === "TARGET_MEMBERSHIP_AMBIGUOUS") notice("目标门店有多条授权，请负责人核对。");
        else if (error.status === 409) notice("任职状态已变化，请刷新后核对调店结果。");
        else notice(errorText(error));
      } finally {
        transfer.disabled = false;
      }
    });
  }

  async function loadPermissions() {
    const current = state;
    if (current?.role !== "owner") return;
    try {
      const { memberships } = await api(current.base + "/memberships");
      if (state !== current) return;
      const options = byId("work-memberships");
      options.replaceChildren();
      for (const member of memberships) {
        const card = addText(options,"article","","work-record");
        const line = addText(card,"form","");
        const status = [member.username, member.role === "manager" ? "店长" : "员工"];
        if (!member.account_enabled) status.push("账号已停用");
        const canConfirm = member.can_confirm_primary;
        if (member.role === "manager" || member.primary_confirmed) {
          status.push(member.active ? "已授权" : "已停用");
        }
        if (member.primary_confirmed) status.push("主店已确认");
        else if (canConfirm) status.push(member.active ? "待确认主店" : "待确认主店 · 授权停用");
        else if (member.role === "employee") status.push("非当前主店");
        addText(line,"p",status.join(" · "));
        const label = addText(line,"label","原因 ");
        const input = addText(label,"input","");
        input.required = true;
        input.maxLength = 240;
        if (member.role === "employee") employmentControls(card, current, member);
        const confirm = canConfirm ? addText(line,"button","确认主店","local-link") : null;
        const update = addText(line,"button",member.active ? "停用门店访问" : "恢复门店访问","local-link");
        const account = member.can_manage_account
          ? addText(line,"button",member.account_enabled ? "停用账号" : "恢复账号","local-link") : null;
        const reset = member.role === "manager" && member.can_manage_account && !member.needs_mfa_authorization
          ? addText(line,"button","重置身份验证","local-link") : null;
        const grant = member.can_manage_account && member.needs_mfa_authorization
          ? addText(line,"button","发放一次性设置授权","local-link") : null;
        if (reset) reset.formNoValidate = true;
        if (grant) grant.formNoValidate = true;
        const actions = [confirm, update, account, reset, grant].filter(Boolean);
        for (const action of actions) action.type = "submit";
        line.addEventListener("submit",async event => {
          event.preventDefault();
          if (state !== current) return;
          const confirming = confirm !== null && event.submitter === confirm;
          const changingAccount = account !== null && event.submitter === account;
          const resetting = reset !== null && event.submitter === reset;
          const granting = grant !== null && event.submitter === grant;
          if (resetting && !window.confirm("重置后，这位店长需要重新登录并设置身份验证器。继续？")) return;
          if (granting && !window.confirm("已确认是这位店长本人，可以通过独立渠道交付设置授权？")) return;
          const path = `${current.base}/memberships/${member.id}`
            + (confirming ? "/primary" : changingAccount ? "/account" : resetting ? "/mfa-reset" : granting ? "/mfa-enrollment" : "");
          const payload = resetting || granting ? {} : {reason:input.value};
          if (!confirming && !granting) payload.request_key = crypto.randomUUID().replaceAll("-", "");
          if (changingAccount) payload.enabled = !member.account_enabled;
          else if (!confirming && !resetting && !granting) payload.active = !member.active;
          for (const action of actions) action.disabled = true;
          try {
            const result = await api(path, {method:"POST",body:payload});
            if (state !== current) return;
            if (granting) {
              window.prompt("请通过独立渠道交给店长本人。此授权十分钟内有效，只显示这一次。", result.enrollment_code);
              notice("已发放一次性设置授权。");
            } else if (resetting) notice("身份验证已重置。请为店长发放新的设置授权。");
            else if (changingAccount) notice(payload.enabled ? "账号已恢复。请让对方重新登录。" : "账号已停用。");
            else notice(confirming ? "已确认该员工的主店。" : "门店访问权限已更新。");
            await loadPermissions();
          } catch (error) {
            if (state === current) {
              if (error.status === 401) {
                showLogin(accessEnded);
                return;
              }
              const conflict = error.message === "PRIMARY_STORE_CONFIRMATION_REQUIRED"
                ? "请先确认员工的主店，再更改门店访问。"
                : "请刷新后核对当前的任职及账号状态。";
              notice(error.status === 409 ? conflict : errorText(error));
            }
          } finally {
            for (const action of actions) action.disabled = false;
          }
        });
      }
    } catch (error) {
      if (state !== current) return;
      if (error.status === 401) showLogin(accessEnded);
      else notice(errorText(error));
    }
  }

  async function navigate(viewer,stores) {
    clear();
    const sequence = navigation;
    const hash = location.hash.slice(1);
    const first = stores[0];
    const selected = hash === "" || (hash === "management" && viewer.management) ? first :
      stores.find(item => hash === `stores/${item.id}`);
    const nav = byId("store-nav");
    nav.replaceChildren();
    for (const store of stores) addLink(addText(nav,"li",""),store.name,storeHash(store));
    byId("employee-nav-section").hidden = true;
    byId("management-nav").hidden = true;
    if (!selected) {
      showStatus("此账号没有可查看的门店，请联系负责人。");
      return;
    }
    notice();
    showStatus();
    const root = "/api/work/stores/" + encodeURIComponent(selected.id);
    const employee = viewer.role === "employee";
    state = { base:root, role:viewer.role, store:selected, stores,
              storagePrefix:`beautyledger-work:${viewer.username}:`, editing:null };
    const storeSelect = byId("work-store");
    storeSelect.replaceChildren(...stores.map(store => new Option(store.name,store.id)));
    storeSelect.value = selected.id;
    byId("work-store-label").hidden = stores.length < 2;
    byId("work-day").value = today();
    byId("work-issues").checked = false;
    byId("work-issues-label").hidden = employee;
    byId("work-permissions").hidden = viewer.role !== "owner";
    byId("work-add").hidden = !employee;
    setText("work-heading",employee ? "今日记工" : viewer.management ? "三店记工管理" : "待审核记录");
    setText("work-list-heading",employee ? "我的记录" : "员工提交记录");
    setText("work-identity",selected.name);
    byId("work-page").hidden = false;
    try {
      if (employee) {
        const options = await api(root + "/options");
        if (navigation !== sequence) return;
        state.options = options;
        setText("work-identity",`${selected.name} · ${options.employee}`);
        byId("work-service").replaceChildren(...options.services.map(service => new Option(service.name,service.id)));
        byId("work-second").replaceChildren(new Option("无",""),...options.colleagues.map(person => new Option(person.name,person.id)));
        if (options.assignment_id) state.key = `${state.storagePrefix}${selected.id}:assignment:${options.assignment_id}`;
        loadPending(state);
        showRecovery(state);
        controls();
      }
      await refresh();
      if (navigation !== sequence) return;
      if (state.options?.can_record === false) notice("请联系负责人确认主店后再记工。");
      if (state.pending) void send();
      if (viewer.management) await loadPermissions();
    } catch (error) {
      if (navigation !== sequence) return;
      if (error.status === 401) showLogin(accessEnded);
      else notice(errorText(error));
    }
  }

  function setup() {
    byId("work-day").addEventListener("change", refresh);
    byId("work-issues").addEventListener("change", refresh);
    byId("work-store").addEventListener("change", event => { location.hash = "stores/" + event.target.value; });
    byId("work-add").addEventListener("click", () => { if (state?.options) { fill(null); form().elements.service_id.focus(); } });
    byId("work-close").addEventListener("click", () => { form().hidden = true; });
    byId("work-retry").addEventListener("click", send);
    form().addEventListener("input", () => { state.dirty = true; controls(); });
    byId("work-service").addEventListener("change", event => {
      const selected = state.options.services.find(service => service.id === event.target.value);
      if (selected) form().elements.amount.value = money(selected.list_price_cents);
    });
    form().addEventListener("submit", event => {
      event.preventDefault();
      try {
        const values = body();
        if (state.editing) command("edit", {...values,revision:state.editing.revision},state.editing.id);
        else command("create",values);
      } catch (error) { notice(error.message); }
    });
    byId("work-submit").addEventListener("click", () => {
      if (state.editing && !state.dirty) command("submit", {revision:state.editing.revision},state.editing.id);
    });
  }

  return {clear,navigate,setup};
})();
