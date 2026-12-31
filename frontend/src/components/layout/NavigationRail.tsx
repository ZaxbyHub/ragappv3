import {
  BookCheck,
  ChevronLeft,
  ChevronRight,
  Library,
  Search,
} from "lucide-react";
import { useThemeStore, type Theme } from "@/stores/useThemeStore";
import { useAuthStore } from "@/stores/useAuthStore";
import { cn } from "@/lib/utils";
import { NavLink, useLocation, useNavigate } from "react-router-dom";
import type { NavItemId, NavigationProps } from "./navigationTypes";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  DropdownMenu,
  DropdownMenuTrigger,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
} from "@/components/ui/dropdown-menu";
import { useState, useEffect } from "react";
import { HugeiconsIcon, type IconSvgElement } from "@hugeicons/react";
import { MessageMultiple01Icon, AiBrain01Icon, Files01Icon, Database02Icon, BookOpenTextIcon, UserSettings01Icon, UserCircleIcon, UserGroupIcon, Setting07Icon, Building03Icon, Sun02Icon, MoonIcon, Logout01Icon, PencilEdit01Icon } from "@hugeicons/core-free-icons";
import { MeridianLogo } from "../icons/MeridianLogo";
import { useDraftRoomVisible } from "@/hooks/useDraftRoomCapabilities";
import { useGeneralChatVisible } from "@/hooks/useGeneralChatVisible";
import { DRAFT_ROOM_NAV_LABEL } from "@/components/draft-room/labels";
import { captureAuthOwner, isCurrentAuthOwner } from "@/lib/api/auth-lifecycle";
import { toast } from "sonner";

// Re-export types for backward compatibility
export type { NavItemId, NavigationProps };

type NavSection = "workspace" | "admin" | "account";

interface NavConfigItem {
  id: NavItemId;
  label: string;
  icon: React.ComponentType<{ className?: string }> | IconSvgElement;
  to: string;
  section: NavSection;
  adminOnly?: boolean;
  /** Gated behind a live capability check (e.g. Draft Room), separate from
   *  `adminOnly` — a nav entry must never point at a pipeline the backend
   *  hasn't advertised as fully installed (SPEC 16.2, 1.1). */
  capabilityGated?: boolean;
}

// Canonical destination list for every nav surface (issue #775: the command
// palette consumes this export instead of hand-copying a subset — one source
// for destinations, labels and gating).
export const navItems: NavConfigItem[] = [
  { id: "chat", label: "Chat", icon: MessageMultiple01Icon, to: "/chat", section: "workspace" },
  { id: "generalChat", label: "General Chat", icon: MessageMultiple01Icon, to: "/general-chat", section: "workspace" },
  { id: "documents", label: "Documents", icon: Files01Icon, to: "/documents", section: "workspace" },
  { id: "memory", label: "Memory", icon: AiBrain01Icon, to: "/memory", section: "workspace" },
  { id: "wiki", label: "Wiki", icon: BookOpenTextIcon, to: "/wiki", section: "workspace" },
  { id: "kms", label: "KMS", icon: Library, to: "/kms", section: "workspace" },
  { id: "reviewQueue", label: "Review", icon: BookCheck, to: "/review-queue", section: "workspace" },
  { id: "draftRoom", label: DRAFT_ROOM_NAV_LABEL, icon: PencilEdit01Icon, to: "/draft-room", section: "workspace", capabilityGated: true },
  { id: "vaults", label: "Vaults", icon: Database02Icon, to: "/vaults", section: "workspace" },
  { id: "groups", label: "Groups", icon: UserGroupIcon, to: "/admin/groups", section: "admin", adminOnly: true },
  { id: "users", label: "Users", icon: UserSettings01Icon, to: "/admin/users", section: "admin", adminOnly: true },
  { id: "organizations", label: "Organizations", icon: Building03Icon, to: "/admin/organizations", section: "admin", adminOnly: true },
  { id: "settings", label: "Settings", icon: Setting07Icon, to: "/settings", section: "account" },
  { id: "profile", label: "Profile", icon: UserCircleIcon, to: "/profile", section: "account" },
];

/** Role predicate for nav visibility (issue #775 single definition — the
 *  command palette applies the same rule the rail does). */
export function isAdminRole(role: string | undefined): boolean {
  return role === "admin" || role === "superadmin";
}

/** Nav visibility rule (issue #775 single definition): admin-only items need
 *  an admin role; capability-gated items need their capability advertised. */
