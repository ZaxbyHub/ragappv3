# Sign Out Other Devices uses the current browser session

The Profile device list and Sign Out Other Devices action now use session routes under the refresh cookie path. The browser can identify the current device, revoke the others, refresh the list, and keep the current session. Clients that rely on automatic cookie handling should use `/api/auth/refresh/sessions`. Clients using the legacy `/api/auth/sessions` route must send the refresh cookie explicitly to identify the current session or revoke other sessions.

Other devices can no longer refresh their sessions. Any access token they already hold remains valid until it expires, within 15 minutes.
