import { ReactNode, useEffect, useState } from "react";
import { useLocation } from "react-router-dom";
import { motion, AnimatePresence, useReducedMotion } from "framer-motion";
import { Navigation } from "./Navigation";
import { ErrorBoundary } from "@/components/ErrorBoundary";
import { ActivityTray } from "./ActivityTray";
import { UploadIndicator } from "@/components/shared/UploadIndicator";
import UnconfiguredChatBanner from "@/components/UnconfiguredChatBanner";
import FirstRunChecklist from "@/components/onboarding/FirstRunChecklist";
import { getSettings } from "@/lib/api";
import { useSettingsStore } from "@/stores/useSettingsStore";
import type { HealthStatus } from "@/types/health";
import type { NavItemId } from "./navigationTypes";

interface PageShellProps {
  children: ReactNode;
  // null = no nav item owns the route (issue #779 / UI-R1-08).
  activeItem: NavItemId | null;
  onItemSelect: (id: NavItemId) => void;
  healthStatus: HealthStatus;
}

export function PageShell({ children, activeItem, onItemSelect, healthStatus }: PageShellProps) {
  const location = useLocation();
  const prefersReducedMotion = useReducedMotion();

  // First-login banner signal (issue #622): one fetch per shell mount.
  // null = unknown (still loading or fetch failed) — the banner renders
  // only on an authoritative false, so a failed fetch never nags. The
  // getSettings call is deferred through Promise.resolve() so ANY failure
  // (including a test double that doesn't export it) lands in .catch()
  // instead of throwing synchronously inside the effect.
  const [chatConfigured, setChatConfigured] = useState<boolean | null>(null);
  useEffect(() => {
    let cancelled = false;
    Promise.resolve()
      .then(() => getSettings())
      .then((settings) => {
        if (cancelled) return;
        setChatConfigured(settings.chat_configured !== false);
        // Populate the settings store so server-configured upload limits
        // (max_file_size_mb, allowed_extensions) reach every upload surface
        // without the Settings page being opened (issue #768 AC7). The write
        // is guarded to FILL-ONLY: a store already populated by the Settings
        // page's load/save is newer than this shell response, so a late shell
        // fetch must never clobber it (plan-critic Round 1 R6 stale-write
        // guard). A failed fetch writes nothing — the store keeps the null
        // "unloaded" state and consumers use their fallbacks.
        const store = useSettingsStore.getState();
        if (store.settings == null) {
          store.setSettings(settings);
        }
      })
      .catch(() => {
        if (!cancelled) setChatConfigured(null);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // Chat pages get edge-to-edge layout (no horizontal padding, no page scroll).
  // General Chat and /chat with an optional session ID stay full-bleed. The canvas route
  // (/chat/:sessionId/canvas/:artifactUid) is a regular scrolling page, so the
  // match is anchored to at most one trailing segment (issue #776/UI-R4-05).
  const isGeneralChat = activeItem === "generalChat";
  const isChat = isGeneralChat || /^\/chat(\/[^/]+)?\/*$/.test(location.pathname);

  // Suppress translate when user prefers reduced motion; keep a brief opacity
  // cross-fade so the page transition still has perceptible feedback.
  const pageVariants = prefersReducedMotion
    ? {
        initial: { opacity: 0 },
        animate: { opacity: 1 },
        exit: { opacity: 0 },
      }
    : {
        initial: { opacity: 0, y: 8 },
        animate: { opacity: 1, y: 0 },
        exit: { opacity: 0, y: -8 },
      };

  return (
    <div className="flex h-screen overflow-hidden">
      {/* Skip navigation link (CR-3, LOW-14/#394).
          PageShell wraps every authenticated route (App.tsx shell routes
          159-305), so this link is present on every page that has repeated
          navigation to bypass. Shell-less routes (/login, /register, /setup,
          /change-password, /404) intentionally bypass PageShell — they are
          full-page forms with no repeated nav blocks, so WCAG 2.4.1 (Bypass
          Blocks) does not require a skip link there. The nested <main> in
          ChatShell.tsx is a separate landmark-duplicate finding tracked
          outside this issue. */}
      <a
        href="#main-content"
        onClick={(event) => {
          event.currentTarget.ownerDocument.getElementById("main-content")?.focus();
        }}
        className="sr-only focus:not-sr-only focus:fixed focus:top-4 focus:left-4 focus:z-50 focus:px-4 focus:py-2 focus:bg-primary focus:text-primary-foreground focus:rounded-sm focus:text-sm focus:font-medium focus:shadow-lg"
      >
        Skip to main content
      </a>

      {/* Navigation - Responsive (Desktop Rail / Mobile Bottom Nav) */}
      <Navigation activeItem={activeItem} onItemSelect={onItemSelect} healthStatus={healthStatus} />

      {/* Main Content Area */}
      <main
        id="main-content"
        tabIndex={-1}
        className={
          isGeneralChat
            ? "flex-1 flex flex-col min-h-0 min-w-0 overflow-hidden pb-20 md:pb-0"
            : "flex-1 flex flex-col min-h-0 min-w-0 overflow-hidden"
        }
      >
        {activeItem !== "generalChat" && chatConfigured === false && (
          <UnconfiguredChatBanner chatConfigured={false} />
        )}
        {/* Issue #782: server-driven first-run checklist — visible wherever
            the user lands after Setup finishes, self-hiding when complete or
            dismissed. Renders null while pending/failed (fail-open). */}
        <FirstRunChecklist />
        {/* Issue #776 (UI-R1-01, UI-R3-07): chat clears the fixed mobile bottom
            nav below md; General Chat reserves that space on <main> so its
            in-flow Activity dock stays above the nav. The non-chat branch caps
            the content measure so `mx-auto` actually centers wide screens. */}
        <div
          className={
            isGeneralChat
              ? "flex-1 min-h-0 overflow-hidden"
              : isChat
                ? "flex-1 min-h-0 overflow-hidden pb-20 md:pb-0"
                : "flex-1 min-h-0 p-6 lg:p-8 overflow-auto pb-20 md:pb-6 max-w-[1536px] mx-auto w-full"
          }
        >
          {/* Issue #779 (UI-R2-06): route-scoped containment. The only
              other boundary wraps the whole router (App.tsx), so a page
              render error used to unmount navigation entirely and its
              Retry re-rendered the same cached failing tree. This boundary
              wraps the routed content area with the default fallback
              ("Something went wrong" + Try Again); the top-level boundary
              remains as the last resort.

              Recovery-on-navigation is a STATE reset, not a remount. The
              boundary stays persistent while resetOnChange serializes pathname,
              search, and hash, so query/hash-only transitions recover a fault.
              The pathname key remains on the motion subtree to preserve the
              existing exit/enter behavior for same-component route transitions
              like /chat -> /chat/:id (the #821 regression class). */}
          <ErrorBoundary
            resetOnChange={JSON.stringify([location.pathname, location.search, location.hash])}
          >
            <AnimatePresence mode="wait">
              <motion.div
                key={location.pathname}
                variants={pageVariants}
                initial="initial"
                animate="animate"
                exit="exit"
                transition={{ duration: prefersReducedMotion ? 0.1 : 0.15, ease: "easeOut" }}
                className="h-full"
              >
                {children}
              </motion.div>
            </AnimatePresence>
          </ErrorBoundary>
        </div>
        {/* One shell-owned Activity tray stays mounted across routes. */}
        <ActivityTray placement={isGeneralChat ? "dock" : "overlay"} />
      </main>

      {/* Global Upload Indicator - Shows on all pages */}
      <UploadIndicator />

    </div>
  );
}
