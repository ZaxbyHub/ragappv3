import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { once } from "node:events";
import { unlink, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";

const e2e = fileURLToPath(new URL(".", import.meta.url));
let healthRequests = 0;
const makeListener = () => createServer((_request, response) => {
  response.writeHead(200, { "Content-Type": "application/json" });
  response.end('{"status":"ok"}');
});
const start = async (server, port) => {
  server.listen(port, "127.0.0.1");
  await once(server, "listening");
};
const close = (server) => new Promise((resolve, reject) => {
  server.close((error) => error ? reject(error) : resolve());
  server.closeAllConnections();
});

const stub = makeListener();
stub.on("request", (request) => {
  if (request.url === "/api/health") healthRequests += 1;
});
const preview = makeListener();
const spec = "stub-port-probe.spec.ts";
const specPath = new URL(spec, import.meta.url);
const env = { ...process.env };
delete env.CI;
delete env.E2E_STUB_PORT;
const marker = "STUB_PORT_PROBE_EXECUTED";
let specCreated = false;

try {
  await start(stub, 9090);
  await start(preview, 4173);
  await writeFile(specPath, `import { test } from "@playwright/test";\ntest("startup probe", () => console.log("${marker}"));\n`, { flag: "wx" });
  specCreated = true;
  const child = spawn(process.execPath, ["node_modules/@playwright/test/cli.js", "test", "--config=playwright.config.ts", spec, "--reporter=line"], {
    cwd: e2e, env, stdio: ["ignore", "pipe", "pipe"], windowsHide: true,
  });
  let output = "";
  let exceeded = false;
  const consume = (chunk) => {
    if (output.length + chunk.length > 65_536) {
      exceeded = true;
      child.kill();
      return;
    }
    output += chunk;
  };
  child.stdout.on("data", consume);
  child.stderr.on("data", consume);
  const timeout = setTimeout(() => child.kill(), 15_000);
  let result;
  try {
    result = await once(child, "close");
  } finally {
    clearTimeout(timeout);
  }
  assert.ok(!exceeded, "Playwright output exceeded the limit");
  assert.equal(result[1], null, output);
  if (result[0] === 0 && output.includes(marker)) {
    assert.ok(healthRequests > 0, "The baseline marker ran without consulting the fake stub");
    assert.fail("Playwright reused the unrelated listener and executed the spec");
  }
  assert.equal(result[0], 1, output);
  assert.match(output, /9090.*E2E_STUB_PORT/, output);
  assert.doesNotMatch(output, new RegExp(marker), output);
  assert.equal(healthRequests, 0);
  console.log("Playwright stopped on the occupied stub port before executing the spec");
} finally {
  await Promise.all([
    ...(specCreated ? [unlink(specPath)] : []),
    ...[stub, preview].filter((server) => server.listening).map(close),
  ]);
}
