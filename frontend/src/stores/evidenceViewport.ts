export const isWideEvidenceViewport = (): boolean => {
  if (typeof window === "undefined") return false;
  if (typeof window.matchMedia === "function") {
    return window.matchMedia("(min-width: 2560px)").matches;
  }
  return window.innerWidth >= 2560;
};

export const getMaxRightPaneWidth = (): number =>
  isWideEvidenceViewport() ? 1200 : 600;
