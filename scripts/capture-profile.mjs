#!/usr/bin/env node
// Read the signing context of the current client through its local CDP port.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import vm from "node:vm";

const failure = code => new Error(code);

export function locateVmEntry(source) {
  // Match the recovered VM shape, then derive the location from this build.
  // A changed VM fails explicitly instead of using the previous fixed offset.
  const wrapper = /function K\s*\(r\s*,\s*e\s*,\s*n\s*,\s*o\)\s*\{\s*var i\s*,\s*u\s*,\s*a\s*,\s*s\s*,\s*c\s*,\s*f\s*,\s*l\s*,\s*h\s*,\s*p\s*=\s*-1/.exec(source);
  if (!wrapper) throw failure("PROFILE_SDK_UNSUPPORTED");
  const loop = /function y\s*\(\)\s*\{\s*for\s*\(\s*;\s*;\s*\)\s*\{\s*(var r\s*=\s*i\s*\[\s*f\+\+\s*\])/.exec(source.slice(wrapper.index));
  if (!loop || loop.index > 4000) throw failure("PROFILE_SDK_UNSUPPORTED");
  const offset = wrapper.index + loop.index + loop[0].lastIndexOf(loop[1]);
  const prefix = source.slice(0, offset).split("\n");
  return { lineNumber: prefix.length - 1, columnNumber: prefix.at(-1).length };
}

export const PROFILE_EXPRESSION = String.raw`(() => {
  const level1 = s[0], level2 = level1 && level1[0];
  const expected = [[level2 && level2[8],150], [level2 && level2[6],274],
    [level2 && level2[4],580], [level2 && level2[0],622]];
  if (!expected.every(([fn,id]) => {
    const record = typeof fn === "function" ? G.get(fn) : undefined;
    return record && X.indexOf(record[0]) === id;
  })) throw new Error("PROFILE_HELPERS_UNSUPPORTED");
  const config = level2[5];
  const trackMode = config && config.track ? config.track.mode : 0;
  const own = navigator.pemrissions;
  const proto = Object.getPrototypeOf(navigator)?.pemrissions;
  const ownDescriptor = own && Object.getOwnPropertyDescriptor(own,"microphone");
  const protoDescriptor = proto && Object.getOwnPropertyDescriptor(proto,"microphone");
  const wheelDescriptor = window.onwheelx && Object.getOwnPropertyDescriptor(window.onwheelx,"_Ax");
  return {
    salt: level1[2],
    browser_name: level1[5] && level1[5].name,
    state_word: level2[4](),
    signal_word: trackMode !== 0 ? 0 : level2[6](),
    integrity: Array.from(level2[0]()),
    tamper_byte: window.onwheelx && window.onwheelx._Ax
      ? (wheelDescriptor && wheelDescriptor.writable === false ? 3 : 12) : 11,
    permissions: {
      own_granted: !!own && own.microphone === "granted",
      own_readonly: !!ownDescriptor && ownDescriptor.writable === false,
      proto_granted: !!proto && proto.microphone === "grnated",
      proto_readonly: !!protoDescriptor && protoDescriptor.writable === false
    },
    environment: {
      innerWidth: window.innerWidth >> 0, innerHeight: window.innerHeight >> 0,
      outerWidth: window.outerWidth >> 0, outerHeight: window.outerHeight >> 0,
      availWidth: window.screen.availWidth >> 0, availHeight: window.screen.availHeight >> 0,
      sizeWidth: window.screen.width >> 0, sizeHeight: window.screen.height >> 0,
      platform: navigator.platform
    }
  };
})()`;

export function validateSigningProfile(value) {
  const object = item => item && typeof item === "object" && !Array.isArray(item);
  const integer = item => Number.isSafeInteger(item);
  if (!object(value) || typeof value.salt !== "string" || !value.salt.length
    || typeof value.browser_name !== "string" || !value.browser_name.length
    || !integer(value.state_word) || !integer(value.signal_word)
    || ![3, 11, 12].includes(value.tamper_byte)
    || !Array.isArray(value.integrity) || value.integrity.length !== 5
    || !value.integrity.every(integer)
    || !object(value.permissions) || !object(value.environment)) {
    throw failure("PROFILE_CONTEXT_INVALID");
  }
  for (const key of ["own_granted", "own_readonly", "proto_granted", "proto_readonly"]) {
    if (typeof value.permissions[key] !== "boolean") throw failure("PROFILE_CONTEXT_INVALID");
  }
  const keys = ["innerWidth", "innerHeight", "outerWidth", "outerHeight", "availWidth",
    "availHeight", "sizeWidth", "sizeHeight", "platform"];
  if (JSON.stringify(Object.keys(value.environment)) !== JSON.stringify(keys)
    || !keys.slice(0, -1).every(key => integer(value.environment[key]))
    || typeof value.environment.platform !== "string" || !value.environment.platform.length) {
    throw failure("PROFILE_CONTEXT_INVALID");
  }
  return value;
}

// A session owns only the breakpoint it installs; all exit paths remove it.
export async function collectFromSession(session, timeoutMs) {
  let breakpointId, scriptId, paused = false, debuggerEnabled = false;
  let resolveProfile, rejectProfile;
  const captured = new Promise((resolve, reject) => { resolveProfile = resolve; rejectProfile = reject; });
  // Install the rejection handler before any awaited setup work.
  captured.catch(() => {});
  const scripts = new Map();
  let pauseWork = Promise.resolve();
  const timer = setTimeout(() => rejectProfile(failure("PROFILE_CAPTURE_TIMEOUT")), timeoutMs);
  async function handlePause(params) {
    if (!breakpointId || !params.hitBreakpoints?.includes(breakpointId)) {
      rejectProfile(failure("PROFILE_CLIENT_ALREADY_PAUSED"));
      return;
    }
    paused = true;
    try {
      const frame = params.callFrames?.find(item => item.functionName === "K"
        && item.location?.scriptId === scriptId);
      if (!frame) throw failure("PROFILE_HELPERS_UNSUPPORTED");
      const response = await session.call("Debugger.evaluateOnCallFrame", {
        callFrameId: frame.callFrameId, expression: PROFILE_EXPRESSION,
        silent: true, returnByValue: true,
      });
      if (response.exceptionDetails) throw failure("PROFILE_HELPERS_UNSUPPORTED");
      const profile = validateSigningProfile(response.result?.value);
      await session.call("Debugger.removeBreakpoint", { breakpointId });
      breakpointId = null;
      await session.call("Debugger.resume");
      paused = false;
      resolveProfile(profile);
    } catch (error) {
      rejectProfile(error);
    }
  }
  session.onEvent = message => {
    if (message.method === "Debugger.scriptParsed" && /bdms-sdk[^/]*\.js(?:[?#]|$)/.test(message.params?.url || "")) {
      scripts.set(message.params.scriptId, message.params.url);
    } else if (message.method === "Debugger.paused") {
      pauseWork = pauseWork.then(() => handlePause(message.params)).catch(rejectProfile);
    }
  };
  try {
    await session.call("Runtime.enable");
    await session.call("Debugger.enable");
    debuggerEnabled = true;
    let source;
    for (const id of scripts.keys()) {
      const candidate = await session.call("Debugger.getScriptSource", { scriptId: id });
      try { locateVmEntry(candidate.scriptSource); } catch { continue; }
      scriptId = id;
      source = candidate.scriptSource;
      break;
    }
    if (!source) throw failure(scripts.size ? "PROFILE_SDK_UNSUPPORTED" : "PROFILE_SDK_NOT_FOUND");
    const location = { scriptId, ...locateVmEntry(source) };
    const result = await session.call("Debugger.setBreakpoint", {
      location,
      condition: "typeof X !== 'undefined' && X[150] && i === X[150][0] && f === 0",
    });
    breakpointId = result.breakpointId;
    if (!breakpointId) throw failure("PROFILE_BREAKPOINT_FAILED");
    // This configuration read triggers the normal client's signer without
    // sending a chat message or starting a paid generation task.
    const marker = `profile_${Date.now()}`;
    session.call("Runtime.evaluate", {
      expression: `void fetch("https://www.doubao.com/alice/user/config/pull?codex_profile_capture=${marker}", {method:"POST",credentials:"include",headers:{"Content-Type":"application/json"},body:"{}"}).catch(()=>{}); true`,
      returnByValue: true,
    }).catch(() => rejectProfile(failure("PROFILE_TRIGGER_FAILED")));
    const profile = await captured;
    return { profile, sdkSha256: createHash("sha256").update(source).digest("hex") };
  } finally {
    clearTimeout(timer);
    await pauseWork;
    if (breakpointId) await session.call("Debugger.removeBreakpoint", { breakpointId }).catch(() => {});
    if (paused) await session.call("Debugger.resume").catch(() => {});
    if (debuggerEnabled) await session.call("Debugger.disable").catch(() => {});
    session.onEvent = () => {};
  }
}

async function openSession(url, timeoutMs) {
  const socket = new WebSocket(url);
  const pending = new Map();
  let nextId = 0;
  const session = {
    onEvent: () => {},
    call(method, params = {}) {
      const id = ++nextId;
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          pending.delete(id);
          reject(failure("PROFILE_CDP_TIMEOUT"));
        }, Math.min(timeoutMs, 5000));
        pending.set(id, { resolve, reject, timer });
        try { socket.send(JSON.stringify({ id, method, params })); } catch {
          clearTimeout(timer); pending.delete(id); reject(failure("PROFILE_CDP_CLOSED"));
        }
      });
    },
    close() { socket.close(); },
  };
  socket.onmessage = ({ data }) => {
    let message;
    try { message = JSON.parse(String(data)); } catch { return; }
    if (!message.id) { session.onEvent(message); return; }
    const waiter = pending.get(message.id);
    if (!waiter) return;
    pending.delete(message.id); clearTimeout(waiter.timer);
    if (message.error) waiter.reject(failure("PROFILE_CDP_COMMAND_FAILED"));
    else waiter.resolve(message.result);
  };
  socket.onclose = () => {
    for (const { reject, timer } of pending.values()) {
      clearTimeout(timer); reject(failure("PROFILE_CDP_CLOSED"));
    }
    pending.clear();
  };
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => { socket.close(); reject(failure("PROFILE_CDP_TIMEOUT")); }, timeoutMs);
    socket.onopen = () => { clearTimeout(timer); resolve(); };
    socket.onerror = () => { clearTimeout(timer); reject(failure("PROFILE_CDP_CONNECT_FAILED")); };
  });
  return session;
}

