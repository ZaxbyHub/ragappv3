import { cleanup } from "@testing-library/react";
import { afterEach, it } from "vitest";

import { expectOpenedVersion, mountCanvas, seedCanvas, submitSelection } from "@/test/b1180CanvasFixture";

afterEach(cleanup);

it("sends the selected line and keeps the following line byte-identical after reopening (#1405 AC1)", async () => {
  const sentinel = "keep this 🦊";
  seedCanvas("replace me\n" + sentinel + "\n");
  const firstMount = mountCanvas();
  await submitSelection(0, "replace me\n".length, 1, 1);

  firstMount.unmount();
  mountCanvas();
  await expectOpenedVersion("replacement\n" + sentinel + "\n", 2, sentinel);
});
