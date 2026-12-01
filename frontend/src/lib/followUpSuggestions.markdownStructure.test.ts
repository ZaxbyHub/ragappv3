// frontend/src/lib/followUpSuggestions.markdownStructure.test.ts
// Issue #1254 (U-02): follow-up chips are derived from the answer's FIRST
// content line with its block markers removed. Before the fix the whole
// answer was whitespace-collapsed, so a leading heading fused with the next
// line ("...Coolant service interval The standard?") and list markers
// survived ("...around - Default: 500 h - 7-series: 400 h?").
import { describe, expect, it } from "vitest";
import { deriveFollowUps } from "./followUpSuggestions";

const LIST_MARKER = /(^|\s)[-*+](\s|$)|(^|\s)\d+[.)]\s/;

describe("deriveFollowUps markdown structure (issue #1254)", () => {
  it("a leading heading is the topic and is not merged with the next line", () => {
    const suggestions = deriveFollowUps(
      "## Coolant service interval\nThe standard interval is 500 hours [S1].",
      []
    );
    expect(suggestions[0]).toBe("What are the key risks around Coolant service interval?");
  });

  it("list markers never reach a suggestion", () => {
    const bulleted = deriveFollowUps("- Default: 500 h [S1]\n- 7-series: 400 h [S3]", []);
    const numbered = deriveFollowUps("1. Default: 500 h\n2. 7-series: 400 h", []);
    // Non-vacuous: both answers still yield suggestions.
    expect(bulleted.length).toBeGreaterThan(0);
    expect(numbered.length).toBeGreaterThan(0);
    for (const suggestion of [...bulleted, ...numbered]) {
      expect(suggestion).not.toMatch(LIST_MARKER);
    }
  });

  it("code fences, thematic breaks and table rows never become the topic", () => {
    for (const answer of [
      "```python\ndef foo(): pass\n```\nCoolant service interval is 500 h.",
      "---\nCoolant service interval is 500 h.",
      "| Col | Col2 |\n| --- | --- |\nCoolant service interval is 500 h.",
    ]) {
      const [first] = deriveFollowUps(answer, []);
      expect(first, answer).toBe("What are the key risks around Coolant service interval is 500 h?");
    }
  });
});
