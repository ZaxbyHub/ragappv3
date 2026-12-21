import { cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import {
  expectOpenedVersion,
  expectPriorVersion,
  mountCanvas,
  seedCanvas,
  setSelection,
  submitSelection,
} from "@/test/b1180CanvasFixture";

afterEach(cleanup);

const sentinel = "neighbor 🦊";

it.each([
  {
    label: "Unicode before a newline",
    content: "🧪 first\n" + sentinel,
    selection: [0, "🧪 first\n".length],
    line: 1,
    expected: "replacement\n" + sentinel,
    sentinelLine: 2,
  },
  {
    label: "inside a line",
    content: "first\n" + sentinel,
    selection: [1, 3],
    line: 1,
    expected: "replacement\n" + sentinel,
    sentinelLine: 2,
  },
  {
    label: "terminal newline",
    content: sentinel + "\nlast\n",
    selection: [sentinel.length + 1, (sentinel + "\nlast\n").length],
    line: 2,
    expected: sentinel + "\nreplacement\n",
    sentinelLine: 1,
  },
  {
    label: "end of file without a newline",
    content: sentinel + "\nlast",
    selection: [sentinel.length + 2, (sentinel + "\nlast").length],
    line: 2,
    expected: sentinel + "\nreplacement",
    sentinelLine: 1,
  },
])("reopens $label with neighboring bytes and prior history intact (#1405 AC3)", async ({
  content, selection, line, expected, sentinelLine,
}) => {
  seedCanvas(content);
  const firstMount = mountCanvas();
  await submitSelection(selection[0], selection[1], line, line);
  firstMount.unmount();

  mountCanvas();
  await expectOpenedVersion(expected, sentinelLine, sentinel);
  await expectPriorVersion(2, content);
});

it("does not edit or change versions when an active selection collapses (#1405 AC3)", async () => {
  const original = "first\n" + sentinel;
  const earlier = "earlier\n" + sentinel;
  const api = seedCanvas(original, earlier);
  const firstMount = mountCanvas();
  await setSelection(0, 1);
  const button = screen.getByTestId("canvas-edit-selection-button");
  expect(button).toBeEnabled();
  await setSelection(1, 1);
  expect(button).toBeDisabled();
  fireEvent.click(button);
  expect(api.editCanvasRange).not.toHaveBeenCalled();
  firstMount.unmount();

  mountCanvas();
  await expectOpenedVersion(original, 2, sentinel);
  expect(screen.getAllByTestId("canvas-version-button")).toHaveLength(2);
  await expectPriorVersion(1, earlier);
});
