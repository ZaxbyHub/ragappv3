// Guard: the org-managed portal in front of production rejects native PATCH
// and also rejects any POST carrying an `X-HTTP-Method-Override: PATCH`
// header (HTML 403 before the request reaches the app). The backend exposes a
// plain POST route on the same path as every PATCH route, so frontend source
// must never put either shape on the wire.
import { describe, it, expect } from "vitest";
import { readFileSync, readdirSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SRC_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");

const FORBIDDEN: { label: string; pattern: RegExp }[] = [
  { label: "X-HTTP-Method-Override header", pattern: /X-HTTP-Method-Override/i },
  { label: "withMethodOverride helper", pattern: /withMethodOverride/ },
  { label: "apiClient.patch(", pattern: /\bapiClient\s*\.\s*patch\s*\(/ },
  { label: "authClient.patch(", pattern: /\bauthClient\s*\.\s*patch\s*\(/ },
  { label: ".patch<...> axios call", pattern: /\.patch\s*</ },
  { label: ".patch( call on any receiver", pattern: /\.\s*patch\s*[(<]/ },
  { label: '["patch"] access', pattern: /\[\s*["'`]patch["'`]\s*\]/i },
  { label: 'method: "PATCH" (fetch/axios.request)', pattern: /method\s*:\s*["'`]PATCH["'`]/i },
];

function isTestFile(file: string): boolean {
  return /\.(test|spec)\.[tj]sx?$/.test(file) || file.split(path.sep).includes("__tests__");
}

function collectSourceFiles(dir: string, out: string[] = []): string[] {
  for (const entry of readdirSync(dir)) {
    const full = path.join(dir, entry);
    if (statSync(full).isDirectory()) {
      if (entry === "node_modules" || entry === "tests" || entry === "__tests__") continue;
      collectSourceFiles(full, out);
    } else if (/\.tsx?$/.test(entry) && !entry.endsWith(".d.ts") && !isTestFile(full)) {
      out.push(full);
    }
  }
  return out;
}

function findViolations(source: string): string[] {
  return FORBIDDEN.filter(({ pattern }) => pattern.test(source)).map(({ label }) => label);
}

describe("no PATCH / method override on the wire", () => {
  it("scanner flags synthetic offending source (self-check)", () => {
    expect(findViolations('headers: { "X-HTTP-Method-Override": "PATCH" }')).toContain(
      "X-HTTP-Method-Override header",
    );
    expect(findViolations("apiClient.post(u, d, withMethodOverride())")).toContain("withMethodOverride helper");
    expect(findViolations("await apiClient.patch(`/x`, body)")).toContain("apiClient.patch(");
    expect(findViolations("await authClient.patch('/auth/me', b)")).toContain("authClient.patch(");
    expect(findViolations("client.patch<User>('/x', b)")).toContain(".patch<...> axios call");
    expect(findViolations("fetch(url, { method: 'PATCH', body })")).toContain('method: "PATCH" (fetch/axios.request)');
    expect(findViolations("await c.patch('/x', b)")).toContain(".patch( call on any receiver");
    expect(findViolations("axios.patch('/x', b)")).toContain(".patch( call on any receiver");
    expect(findViolations("instance\n  .patch(url, b)")).toContain(".patch( call on any receiver");
    expect(findViolations("x['patch']('/x', b)")).toContain('["patch"] access');
    expect(findViolations('x["PATCH"](u)')).toContain('["patch"] access');
    expect(findViolations("const next = { ...patch, id }")).toEqual([]);
    expect(findViolations("await apiClient.post('/x', body)")).toEqual([]);
  });

  it("scans a non-trivial set of source files", () => {
    const files = collectSourceFiles(SRC_ROOT);
    expect(files.length).toBeGreaterThan(50);
    expect(files.some((f) => f.endsWith(path.join("lib", "api", "core.ts")))).toBe(true);
  });

  it("no non-test frontend source sends PATCH or the method-override header", () => {
    const offenders: string[] = [];
    for (const file of collectSourceFiles(SRC_ROOT)) {
      const hits = findViolations(readFileSync(file, "utf-8"));
      if (hits.length) offenders.push(`${path.relative(SRC_ROOT, file)}: ${hits.join(", ")}`);
    }
    expect(offenders).toEqual([]);
  });
});
