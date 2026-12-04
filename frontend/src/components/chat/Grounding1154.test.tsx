import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { CitationConfidence } from "./CitationConfidence";
import { getRelevanceLabel } from "@/lib/relevance";

describe("evidence support labels", () => {
  it("uses neutral colors for weak relevance", () => {
    expect(getRelevanceLabel(0.9, "distance")?.color).not.toContain("destructive");
    expect(getRelevanceLabel(0.05, "rerank")?.color).not.toContain("destructive");
  });

  it("shows the support level in text without a red low indicator", () => {
    render(<CitationConfidence score={0.1} />);
    expect(screen.getByText(/low/i)).toBeTruthy();
    expect(screen.getByRole("img")).toHaveClass("bg-muted-foreground");
  });
});
