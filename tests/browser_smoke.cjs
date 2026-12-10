const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { createHash, createHmac, randomBytes, X509Certificate } = require("node:crypto");
const { existsSync } = require("node:fs");
const { mkdtemp, readFile, realpath, rm } = require("node:fs/promises");
const { get } = require("node:https");
const { tmpdir } = require("node:os");
const { dirname, join } = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");

let base;
try {
  base = new URL(process.argv[2] || "http://127.0.0.1:8000/");
} catch {
  throw new Error("Provide a valid loopback test URL.");
}
const work = process.argv[3] === "--work";
assert.equal(base.protocol, work ? "https:" : "http:");
assert.ok(["127.0.0.1", "localhost"].includes(base.hostname));
if (work) {
  assert.ok(process.argv[2] && process.env.BL1_ENV === "work-test" &&
    base.hostname === "127.0.0.1" && base.port && !base.username && !base.password &&
    base.pathname === "/" && !base.search && !base.hash && base.origin === process.env.BL1_TEST_WORK_ORIGIN,
  "Use the explicit HTTPS BL1_TEST_WORK_ORIGIN of a work-test instance.");
}
const password = process.env.BL1_TEST_PASSWORD;
let accounts = {};
if (work) {
  try {
    accounts = JSON.parse(process.env.BL1_TEST_ACCOUNT_PASSWORDS || "{}");
  } catch {
    throw new Error("Invalid synthetic account configuration.");
  }
}
if (work ? !accounts?.["demo-jc-01"] || !accounts?.["demo-manager"] || !process.env.BL1_TEST_WEB_CERT ||
    !process.env.BL1_TEST_WEB_KEY || !process.env.BL1_TEST_PYTHON : !password?.trim()) {
  console.error("Provide explicit credentials and the certificate for the selected synthetic test mode.");
  process.exit(1);
}
const windowsPrograms = process.env.ProgramFiles || "C:\\Program Files";
const windowsProgramsX86 = process.env["ProgramFiles(x86)"] || "C:\\Program Files (x86)";
const edge = process.env.BL1_TEST_EDGE || join(windowsProgramsX86, "Microsoft", "Edge", "Application", "msedge.exe");
const chrome = process.env.BL1_TEST_CHROME || join(windowsPrograms, "Google", "Chrome", "Application", "chrome.exe");
const managerRecovery = [];
const mfaValues = new Set();
let ownerEnrollment = work ? process.env.BL1_TEST_OWNER_ENROLLMENT : undefined;
delete process.env.BL1_TEST_OWNER_ENROLLMENT;
if (ownerEnrollment) mfaValues.add(ownerEnrollment);

function syntheticAuthenticator(key) {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  assert.match(key, /^[A-Z2-7]{32}$/);
  const bits = [...key].map(character => alphabet.indexOf(character).toString(2).padStart(5, "0")).join("");
  const secret = Buffer.from(bits.match(/.{8}/g).map(value => parseInt(value, 2)));
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor(Date.now() / 30_000)));
  const mac = createHmac("sha1", secret).update(counter).digest();
  const offset = mac[mac.length - 1] & 15;
  return String((mac.readUInt32BE(offset) & 0x7fffffff) % 1_000_000).padStart(6, "0");
}

function startWorkTarget() {
  const launch = randomBytes(32).toString("hex");
  const child = spawn(process.env.BL1_TEST_PYTHON, ["-B", "-m", "app.work_test_server"],
    { env: { ...process.env, BL1_TEST_BROWSER_LAUNCH_ID: launch },
      stdio: ["ignore", "pipe", "inherit"], windowsHide: true });
  const lifetime = new AbortController();
  const stopped = new Promise(resolve => child.once("close", resolve));
  child.once("exit", () => lifetime.abort(new Error("The owned work-test instance exited.")));
  child.once("error", () => lifetime.abort(new Error("Could not start the owned work-test instance.")));
  let output = "";
  let ready = false;
  child.stdout.setEncoding("utf8").on("data", chunk => {
    output = (output + chunk).slice(-2048);
    if (output.split(/\r?\n/).includes("WP10A_TEST_LISTENER_READY")) ready = true;
  });
  return {
    launch,
    signal: lifetime.signal,
    ready: () => ready,
    async stop() {
      if (child.exitCode === null && child.signalCode === null && !lifetime.signal.aborted) child.kill();
      await stopped;
    },
  };
}

