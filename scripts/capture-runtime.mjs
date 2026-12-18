#!/usr/bin/env node

import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const RUNTIME_NAMES = [
  "cookie.txt",
  "headers.json",
  "request-body.json",
  "query.txt",
  "bdms-profile.json",
  "device-id.txt",
  "ms-token.txt",
];

function parseArgs(argv) {
  const options = {
    cdpUrl: "http://127.0.0.1:9222",
    mode: "token",
    outputDir: path.resolve("runtime"),
    timeoutMs: 120000,
    targetId: "",
    profileFile: "",
    accountLabel: "",
    replace: false,
    selftest: false,
  };
  for (let index = 0; index < argv.length; index += 1) {
    const value = argv[index];
    if (value === "--replace") options.replace = true;
    else if (value === "--selftest") options.selftest = true;
    else if (value === "--cdp-url") options.cdpUrl = String(argv[++index] || "");
    else if (value === "--mode") options.mode = String(argv[++index] || "");
    else if (value === "--output-dir") options.outputDir = path.resolve(argv[++index] || "");
    else if (value === "--timeout-ms") options.timeoutMs = Number(argv[++index]);
    else if (value === "--target-id") options.targetId = String(argv[++index] || "");
    else if (value === "--profile-file") options.profileFile = path.resolve(argv[++index] || "");
    else if (value === "--account-label") options.accountLabel = String(argv[++index] || "");
    else throw new Error(`unknown argument: ${value}`);
  }
  if (!new Set(["token", "full"]).has(options.mode)) {
    throw new Error("--mode must be token or full");
  }
  if (!Number.isFinite(options.timeoutMs) || options.timeoutMs < 1000) {
    throw new Error("--timeout-ms must be at least 1000");
  }
  if (!options.cdpUrl.startsWith("http://") && !options.cdpUrl.startsWith("https://")) {
    throw new Error("--cdp-url must be an HTTP(S) URL");
  }
  return options;
}

function publicQuery(url) {
  return [...url.searchParams.entries()].filter(
    ([key]) => key !== "a_bogus" && key !== "msToken",
  );
}

function cookieHeader(cookies) {
  return cookies.map((cookie) => `${cookie.name}=${cookie.value}`).join("; ");
}

function cookieValue(cookies, name) {
  return String(cookies.find((cookie) => cookie.name === name)?.value || "");
}

function safeManifest(options, artifacts, metadata = {}) {
  return {
    schema_version: 1,
    captured_at: new Date().toISOString(),
    mode: options.mode,
    account_label: options.accountLabel,
    cdp_origin: new URL(options.cdpUrl).origin,
    files: Object.fromEntries(
      Object.entries(artifacts).map(([name, content]) => [name, {
        present: true,
        bytes: Buffer.byteLength(content),
      }]),
    ),
    ...metadata,
  };
}

function chmodPrivate(target, mode) {
  try { fs.chmodSync(target, mode); } catch (error) {
    if (process.platform !== "win32") throw error;
  }
}

function writePrivateAtomic(outputDir, name, content) {
  fs.mkdirSync(outputDir, { recursive: true, mode: 0o700 });
  chmodPrivate(outputDir, 0o700);
  const target = path.join(outputDir, name);
  const temporary = path.join(
    outputDir,
    `.${name}.${process.pid}.${Math.random().toString(16).slice(2)}.tmp`,
  );
  try {
    fs.writeFileSync(temporary, content, { mode: 0o600, flag: "wx" });
    chmodPrivate(temporary, 0o600);
    try {
      fs.renameSync(temporary, target);
    } catch (error) {
      // Windows refuses to rename over an existing file. The caller has
      // already staged all replacement data, so remove only that target and
      // retry; other platforms retain the atomic replace behavior.
      if (process.platform !== "win32"
        || !["EEXIST", "EPERM", "ENOTEMPTY"].includes(error?.code)) throw error;
      fs.rmSync(target, { force: true });
      fs.renameSync(temporary, target);
    }
    chmodPrivate(target, 0o600);
  } finally {
    fs.rmSync(temporary, { force: true });
  }
}

