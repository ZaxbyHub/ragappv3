import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { SearchSnippet } from "./SearchSnippet";

describe("SearchSnippet", () => {
  it("renders only server-marked segments while preserving markup-looking document text", () => {
    const text = "Literal <mark>close</mark> and <script>alert(1)</script> token.";
    const { container } = render(
      <SearchSnippet
        text="legacy snippet"
        segments={[
          { text: "Literal <mark>close</mark> and <script>alert(1)</script> ", highlighted: false },
          { text: "token", highlighted: true },
          { text: ".", highlighted: false },
        ]}
      />,
    );

    expect(container.textContent).toBe(text);
    expect(container.querySelectorAll("mark")).toHaveLength(1);
    expect(container.querySelector("mark")?.textContent).toBe("token");
    expect(container.querySelector("script")).toBeNull();
  });

  it("treats legacy markup-looking snippets as plain text when segments are absent", () => {
    const text = "Literal <mark>close</mark>";
    const { container } = render(<SearchSnippet text={text} />);

    expect(container.textContent).toBe(text);
    expect(container.querySelector("mark")).toBeNull();
  });
});
