// Review finding F2: the checked radio must be visibly distinct. jsdom does
// not compute CSS, so these tests pin the STRUCTURE that makes the checked
// state render: the visual indicator carries data-state from React state
// (not a `peer-checked:` variant that only matches siblings of the sr-only
// input), and a filled dot is rendered only for the checked item.
import { describe, it, expect } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import "@testing-library/jest-dom";
import { RadioGroup, RadioGroupItem } from "./radio-group";

function indicatorFor(input: HTMLElement): HTMLElement {
  const indicator = input.parentElement?.querySelector<HTMLElement>('[data-slot="radio-indicator"]');
  expect(indicator).not.toBeNull();
  return indicator as HTMLElement;
}

function Harness() {
  return (
    <RadioGroup defaultValue="a" aria-label="choice">
      <RadioGroupItem value="a" aria-label="A" />
      <RadioGroupItem value="b" aria-label="B" />
    </RadioGroup>
  );
}

describe("RadioGroupItem checked state is visible (review F2)", () => {
  it("only the checked item's indicator is in the checked state and has a filled dot", () => {
    render(<Harness />);
    const a = screen.getByRole("radio", { name: "A" });
    const b = screen.getByRole("radio", { name: "B" });
    expect(a).toBeChecked();
    expect(indicatorFor(a)).toHaveAttribute("data-state", "checked");
    expect(indicatorFor(b)).toHaveAttribute("data-state", "unchecked");
    const dotA = indicatorFor(a).querySelector('[data-slot="radio-dot"]');
    expect(dotA).not.toBeNull();
    expect(dotA).toHaveClass("bg-primary");
    expect(indicatorFor(b).querySelector('[data-slot="radio-dot"]')).toBeNull();
  });

  it("the indicator follows a selection change", () => {
    render(<Harness />);
    const a = screen.getByRole("radio", { name: "A" });
    const b = screen.getByRole("radio", { name: "B" });
    fireEvent.click(b);
    expect(b).toBeChecked();
    expect(indicatorFor(b)).toHaveAttribute("data-state", "checked");
    expect(indicatorFor(a)).toHaveAttribute("data-state", "unchecked");
    expect(indicatorFor(b).querySelector('[data-slot="radio-dot"]')).not.toBeNull();
    expect(indicatorFor(a).querySelector('[data-slot="radio-dot"]')).toBeNull();
  });

  it("no indicator styling depends on a peer-* variant that cannot match (the dot is not a sibling of the input)", () => {
    render(<Harness />);
    const a = screen.getByRole("radio", { name: "A" });
    // Any element using peer-* variants must be a SIBLING of the peer input.
    const label = a.parentElement as HTMLElement;
    label.querySelectorAll<HTMLElement>("*").forEach((el) => {
      if (/\bpeer-[a-z-]+:/.test(el.className)) {
        expect(el.parentElement).toBe(a.parentElement);
      }
    });
  });

  it("the indicator is the div sibling the e2e focus-outline gate measures", () => {
    render(<Harness />);
    const a = screen.getByRole("radio", { name: "A" });
    // frontend/e2e/a11y-focus-outline.spec.ts measureSelector.
    const measured = a.parentElement?.querySelector('input[type="radio"] ~ div');
    expect(measured).toBe(indicatorFor(a));
    expect(measured?.className).toMatch(/peer-focus-visible:ring-2/);
  });
});
