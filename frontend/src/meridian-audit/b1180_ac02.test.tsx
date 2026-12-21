import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import {
  bytes,
  digest,
  expectOpenedVersion,
  expectPriorVersion,
  mountCanvas,
  seedCanvas,
  submitSelection,
} from "@/test/b1180CanvasFixture";

afterEach(cleanup);

it("downloads the edited bytes and restores the original while retaining its digest (#1405 AC2)", async () => {
  const sentinel = "keep this 🦊";
  const original = "replace me\n" + sentinel + "\n";
  const edited = "replacement\n" + sentinel + "\n";
  const api = seedCanvas(original);
  const firstMount = mountCanvas();
  await submitSelection(0, "replace me\n".length, 1, 1);
  firstMount.unmount();
  const editedMount = mountCanvas();
  await expectOpenedVersion(edited, 2, sentinel);

  const createObjectURL = vi.fn((_blob: Blob) => "blob:canvas-version");
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = createObjectURL;
    static revokeObjectURL = vi.fn();
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  try {
    fireEvent.click(screen.getByTestId("canvas-download-button"));
    await waitFor(() => expect(createObjectURL).toHaveBeenCalledOnce());
    expect(api.downloadCanvasVersion).toHaveBeenCalledWith("cav_b1180", 3);
    const downloaded = await createObjectURL.mock.calls[0][0].arrayBuffer();
    expect(Array.from(new Uint8Array(downloaded))).toEqual(bytes(edited));

    const editedResponse = await api.editCanvasRange.mock.results[0].value;
    expect(editedResponse.content_sha256).toBe(digest(edited));
    expect(editedResponse.content_sha256).not.toBe(digest(original));
    await expectPriorVersion(2, original);

    fireEvent.click(screen.getByTestId("canvas-restore-button"));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(api.restoreCanvasVersion).toHaveBeenCalledExactlyOnceWith(
      "cav_b1180", { version_no: 2, base_version_no: 3 },
    ));
    editedMount.unmount();
    mountCanvas();
    await expectOpenedVersion(original, 2, sentinel);
    await expectPriorVersion(2, original);
  } finally {
    click.mockRestore();
    vi.unstubAllGlobals();
  }
});
