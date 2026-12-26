import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { testDonsetchConnection } from "@/lib/api";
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
  const [connectionFeedback, setConnectionFeedback] =
    useState<ConnectionFeedback | null>(null);

  useEffect(() => {
    setConnectionFeedback(null);
  }, [
    embeddedMode,
    formData.donsetch_url,
    formData.general_chat_enabled,
    hasSavedDonsetchApiKey,
    donsetchApiKeyDraft,
    canTestSavedConnection,
  ]);

  const handleTestSavedConnection = async () => {
    setTestingConnection(true);
    setConnectionFeedback(null);
    try {
      const result = await testDonsetchConnection();
      setConnectionFeedback(
        result.ok
          ? { kind: "success", message: "Saved connection succeeded." }
          : {
              kind: "error",
              message: "Saved connection failed.",
            },
      );
    } catch {
      setConnectionFeedback({
        kind: "error",
        message: "Could not test the saved connection.",
      });
    } finally {
      setTestingConnection(false);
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
          Thinking and Instant modes configured in Settings → Models. The selected provider
          receives messages and file excerpts even when web research is off. Auto mode is the
          default when a Donsetch endpoint is configured.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="flex items-center gap-2">
          <Checkbox
            id="general-enabled"
            checked={formData.general_chat_enabled}
            disabled={saving || testingConnection}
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
            disabled={saving || testingConnection}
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
                disabled={saving || testingConnection || !formData.donsetch_url}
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
                    disabled={saving || testingConnection}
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
              <Button
                type="button"
                variant="outline"
                disabled={saving || !canTestSavedConnection || testingConnection}
                onClick={() => void handleTestSavedConnection()}
              >
                {testingConnection ? "Testing connection…" : "Test connection"}
              </Button>
              <p className="text-sm text-muted-foreground">
                Save and enable General Chat first. This test uses the saved endpoint and key.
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
            </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}