function validateProfile(content) {
  const value = JSON.parse(content);
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("BDMS profile must be a JSON object");
  }
  for (const key of [
    "browser_name",
    "state_word",
    "signal_word",
    "integrity",
    "tamper_byte",
    "permissions",
    "environment",
  ]) {
    if (!(key in value)) throw new Error(`BDMS profile is missing ${key}`);
  }
  return `${JSON.stringify(value, null, 2)}\n`;
}

function existingRuntimeFiles(outputDir) {
  return RUNTIME_NAMES.filter((name) => fs.existsSync(path.join(outputDir, name)));
}

function commitArtifacts(options, artifacts, metadata) {
  if (options.mode === "full") {
    const existing = existingRuntimeFiles(options.outputDir).filter(
      (name) => name !== "bdms-profile.json",
    );
    if (existing.length && !options.replace) {
      throw new Error(
        `runtime already contains ${existing.join(", ")}; use --replace or a new output directory`,
      );
    }
  }
  for (const [name, content] of Object.entries(artifacts)) {
    writePrivateAtomic(options.outputDir, name, content);
  }
  const manifest = safeManifest(options, artifacts, metadata);
  writePrivateAtomic(
    options.outputDir,
    "capture-manifest.json",
    `${JSON.stringify(manifest, null, 2)}\n`,
  );
  return manifest;
}

function buildTokenArtifacts(cookies, explicitToken = "") {
  const msToken = explicitToken || cookieValue(cookies, "msToken");
  if (!msToken) {
    throw new Error("msToken Cookie is missing; the unsupported fallback token was not exported");
  }
  return {
    "cookie.txt": `${cookieHeader(cookies)}\n`,
    "ms-token.txt": `${msToken}\n`,
  };
}

function buildFullArtifacts(request, requestUrl, cookies, browserState, profileContent) {
  const body = JSON.parse(request.postData || "{}");
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    throw new Error("captured request body is not a JSON object");
  }
  const pairs = publicQuery(requestUrl);
  const query = new URLSearchParams(pairs).toString();
  const queryValues = Object.fromEntries(pairs);
  const deviceId = String(queryValues.device_id || queryValues.tea_uuid || "");
  if (!deviceId) throw new Error("captured query does not contain device_id or tea_uuid");

  const headers = Object.fromEntries(
    Object.entries(request.headers || {}).filter(
      ([key]) => !["cookie", "content-length", "host"].includes(key.toLowerCase()),
    ),
  );
  headers["User-Agent"] = String(browserState.userAgent || "");
  if (!headers["User-Agent"]) throw new Error("unable to capture navigator.userAgent");

  const msToken = String(requestUrl.searchParams.get("msToken") || "")
    || cookieValue(cookies, "msToken");
  if (!msToken) throw new Error("captured request and Cookie jar do not contain msToken");

  const artifacts = {
    "cookie.txt": `${cookieHeader(cookies)}\n`,
    "headers.json": `${JSON.stringify(headers, null, 2)}\n`,
    "request-body.json": `${JSON.stringify(body, null, 2)}\n`,
    "query.txt": `${query}\n`,
    "device-id.txt": `${deviceId}\n`,
    "ms-token.txt": `${msToken}\n`,
  };
  if (profileContent) artifacts["bdms-profile.json"] = profileContent;
  return {
    artifacts,
    metadata: {
      complete: Boolean(profileContent),
      missing_files: profileContent ? [] : ["bdms-profile.json"],
      query_key_count: pairs.length,
      header_count: Object.keys(headers).length,
      cookie_count: cookies.length,
      body_key_count: Object.keys(body).length,
      device_id_source: queryValues.device_id ? "device_id" : "tea_uuid",
      browser_platform: String(browserState.platform || ""),
    },
  };
}

