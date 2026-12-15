# Sign Out Other Devices uses the current browser session

The Profile device list and Sign Out Other Devices action now use session routes under the refresh cookie path. The browser can identify the current device, revoke the others, refresh the list, and keep the current session. Existing session route URLs remain available for API clients.
