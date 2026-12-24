import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:http";
import { fileURLToPath } from "node:url";

const cwd = fileURLToPath(new URL(".", import.meta.url));
const checkMarker = "STUB_PORT_PROBE_EXECUTED";

async function runProbe(port, host) {
  const env = { ...process.env, STUB_PROBE_HOST: host };
  if (port === undefined) delete env.E2E_STUB_PORT;
  else env.E2E_STUB_PORT = String(port);

  const child = spawn(process.execPath, [
    "node_modules/@playwright/test/cli.js", "test",
    "--config=stub-port-probe.config.ts", "--reporter=line",
  ], { cwd, env, stdio: ["ignore", "pipe", "pipe"], windowsHide: true });
  const chunks = [];
  let bytes = 0;
  let exceeded = false;
  let timedOut = false;
  const consume = (chunk) => {
    bytes += chunk.length;
    if (bytes > 65_536) {
      exceeded = true;
      child.kill();
      return;
    }
    chunks.push(chunk);
  };
  child.stdout.on("data", consume);
  child.stderr.on("data", consume);
  const timer = setTimeout(() => {
    timedOut = true;
    child.kill();
  }, 40_000);
  try {
    const [code, signal] = await once(child, "close");
    const output = Buffer.concat(chunks).toString("utf8");
    assert.ok(!exceeded, "Playwright output exceeded 64 KiB");
    assert.ok(!timedOut, `Playwright startup probe exceeded 40 seconds\n${output}`);
    assert.equal(signal, null, output);
    return { code, output };
  } finally {
    clearTimeout(timer);
  }
}

async function withListener(host, port, callback) {
  const server = createServer((_request, response) => {
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end('{"owner":"collision fixture"}');
  });
  server.listen(port, host);
  await once(server, "listening");
  try {
    await callback(server.address().port);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

async function checkCollision(host, port) {
  await withListener(host, port ?? 9090, async (occupiedPort) => {
    const { code, output } = await runProbe(port === undefined ? undefined : occupiedPort, host);
    assert.equal(code, 1, output);
    assert.match(output, new RegExp(`Port ${occupiedPort} is already in use.*E2E_STUB_PORT`), output);
    assert.ok(!output.includes(checkMarker), output);
  });
  console.log(`Playwright stopped before executing the probe on occupied ${host}`);
}

try {
  await checkCollision("127.0.0.1");
} catch (error) {
  if (error.code !== "EADDRINUSE") throw error;
  throw new Error("Free loopback port 9090 before running the default-port probe", { cause: error });
}
let ipv6Available = true;
try {
  await checkCollision("::1", 0);
} catch (error) {
  if (error.code !== "EAFNOSUPPORT" && error.code !== "EADDRNOTAVAIL") throw error;
  ipv6Available = false;
  console.log("IPv6 loopback is unavailable on this runner");
}

const { code: invalidCode, output: invalidOutput } = await runProbe(0, "127.0.0.1");
assert.equal(invalidCode, 1, invalidOutput);
assert.match(invalidOutput, /Set E2E_STUB_PORT to a decimal port from 1 to 65535/, invalidOutput);
assert.ok(!invalidOutput.includes(checkMarker), invalidOutput);

let freePort;
await withListener("127.0.0.1", 0, (port) => { freePort = port; });
const { code, output } = await runProbe(freePort, ipv6Available ? "both" : "127.0.0.1");
assert.equal(code, 0, output);
assert.ok(output.includes(checkMarker), output);
console.log("Playwright waited for the stub and reached its health route on the overridden port");
