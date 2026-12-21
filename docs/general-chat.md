# General Chat operator guide

General Chat runs outside Meridian's knowledge service. It has its own web origin, local model gateway, SQLite store and offline file parser. Users launch it from the Chat header. **Web on** is the default when a Donsetch endpoint is configured. Turn the web off to keep a conversation out of search. Use Deep Research for editable, multi-query research.

## Provision the optional service

1. Use individual Meridian accounts. Choose a separate HTTPS hostname such as `research.example.net`. Do not share parent-domain cookies, a service worker, storage or analytics with Meridian. Use a host-only cookie policy. The isolated site occupies the root of its hostname, even when Meridian runs under a path prefix.
2. Provide a dedicated local OpenAI-compatible chat completions server. Disable tools, logging of prompts and provider-side conversation memory. Give it no access to the internet, user accounts, knowledge stores or Meridian APIs. Set the model list to IDs served there. Both planning and answers use this gateway.
3. For research, provide a dedicated Donsetch **Streamable HTTP** MCP endpoint supporting `web_search` and `web_fetch`. A desktop stdio registration alone does not expose this endpoint. Only expose this service privately to the chat container. If authentication is required, terminate it at a dedicated gateway. Never put secrets in the URL. No standalone Chromium daemon is needed.
4. Add the following to your deployment environment, replacing example hosts and model names. Keep the endpoint list empty for offline-only operation.

```dotenv
GENERAL_CHAT_ORIGIN=https://research.example.net
GENERAL_CHAT_MODELS=local-small,local-large
GENERAL_CHAT_MODEL_URL=http://inference:8080/v1
GENERAL_CHAT_MCP_ENDPOINTS=http://donsetch:8081/mcp
```

5. Layer `docker-compose.general-chat.yml` over your existing Compose configuration. Attach the local inference service to **general_inference** with the alias `inference` and only the dedicated Donsetch ingress to **general_research** with the alias `donsetch`. Define these services in your own site overlay. Do not attach General Chat to the default, host or unrestricted outbound network. The example hostnames resolve only after these services are attached. The parser runs with networking disabled. The research worker shares no application network or content storage with Meridian or the chat service. It receives bounded query jobs over a Unix socket. The service connects to the parser through a second socket.

   Only add an endpoint to the allowlist after verifying that its operator restricts outbound traffic at the network layer to public web destinations, including DNS, redirects and browser subrequests. Deny loopback, reserved, private, metadata, application and internal addresses, including IPv6. The overlay cannot enforce policies inside a separately operated Donsetch instance. Keep the allowlist empty if its policy is unknown. Use a comma-separated list without spaces.
6. In your site overlay, attach an ingress proxy and General Chat to a dedicated internal network. Route the separate HTTPS host through that proxy to the General Chat listener on port 9091. The overlay also requests a loopback-only port mapping, which some engines ignore on internal networks. Disable proxy buffering and caching, allow streamed responses, enforce a 6 MiB request limit, set a timeout above five minutes and disable content logging. Never proxy the Meridian API on this hostname. Start the stack with the same Compose project name used for Meridian. For example, run `docker compose -f docker-compose.yml -f docker-compose.general-chat.yml -f site.yml up -d --build`.
7. In **Settings → Maintenance → General Chat**, enter an exact URL from the comma-separated `GENERAL_CHAT_MCP_ENDPOINTS` list, select **Enable General Chat** and save. Both services check the allowlist. Return to Chat and click **General Chat**. Changing the endpoint or disabling the feature invalidates outstanding grants.

## Data and limits

Meridian issues a random, 30-minute bearer grant after authentication and CSRF validation. Its single application worker keeps only a digest, subject, deadline and approved endpoint in memory. General Chat sends the 32-byte digest over a dedicated Unix socket for each request. A valid response contains the subject and endpoint. Closing Meridian clears grants, and a missing broker denies access. This deployment requires Linux containers and one Meridian worker. Reopen General Chat from Meridian after expiry. Logging out revokes the user's General Chat grants across tabs. Discard the chat store before reusing account IDs or restoring a different identity database.

General Chat keeps its own temporary thread history, extracted text, queries and citations. Uploads accept UTF-8 text, Markdown and text PDFs, up to eight files of 5 MiB each, 40 PDF pages and 120,000 extracted characters per file. Original bytes are discarded after parsing. The model uses bounded context, so large files and long threads may be excerpted. Threads expire after 24 hours of inactivity. Each account may keep up to 50 threads with up to 100 messages each. Start a new thread before a question and reply would exceed that limit. Deletion and expiry remove records from the active store. SQLite overwrites deleted cells, but journal files, snapshots and underlying storage may retain copies. Exclude the temporary volumes from backups. Neither removal nor expiry deletes content already sent to external search providers.

Search terms are generated from the current conversation and attachments. Filtering can miss personal names, organizations, project names and other sensitive details. Set `GENERAL_CHAT_PRIVATE_TERMS` to a comma-separated list of sensitive terms to exclude. Donsetch may send a query to multiple search engines and retain cache entries or logs outside Meridian. Deleting a chat cannot recall those requests. Do not submit material that must stay confidential with Web on. Web off still sends content to the configured local model. Source links open external sites. Review linked passages before relying on an answer.

## Local development

Build the frontend with `npm run build` in `frontend/` and set `GENERAL_CHAT_STATIC` to the absolute path of the resulting `dist` directory in the isolated service. Rebuild after editing the UI. Use the separate General Chat origin and launch from Meridian. The main Vite development server proxies API calls to Meridian and cannot host an authenticated General Chat session.

## Verify before rollout

Use disposable data. Confirm the service cannot open a vault, mount the main database, reach a private API or use arbitrary internet destinations. Check that a synthetic product identifier from a quote informs a follow-up search, while private reference numbers, the full file and the transcript stay out of the Donsetch request. Confirm Web off produces no MCP calls, another account cannot read the thread, and deletion, logout and expiry end access. Verify a JavaScript-rendered source through the deployment's own Donsetch gateway. The test suite uses controlled services and cannot establish the network policy of a particular deployment.