function runSelftest() {
  const options = parseArgs([
    "--mode", "full",
    "--cdp-url", "http://127.0.0.1:9333",
    "--output-dir", "runtime/account-a",
    "--timeout-ms", "5000",
    "--replace",
  ]);
  assert.equal(options.mode, "full");
  assert.equal(options.timeoutMs, 5000);
  const privateDir = fs.mkdtempSync(path.join(os.tmpdir(), "doubao-capture-selftest-"));
  try {
    writePrivateAtomic(privateDir, "replacement.txt", "first\n");
    writePrivateAtomic(privateDir, "replacement.txt", "second\n");
    assert.equal(fs.readFileSync(path.join(privateDir, "replacement.txt"), "utf8"), "second\n");
  } finally {
    fs.rmSync(privateDir, { recursive: true, force: true });
  }
  const url = new URL(
    "https://www.doubao.com/chat/completion?aid=1&device_id=device-test&msToken=secret&a_bogus=signed",
  );
  assert.deepEqual(publicQuery(url), [["aid", "1"], ["device_id", "device-test"]]);
  const cookies = [
    { name: "sessionid", value: "test" },
    { name: "msToken", value: "fixed-token" },
  ];
  assert.equal(buildTokenArtifacts(cookies)["ms-token.txt"], "fixed-token\n");
  const full = buildFullArtifacts(
    {
      postData: JSON.stringify({ client_meta: { bot_id: "test" } }),
      headers: { "content-type": "application/json", cookie: "not-exported-here" },
    },
    url,
    cookies,
    { userAgent: "Fixed-UA", platform: "Test" },
    "{\"browser_name\":\"Chrome\"}\n",
  );
  assert.equal(full.artifacts["device-id.txt"], "device-test\n");
  assert.ok(!full.artifacts["query.txt"].includes("msToken"));
  assert.ok(!full.artifacts["headers.json"].toLowerCase().includes('"cookie"'));
  process.stdout.write("capture_runtime_selftest: ok\n");
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  if (options.selftest) {
    runSelftest();
    return;
  }
  if (typeof WebSocket === "undefined") {
    throw new Error("Node.js with global WebSocket support is required (Node 22 recommended)");
  }

  let profileContent = "";
  if (options.profileFile) {
    profileContent = validateProfile(fs.readFileSync(options.profileFile, "utf8"));
  } else {
    const existingProfile = path.join(options.outputDir, "bdms-profile.json");
    if (fs.existsSync(existingProfile)) {
      profileContent = validateProfile(fs.readFileSync(existingProfile, "utf8"));
    }
  }

  const response = await fetch(`${options.cdpUrl.replace(/\/$/, "")}/json/list`);
  if (!response.ok) throw new Error(`CDP target list returned HTTP ${response.status}`);
  const targets = await response.json();
  const target = targets.find((item) => (
    item.webSocketDebuggerUrl
    && (options.targetId
      ? item.id === options.targetId
      : item.type === "page" && String(item.url || "").includes("doubaowork-chat/chat"))
  ));
  if (!target) throw new Error("DoubaoWork chat target not found");

  const socket = new WebSocket(target.webSocketDebuggerUrl);
  const pending = new Map();
  let nextId = 1;
  let finished = false;
  let timer;
  let tokenCookies = [];
  let tokenProbe = "";

  function call(method, params = {}) {
    const id = nextId++;
    socket.send(JSON.stringify({ id, method, params }));
    return new Promise((resolve, reject) => pending.set(id, { resolve, reject }));
  }

  function finish(code, value) {
    if (finished) return;
    finished = true;
    if (timer) clearTimeout(timer);
    for (const waiter of pending.values()) waiter.reject(new Error("CDP connection closed"));
    pending.clear();
    process.stdout.write(`${JSON.stringify(value)}\n`);
    socket.close();
    setTimeout(() => process.exit(code), 25);
  }

  socket.onmessage = async ({ data }) => {
    let message;
    try { message = JSON.parse(String(data)); } catch { return; }
    if (message.id) {
      const waiter = pending.get(message.id);
      if (!waiter) return;
      pending.delete(message.id);
      if (message.error) waiter.reject(new Error(message.error.message));
      else waiter.resolve(message.result);
      return;
    }
    if (message.method !== "Network.requestWillBeSent") return;
    const request = message.params?.request || {};
    const url = new URL(request.url || "about:blank");
    if (options.mode === "token" && tokenProbe) {
      if (url.searchParams.get("codex_runtime_capture") !== tokenProbe) return;
      const token = String(url.searchParams.get("msToken") || "");
      if (!token) return;
      try {
        const artifacts = buildTokenArtifacts(tokenCookies, token);
        commitArtifacts(options, artifacts, {
          complete: true,
          cookie_count: tokenCookies.length,
          token_source: "signed_probe",
        });
        finish(0, {
          ok: true,
          mode: options.mode,
          outputDir: options.outputDir,
          files: Object.keys(artifacts).sort(),
          cookieCount: tokenCookies.length,
          tokenSource: "signed_probe",
        });
      } catch (error) {
        finish(2, { ok: false, mode: options.mode, error: String(error.message || error) });
      }
      return;
    }
    if (options.mode !== "full" || finished) return;
    if (url.pathname !== "/chat/completion" || request.method !== "POST") return;

    try {
      if (!request.postData) {
        const result = await call("Network.getRequestPostData", {
          requestId: message.params.requestId,
        });
        request.postData = result.postData;
      }
      const cookieResult = await call("Network.getCookies", {
        urls: ["https://www.doubao.com/"],
      });
      const browserResult = await call("Runtime.evaluate", {
        expression: "({userAgent:navigator.userAgent,platform:navigator.platform})",
        returnByValue: true,
      });
      const { artifacts, metadata } = buildFullArtifacts(
        request,
        url,
        cookieResult.cookies || [],
        browserResult.result?.value || {},
        profileContent,
      );
      const manifest = commitArtifacts(options, artifacts, metadata);
      finish(0, {
        ok: true,
        mode: options.mode,
        outputDir: options.outputDir,
        complete: manifest.complete,
        files: Object.keys(artifacts).sort(),
        missingFiles: manifest.missing_files,
        cookieCount: metadata.cookie_count,
        queryKeyCount: metadata.query_key_count,
      });
    } catch (error) {
      finish(2, { ok: false, mode: options.mode, error: String(error.message || error) });
    }
  };

  await new Promise((resolve, reject) => {
    socket.onopen = resolve;
    socket.onerror = () => reject(new Error("CDP WebSocket connection failed"));
  });
  await call("Network.enable", { maxPostDataSize: 10485760 });

  if (options.mode === "token") {
    try {
      const cookieResult = await call("Network.getCookies", {
        urls: ["https://www.doubao.com/"],
      });
      tokenCookies = cookieResult.cookies || [];
      const cookieToken = cookieValue(tokenCookies, "msToken");
      if (cookieToken) {
        const artifacts = buildTokenArtifacts(tokenCookies);
        commitArtifacts(options, artifacts, {
          complete: true,
          cookie_count: tokenCookies.length,
          token_source: "cookie",
        });
        finish(0, {
          ok: true,
          mode: options.mode,
          outputDir: options.outputDir,
          files: Object.keys(artifacts).sort(),
          cookieCount: tokenCookies.length,
          tokenSource: "cookie",
        });
        return;
      }

      tokenProbe = `${Date.now()}-${Math.random().toString(16).slice(2)}`;
      timer = setTimeout(
        () => finish(3, {
          ok: false,
          mode: options.mode,
          error: "Timed out waiting for signed msToken probe",
        }),
        options.timeoutMs,
      );
      process.stdout.write(`${JSON.stringify({
        ready: true,
        mode: options.mode,
        outputDir: options.outputDir,
        tokenSource: "signed_probe",
      })}\n`);
      const probeUrl = `https://www.doubao.com/alice/user/config/pull?codex_runtime_capture=${encodeURIComponent(tokenProbe)}`;
      await call("Runtime.evaluate", {
        expression: `void fetch(${JSON.stringify(probeUrl)}, {method:"POST",credentials:"include",headers:{"Content-Type":"application/json"},body:"{}"}).catch(()=>{}); true`,
        returnByValue: true,
      });
    } catch (error) {
      finish(2, { ok: false, mode: options.mode, error: String(error.message || error) });
    }
    return;
  }

  process.stdout.write(`${JSON.stringify({
    ready: true,
    mode: options.mode,
    outputDir: options.outputDir,
    action: "send one ordinary message in this DoubaoWork account",
  })}\n`);
  timer = setTimeout(
    () => finish(3, { ok: false, mode: options.mode, error: "Timed out waiting for /chat/completion" }),
    options.timeoutMs,
  );
}

main().catch((error) => {
  process.stderr.write(`${JSON.stringify({ ok: false, error: String(error.message || error) })}\n`);
  process.exit(2);
});
