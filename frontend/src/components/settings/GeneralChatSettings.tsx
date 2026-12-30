import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { probeDonsetchPublicAccess, testDonsetchConnection } from "@/lib/api";
import type { SettingsFormData } from "@/stores/useSettingsStore";

interface Props {
  formData: Pick<
    SettingsFormData,
    "general_chat_enabled" | "donsetch_url"
  >;
  onChange: <K extends "general_chat_enabled" | "donsetch_url">(
    key: K,
    value: SettingsFormData[K],
  ) => void;
  embeddedMode: boolean;
  donsetchApiKeyDraft: string | null;
  onDonsetchApiKeyDraftChange: (value: string | null) => void;
  hasSavedDonsetchApiKey: boolean;
  canTestSavedConnection: boolean;
  saving: boolean;
}

type ConnectionFeedback = {
  kind: "success" | "error";
  message: string;
};

export function GeneralChatSettings({
  formData,
  onChange,
  embeddedMode,
  donsetchApiKeyDraft,
  onDonsetchApiKeyDraftChange,
  hasSavedDonsetchApiKey,
  canTestSavedConnection,
  saving,
}: Props) {
  const [testingConnection, setTestingConnection] = useState(false);
  const [probingPublicAccess, setProbingPublicAccess] = useState(false);
  const [connectionFeedback, setConnectionFeedback] =
    useState<ConnectionFeedback | null>(null);
  const [publicProbeFeedback, setPublicProbeFeedback] =
    useState<ConnectionFeedback | null>(null);
  const requestEpoch = useRef(0);
  const busy = testingConnection || probingPublicAccess;

  useEffect(() => {
    const epoch = ++requestEpoch.current;
    setTestingConnection(false);
    setProbingPublicAccess(false);
    setConnectionFeedback(null);
    setPublicProbeFeedback(null);
    return () => {
      if (requestEpoch.current === epoch) requestEpoch.current += 1;
    };
  }, [
    embeddedMode,
    formData.donsetch_url,
    formData.general_chat_enabled,
    hasSavedDonsetchApiKey,
    donsetchApiKeyDraft,
    canTestSavedConnection,
  ]);

  const handleTestSavedConnection = async () => {
    const epoch = requestEpoch.current;
    setTestingConnection(true);
    setConnectionFeedback(null);
    try {
      const result = await testDonsetchConnection();
      if (epoch !== requestEpoch.current) return;
      setConnectionFeedback(
        result.ok
          ? { kind: "success", message: "Saved endpoint connection succeeded." }
          : {
              kind: "error",
              message: "Saved endpoint connection failed.",
            },
      );
    } catch {
      if (epoch !== requestEpoch.current) return;
      setConnectionFeedback({
        kind: "error",
        message: "Could not test the saved connection.",
      });
    } finally {
      if (epoch === requestEpoch.current) setTestingConnection(false);
    }
  };

  const handleProbePublicAccess = async () => {
    const epoch = requestEpoch.current;
    setProbingPublicAccess(true);
    setPublicProbeFeedback(null);
    try {
      const result = await probeDonsetchPublicAccess();
      if (epoch !== requestEpoch.current) return;
      setPublicProbeFeedback(
        result.ok
          ? { kind: "success", message: "Public search and page read succeeded." }
          : { kind: "error", message: "Public search and page read failed." },
      );
    } catch {
      if (epoch !== requestEpoch.current) return;
      setPublicProbeFeedback({
        kind: "error",
        message: "Could not complete the public search and page read probe.",
      });
    } finally {
      if (epoch === requestEpoch.current) setProbingPublicAccess(false);
    }
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle>General Chat</CardTitle>
        <CardDescription>
          Make General Chat available to signed-in users. The existing-site deployment adds it to
          Meridian navigation. The standalone deployment opens it from Chat. Changing these
          settings ends active General Chat sessions. Inside Meridian, General Chat uses the
          Thinking and Instant modes configured in Settings → Models. Only local model endpoints
          are supported. The selected local model receives messages and file excerpts even when
          web research is off. Auto mode is the
          default when a Donsetch endpoint is configured.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="flex items-center gap-2">
          <Checkbox
            id="general-enabled"
            checked={formData.general_chat_enabled}
            disabled={saving || busy}
            onCheckedChange={(value) => onChange("general_chat_enabled", value === true)}
          />
          <Label htmlFor="general-enabled">Enable General Chat</Label>
        </div>

        <div className="space-y-2">
          <Label htmlFor="donsetch-url">Donsetch MCP endpoint</Label>
          <Input
            id="donsetch-url"
            type="url"
            placeholder="https://research.example.org/mcp"
            value={formData.donsetch_url ?? ""}
            aria-describedby="donsetch-help"
            disabled={saving || busy}
            onChange={(event) => {
              const nextUrl = event.target.value.trim();
              if (nextUrl !== formData.donsetch_url) {
                onDonsetchApiKeyDraftChange(null);
              }
              onChange("donsetch_url", nextUrl);
            }}
          />
          <p id="donsetch-help" className="text-sm text-muted-foreground">
            {embeddedMode ? (
              <>Leave blank for model-only chat. Admins must trust the dedicated service to restrict
                browsing to public websites.</>
            ) : (
              <>Leave blank for model-only chat. Standalone web research requires an endpoint
                configured by the deployment operator.</>
            )}
          </p>
        </div>

        {embeddedMode && (
          <>
            <div className="space-y-2">
              <Label htmlFor="donsetch-api-key">Bearer API key (optional)</Label>
              <Input
                id="donsetch-api-key"
                type="password"
                autoComplete="new-password"
                disabled={saving || busy || !formData.donsetch_url}
                placeholder={
                  hasSavedDonsetchApiKey
                    ? "Saved key, enter a replacement"
                    : "Leave blank to send no key"
                }
                value={donsetchApiKeyDraft ?? ""}
                aria-describedby="donsetch-api-key-help"
                onChange={(event) =>
                  onDonsetchApiKeyDraftChange(
                    event.target.value.length > 0 ? event.target.value : null,
                  )
                }
              />
              <p id="donsetch-api-key-help" className="text-sm text-muted-foreground">
                Enter the token only. It is sent as a Bearer credential and stored on the server.
                Leave blank to keep the saved key. Changing the endpoint clears its saved key.
              </p>
              {hasSavedDonsetchApiKey && (
                <div className="flex items-center gap-3">
                  <span className="text-sm text-muted-foreground">
                    {donsetchApiKeyDraft === "" ? "Key will be cleared on save." : "A key is saved."}
                  </span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={saving || busy}
                    onClick={() =>
                      onDonsetchApiKeyDraftChange(
                        donsetchApiKeyDraft === "" ? null : "",
                      )
                    }
                  >
                    {donsetchApiKeyDraft === "" ? "Undo clear" : "Clear saved key"}
                  </Button>
                </div>
              )}
            </div>

            <div className="space-y-2">
              <p className="text-sm text-muted-foreground">
                Model-only chat uses the provider configured in Settings → Models and works
                independently of Web research.
              </p>
              <Button
                type="button"
                variant="outline"
                disabled={saving || !canTestSavedConnection || busy}
                onClick={() => void handleTestSavedConnection()}
              >
                {testingConnection ? "Checking saved connection…" : "Check saved connection"}
              </Button>
              <p className="text-sm text-muted-foreground">
                Uses the saved endpoint and key to check connectivity. It does not search or read
                public pages.
              </p>
              {connectionFeedback && (
                <p
                  role="status"
                  aria-live="polite"
                  className={
                    connectionFeedback.kind === "error"
                      ? "text-sm text-destructive"
                      : "text-sm text-muted-foreground"
                  }
                >
                  {connectionFeedback.message}
                </p>
              )}
              <Button
                type="button"
                variant="outline"
                disabled={saving || !canTestSavedConnection || busy}
                onClick={() => void handleProbePublicAccess()}
              >
                {probingPublicAccess
                  ? "Checking public search and page read…"
                  : "Check public search and page read"}
              </Button>
              <p className="text-sm text-muted-foreground">
                Admin initiated. Runs one real public search and reads a result using the saved
                endpoint and key. Save and enable General Chat first.
              </p>
              {publicProbeFeedback && (
                <p
                  role="status"
                  aria-live="polite"
                  className={
                    publicProbeFeedback.kind === "error"
                      ? "text-sm text-destructive"
                      : "text-sm text-muted-foreground"
                  }
                >
                  {publicProbeFeedback.message}
                </p>
              )}
            </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}