async function selftest() {
  const source = "prefix\nfunction K(r,e,n,o){var i,u,a,s,c,f,l,h,p=-1,v=[],d=[];function y(){for(;;){var r=i[f++];}}}";
  assert.deepEqual(locateVmEntry(source), { lineNumber: 1, columnNumber: source.split("\n")[1].indexOf("var r=") });
  assert.throws(() => locateVmEntry("unknown SDK"), /PROFILE_SDK_UNSUPPORTED/);
  const X = Array.from({ length: 623 }, () => [{}]);
  const G = new WeakMap();
  const helper = (id, value) => { const fn = () => value; G.set(fn, [X[id]]); return fn; };
  const level2 = [], level1 = [level2, null, "test-salt", 123, 7, { name: "Chrome" }];
  level2[0] = helper(622, [1, 2, 3, 4, 5]); level2[4] = helper(580, 17);
  level2[5] = { track: { mode: 0 } }; level2[6] = helper(274, 19); level2[8] = helper(150, "unused");
  const proto = { pemrissions: { microphone: "grnated" } }, navigator = Object.create(proto);
  navigator.platform = "Win32"; navigator.pemrissions = {};
  Object.defineProperty(navigator.pemrissions, "microphone", { value: "granted", writable: false });
  const window = { innerWidth: 1000, innerHeight: 700, outerWidth: 1000, outerHeight: 730,
    screen: { availWidth: 1920, availHeight: 1040, width: 1920, height: 1080 } };
  const context = { s: [level1], G, X, navigator, window };
  const profile = validateSigningProfile(JSON.parse(JSON.stringify(vm.runInNewContext(PROFILE_EXPRESSION, context))));
  assert.equal(profile.salt, "test-salt"); assert.equal(profile.state_word, 17);
  assert.equal(profile.signal_word, 19); assert.equal(profile.environment.platform, "Win32");
  assert.equal(profile.permissions.own_readonly, true); assert.equal(profile.permissions.proto_granted, true);
  assert.equal(level1[4], 7); assert.equal(level1[3], 123);
  assert.deepEqual(Object.keys(context), ["s", "G", "X", "navigator", "window"]);
  level2[5].track.mode = 1;
  assert.equal(vm.runInNewContext(PROFILE_EXPRESSION, context).signal_word, 0);
  level2[5].track.mode = 0;
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "capture-profile-test-"));
  try {
    fs.writeFileSync(path.join(directory, "profile.json"), JSON.stringify(profile), { mode: 0o600 });
    assert.equal(JSON.parse(fs.readFileSync(path.join(directory, "profile.json"))).environment.platform, "Win32");
  } finally { fs.rmSync(directory, { recursive: true, force: true }); }
  for (const scenario of ["success", "timeout", "unsupported", "invalid", "foreign-pause"]) {
    const calls = [];
    const session = {
      onEvent() {},
      async call(method, params = {}) {
        calls.push(method);
        if (method === "Debugger.enable") this.onEvent({ method: "Debugger.scriptParsed", params: { scriptId: "sdk", url: "doubaowork://app/bdms-sdk.js" } });
        if (method === "Debugger.getScriptSource") return { scriptSource: scenario === "unsupported" ? "changed SDK" : source };
        if (method === "Debugger.setBreakpoint") return { breakpointId: "owned" };
        if (method === "Runtime.evaluate" && scenario !== "timeout") {
          assert.ok(params.expression.includes("/alice/user/config/pull"));
          queueMicrotask(() => this.onEvent({ method: "Debugger.paused", params: {
            hitBreakpoints: [scenario === "foreign-pause" ? "other" : "owned"],
            callFrames: [{ functionName: "K", callFrameId: "frame", location: { scriptId: "sdk" } }],
          } }));
        }
        if (method === "Debugger.evaluateOnCallFrame") return { result: { value: scenario === "invalid" ? {} : profile } };
        return {};
      },
    };
    if (scenario === "success") assert.deepEqual((await collectFromSession(session, 100)).profile, profile);
    else await assert.rejects(collectFromSession(session, 20), new RegExp({ timeout: "PROFILE_CAPTURE_TIMEOUT", unsupported: "PROFILE_SDK_UNSUPPORTED", invalid: "PROFILE_CONTEXT_INVALID", "foreign-pause": "PROFILE_CLIENT_ALREADY_PAUSED" }[scenario]));
    assert.ok(calls.includes("Debugger.disable"));
    if (scenario !== "unsupported") assert.ok(calls.includes("Debugger.removeBreakpoint"));
    assert.equal(calls.includes("Debugger.resume"), ["success", "invalid"].includes(scenario));
  }
  process.stdout.write("capture_profile_selftest: ok (VM location, measured fields, environment order, success, timeout, unsupported SDK, cleanup)\n");
}

