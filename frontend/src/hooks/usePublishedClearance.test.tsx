// frontend/src/hooks/usePublishedClearance.test.tsx
//
// Issue #1256 (F-007): the shared clearance publisher (Composer,
// DocumentTable) skips unchanged writes and ends its post-mount settle loop
// while the element is hidden. jsdom has no layout, so the element's rect is
// stubbed and requestAnimationFrame is driven by hand; the real geometry is
// covered by e2e/ui-layout.geometry.spec.ts.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useRef } from "react";
import { render } from "@testing-library/react";
import { usePublishedClearance, type PublishedClearanceOptions } from "./usePublishedClearance";

const VAR = "--test-clearance";
let top = 600;
let height = 180;
let frames: FrameRequestCallback[] = [];

function Probe({ options }: { options: PublishedClearanceOptions }) {
  const ref = useRef<HTMLDivElement>(null);
  usePublishedClearance(ref, VAR, options);
  return <div ref={ref} data-testid="target" />;
}

/** Run queued animation frames one at a time; returns how many ran. */
function runFrames(max: number): number {
  let ran = 0;
  while (frames.length > 0 && ran < max) {
    const next = frames.shift() as FrameRequestCallback;
    next(0);
    ran += 1;
  }
  return ran;
}

describe("usePublishedClearance (issue #1256 F-007)", () => {
  beforeEach(() => {
    top = 600;
    height = 180;
    frames = [];
    Object.defineProperty(window, "innerHeight", { configurable: true, value: 900 });
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
      frames.push(cb);
      return frames.length;
    });
    vi.stubGlobal("cancelAnimationFrame", () => {});
    // Frozen clock: only the stable-frame rule can end the settle loop.
    vi.spyOn(performance, "now").mockReturnValue(0);
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      function (this: HTMLElement) {
        const isTarget = this.dataset.testid === "target";
        const t = isTarget ? top : 0;
        const h = isTarget ? height : 0;
        return {
          top: t,
          bottom: t + h,
          height: h,
          left: 0,
          right: 0,
          width: 0,
          x: 0,
          y: t,
          toJSON: () => ({}),
        } as DOMRect;
      },
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    document.documentElement.style.removeProperty(VAR);
  });

  it("writes an unchanged value once, however many frames re-measure it", () => {
    const setProperty = vi.spyOn(CSSStyleDeclaration.prototype, "setProperty");
    render(<Probe options={{ observe: "nearest-main" }} />);
    expect(document.documentElement.style.getPropertyValue(VAR)).toBe("308px");

    const ran = runFrames(50);
    // The settle loop ends after 10 stable frames.
    expect(ran).toBeLessThanOrEqual(11);
    expect(frames).toHaveLength(0);
    const writes = setProperty.mock.calls.filter(([name]) => name === VAR);
    expect(writes).toEqual([[VAR, "308px"]]);

    // A real change is still written.
    top = 500;
    window.dispatchEvent(new Event("resize"));
    expect(document.documentElement.style.getPropertyValue(VAR)).toBe("408px");
    expect(setProperty.mock.calls.filter(([name]) => name === VAR)).toHaveLength(2);
  });

  it("removes the property while the element is hidden and ends the settle loop", () => {
    height = 0;
    const removeProperty = vi.spyOn(CSSStyleDeclaration.prototype, "removeProperty");
    const view = render(
      <Probe options={{ observe: "ancestors-to-scroller", scrollCompensation: true, removeWhenHidden: true }} />,
    );
    expect(document.documentElement.style.getPropertyValue(VAR)).toBe("");

    // Hidden frames count as stable: the loop ends after 10 frames instead
    // of running until its 2s cap (the clock is frozen here, so a loop that
    // never sees a stable frame would never end).
    const ran = runFrames(50);
    expect(ran).toBeLessThanOrEqual(11);
    expect(frames).toHaveLength(0);
    // Nothing was ever published, so nothing is removed per frame.
    expect(removeProperty.mock.calls.filter(([name]) => name === VAR)).toHaveLength(0);

    view.unmount();
    expect(document.documentElement.style.getPropertyValue(VAR)).toBe("");
  });
});