async function verifyWorkTarget(target) {
  await poll(target.ready, "the owned HTTPS listener", target.signal);
  const certificate = await readFile(process.env.BL1_TEST_WEB_CERT).catch(() => {
    throw new Error("Unable to read BL1_TEST_WEB_CERT.");
  });
  const response = await new Promise((resolve, reject) => {
    get(new URL("/api/health", base), { ca: certificate,
      signal: AbortSignal.any([target.signal, AbortSignal.timeout(5000)]),
      headers: { "X-BeautyLedger-Test-Launch": target.launch } }, resolve)
      .on("error", reject);
  });
  assert.equal(response.statusCode, 200, "The isolated test application failed its database health check.");
  let body = "";
  for await (const chunk of response) body += chunk.toString("utf8");
  const health = JSON.parse(body);
  assert.ok(health.mode === "WORK_LEDGER" && health.environment === "work-test" &&
    health.browser_launch === target.launch && /^[0-9a-f]{64}$/.test(health.test_run),
  "Refusing to run smoke tests against a different work-test instance.");
  target.signal.throwIfAborted();
  return { certificate: new X509Certificate(certificate), run: health.test_run, signal: target.signal };
}

async function poll(read, description, signal, timeoutMs = 5000) {
  const deadline = performance.now() + timeoutMs;
  while (performance.now() < deadline) {
    signal?.throwIfAborted();
    const result = await read();
    signal?.throwIfAborted();
    if (result) return result;
    await delay(50, undefined, { signal });
  }
  throw new Error("Timed out waiting for " + description);
}