export function isNavItemVisible(
  item: Pick<NavConfigItem, "adminOnly" | "capabilityGated">,
  isAdmin: boolean,
  capabilityVisible: boolean
): boolean {
  return (!item.adminOnly || isAdmin) && (!item.capabilityGated || capabilityVisible);
}

const sectionLabels: Record<NavSection, string> = {
  workspace: "Workspace",
  admin: "Administration",
  account: "Account",
};

const themeOptions: { value: Theme; label: string }[] = [
  { value: "light", label: "Light" },
  { value: "dark", label: "Dark" },
  { value: "system", label: "System" },
  { value: "high-contrast", label: "High contrast" },
];

// Unified discovery search (issue #515 / PRODUCT-ENH-11). The entity-type ids
// mirror the backend GET /search/unified `types` contract (document, wiki,
// kms, chat); kept local so the shell renders without importing the API layer.
// Accessible names are prefixed with "Search " so they never collide with the
// identically-named navigation items in getByLabelText-style queries.
type GlobalSearchTypeId = "document" | "wiki" | "kms" | "chat";

const GLOBAL_SEARCH_TYPE_OPTIONS: Array<{
  id: GlobalSearchTypeId;
  short: string;
  a11y: string;
}> = [
  { id: "document", short: "Docs", a11y: "Search documents" },
  { id: "wiki", short: "Wiki", a11y: "Search wiki" },
  { id: "kms", short: "KMS", a11y: "Search KMS" },
  { id: "chat", short: "Chat", a11y: "Search chat" },
];

const DEFAULT_GLOBAL_SEARCH_TYPES: Record<GlobalSearchTypeId, boolean> = {
  document: true,
  wiki: true,
  kms: true,
  chat: true,
};

// Hugeicons icons are IconSvgElement arrays; everything else (lucide icons,
// etc.) is a React component. lucide icons are forwardRef OBJECTS, not
// functions, so a `typeof === "function"` check would misroute them into
// HugeiconsIcon, which spreads its icon prop (`[...icon]`) and crashes with
// "currentIcon is not iterable". Array.isArray is the correct discriminator,
// and as a user-defined type guard it also narrows the component branch.
// Exported (issue #775) so the command palette renders the same icon kinds.
export function isHugeicon(icon: NavConfigItem["icon"]): icon is IconSvgElement {
  return Array.isArray(icon);
}

function StatusIndicator({ isUp, label, loading, isExpanded }: { isUp: boolean; label: string; loading?: boolean; isExpanded?: boolean }) {
  return (
    <div className="flex items-center min-h-4 gap-2.5">
      <div
        className={cn(
          "rounded-full shrink-0 size-3",
          loading ? "bg-warning animate-pulse" : isUp ? "bg-success" : "bg-destructive"
        )}
        // Non-color cue + accessible name on the dot itself so collapsed-rail
        // status is not conveyed by color alone (UI-A11Y-6, #294).
        role="img"
        aria-label={`${label}: ${loading ? "checking" : isUp ? "online" : "offline"}`}
        title={`${label}: ${loading ? "checking" : isUp ? "online" : "offline"}`}
      />
      {isExpanded && (
        <span className="text-[11px] text-muted-foreground truncate whitespace-nowrap">
          {loading ? "Checking" : label}
        </span>
      )}
      {/* Always announced (even when collapsed) so screen readers convey status
          via text, not color. Previously gated behind {isExpanded}. */}
      <span className="sr-only">{label}: {loading ? "checking" : isUp ? "online" : "offline"}</span>
    </div>
  );
}

interface NavigationRailProps {
  healthStatus: NavigationProps["healthStatus"];
}

const SIDEBAR_EXPANDED_KEY = "sidebar-expanded";

