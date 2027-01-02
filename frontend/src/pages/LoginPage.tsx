import { useState, useEffect, useRef } from "react";
import { useNavigate, Navigate, Link, useLocation } from "react-router-dom";
import { useAuthStore } from "@/stores/useAuthStore";
import { getRecoverableGeneralChatSignOut, subscribeGeneralChatSignOut } from "@/lib/general-chat-signout";
import { captureAuthOwner, captureAuthPrincipalGeneration, isCurrentAuthOwner } from "@/lib/api/auth-lifecycle";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Card,
  CardContent,
  CardFooter,
  CardHeader,
  CardTitle,
  CardDescription,
} from "@/components/ui/card";
import { Loader2 } from "lucide-react";
import { MeridianLogo } from "@/components/icons/MeridianLogo";
import { HugeiconsIcon } from "@hugeicons/react";
import { LockPasswordIcon, Login01Icon, User02Icon, ViewOffSlashIcon, ViewIcon } from "@hugeicons/core-free-icons";

// Gate the demo-credential bypass on import.meta.env.DEV so it is
// dead-code-eliminated in production builds (B7-1, #290) — matching App.tsx.
// Without the DEV gate, an operator setting VITE_TEST_MODE=true at production
// build time would ship a live client-side login bypass.
const TEST_MODE = import.meta.env.DEV && import.meta.env.VITE_TEST_MODE === "true";
const DEMO_USERNAME = import.meta.env.VITE_DEMO_USERNAME || "demo";
const DEMO_PASSWORD = import.meta.env.VITE_DEMO_PASSWORD || "demo123";

