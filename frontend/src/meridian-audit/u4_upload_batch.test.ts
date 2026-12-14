import { afterEach, expect, it, vi } from "vitest";
import { useUploadStore } from "@/stores/useUploadStore";

const { uploadDocument } = vi.hoisted(() => ({ uploadDocument: vi.fn() }));
vi.mock("@/lib/api", () => ({ uploadDocument }));

afterEach(() => {
  useUploadStore.getState().resetForIdentitySwitch();
  vi.unstubAllGlobals();
});

it("keeps one valid batch on a browser with getRandomValues but no randomUUID", async () => {
  vi.stubGlobal("crypto", { getRandomValues: (bytes: Uint8Array) => bytes.fill(7) });
  uploadDocument.mockResolvedValueOnce({ id: 1 }).mockResolvedValueOnce({ id: 2 });

  useUploadStore.getState().addUploads(
    [new File(["first"], "first.txt"), new File(["second"], "second.txt")],
    1,
  );
  await vi.waitFor(() => expect(uploadDocument).toHaveBeenCalledTimes(2));
  const ids = uploadDocument.mock.calls.map((call) => call[3]);
  expect(ids).toEqual(Array(2).fill("07070707-0707-4707-8707-070707070707"));
});
