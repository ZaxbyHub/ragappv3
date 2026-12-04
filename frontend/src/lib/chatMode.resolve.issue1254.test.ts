// frontend/src/lib/chatMode.resolve.issue1254.test.ts
// Review F-009 (PR #1263): the "health known?" / "server default" rule used
// to be written twice — once in Composer.tsx, once in useSendMessage.ts —
// and both now call resolveChatModeInputs. This parity test enumerates every
// input state and checks the shared helper against BOTH pre-refactor
// formulas (copied verbatim below), so the refactor is behaviour-identical
// for the highlight, the titles' inputs and the request payload.
import { describe, expect, it } from "vitest";
import {
  computeEffectiveChatMode,
  isLlmHealthKnown,
  resolveChatModeInputs,
  type ChatMode,
} from "./chatMode";

const MODES: Array<ChatMode | null | undefined> = ["instant", "thinking", null, undefined];
const BOOLS = [true, false];

// Pre-refactor Composer.tsx (0bd88f4 lines 260-278).
function composerBefore(
  stored: ChatMode | null | undefined,
  defaultChatMode: ChatMode | null | undefined,
  lastCheckedAt: number | null,
  thinkingProbe: boolean,
  instantProbe: boolean,
) {
  const healthUnknown = lastCheckedAt === null;
  const thinkingHealthy = healthUnknown || thinkingProbe;
  const instantHealthy = healthUnknown || instantProbe;
  const effective = computeEffectiveChatMode({
    stored,
    defaultMode: defaultChatMode,
    thinkingHealthy,
    instantHealthy,
  });
  const desired: ChatMode = stored ?? defaultChatMode ?? "thinking";
  const serverDefaultMode: ChatMode = defaultChatMode ?? "thinking";
  return { thinkingHealthy, instantHealthy, effective, desired, serverDefaultMode };
}

// Pre-refactor useSendMessage.ts (0bd88f4 lines 557-564).
function sendBefore(
  stored: ChatMode | null | undefined,
  defaultMode: ChatMode | null | undefined,
  health: { lastCheckedAt: number | null; thinking: boolean; instant: boolean },
) {
  const healthKnown = health.lastCheckedAt !== null;
  return computeEffectiveChatMode({
    stored,
    defaultMode,
    thinkingHealthy: healthKnown ? health.thinking : true,
    instantHealthy: healthKnown ? health.instant : true,
  });
}

describe("resolveChatModeInputs parity (review F-009)", () => {
  it("matches both pre-refactor formulas for every input state", () => {
    let cases = 0;
    for (const stored of MODES) {
      for (const serverDefault of MODES) {
        for (const lastCheckedAt of [null, 1_700_000_000_000]) {
          for (const thinking of BOOLS) {
            for (const instant of BOOLS) {
              const health = { lastCheckedAt, thinking, instant };
              const resolved = resolveChatModeInputs({
                stored,
                serverDefault,
                healthKnown: isLlmHealthKnown(health),
                thinkingProbe: thinking,
                instantProbe: instant,
              });
              const before = composerBefore(stored, serverDefault, lastCheckedAt, thinking, instant);
              const label = JSON.stringify({ stored, serverDefault, lastCheckedAt, thinking, instant });
              expect(resolved.thinkingHealthy, label).toBe(before.thinkingHealthy);
              expect(resolved.instantHealthy, label).toBe(before.instantHealthy);
              expect(resolved.desired, label).toBe(before.desired);
              expect(resolved.serverDefaultMode, label).toBe(before.serverDefaultMode);
              expect(resolved.serverDefaultKnown, label).toBe(serverDefault !== undefined);
              const effective = computeEffectiveChatMode(resolved);
              expect(effective, label).toBe(before.effective);
              expect(effective, label).toBe(sendBefore(stored, serverDefault, health));
              cases += 1;
            }
          }
        }
      }
    }
    expect(cases).toBe(4 * 4 * 2 * 2 * 2);
  });

  it("an unknown health state applies no fallback; a known-down mode falls back", () => {
    const base = { stored: null, serverDefault: "instant" as const, thinkingProbe: true, instantProbe: false };
    expect(computeEffectiveChatMode(resolveChatModeInputs({ ...base, healthKnown: false }))).toBe("instant");
    expect(computeEffectiveChatMode(resolveChatModeInputs({ ...base, healthKnown: true }))).toBe("thinking");
  });
});
