import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import type { SettingsFormData } from "@/stores/useSettingsStore";

interface Props {
  formData: Pick<SettingsFormData, "general_chat_enabled" | "donsetch_url">;
  onChange: <K extends keyof Props["formData"]>(key: K, value: SettingsFormData[K]) => void;
}

export function GeneralChatSettings({ formData, onChange }: Props) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>General Chat</CardTitle>
        <CardDescription>
          Make General Chat available to signed-in users. The existing-site deployment adds it to
          Meridian navigation. The standalone deployment opens it from Chat. Changing these
          settings ends active General Chat sessions. Inside Meridian, General Chat uses the
          Thinking and Instant modes configured in Settings → Models. The selected provider
          receives messages and file excerpts even when web research is off.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="flex items-center gap-2">
          <Checkbox id="general-enabled" checked={formData.general_chat_enabled}
            onCheckedChange={(value) => onChange("general_chat_enabled", value === true)} />
          <Label htmlFor="general-enabled">Enable General Chat</Label>
        </div>
        <div className="space-y-2">
          <Label htmlFor="donsetch-url">Donsetch MCP endpoint</Label>
          <Input id="donsetch-url" type="url" placeholder="https://research.example.org/mcp"
            value={formData.donsetch_url ?? ""} aria-describedby="donsetch-help"
            onChange={(event) => onChange("donsetch_url", event.target.value.trim())} />
          <p id="donsetch-help" className="text-sm text-muted-foreground">
            Enter an approved Streamable HTTP URL without credentials. Leave blank for local chat.
            On the existing site, web research also requires a healthy, policy-approved worker.
          </p>
        </div>
      </CardContent>
    </Card>
  );
}