export default function LoginPage() {
  const [credentials, setCredentials] = useState({
    username: TEST_MODE ? DEMO_USERNAME : "",
    password: TEST_MODE ? DEMO_PASSWORD : "",
  });

  const [error, setError] = useState("");
  const [showPassword, setShowPassword] = useState(false);

  const { login, needsSetup, isLoading, authMode, initializationFailed } = useAuthStore();
  const [recovery, setRecovery] = useState(getRecoverableGeneralChatSignOut);
  const [recoveryNow, setRecoveryNow] = useState(Date.now);
  const [peerFailure, setPeerFailure] = useState<number | null>(null);
  const init = useAuthStore((state) => state.init);
  const mountedRef = useRef(true);
  const activeLoginInvocationRef = useRef(0);

  const navigate = useNavigate();
  const location = useLocation();
  // RT-03 fix: restore return-to URL after login
  const returnTo = (location.state as { from?: { pathname: string } })?.from?.pathname || "/";

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  useEffect(() => {
    const refresh = () => {
      setRecovery(getRecoverableGeneralChatSignOut());
      setRecoveryNow(Date.now());
    };
    const unsubscribe = subscribeGeneralChatSignOut((event) => {
      refresh();
      if (event.phase === "final" && !event.generalChatRevoked && !getRecoverableGeneralChatSignOut()) {
        setPeerFailure(event.userId);
      } else if (event.phase === "session-started" || (event.phase === "final" && event.generalChatRevoked)) {
        setPeerFailure((current) => current === event.userId ? null : current);
      }
    });
    refresh();
    return unsubscribe;
  }, []);

  useEffect(() => {
    if (recovery?.status !== "pending" || recovery.startedAt === undefined) return;
    const remaining = recovery.startedAt + 15_000 - Date.now();
    if (remaining <= 0) return;
    const timer = window.setTimeout(() => setRecoveryNow(Date.now()), remaining);
    return () => window.clearTimeout(timer);
  }, [recovery]);

  const canRetrySignOut = recovery !== null &&
    (recovery.status === "incomplete" || recovery.startedAt === undefined ||
      recoveryNow - recovery.startedAt >= 15_000);

  // Initialize auth store on mount (skip in test mode)
  useEffect(() => {
    if (!TEST_MODE) {
      useAuthStore.getState().init();
    }
  }, []);

  if (initializationFailed && needsSetup === null) {
    const retryOwner = captureAuthOwner();
    const retryPrincipalGeneration = captureAuthPrincipalGeneration();
    const retry = () => {
      if (!mountedRef.current || !isCurrentAuthOwner(retryOwner)) return;
      if (captureAuthPrincipalGeneration() !== retryPrincipalGeneration) return;
      void init();
    };
    return (
      <div className="flex min-h-screen items-center justify-center bg-background p-4" role="alert">
        <div className="flex flex-col items-center gap-3">
          <p className="text-sm text-muted-foreground">Unable to initialize authentication.</p>
          <Button type="button" onClick={retry}>Retry</Button>
        </div>
      </div>
    );
  }

  // Show loading while checking setup status
  if (needsSetup === null) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-background p-4">
        <div className="flex flex-col items-center gap-3">
          <Loader2 className="h-8 w-8 animate-spin text-primary" aria-hidden="true" />
          <p className="text-sm text-muted-foreground">Loading Meridian…</p>
        </div>
      </div>
    );
  }

  // Redirect to setup if needsSetup is true
  if (needsSetup === true) {
    return <Navigate to="/setup" replace />;
  }

  if (authMode === "single_admin") {
    return (
      <div className="flex min-h-screen items-center justify-center p-4">
        <Card className="w-full max-w-md">
          <CardHeader className="space-y-1">
            <div className="flex items-center justify-center mb-2">
              <div className="flex flex-col items-center justify-center">
                <MeridianLogo className="size-20" />
                <span className="text-2xl font-bold text-primary font-electrolize tracking-tighter uppercase">
                  Meridian
                </span>
              </div>
            </div>
            <CardTitle className="text-2xl text-center">Single-Admin Mode</CardTitle>
            <CardDescription className="text-center">
              User accounts are disabled for this deployment.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <p className="text-sm text-muted-foreground text-center">
              Access is controlled by the configured admin secret. Ask the operator to enable user accounts before signing in here.
            </p>
          </CardContent>
        </Card>
      </div>
    );
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    let loginInvocation: number | null = null;
    let loginOwner: ReturnType<typeof captureAuthOwner> | null = null;

    if (!credentials.username.trim() || !credentials.password) {
      setError("Please enter both username and password");
      return;
    }

    try {
      if (TEST_MODE) {
        // In test mode, validate against env credentials instead of backend
        if (
          credentials.username === DEMO_USERNAME &&
          credentials.password === DEMO_PASSWORD
        ) {
          const role = import.meta.env.VITE_DEMO_ROLE || "superadmin";
          useAuthStore.setState({
            user: {
              id: 1,
              username: DEMO_USERNAME,
              full_name: import.meta.env.VITE_DEMO_FULL_NAME || "Demo User",
              role: role as "superadmin" | "admin" | "member" | "viewer",
              is_active: true,
            },
            accessToken: "demo-token",
            isAuthenticated: true,
            isInitialized: true,
            needsSetup: false,
            isLoading: false,
            authMode: "jwt",
          });
          navigate(returnTo, { replace: true });
          return;
        }
        throw new Error("Invalid demo credentials");
      }

      if (!mountedRef.current) return;
      const invocation = ++activeLoginInvocationRef.current;
      const loginPromise = login(credentials.username, credentials.password);
      // login synchronously reserves its replacement owner before its first await.
      const owner = captureAuthOwner();
      loginInvocation = invocation;
      loginOwner = owner;
      await loginPromise;
      if (mountedRef.current
        && activeLoginInvocationRef.current === invocation
        && isCurrentAuthOwner(owner)) {
        navigate(returnTo, { replace: true });
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : "Login failed";
      if (loginInvocation === null || loginOwner === null) {
        setError(message);
        return;
      }
      setError((previous) => (
        mountedRef.current
        && activeLoginInvocationRef.current === loginInvocation
        && isCurrentAuthOwner(loginOwner)
          ? message
          : previous
      ));
    }
  };

  const handleCredentialsChange = (field: string) => (
    e: React.ChangeEvent<HTMLInputElement>
  ) => {
    setCredentials((prev) => ({ ...prev, [field]: e.target.value }));
  };

  const retrySignOut = async () => {
    try {
      await useAuthStore.getState().logout();
    } catch {
      // The sign-out marker remains visible until a later successful re-authentication.
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center p-4">
      <Card className="w-full max-w-md">
        <CardHeader className="space-y-1">
          <div className="flex items-center justify-center mb-2">
            <div className="flex flex-col items-center justify-center">
              <MeridianLogo className="size-20" />
              <span className="text-2xl font-bold text-primary font-electrolize tracking-tighter uppercase">
                Meridian
              </span>
            </div>
          </div>
          <CardTitle className="text-2xl text-center">Welcome Back</CardTitle>
          <CardDescription className="text-center">
            Enter your credentials to access
          </CardDescription>
        </CardHeader>
        <CardContent>
          {!canRetrySignOut && peerFailure !== null && (
            <div role="status" className="mb-4 rounded-md border border-destructive/40 p-3 text-sm">
              A General Chat sign-out in another tab could not be confirmed.
            </div>
          )}
          {canRetrySignOut && (
            <div role="alert" className="mb-4 rounded-md border border-destructive/40 p-3 text-sm">
              <p>General Chat sign-out could not be confirmed. Existing sessions may still be active.</p>
              <Button type="button" variant="outline" className="mt-3" onClick={() => void retrySignOut()} disabled={isLoading}>
                Retry sign-out
              </Button>
            </div>
          )}
          <form onSubmit={handleSubmit} className="space-y-4">
            <div className="space-y-2">
              <Label htmlFor="login-username">Username</Label>
              <div className="relative">
                <HugeiconsIcon strokeWidth={1.2} icon={User02Icon} className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
                <Input
                  id="login-username"
                  type="text"
                  placeholder="Username"
                  value={credentials.username}
                  onChange={handleCredentialsChange("username")}
                  disabled={isLoading}
                  // eslint-disable-next-line jsx-a11y-x/no-autofocus -- Intentional first-field focus for the login form.
                  autoFocus
                  aria-required="true"
                  aria-describedby={error ? "login-error" : undefined}
                  aria-invalid={!!error}
                  className="pl-10"
                />
              </div>
            </div>
            <div className="space-y-2">
              <Label htmlFor="login-password">Password</Label>
              <div className="relative">
                <HugeiconsIcon strokeWidth={1.2} icon={LockPasswordIcon} className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
                <Input
                  id="login-password"
                  type={showPassword ? "text" : "password"}
                  placeholder="Password"
                  value={credentials.password}
                  onChange={handleCredentialsChange("password")}
                  disabled={isLoading}
                  aria-required="true"
                  aria-describedby={error ? "login-error" : undefined}
                  aria-invalid={!!error}
                  className="pl-10 pr-10"
                />
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="absolute right-0.5 top-1/2 -translate-y-1/2"
                  onClick={() => setShowPassword((v) => !v)}
                  aria-label={showPassword ? "Hide password" : "Show password"}
                >
                  {showPassword ? <HugeiconsIcon strokeWidth={1.2} icon={ViewOffSlashIcon} className="h-4 w-4" aria-hidden="true" /> : <HugeiconsIcon strokeWidth={1.2} icon={ViewIcon} className="h-4 w-4" aria-hidden="true" />}
                </Button>
              </div>
            </div>

            {error && (
              <p id="login-error" role="alert" className="text-sm text-destructive text-center">{error}</p>
            )}

            <Button
              type="submit"
              className="w-full"
              disabled={isLoading || !credentials.username.trim() || !credentials.password}
            >
              {isLoading ? (
                <>
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                  Verifying...
                </>
              ) : (
                <>
                  <HugeiconsIcon strokeWidth={1.2} icon={Login01Icon} className="mr-2 h-4 w-4" aria-hidden="true" />
                  Sign In
                </>
              )}
            </Button>
          </form>
        </CardContent>

        <CardFooter className="flex justify-center border-t pt-4">
          <p className="text-sm text-muted-foreground">
            Don't have an account?{" "}
            <Link
              to="/register"
              className="text-primary hover:underline font-medium"
            >
              Register
            </Link>
          </p>
        </CardFooter>
      </Card>
    </div>
  );
}