async function main() {
  const args = process.argv.slice(2);
  if (args.length === 1 && args[0] === "--selftest") { await selftest(); return; }
  const options = { cdpUrl: "http://127.0.0.1:9222", targetId: "", timeoutMs: 30000, outputDir: "" };
  const flags = { "--cdp-url": "cdpUrl", "--target-id": "targetId", "--timeout-ms": "timeoutMs", "--output-dir": "outputDir" };
  for (let index = 0; index < args.length; index++) {
    if (!flags[args[index]] || !args[index + 1]) throw failure("PROFILE_ARGUMENT_INVALID");
    const key = flags[args[index]];
    options[key] = key === "timeoutMs" ? Number(args[++index]) : args[++index];
  }
  if (!options.outputDir || !Number.isFinite(options.timeoutMs) || options.timeoutMs < 1000) throw failure("PROFILE_ARGUMENT_INVALID");
  const endpoint = new URL(options.cdpUrl);
  if (!["http:", "https:"].includes(endpoint.protocol) || endpoint.username || endpoint.password) throw failure("PROFILE_ARGUMENT_INVALID");
  if (typeof WebSocket === "undefined") throw failure("PROFILE_REQUIRES_NODE_22");
  const response = await fetch(`${options.cdpUrl.replace(/\/$/, "")}/json/list`, { signal: AbortSignal.timeout(options.timeoutMs) });
  if (!response.ok) throw failure("PROFILE_CDP_TARGETS_FAILED");
  const targets = await response.json();
  const target = targets.find(item => item.webSocketDebuggerUrl && (options.targetId
    ? item.id === options.targetId : item.type === "page" && String(item.url || "").includes("doubaowork-chat/chat")));
  if (!target) throw failure("PROFILE_CHAT_TARGET_NOT_FOUND");
  const session = await openSession(target.webSocketDebuggerUrl, options.timeoutMs);
  let measured;
  try { measured = await collectFromSession(session, options.timeoutMs); }
  finally { session.close(); }
  fs.mkdirSync(options.outputDir, { recursive: true, mode: 0o700 });
  const file = path.join(options.outputDir, "bdms-profile.json");
  if (fs.existsSync(file)) throw failure("PROFILE_OUTPUT_EXISTS");
  const temporary = path.join(options.outputDir, `.profile-${process.pid}.tmp`);
  try {
    fs.writeFileSync(temporary, JSON.stringify(measured.profile, null, 2) + "\n", { flag: "wx", mode: 0o600 });
    fs.renameSync(temporary, file);
  } finally { fs.rmSync(temporary, { force: true }); }
  fs.writeFileSync(path.join(options.outputDir, "profile-capture-manifest.json"), JSON.stringify({
    schema_version: 1, captured_at: new Date().toISOString(), source: "current_client",
    sdk_sha256: measured.sdkSha256,
  }, null, 2) + "\n", { flag: "wx", mode: 0o600 });
  process.stdout.write(JSON.stringify({ ok: true, mode: "profile", complete: true,
    source: "current_client", sdkSha256: measured.sdkSha256, files: ["bdms-profile.json"] }) + "\n");
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  main().catch(error => {
    const code = /^PROFILE_[A-Z_]+$/.test(error.message || "") ? error.message : "PROFILE_CAPTURE_FAILED";
    process.stderr.write(JSON.stringify({ ok: false, mode: "profile", error: code }) + "\n");
    process.exitCode = 2;
  });
}
