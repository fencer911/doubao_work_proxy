// Offline CDP server: exercises the real HTTP/WebSocket CLI using fixture data.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import vm from "node:vm";

const source = "function K(r,e,n,o){var i,u,a,s,c,f,l,h,p=-1,v=[],d=[];function y(){for(;;){var r=i[f++];}}}";
const X = Array.from({ length: 623 }, () => [{}]), G = new WeakMap();
const helper = (id, value) => { const fn = () => value; G.set(fn, [X[id]]); return fn; };
const level2 = [], level1 = [level2, null, "SYNTHETIC_PROFILE_SALT", 123, 7, { name: "Chrome" }];
level2[0] = helper(622, [1, 2, 3, 4, 5]); level2[4] = helper(580, 17);
level2[5] = { track: { mode: 0 } }; level2[6] = helper(274, 19); level2[8] = helper(150, "unused");
const context = { s: [level1], X, G, navigator: { platform: "Win32" }, window: {
  innerWidth: 1000, innerHeight: 700, outerWidth: 1000, outerHeight: 730,
  screen: { availWidth: 1920, availHeight: 1040, width: 1920, height: 1080 },
} };
const directory = fs.mkdtempSync(path.join(os.tmpdir(), "profile-cdp-test-"));
let scenario = "success", methods = [];
const sockets = new Set();
function send(socket, value, opcode = 1) {
  const payload = Buffer.from(typeof value === "string" ? value : JSON.stringify(value));
  const header = Buffer.alloc(payload.length < 126 ? 2 : 4);
  header[0] = 0x80 | opcode;
  header[1] = payload.length < 126 ? payload.length : 126;
  if (header.length === 4) header.writeUInt16BE(payload.length, 2);
  socket.write(Buffer.concat([header, payload]));
}
const server = http.createServer((request, response) => {
  assert.equal(request.url, "/json/list");
  response.setHeader("Content-Type", "application/json");
  response.end(JSON.stringify([{ type: "page", id: "fixture", url: "doubaowork://doubaowork-chat/chat",
    webSocketDebuggerUrl: `ws://127.0.0.1:${server.address().port}/devtools/page/fixture` }]));
});
server.on("upgrade", (request, socket) => {
  const accept = createHash("sha1").update(request.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
  socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
  sockets.add(socket); socket.on("close", () => sockets.delete(socket));
  let buffer = Buffer.alloc(0);
  socket.on("data", chunk => {
    buffer = Buffer.concat([buffer, chunk]);
    while (buffer.length >= 2) {
      const opcode = buffer[0] & 15, masked = !!(buffer[1] & 128);
      let size = buffer[1] & 127, offset = 2;
      if (size === 126) { if (buffer.length < 4) return; size = buffer.readUInt16BE(2); offset = 4; }
      if (size === 127) { if (buffer.length < 10) return; size = Number(buffer.readBigUInt64BE(2)); offset = 10; }
      const mask = masked ? buffer.subarray(offset, offset + 4) : null;
      if (masked) offset += 4;
      if (buffer.length < offset + size) return;
      const body = Buffer.from(buffer.subarray(offset, offset + size));
      if (masked) for (let index = 0; index < body.length; index++) body[index] ^= mask[index % 4];
      buffer = buffer.subarray(offset + size);
      if (opcode === 8) { socket.end(Buffer.from([0x88, 0])); return; }
      if (opcode === 9) { send(socket, body.toString(), 10); continue; }
      if (opcode !== 1) continue;
      const { id, method, params } = JSON.parse(body.toString());
      methods.push(method);
      let result = {};
      if (method === "Debugger.enable") send(socket, { method: "Debugger.scriptParsed", params: { scriptId: "sdk", url: "doubaowork://app/bdms-sdk.js" } });
      if (method === "Debugger.getScriptSource") result = { scriptSource: scenario === "unsupported" ? "changed SDK" : source };
      if (method === "Debugger.setBreakpoint") result = { breakpointId: "owned", actualLocation: params.location };
      if (method === "Runtime.evaluate" && scenario === "success") {
        assert.ok(params.expression.includes("/alice/user/config/pull"));
        send(socket, { method: "Debugger.paused", params: { hitBreakpoints: ["owned"],
          callFrames: [{ functionName: "K", callFrameId: "frame", location: { scriptId: "sdk" } }] } });
      }
      if (method === "Debugger.evaluateOnCallFrame") result = { result: { value: vm.runInNewContext(params.expression, context) } };
      send(socket, { id, result });
    }
  });
});
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
try {
  for (scenario of ["success", "timeout", "unsupported"]) {
    methods = [];
    const output = path.join(directory, "中文 output", scenario);
    const child = spawn(process.execPath, [path.join(import.meta.dirname, "capture-profile.mjs"),
      "--cdp-url", `http://127.0.0.1:${server.address().port}`, "--output-dir", output,
      "--target-id", "fixture", "--timeout-ms", "1000"]);
    let stdout = "", stderr = "";
    child.stdout.on("data", chunk => { stdout += chunk; });
    child.stderr.on("data", chunk => { stderr += chunk; });
    const code = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => { child.kill(); reject(new Error("fixture child timeout")); }, 10000);
      child.on("exit", exit => { clearTimeout(timer); resolve(exit); });
      child.on("error", reject);
    });
    assert.ok(methods.includes("Debugger.disable"));
    assert.ok(!stdout.includes("SYNTHETIC_PROFILE_SALT"));
    if (scenario === "success") {
      assert.equal(code, 0, stderr);
      assert.equal(JSON.parse(stdout).source, "current_client");
      const profile = JSON.parse(fs.readFileSync(path.join(output, "bdms-profile.json"), "utf8"));
      assert.equal(profile.salt, "SYNTHETIC_PROFILE_SALT");
      assert.equal(profile.environment.platform, "Win32");
      assert.equal(JSON.parse(fs.readFileSync(path.join(output, "profile-capture-manifest.json"))).source, "current_client");
      assert.ok(methods.includes("Debugger.removeBreakpoint") && methods.includes("Debugger.resume"));
    } else {
      assert.equal(code, 2);
      assert.ok(!fs.existsSync(path.join(output, "bdms-profile.json")));
      assert.equal(JSON.parse(stderr).error, scenario === "timeout" ? "PROFILE_CAPTURE_TIMEOUT" : "PROFILE_SDK_UNSUPPORTED");
      if (scenario === "timeout") assert.ok(methods.includes("Debugger.removeBreakpoint"));
    }
  }
  assert.equal(level1[3], 123); assert.equal(level1[4], 7);
  console.log("capture_profile_cdp_test: ok (real HTTP/WebSocket CLI, UTF-8 output, private profile, timeout, unsupported SDK, cleanup)");
} finally {
  for (const socket of sockets) socket.destroy();
  await new Promise(resolve => server.close(resolve));
  fs.rmSync(directory, { recursive: true, force: true });
}