async function connect(address, owner) {
  owner?.throwIfAborted();
  const socket = new WebSocket(address);
  const ready = new Promise((resolve, reject) => {
    socket.addEventListener("open", resolve, { once: true });
    socket.addEventListener("error", reject, { once: true });
  });
  const timeout = AbortSignal.timeout(5000);
  const signal = owner ? AbortSignal.any([owner, timeout]) : timeout;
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

async function browserScenario(executable, width, height, touch, target, paired) {
  target?.signal.throwIfAborted();
  assert.ok(existsSync(executable), "Browser missing: " + executable);
  const temp = await realpath(tmpdir());
  const profile = await mkdtemp(join(temp, "beautyledger-phase1-"));
  const args = ["--headless=new", "--remote-debugging-port=0", "--enable-logging=stderr", "--no-first-run",
    "--no-default-browser-check", "--disable-background-networking", "--disable-extensions",
    "--disable-sync", "--disable-gpu", "--no-proxy-server", "--user-data-dir=" + profile];
  if (work) {
    const spki = target.certificate.publicKey.export({ type: "spki", format: "der" });
    args.push("--ignore-certificate-errors-spki-list=" + createHash("sha256").update(spki).digest("base64"));
  }
  if (process.env.BL1_TEST_NESTED_SANDBOX === "1") args.push("--no-sandbox");
  const browserEnv = Object.fromEntries(Object.entries(process.env).filter(([name]) => !name.startsWith("BL1_")));
  const browserName = executable === edge ? "Edge" : "Chrome";
  const child = spawn(executable, [...args, "about:blank"],
                      { env: browserEnv, stdio: ["ignore", "ignore", "pipe"], windowsHide: true });
  let startupLog = "";
  let waitingForPort = true;
  child.stderr.setEncoding("utf8").on("data", chunk => {
    if (waitingForPort) startupLog = (startupLog + chunk).slice(-4096);
  });
  let launchError;
  child.on("error", error => { launchError = error; });
  let socket;
  try {
    let port;
    try {
      port = await poll(async () => {
        if (launchError) throw launchError;
        if (child.exitCode !== null) throw new Error("Browser exited: " + child.exitCode);
        const content = await readFile(join(profile, "DevToolsActivePort"), "utf8").catch(() => "");
        const [number, path] = content.trim().split(/\r?\n/);
        if (/^\d+$/.test(number) && path?.startsWith("/devtools/browser/")) return number;
        return startupLog.match(/^DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)\/devtools\/browser\/[a-f0-9-]+\s*$/m)?.[1];
      }, `the ${browserName} debugger port at ${width}x${height}`, target?.signal, 25000);
    } catch (error) {
      throw new Error(`${browserName} ${width}x${height} startup failed: ${error.message}\n${startupLog}`);
    } finally {
      waitingForPort = false;
    }
    const timeout = AbortSignal.timeout(5000);
    const targets = await (await fetch("http://127.0.0.1:" + port + "/json/list",
      { signal: target ? AbortSignal.any([target.signal, timeout]) : timeout })).json();
    socket = await connect(targets.find(item => item.type === "page" && item.url === "about:blank")
                                  .webSocketDebuggerUrl, target?.signal);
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
      target?.signal.throwIfAborted();
      return new Promise((resolve, reject) => {
        const id = ++messageId;
        function fail(error) {
          clearTimeout(timeout);
          pending.delete(id);
          target?.signal.removeEventListener("abort", abort);
          reject(error);
        }
        const abort = () => fail(target.signal.reason);
        const timeout = setTimeout(() => {
          fail(new Error("Browser command timed out: " + method));
        }, 5000);
        pending.set(id, { resolve(value) {
          target?.signal.removeEventListener("abort", abort);
          resolve(value);
        }, reject: fail, timeout });
        target?.signal.addEventListener("abort", abort, { once: true });
        socket.send(JSON.stringify({ id, method, params }));
      });
    }

    async function evaluate(expression) {
      const response = await command("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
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
      return poll(() => evaluate(expression), expression, target?.signal);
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

    async function login(role, value = password, enrollment) {
      await evaluate(element("#username") + ".value = " + JSON.stringify(role));
      await evaluate(element("#password") + ".value = " + JSON.stringify(value));
      if (enrollment) await evaluate(element("#binding-code") + ".value = " + JSON.stringify(enrollment));
      await click("#login-form button[type=submit]");
    }

    async function submitFactor(factor) {
      mfaValues.add(factor);
      await evaluate(element("#identity-code") + ".value = " + JSON.stringify(factor));
      await click("#identity-form button[type=submit]");
    }

    async function enroll(username, grant) {
      await login(username, accounts[username]);
      await waitFor(visible("#binding-code"));
      await login(username, accounts[username], grant);
      await waitFor(visible("#identity-key"));
      const key = await evaluate(element("#identity-key") + ".value");
      mfaValues.add(key);
      await submitFactor(syntheticAuthenticator(key));
      await waitFor(visible("#identity-saved"));
      const codes = await evaluate("[...document.querySelectorAll('#identity-recovery-codes li')].map(row => row.textContent)");
      for (const code of codes) mfaValues.add(code);
      assert.equal(codes.length, 8);
      await click("#identity-saved");
      await click("#identity-form button[type=submit]");
      await waitFor(visible("#work-page"));
      return codes;
    }

    async function issueManagerEnrollment() {
      const result = await evaluate(`(async () => {
        const path = "/api/work/stores/joo-chiat/memberships";
        const directory = await fetch(path);
        if (!directory.ok) return { stage: "directory", status: directory.status };
        const managers = (await directory.json()).memberships.filter(member =>
          member.username === "demo-manager" && member.needs_mfa_authorization);
        if (managers.length !== 1) return { stage: "membership", status: managers.length };
        const grant = await fetch(path + "/" + managers[0].id + "/mfa-enrollment", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: "{}"
        });
        return { stage: "grant", status: grant.status, code: grant.ok ? (await grant.json()).enrollment_code : null };
      })()`);
      if (result.code) mfaValues.add(result.code);
      assert.equal(result.stage, "grant", "The synthetic Manager enrollment target was not found.");
      assert.equal(result.status, 200, "The synthetic Owner could not issue a Manager grant.");
      assert.ok(/^[A-Za-z0-9_-]{43}$/.test(result.code), "Invalid synthetic Manager grant.");
      return result.code;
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
    if (work) await command("Network.setExtraHTTPHeaders", { headers: { "X-BeautyLedger-Test-Run": target.run } });
    await command("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile: touch });
    if (touch) await command("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 5 });
    const navigation = await command("Page.navigate", { url: base.href });
    assert.equal(navigation.errorText, undefined, JSON.stringify(navigation));
    await waitFor(visible("#login-page"));
    if (work) {
      assert.ok(await evaluate("location.origin") === base.origin, "Unexpected browser test origin.");
      if (paired) {
        await login("demo-jc-01", accounts["demo-jc-01"]);
        await waitFor(visible("#work-page"));
        return await paired(evaluate);
      }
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
      if (ownerEnrollment) {
        await enroll("demo-owner", ownerEnrollment);
        const grant = await issueManagerEnrollment();
        await click("#logout-button");
        await waitFor(visible("#login-page"));
        managerRecovery.push(...await enroll("demo-manager", grant));
        ownerEnrollment = undefined;
      } else {
        const factor = managerRecovery.shift();
        assert.ok(factor, "The synthetic Manager is missing a fresh recovery code.");
        await login("demo-manager", accounts["demo-manager"]);
        await waitFor(visible("#identity-code"));
        await submitFactor(factor);
      }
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
    target?.signal.throwIfAborted();
    console.log(JSON.stringify({ browser: browser.product, viewport: [width, height],
                                 touch, layout: originalStyles, api: "PASS", result: "PASS" }));
  } finally {
    if (socket) socket.close();
    if (child.exitCode === null) child.kill();
    assert.equal(dirname(profile), temp);
    assert.equal(await realpath(profile), profile);
    await rm(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 250 });
  }
}

async function concurrentProfiles(target) {
  const key = randomBytes(16).toString("hex");
  let ready = 0;
  async function submit(evaluate) {
    ready++;
    await poll(() => ready === 2, "two isolated profiles ready to submit", target.signal, 40000);
    return evaluate(`(async () => {
      const scope = (await (await fetch('/api/stores')).json()).stores[0];
      const path = '/api/work/stores/' + encodeURIComponent(scope.id);
      const {assignment_id} = await (await fetch(path + '/options')).json();
      const response = await fetch(path + '/records', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({expected_assignment_id:assignment_id, request_key:${JSON.stringify(key)},
                             business_date:'2026-12-01', service_id:'care-60', amount_cents:2719})});
      const result = await response.json();
      return {status:response.status, id:result.record?.id, revision:result.record?.revision};
    })()`);
  }
  const results = await Promise.allSettled([
    browserScenario(chrome, 1280, 800, false, target, submit),
    browserScenario(chrome, 390, 844, true, target, submit),
  ]);
  const failure = results.find(result => result.status === "rejected");
  if (failure) throw failure.reason;
  const [first, second] = results.map(result => result.value);
  assert.equal(first.status, 200);
  assert.match(first.id, /^[a-f0-9]{32}$/);
  assert.equal(first.revision, 1);
  assert.deepEqual(second, first);
  console.log("REC01_BROWSER_PAIR=PASS profiles=2 equivalent_receipts=1");
}

(async () => {
  const owned = work ? startWorkTarget() : undefined;
  try {
    const target = owned ? await verifyWorkTarget(owned) : undefined;
    if (work) console.log("INSTANCE_SAFETY_PRECHECK=PASS");
    if (work && process.argv[4] === "--precheck") return;
    if (work) {
      assert.ok(accounts["demo-owner"] && /^[A-Za-z0-9_-]{43}$/.test(ownerEnrollment),
        "Run the full Work browser smoke with the disposable MySQL runner and its synthetic Owner grant.");
    }
    if (!work) {
      const status = await fetch(new URL("/api/health", base), { signal: AbortSignal.timeout(5000) });
      assert.equal((await status.json()).mode, "TEST_ONLY");
    }
    const viewports = {desktop:[edge,1440,900,false], tablet:[edge,768,1024,true],
                       ...(work && {edgePhone:[edge,390,844,true]}), chromePhone:[chrome,390,844,true]};
    const requested = process.argv[4];
    if (requested) assert.ok(Object.hasOwn(viewports, requested));
    for (const [name, configuration] of Object.entries(viewports)) {
      if (!requested || requested === name) await browserScenario(...configuration, target);
    }
    if (work && !requested) await concurrentProfiles(target);
  } finally {
    await owned?.stop();
  }
})().catch(error => {
  let message = String(error.stack || error);
  for (const secret of [password, ...Object.values(accounts), ...mfaValues].filter(Boolean)) {
    message = message.split(secret).join("[redacted]").split(JSON.stringify(secret).slice(1, -1)).join("[redacted]");
  }
  console.error(message);
  process.exitCode = 1;
});
