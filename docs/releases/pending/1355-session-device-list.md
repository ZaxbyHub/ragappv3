# Sign Out Other Devices uses the current browser session

The Profile device list and Sign Out Other Devices action now use session routes under the refresh cookie path. The browser can identify the current device, revoke the others, refresh the list, and keep the current session. Clients that rely on automatic cookie handling should use `/api/auth/refresh/sessions`. Clients using the legacy `/api/auth/sessions` route must send the refresh cookie explicitly to identify the current session or revoke other sessions.

Revoking another device's session immediately rejects its existing session-bound access token on the next authenticated request. Tokens issued before this change carry no session binding and remain accepted, matching the backward-compatibility guarantee for non-session tokens.
