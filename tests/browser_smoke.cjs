const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { createHash, X509Certificate } = require("node:crypto");
const { existsSync } = require("node:fs");
const { mkdtemp, readFile, rm } = require("node:fs/promises");
const { tmpdir } = require("node:os");
const { dirname, join } = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");

const base = new URL(process.argv[2] || "http://127.0.0.1:8000/");
const work = process.argv[3] === "--work";
assert.equal(base.protocol, work ? "https:" : "http:");
assert.ok(["127.0.0.1", "localhost"].includes(base.hostname));
const password = process.env.BL1_TEST_PASSWORD;
const accounts = work ? JSON.parse(process.env.BL1_TEST_ACCOUNT_PASSWORDS || "{}") : {};
if (work ? !accounts["demo-jc-01"] || !accounts["demo-manager"] || !process.env.BL1_WEB_CERT : !password?.trim()) {
  console.error("Provide explicit credentials and the certificate for the selected synthetic test mode.");
  process.exit(1);
}
const windowsPrograms = process.env.ProgramFiles || "C:\\Program Files";
const windowsProgramsX86 = process.env["ProgramFiles(x86)"] || "C:\\Program Files (x86)";
const edge = process.env.BL1_TEST_EDGE || join(windowsProgramsX86, "Microsoft", "Edge", "Application", "msedge.exe");
const chrome = process.env.BL1_TEST_CHROME || join(windowsPrograms, "Google", "Chrome", "Application", "chrome.exe");

async function poll(read, description) {
  for (let attempt = 0; attempt < 100; attempt++) {
    const result = await read();
    if (result) return result;
    await delay(50);
  }
  throw new Error("Timed out waiting for " + description);
}

async function connect(target) {
  const socket = new WebSocket(target);
  const ready = new Promise((resolve, reject) => {
    socket.addEventListener("open", resolve, { once: true });
    socket.addEventListener("error", reject, { once: true });
  });
  const signal = AbortSignal.timeout(5000);
  try {
    await Promise.race([ready, new Promise((_, reject) => {
      signal.addEventListener("abort", () => reject(signal.reason), { once: true });
    })]);
  } catch (error) {
    socket.close();
    throw error;
  }
  return socket;
}