export function NavigationRail({ healthStatus }: NavigationRailProps) {
  const location = useLocation();
  const pathname = location.pathname;
  const navigate = useNavigate();
  const { theme, setTheme } = useThemeStore();
  const userRole = useAuthStore((state) => state.user?.role);
  const logout = useAuthStore((state) => state.logout);
  const isAdmin = isAdminRole(userRole);
  const draftRoomVisible = useDraftRoomVisible();
  const generalChatVisible = useGeneralChatVisible();

  const handleLogout = () => {
    const operation = logout();
    const logoutOwner = captureAuthOwner();
    void operation.then(
      (result) => {
        if (!isCurrentAuthOwner(logoutOwner)) return;
        if (result?.generalChatRevoked === true) {
          toast.success("Signed out. Existing General Chat sessions were revoked.");
        } else {
          toast.error("This tab was cleared. Sign-out is incomplete. Check your other tabs and sign out again.");
        }
      },
      () => {
        if (isCurrentAuthOwner(logoutOwner)) {
          toast.error("This tab was cleared. Sign-out is incomplete. Check your other tabs and sign out again.");
        }
      },
    );
  };

  // Global search state (issue #515 / PRODUCT-ENH-11) — submitting routes to
  // the /search results page, which owns the unified API call.
  const [globalQuery, setGlobalQuery] = useState("");
  const [globalSearchTypes, setGlobalSearchTypes] = useState<Record<GlobalSearchTypeId, boolean>>(
    () => ({ ...DEFAULT_GLOBAL_SEARCH_TYPES })
  );

  const submitGlobalSearch = () => {
    const query = globalQuery.trim();
    if (!query) return;
    const activeTypes = GLOBAL_SEARCH_TYPE_OPTIONS.filter(
      (option) => globalSearchTypes[option.id]
    ).map((option) => option.id);
    const search = new URLSearchParams({ q: query });
    // Omit `types` when every entity kind is selected — the backend default
    // for an absent parameter is "search everything".
    if (activeTypes.length > 0 && activeTypes.length < GLOBAL_SEARCH_TYPE_OPTIONS.length) {
      search.set("types", activeTypes.join(","));
    }
    navigate({ pathname: "/search", search: search.toString() });
  };

  const [isExpanded, setIsExpanded] = useState(() => {
    const saved = localStorage.getItem(SIDEBAR_EXPANDED_KEY);
    return saved === null ? true : saved === "true";
  });

  useEffect(() => {
    localStorage.setItem(SIDEBAR_EXPANDED_KEY, String(isExpanded));
  }, [isExpanded]);

  // Track the OS color-scheme so the trigger icon reflects the *resolved*
  // appearance while in "system" mode (otherwise system+dark shows the light
  // icon, misreporting the active theme).
  const [systemDark, setSystemDark] = useState(
    () => window.matchMedia("(prefers-color-scheme: dark)").matches
  );

  useEffect(() => {
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const onChange = (e: MediaQueryListEvent) => setSystemDark(e.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  const resolvedDark = theme === "dark" || (theme === "system" && systemDark);

  const getActiveItem = (): NavItemId | null => {
    for (const item of navItems) {
      if (item.to === pathname) return item.id;
    }
    if (pathname.startsWith("/chat/")) return "chat";
    if (pathname.startsWith("/draft-room")) return "draftRoom";
    if (pathname.startsWith("/admin/groups")) return "groups";
    if (pathname.startsWith("/admin/users")) return "users";
    if (pathname.startsWith("/admin/organizations")) return "organizations";
    if (pathname.startsWith("/profile")) return "profile";
    // Detail routes keep their parent nav item selected (UI-047) — navigating
    // from the list to /documents/<id> (or /kms/<id>, /memory/<id>, /wiki/<id>)
    // must not drop the section highlight.
    if (pathname.startsWith("/documents/")) return "documents";
    if (pathname.startsWith("/kms/")) return "kms";
    if (pathname.startsWith("/memory/")) return "memory";
    if (pathname.startsWith("/wiki/")) return "wiki";
    return null;
  };

  const activeItem = getActiveItem();

  const visibleItems = navItems.filter(
    (item) => isNavItemVisible(item, isAdmin, draftRoomVisible) && (item.id !== "generalChat" || generalChatVisible)
  );

  const workspaceItems = visibleItems.filter((i) => i.section === "workspace");
  const adminItems = visibleItems.filter((i) => i.section === "admin");
  const accountItems = visibleItems.filter((i) => i.section === "account");
  return (
    <nav
      className={cn(
        "h-screen bg-card border-r border-border flex flex-col shrink-0 z-50 transition-all duration-300 ease-in-out relative shadow-md",
        isExpanded ? "w-60" : "w-14"
      )}
      aria-label="Main navigation"
    >
      {/* Header / Brand */}
      <div className="flex items-center px-4 pt-5 pb-2 min-h-[76px]">
        <div className="flex items-center mb-4 w-full gap-2">
          <div className={cn("flex items-center justify-center shrink-0 transition-all duration-200 ease-in-out", isExpanded ? "size-8" : "size-6")}>
            <MeridianLogo />
          </div>
          <span
            className={cn(
              "font-bold text-md text-primary transition-all duration-200 ease-in-out font-electrolize uppercase tracking-tighter",
              isExpanded ? "opacity-100 blur-none" : "opacity-0 w-0 overflow-hidden blur-xs"
            )}
          >
            Meridian
          </span>
        </div>
      </div>

      {/* Scrollable nav content */}
      {/* Issue #776 (UI-R3-02): an explicit visible-scrollbar type instead of
            Radix's default hover-only scrollbar, so the nav list's
            scrollability is discoverable at short viewport heights. */}
      <ScrollArea className="flex-1 min-h-0 justify-between" type="auto">
        <div className={cn("pb-2 px-2 overflow-hidden transition-all duration-300 ease-in-out", isExpanded ? "w-full" : "w-14")}>
          {/* Unified discovery search (issue #515 / PRODUCT-ENH-11) */}
          {isExpanded ? (
            <div className="flex flex-col gap-1.5 pt-2 pb-1">
              <input
                type="search"
                value={globalQuery}
                onChange={(e) => setGlobalQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    submitGlobalSearch();
                  }
                }}
                placeholder="Search across everything…"
                aria-label="Search across everything"
                className="flex h-8 w-full min-w-0 rounded-sm border border-border bg-background px-2.5 text-xs text-foreground transition-colors placeholder:text-muted-foreground focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
              />
              <div className="grid grid-cols-2 gap-x-2 gap-y-0.5">
                {GLOBAL_SEARCH_TYPE_OPTIONS.map((option) => (
                  <div
                    key={option.id}
                    className="flex items-center gap-1.5 rounded-sm px-1 py-0.5 min-w-0"
                  >
                    <input
                      type="checkbox"
                      checked={globalSearchTypes[option.id]}
                      onChange={(e) =>
                        setGlobalSearchTypes((prev) => ({
                          ...prev,
                          [option.id]: e.target.checked,
                        }))
                      }
                      aria-label={option.a11y}
                      className="size-3.5 shrink-0 accent-primary"
                    />
                    <span
                      className="text-[11px] text-muted-foreground truncate select-none"
                      aria-hidden="true"
                    >
                      {option.short}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <div className="pt-2 pb-1 flex justify-center">
              <NavLink
                to="/search"
                aria-label="Search across everything"
                title="Search across everything"
                className="flex items-center justify-center rounded-sm text-muted-foreground hover:text-foreground hover:bg-muted transition-colors w-8 min-h-[32px] focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
              >
                <Search className="w-4 h-4 shrink-0" aria-hidden="true" />
              </NavLink>
            </div>
          )}

          {/* Workspace Section */}
          <SectionHeader label={sectionLabels.workspace} isExpanded={isExpanded} />
          <div className="flex flex-col gap-2 pt-2">
            {workspaceItems.map((item) => (
              <NavRow key={item.id} item={item} isActive={activeItem === item.id} isExpanded={isExpanded} />
            ))}
          </div>

          {/* Admin Section */}
          {adminItems.length > 0 && (
            <>
              <SectionHeader label={sectionLabels.admin} isExpanded={isExpanded} />
              <div className="flex flex-col gap-2 pt-2">
                {adminItems.map((item) => (
                  <NavRow key={item.id} item={item} isActive={activeItem === item.id} isExpanded={isExpanded} />
                ))}
              </div>
            </>
          )}
        </div>
      </ScrollArea>

      {/* Footer */}
      <div className={cn("py-3 px-2 border-t border-border transition-all duration-300 ease-in-out overflow-hidden", isExpanded ? "w-full" : "w-14")}>
        {/* Issue #1256 (U-09): the account links are pinned here, outside the
            scrolling list, so Settings and Profile are always visible.
            Expanded: a 2x2 grid (Settings | Profile, Theme | Log out);
            collapsed: one column. */}
        <div className={cn("mb-3", isExpanded ? "grid grid-cols-2 gap-1" : "flex flex-col gap-1")}>
          <div
            role="group"
            aria-label={sectionLabels.account}
            className={isExpanded ? "col-span-2 grid grid-cols-2 gap-1" : "flex flex-col gap-1"}
          >
            {accountItems.map((item) => (
              <NavRow key={item.id} item={item} isActive={activeItem === item.id} isExpanded={isExpanded} />
            ))}
          </div>
          {/* Theme selector */}
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <button
                type="button"
                className="flex items-center rounded-sm text-muted-foreground hover:bg-muted hover:text-foreground text-sm transition-all focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring w-full gap-2 px-3 py-1.5 h-8"
                aria-label="Select theme"
                data-resolved-appearance={resolvedDark ? "dark" : "light"}
              >
                {resolvedDark ? (
                  <HugeiconsIcon strokeWidth={1.2} icon={MoonIcon} size={16} className="shrink-0" aria-hidden="true" />
                ) : (
                  <HugeiconsIcon strokeWidth={1.2} icon={Sun02Icon} size={16} className="shrink-0" aria-hidden="true" />
                )}
                <span className={cn("text-[11px] opacity-0 blur-xs transition-all duration-200 ease-in-out whitespace-nowrap", !isExpanded && "sr-only", isExpanded && "opacity-100 blur-none")}>Theme</span>
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent side="right" align="end" className="w-44">
              <DropdownMenuLabel>Theme</DropdownMenuLabel>
              <DropdownMenuSeparator />
              <DropdownMenuRadioGroup value={theme} onValueChange={(value) => setTheme(value as Theme)}>
                {themeOptions.map((option) => (
                  <DropdownMenuRadioItem key={option.value} value={option.value}>
                    {option.label}
                  </DropdownMenuRadioItem>
                ))}
              </DropdownMenuRadioGroup>
            </DropdownMenuContent>
          </DropdownMenu>

          {/* Logout */}
          <button
            type="button"
            onClick={handleLogout}
            className="flex items-center rounded-sm text-muted-foreground hover:bg-muted hover:text-foreground text-sm transition-all focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring w-full gap-2 px-3 py-1.5 h-8"
            aria-label="Log out"
          >
            <HugeiconsIcon strokeWidth={1.2} icon={Logout01Icon} size={16} className="shrink-0" aria-hidden="true" />
            <span className={cn("text-[11px] opacity-0 blur-xs transition-all duration-200 ease-in-out whitespace-nowrap", !isExpanded && "sr-only", isExpanded && "opacity-100 blur-none")}>Log out</span>
          </button>
        </div>

        {/* Health Status */}
        <div className="flex flex-col gap-2 rounded-sm bg-muted/50 py-2 px-3.5 border border-border h-[82px]">
          <StatusIndicator isUp={healthStatus.backend} label="API" loading={healthStatus.loading} isExpanded={isExpanded} />
          <StatusIndicator isUp={healthStatus.embeddings} label="Embeddings" loading={healthStatus.loading} isExpanded={isExpanded} />
          <StatusIndicator isUp={healthStatus.chat} label="Chat" loading={healthStatus.loading} isExpanded={isExpanded} />
        </div>
      </div>

      {/* Expand button — #1159 AC2: the accessible name names the action the
          button performs in its CURRENT state (collapse when expanded),
          mirroring the ChatShell/FolderTree state-aware-name idiom. */}
      <button
        type="button"
        onClick={() => setIsExpanded(!isExpanded)}
        className="size-8 flex items-center justify-center p-1.5 mb-2 rounded-sm text-muted-foreground bg-card hover:text-foreground transition-colors absolute top-1/2 -translate-y-1/2 border border-border -right-4"
        aria-label={isExpanded ? "Collapse sidebar" : "Expand sidebar"}
        aria-expanded={isExpanded}
      >
        {isExpanded ? <ChevronLeft className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
      </button>
    </nav>
  );
}

function SectionHeader({ label, isExpanded = false }: { label: string; isExpanded: boolean }) {
  return (
    <h3 className="w-full px-2 pt-4 pb-1 text-[11px] font-semibold text-muted-foreground uppercase tracking-wider border-b border-border overflow-hidden">
      <span className={cn("opacity-0 transition-all duration-200 ease-in-out blur-xs whitespace-nowrap", isExpanded && "opacity-100 blur-none")}>{label}</span>
    </h3>
  );
}

function NavRow({
  item,
  isActive,
  isExpanded,
}: {
  item: NavConfigItem;
  isActive: boolean;
  isExpanded: boolean;
}) {
  const Icon = item.icon;
  return (
    <NavLink
      to={item.to}
      className={cn(
        "flex items-center rounded-sm text-sm transition-colors gap-2.5 px-3 py-1.5 min-h-[32px]",
        "focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring",
        isActive
          ? "bg-accent text-accent-foreground font-medium hover:bg-accent/90"
          : "text-muted-foreground hover:text-foreground hover:bg-muted",
      )}
      aria-current={isActive ? "page" : undefined}
      aria-label={item.label}
      title={isExpanded ? undefined : item.label}
    >
      {isHugeicon(Icon) ? (
        <HugeiconsIcon strokeWidth={1.2} icon={Icon} size={16} className="shrink-0" aria-hidden="true" />
      ) : (
        <Icon className="w-4 h-4 shrink-0" aria-hidden="true" />
      )}
      {isExpanded && <span className="truncate whitespace-nowrap">{item.label}</span>}
    </NavLink>
  );
}
