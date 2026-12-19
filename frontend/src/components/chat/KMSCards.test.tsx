import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { KMSCards, KMSCard } from "./KMSCards";
import type { KMSReference } from "@/lib/api";

const makeKms = (overrides: Partial<KMSReference> = {}): KMSReference => ({
  kms_label: "K1",
  entry_id: 7,
  slug: "onboarding-guide",
  title: "Onboarding Guide",
  summary: "How to onboard new members.",
  excerpt: "How to onboard new members and set up access.",
  tags: ["howto", "access"],
  status: "published",
  source_type: "document",
  file_id: 3,
  score: 0.7,
  score_type: "kms_fts",
  ...overrides,
});

describe("KMSCards", () => {
  it("renders nothing when kmsRefs is empty", () => {
    const { container } = render(<KMSCards kmsRefs={[]} />);
    expect(container.firstChild).toBeNull();
  });

  it("renders nothing when kmsRefs is null-cast", () => {
    const { container } = render(<KMSCards kmsRefs={null as unknown as KMSReference[]} />);
    expect(container.firstChild).toBeNull();
  });

  it("renders kms-cards container with header", () => {
    render(<KMSCards kmsRefs={[makeKms()]} />);
    expect(screen.getByTestId("kms-cards")).toBeInTheDocument();
    expect(screen.getByText("Knowledge base:")).toBeInTheDocument();
  });

  it("renders a card per ref", () => {
    render(
      <KMSCards
        kmsRefs={[
          makeKms({ kms_label: "K1", title: "Entry One" }),
          makeKms({ kms_label: "K2", title: "Entry Two" }),
        ]}
      />
    );
    expect(screen.getByLabelText("Knowledge K1: Entry One")).toBeInTheDocument();
    expect(screen.getByLabelText("Knowledge K2: Entry Two")).toBeInTheDocument();
  });
});

describe("KMSCard", () => {
  it("renders the label badge and tags", () => {
    render(<KMSCard kmsRef={makeKms({ kms_label: "K3" })} />);
    expect(screen.getByLabelText("Knowledge label K3")).toBeInTheDocument();
    expect(screen.getByText("howto")).toBeInTheDocument();
  });

  it("expands long body content on toggle", () => {
    const long = "x".repeat(300);
    render(<KMSCard kmsRef={makeKms({ excerpt: long, summary: long })} />);
    const moreBtn = screen.getByRole("button", { name: /more/i });
    expect(moreBtn).toBeInTheDocument();
    fireEvent.click(moreBtn);
    expect(screen.getByRole("button", { name: /less/i })).toBeInTheDocument();
  });
});

describe("KMSCard — KMS entry deep link basename", () => {
  // APP_BASENAME is computed at module load from import.meta.env, so the
  // module under test must be re-imported fresh with the env stubbed.
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it("opens KMS entry with app basename prefix", async () => {
    vi.resetModules();
    vi.stubEnv("VITE_APP_BASENAME", "/meridian");
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    const { KMSCard: FreshCard } = await import("./KMSCards");

    render(<FreshCard kmsRef={makeKms({ entry_id: 3 })} />);
    fireEvent.click(screen.getByRole("button", { name: /Open knowledge entry/i }));

    expect(openSpy).toHaveBeenCalledTimes(1);
    expect(openSpy).toHaveBeenCalledWith("/meridian/kms/3", "_blank", "noopener,noreferrer");
  });

  it("opens KMS entry without a prefix at the deployment root", async () => {
    vi.resetModules();
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    const { KMSCard: FreshCard } = await import("./KMSCards");

    render(<FreshCard kmsRef={makeKms({ entry_id: 3 })} />);
    fireEvent.click(screen.getByRole("button", { name: /Open knowledge entry/i }));

    expect(openSpy).toHaveBeenCalledTimes(1);
    expect(openSpy).toHaveBeenCalledWith("/kms/3", "_blank", "noopener,noreferrer");
  });
});

it("shows draft citations under unreviewed entries, outside the knowledge-base group", () => {
  const { rerender } = render(
    <KMSCards kmsRefs={[makeKms(), makeKms({ kms_label: "K2", title: "Draft notes", status: "draft" })]} />,
  );
  const published = screen.getByRole("group", { name: "Knowledge base:" });
  const unreviewed = screen.getByRole("group", { name: "Unreviewed entries" });
  expect(published).toHaveTextContent("Onboarding Guide");
  expect(published).not.toHaveTextContent("Draft notes");
  expect(unreviewed).toHaveTextContent("Draft notes");
  expect(screen.getByText("Unreviewed", { exact: true })).toBeInTheDocument();

  rerender(<KMSCards kmsRefs={[makeKms({ status: "draft" })]} />);
  expect(screen.queryByText("Knowledge base:")).not.toBeInTheDocument();
});