async function browserScenario(executable, width, height, touch) {
  assert.ok(existsSync(executable), "Browser missing: " + executable);
  const temp = tmpdir();
  const profile = await mkdtemp(join(temp, "beautyledger-phase1-"));
  const args = ["--headless=new", "--remote-debugging-port=0", "--no-first-run",
    "--no-default-browser-check", "--disable-background-networking", "--disable-extensions",
    "--disable-sync", "--disable-gpu", "--no-proxy-server", "--user-data-dir=" + profile];
  if (work) {
    const certificate = new X509Certificate(await readFile(process.env.BL1_WEB_CERT));
    const spki = certificate.publicKey.export({ type: "spki", format: "der" });
    args.push("--ignore-certificate-errors-spki-list=" + createHash("sha256").update(spki).digest("base64"));
  }
  if (process.env.BL1_TEST_NESTED_SANDBOX === "1") args.push("--no-sandbox");
  const child = spawn(executable, [...args, "about:blank"],
                      { stdio: ["ignore", "ignore", "ignore"], windowsHide: true });
  let launchError;
  child.on("error", error => { launchError = error; });
  let socket;
  try {
    const port = await poll(async () => {
      if (launchError) throw launchError;
      if (child.exitCode !== null) throw new Error("Browser exited: " + child.exitCode);
      const content = await readFile(join(profile, "DevToolsActivePort"), "utf8").catch(() => "");
      const [number, path] = content.trim().split(/\r?\n/);
      return /^\d+$/.test(number) && path?.startsWith("/devtools/browser/") ? number : null;
    }, "the browser debugger port");
    const targets = await (await fetch("http://127.0.0.1:" + port + "/json/list",
                                       { signal: AbortSignal.timeout(5000) })).json();
    socket = await connect(targets.find(item => item.type === "page" && item.url === "about:blank")
                                  .webSocketDebuggerUrl);
    const pending = new Map();
    const requests = [];
    const errors = [];
    let messageId = 0;
    socket.onmessage = event => {
      const message = JSON.parse(event.data);
      const request = pending.get(message.id);
      if (request) {
        clearTimeout(request.timeout);
        pending.delete(message.id);
        if (message.error) request.reject(new Error(JSON.stringify(message.error)));
        else request.resolve(message.result);
      }
      if (message.method === "Network.requestWillBeSent") requests.push(message.params.request.url);
      if (message.method === "Runtime.exceptionThrown") errors.push(message.params.exceptionDetails.text);
    };

    function command(method, params = {}) {
      return new Promise((resolve, reject) => {
        const id = ++messageId;
        const timeout = setTimeout(() => {
          pending.delete(id);
          reject(new Error("Browser command timed out: " + method));
        }, 5000);
        pending.set(id, { resolve, reject, timeout });
        socket.send(JSON.stringify({ id, method, params }));
      });
    }

    async function evaluate(expression) {
      const response = await command("Runtime.evaluate", { expression, returnByValue: true });
      if (response.exceptionDetails) throw new Error(JSON.stringify(response.exceptionDetails));
      return response.result.value;
    }

    function element(selector) {
      return "document.querySelector(" + JSON.stringify(selector) + ")";
    }

    function visible(selector) {
      return "Boolean(" + element(selector) + "?.getClientRects().length)";
    }

    function waitFor(expression) {
      return poll(() => evaluate(expression), expression);
    }

    async function click(selector) {
      const [x, y] = await evaluate("(() => { const e = " + element(selector) +
        "; e.scrollIntoView({block:'nearest',inline:'nearest'}); const r = e.getBoundingClientRect();" +
        " return [r.x+r.width/2, r.y+r.height/2]; })()");
      if (touch) {
        await command("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y }] });
        await command("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
      } else {
        await command("Input.dispatchMouseEvent", { type: "mousePressed", button: "left", clickCount: 1, x, y });
        await command("Input.dispatchMouseEvent", { type: "mouseReleased", button: "left", clickCount: 1, x, y });
      }
    }

    async function login(role, value = password) {
      await evaluate(element("#username") + ".value = " + JSON.stringify(role));
      await evaluate(element("#password") + ".value = " + JSON.stringify(value));
      await click("#login-form button[type=submit]");
    }

    function textIs(selector, value) {
      return element(selector) + ".textContent.trim() === " + JSON.stringify(value);
    }

    async function choose(selector, value) {
      await evaluate(element(selector) + ".value = " + JSON.stringify(String(value)) +
        "; " + element(selector) + ".dispatchEvent(new Event('change', {bubbles:true}));");
    }

    async function typeAmount(value) {
      const input = element("#work-form input[name=amount]");
      await evaluate(input + ".value = " + JSON.stringify(value) + ";" +
                     input + ".dispatchEvent(new Event('input', {bubbles:true}));");
    }

    await command("Page.enable");
    await command("Runtime.enable");
    await command("Network.enable");
    await command("Network.setCacheDisabled", { cacheDisabled: true });
    await command("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile: touch });
    if (touch) await command("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 5 });
    const navigation = await command("Page.navigate", { url: base.href });
    assert.equal(navigation.errorText, undefined, JSON.stringify(navigation));
    await waitFor(visible("#login-page"));
    if (work) {
      const amount = `${width}.${executable === chrome ? "83" : "27"}`;
      const finalAmount = amount.replace(/\d$/, "9");
      await login("demo-jc-01", accounts["demo-jc-01"]);
      await waitFor(textIs("#work-heading", "今日记工") + " && " + visible("#work-add"));
      await waitFor(element("#work-service") + ".options.length > 0");
      await click("#work-add");
      assert.equal(await evaluate(element("#work-form details") + ".open"), false);
      await click("#work-form details summary");
      assert.equal(await evaluate(visible("#work-form input[name=discount]")), true);
      await click("#work-form details summary");
      await typeAmount(amount);
      await click("#work-save");
      await waitFor(textIs("#work-message", "已保存 1 条草稿。"));
      await command("Page.reload");
      await waitFor(visible("#work-page") + " && " + element("#work-records") + ".innerText.includes(" + JSON.stringify(`SGD ${amount} · 未提交`) + ")");
      const index = await evaluate("[...document.querySelectorAll('#work-records article')].findIndex(card => card.innerText.includes(" + JSON.stringify(`SGD ${amount} · 未提交`) + ")) + 1");
      await click(`#work-records article:nth-child(${index}) button`);
      assert.equal(await evaluate(element("#work-form input[name=amount]") + ".value"), amount);
      await typeAmount(finalAmount);
      assert.equal(await evaluate(element("#work-submit") + ".disabled"), true);
      await click("#work-save");
      await waitFor(element("#work-records") + ".innerText.includes(" + JSON.stringify(`SGD ${finalAmount} · 未提交`) + ")");
      await click("#work-submit");
      await waitFor(textIs("#work-message", "已成功提交 1 条服务记录，等待审核。"));
      await click("#logout-button");
      await waitFor(visible("#login-page"));
      await login("demo-manager", accounts["demo-manager"]);
      await waitFor(textIs("#work-heading", "待审核记录"));
      const contains = JSON.stringify(`SGD ${finalAmount} · 等待审核`);
      await waitFor(element("#work-records") + ".innerText.includes(" + contains + ")");
      const review = await evaluate("[...document.querySelectorAll('#work-records article')].findIndex(card => card.innerText.includes(" + contains + ")) + 1");
      await click(`#work-records article:nth-child(${review}) summary`);
      const details = await evaluate(element(`#work-records article:nth-child(${review})`) + ".innerText");
      assert.match(details, /创建人.*demo-jc-01/);
      assert.match(details, /提交时间/);
      assert.doesNotMatch(details, /request_key|pending_review|\b[a-f0-9]{32}\b/);
      assert.equal(await evaluate(visible("#work-add")), false);
      assert.equal(await evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth"), true);
      const origins = [...new Set(requests.filter(url => /^https?:/.test(url)).map(url => new URL(url).origin))];
      assert.deepEqual(origins, [base.origin]);
      assert.deepEqual(errors, []);
      const browser = await command("Browser.getVersion");
      console.log(JSON.stringify({ browser: browser.product, viewport: [width, height], touch,
                                   mode: "WORK_LEDGER", result: "PASS" }));
      return;
    }
    assert.equal(await evaluate(visible("#ledger")), false);
    await login("owner", "deliberately-wrong");
    await waitFor(visible("#login-error"));
    await login("owner");
    await waitFor(visible("#ledger") + " && " + textIs("#amount-total", "SGD 240.75"));
    const originalStyles = await evaluate("(() => {" +
      "const ledger = document.querySelector('.ledger-panel').getBoundingClientRect();" +
      "const details = document.querySelector('.details').getBoundingClientRect();" +
      "return { sideBySide: details.x > ledger.x && details.y === ledger.y," +
      " stacked: details.y >= ledger.bottom && details.x === ledger.x," +
      " bodyFits: document.documentElement.scrollWidth <= document.documentElement.clientWidth," +
      " tableScrolls: document.querySelector('#table-scroll').scrollWidth > document.querySelector('#table-scroll').clientWidth," +
      " color: getComputedStyle(document.querySelector('#menu-button')).backgroundColor," +
      " font: getComputedStyle(document.documentElement).fontFamily, columns: document.querySelectorAll('thead th').length }; })()");
    assert.equal(originalStyles.columns, 8);
    assert.equal(originalStyles.color, "rgb(22, 93, 75)");
    assert.match(originalStyles.font, /Segoe UI/);
    assert.equal(originalStyles.bodyFits, true, JSON.stringify(originalStyles));
    assert.equal(touch ? originalStyles.stacked : originalStyles.sideBySide, true);
    if (touch) assert.equal(originalStyles.tableScrolls, true);

    await click("#menu-button");
    await waitFor(visible("#site-menu"));
    await click("#menu-button");
    await waitFor("!" + visible("#site-menu"));
    assert.equal(await evaluate(element("#menu-button") + ".getAttribute('aria-expanded')"), "false");
    await click("tr[data-date='2026-11-12'] button");
    await waitFor(textIs("#selected-note", "另有独立充值"));
    await click("#menu-button");
    await click("#employee-nav a[href*='/jc-02/']");
    await waitFor(visible("#ledger") + " && " + textIs("#amount-total", "SGD 67.50"));
    assert.equal(await evaluate(element("#employee") + ".textContent"), "演示员工 JC-02");
    assert.equal(await evaluate(element("#selected-date") + ".textContent"), "");
    assert.equal(await evaluate(element("#table-scroll") + ".scrollTop"), 0);
    assert.equal(await evaluate(element("#topup-count") + ".textContent"), "0 笔");
    assert.equal(await evaluate(element("#issue-count") + ".textContent"), "0 项");
    await click("tr[data-date='2026-11-03'] button");
    await waitFor(textIs("#selected-note", "JC-02 合成服务记录"));

    for (const [slug, staff] of [["joo-chiat", ["JC-01", "JC-02"]],
                                 ["jalan-sultan", ["JS-01", "JS-02"]],
                                 ["crawford-lane", ["CL-01", "CL-02"]]]) {
      await click("#menu-button");
      await click("#management-link");
      await waitFor(visible("#management-notice"));
      await click("#directory-cards a[href='#stores/" + slug + "']");
      await waitFor("location.hash === '#stores/" + slug + "' && " +
                    visible("#directory-page") + " && !" + visible("#management-notice"));
      const codes = await evaluate("Array.from(document.querySelectorAll('#directory-cards a')," +
                                   " node => node.textContent.split(' ').at(-1))");
      assert.deepEqual(codes, staff);
    }

    await evaluate("location.hash = '#stores/joo-chiat/jc-01/2026-11'");
    await waitFor(visible("#ledger") + " && " + textIs("#amount-total", "SGD 240.75"));
    await choose("#month-select", 2);
    await waitFor(visible("#ledger") + " && document.querySelectorAll('#days tr').length === 28");
    await choose("#year-select", 2028);
    await waitFor(visible("#ledger") + " && document.querySelectorAll('#days tr').length === 29");
    await choose("#month-select", 12);
    await waitFor(visible("#empty-month") + " && document.querySelectorAll('#days tr').length === 31");
    assert.equal(await evaluate(element("#selected-note") + ".textContent"), "");

    await click("#logout-button");
    await waitFor(visible("#login-page"));
    for (const role of ["employee", "manager"]) {
      await login(role);
      await waitFor(visible("#ledger") + " && " + textIs("#amount-total", "SGD 240.75"));
      assert.equal(await evaluate(element("#management-nav") + ".hidden"), true);
      await evaluate("location.hash = '#stores/jalan-sultan/js-01/2026-11'");
      await waitFor(visible("#load-message") + " && !" + visible("#ledger"));
      await click("#logout-button");
      await waitFor(visible("#login-page"));
    }
    assert.ok(requests.some(url => url.includes("/jc-02/ledger?year=2026&month=11")));
    assert.ok(requests.some(url => url.includes("/jc-01/ledger?year=2028&month=12")));
    assert.ok(requests.every(url => new URL(url).origin === base.origin));
    assert.deepEqual(errors, []);
    const browser = await command("Browser.getVersion");
    console.log(JSON.stringify({ browser: browser.product, viewport: [width, height],
                                 touch, layout: originalStyles, api: "PASS", result: "PASS" }));
  } finally {
    if (socket) socket.close();
    if (child.exitCode === null) child.kill();
    assert.equal(dirname(profile), temp);
    await rm(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 250 });
  }
}

(async () => {
  if (!work) {
    const status = await fetch(new URL("/api/health", base), { signal: AbortSignal.timeout(5000) });
    assert.equal((await status.json()).mode, "TEST_ONLY");
  }
  const viewports = {desktop:[edge,1440,900,false], tablet:[edge,768,1024,true],
                     ...(work && {edgePhone:[edge,390,844,true]}), chromePhone:[chrome,390,844,true]};
  const requested = process.argv[4];
  if (requested) assert.ok(Object.hasOwn(viewports, requested));
  for (const [name, configuration] of Object.entries(viewports)) {
    if (!requested || requested === name) await browserScenario(...configuration);
  }
})().catch(error => {
  let message = String(error.stack || error);
  for (const secret of [password, ...Object.values(accounts)].filter(Boolean)) {
    message = message.split(secret).join("[redacted]").split(JSON.stringify(secret).slice(1, -1)).join("[redacted]");
  }
  console.error(message);
  process.exitCode = 1;
});
