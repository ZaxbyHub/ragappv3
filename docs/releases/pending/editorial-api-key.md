# Editorial API key

An explicitly configured Editorial endpoint now uses its own API key. Configure the Editorial API key in Settings when the endpoint requires authentication, including when it shares the Thinking endpoint URL. When the Editorial URL is empty, Editorial continues to use the Thinking endpoint and its credential.

Changing to a different Editorial provider while a saved or environment key is configured requires an explicit key replacement or clearing it first. A key saved for Editorial remains stored when the Editorial URL is cleared.

Set an Editorial URL before saving a new key. Saving the key in Settings also saves the active explicit Editorial URL so a later environment change cannot redirect that credential. To manage both values through the environment, configure `DRAFT_EDITORIAL_CHAT_URL` and `EDITORIAL_API_KEY` together before first startup without saved overrides. On an existing installation, set the key through Models for any saved Editorial URL. Startup leaves an environment key unused when a saved URL points to a different origin.

Before rolling back, review the saved Editorial URL. Versions before this change use Thinking’s API key for an explicit Editorial endpoint. Clear the explicit Editorial URL before downgrading unless you intend that provider to receive the Thinking credential. An empty Editorial URL uses the Thinking endpoint with its own credential.
