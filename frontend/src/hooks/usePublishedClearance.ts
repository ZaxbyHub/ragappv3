// frontend/src/hooks/usePublishedClearance.ts
//
// Issue #1256 (U-01), layout only: publish the distance from the viewport
// bottom to an element's top edge (+8px) as a CSS custom property on
// <html>, so the fixed Activity tray can anchor above that element however
// its position changes. Shared by the chat Composer (`--composer-clearance`)
// and the documents table (`--documents-clearance`); ActivityTray.tsx reads
// both. The property is removed on unmount.
//
// The element can MOVE without resizing, so the value is re-published:
//   - on ResizeObserver callbacks for the element and the ancestors named by
//     `observe` (a padding or content change above it resizes one of them);
//   - on window resize;
//   - on every animation frame after mount until the top has held still for
//     10 frames (max 2s): PageShell animates each route in with a transform
//     that getBoundingClientRect includes but no resize event reports.
// A write is skipped when the value is unchanged, so the settle loop and
// observer callbacks do not touch <html>'s style needlessly.

import { useEffect, type RefObject } from "react";

export interface PublishedClearanceOptions {
  /**
   * Which ancestors to observe for resizes besides the element itself:
   * "nearest-main" — the nearest <main> ancestor (ChatShell pads the chat
   * column while the below-lg evidence sheet is open); "ancestors-to-scroller"
   * — every ancestor up to (excluding) the nearest scroll container (stats,
   * the upload queue or banners appearing above the documents table).
   */
  observe: "nearest-main" | "ancestors-to-scroller";
  /**
   * Measure in the scroll container's unscrolled coordinates (add its
   * scrollTop), so scrolling the page never moves the anchor.
   */
  scrollCompensation?: boolean;
  /**
   * Remove the property while the element has zero height (display:none
   * below md). A hidden frame counts as stable, so the settle loop ends.
   */
  removeWhenHidden?: boolean;
}

const STABLE_FRAMES = 10;
const SETTLE_MAX_MS = 2000;

export function usePublishedClearance(
  ref: RefObject<HTMLElement | null> | undefined,
  property: string,
  { observe, scrollCompensation = false, removeWhenHidden = false }: PublishedClearanceOptions,
): void {
  useEffect(() => {
    const el = ref?.current;
    if (!el) return;
    const docStyle = document.documentElement.style;

    let scroller: HTMLElement | null = null;
    if (scrollCompensation || observe === "ancestors-to-scroller") {
      scroller = el.parentElement;
      while (scroller && !/(auto|scroll)/.test(getComputedStyle(scroller).overflowY)) {
        scroller = scroller.parentElement;
      }
    }

    // The last value written to <html> (null: the property is absent).
    let written: string | null = null;
    // The last measured top; null while hidden, undefined before the first.
    let lastTop: number | null | undefined;
    const publish = () => {
      const rect = el.getBoundingClientRect();
      if (removeWhenHidden && rect.height === 0) {
        lastTop = null;
        if (written !== null) {
          docStyle.removeProperty(property);
          written = null;
        }
        return;
      }
      lastTop = rect.top + (scrollCompensation ? (scroller?.scrollTop ?? 0) : 0);
      const value = `${Math.ceil(window.innerHeight - lastTop + 8)}px`;
      if (value !== written) {
        docStyle.setProperty(property, value);
        written = value;
      }
    };
    publish();

    let frame: number | null = null;
    if (typeof requestAnimationFrame !== "undefined") {
      const startedAt = performance.now();
      let stableFrames = 0;
      const settle = () => {
        const previousTop = lastTop;
        publish();
        const currentTop = lastTop;
        const stable =
          currentTop === null
            ? previousTop === null
            : typeof currentTop === "number" &&
              typeof previousTop === "number" &&
              Math.abs(currentTop - previousTop) < 0.5;
        stableFrames = stable ? stableFrames + 1 : 0;
        frame =
          stableFrames >= STABLE_FRAMES || performance.now() - startedAt > SETTLE_MAX_MS
            ? null
            : requestAnimationFrame(settle);
      };
      frame = requestAnimationFrame(settle);
    }

    const observer =
      typeof ResizeObserver !== "undefined" ? new ResizeObserver(publish) : null;
    if (observe === "nearest-main") {
      observer?.observe(el);
      const column = el.parentElement?.closest("main");
      if (column) observer?.observe(column);
    } else {
      for (let node: HTMLElement | null = el; node && node !== scroller; node = node.parentElement) {
        observer?.observe(node);
      }
    }
    window.addEventListener("resize", publish);
    return () => {
      if (frame !== null) cancelAnimationFrame(frame);
      observer?.disconnect();
      window.removeEventListener("resize", publish);
      docStyle.removeProperty(property);
    };
  }, [ref, property, observe, scrollCompensation, removeWhenHidden]);
}
