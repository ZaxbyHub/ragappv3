# General Chat operator guide

General Chat uses a separate service, temporary SQLite store and offline file parser. Inside Meridian it uses the chat models already configured in **Settings → Models**. It has no vault selector and does not import conversations or files into Meridian knowledge stores.

## Use General Chat inside Meridian

Sign in normally and choose **General Chat** in the left sidebar or **More → General Chat** on mobile. The page stays on the current site. Bookmark `/meridian/general-chat` when deployed under `/meridian`. Refreshing opens the workspace with a new scoped grant. Any signed-in active user can open it when the feature is enabled.

**Auto** researches substantive questions by default when web access is ready. **Deep Research** lets you edit a plan before running it. A plan marked `Research: no` skips search even if it still contains queries. **Web off** disables research. The browser remembers that choice for your account and the service saves changes to an existing thread before the next message. The selected model can use this thread and its temporary files. Only filtered search terms go to the dedicated research worker. Derived terms can still disclose sensitive details.

In Auto, a standalone greeting such as “Hello!” skips planning and search even after a researched answer. A greeting followed by a question still goes to the planner. For follow-ups, General Chat compares the proposed terms with the current question and thread before searching. It ranks search results and passages for relevance and limits each fetch batch to two simultaneous reads. Check the cited passage for each claim. Matching names and dates cannot establish that a source supports the entire claim.

To mark a particular label as private, put it on its own line, for example `Private label: COBALT-ORCHID`. Quote a single value if it contains a comma or instruction-like punctuation. General Chat filters recognized labels from model context, research queries and streamed answers, including common changes of case, spaces and dashes. The original file remains in the thread. This safeguard cannot recognize every sensitive detail or paraphrase. Use Web off for confidential material.

If web research is unavailable, local chat remains usable. If chat itself is unavailable, retry after the service is restored. Sign out to revoke access. After expiry or revocation, reopen the workspace from Meridian.

In the embedded deployment, use the sidebar or mobile menu. General Chat is omitted from the command palette because its availability depends on separate capability discovery. Deploy matching frontend, Meridian and chat service builds together. Refresh cached clients after switching modes.

Both standalone and embedded clients respect explicit no-search decisions. A blank Deep Research plan yields a local answer and a warning. A failed upload, plan or temporary network interruption leaves the session open for retry. Sign-out, revocation and confirmed authorization outages clear the view. A grant lasts up to 30 minutes and can outlive passive expiry of a Meridian session. Sign out explicitly on shared devices.

## Deploy on the existing site

Use one overlay at a time. Keep the existing host, TLS, public listener, reverse proxy and deployment prefix. The existing-site overlay needs no `GENERAL_CHAT_ORIGIN`. Set the frontend base to the existing Meridian prefix as usual. Run the app and isolated services as Linux containers, one worker per service. Use disposable data and a separate Compose project for staging.

1. Check the existing Thinking and Instant configurations in **Settings → Models**. At least one must be configured. General Chat lists configured modes with Meridian's default first. Unified mode can use one endpoint for both. No separate gateway, model list or embedder is needed for General Chat. Only use providers approved to process chat text, file excerpts and research results. Disable provider-side tools, memory and prompt logging. A remote provider receives model inputs even with Web off.
2. Layer `docker-compose.general-chat-embedded.yml` over `docker-compose.yml` and your site-specific internal service definitions. Verify with `docker compose -f docker-compose.yml -f docker-compose.general-chat-embedded.yml -f site.yml config --quiet`. Start only in the approved environment. Verify socket ownership after volume initialization. No chat service publishes a port. Meridian can open the chat socket but cannot mount the chat store. The data route accepts only defined chat operations and a live scoped bearer. It strips cookies and parent headers, forbids redirects, and serves JSON or streamed NDJSON with caching and sniffing disabled. The UI renders Markdown without raw HTML, omits remote images and only activates external HTTP(S) links from cited sources.
3. Connect only the research worker and the dedicated Donsetch service's MCP listener to the internal `general_research` network. For example, give that listener the network alias `donsetch`. The worker publishes no ports and cannot reach arbitrary external URLs. Only Donsetch has its own separate public internet access. Keep Meridian, inference, chat, parser, storage and shared services off this network. A remote MCP URL requires a site-provided dedicated route reachable from this isolated network.
4. In **Settings → Maintenance → General Chat**, enable General Chat and enter the exact Streamable HTTP endpoint, for example `http://donsetch:8081/mcp`. Enter an optional bearer key separately. Save and choose **Test connection**. A blank endpoint keeps chat available without research. Open a new chat to try Auto. A remembered Web off preference still takes precedence.

### Embedded inference

When upgrading, remove the old chat inference network attachment from any site overlay. Embedded mode ignores the standalone `GENERAL_CHAT_MODEL_URL` and `GENERAL_CHAT_MODELS`. Recreate both containers together. General Chat has networking disabled. Its API, parser, grant checks, inference and research use separate Unix sockets. The parent creates `inference.sock` beside `grants.sock` on the named grants volume. Keep the same application UID in both containers and mount the directory read-only in chat. Neither the parser nor the research worker receives this mount.

Meridian resolves each mode against current settings and sends only the supplied General Chat messages to its inference client. Credentials stay in Meridian. The socket accepts mode discovery, planning and answering. Generation requires a live grant. Reopen the workspace after changing modes in Settings. Removing a mode blocks new requests for that mode. Readiness checks configuration and socket availability. Verify the provider with an actual turn. The main application's embedding health is a separate check.

Embedded Auto answers that use public sources require the selected endpoint to accept the OpenAI-compatible `response_format` with type `json_schema`. Configuration readiness does not test this capability. Run a cited Auto question in each configured mode before enabling General Chat for users. If the endpoint rejects structured output, the sourced turn reports an error and does not retry as a free-form answer.

Embedded planning starts with up to 600 tokens. Only when the provider reports a length limit with no visible plan, Meridian retries once with up to 2,048 tokens. The retry stays on the same model within the original planning deadline. A partial plan never authorizes a search. Answers allow up to 8,192 tokens including reasoning, within the parent's five-minute inference deadline. Smaller token limits in Settings → Models always apply.

For troubleshooting, the parent logs the operation, effective token budget, normalized finish reason, whether the provider supplied visible text and a status category. Inspect these fields before attributing an incomplete answer to token exhaustion. For a reasoning model that exhausts the planning budget, verify the model's reasoning controls in Settings. If necessary set a supported planner-only override on the parent with `GENERAL_CHAT_PLANNER_ENABLE_THINKING=false` or `GENERAL_CHAT_PLANNER_REASONING_EFFORT=none`. Check for a visible Auto query. Answer streaming retains the selected mode's reasoning controls.

### Research configuration and trust

The admin's saved endpoint is the only destination for embedded research. Remove the previous policy directory mount and duplicate endpoint variables from site overrides. Recreate the parent, chat and research containers with the updated overlay. No external monitor or approval file is required. Keep the same application UID across these containers. The dedicated `general_donsetch` volume carries a private configuration socket from Meridian to the worker. Only the worker receives the optional key. Chat, its model and the parser never receive it. Changing the destination requires entering the key for that destination again. Save changes and reopen General Chat to get a fresh grant.

Embedded chat receives an opaque configuration revision. Saving a new URL or rotating a key invalidates old grants and research requests. Each worker request checks the current revision. The worker fetches only URLs discovered by searches in the same job. The model cannot supply a fetch target or select other MCP tools. The browser does not load remote images and only enables links that match source records.

The administrator is trusting this service to process filtered queries and links. Use a dedicated instance whose deployment enforces public-only DNS, connections, redirects and browser subrequests, including IPv6. Keep rendering disabled unless its network isolation has been verified. Use TLS for credentials outside a trusted private network. Never put credentials, query strings or fragments in the endpoint.

**Test connection** asks the worker to initialize MCP and list tools at the saved URL. It checks for `web_search` and `web_fetch` without searching or fetching. It cannot certify network policy or answer quality. Routine status checks use only the private sockets. An unreachable worker disables research. If the configured MCP service fails during a turn, chat can continue with a warning and no verified web evidence. Test a real question after setup.

### Acceptance and rollback

Use two disposable non-admin accounts on the production-style prefixed build. Verify sidebar and mobile keyboard navigation, refresh, back/forward, anonymous denial, thread and file separation, and transcript removal after logout, account changes and broker loss. With synthetic public content, correlate a streamed cited answer with actual search and fetch calls. Compare worker counts before and after Web off, plan review, and an explicit no-search plan. Disconnect the worker and verify local chat. Record exact image revisions and check the merged revision separately from PR CI.

Treat healthy startup, network-policy approval, and rollback after accepted writes as separate gates. Before rollout rehearse disabling the feature, draining turns and reverting the app and service images against disposable data. Preserve the previous image digests. After live writes, quiesce writes and establish data compatibility before reverting. Do not drop volumes or restore an old identity database over new user data. Keep the feature disabled if the rollback rehearsal fails.

## Provision the standalone service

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

Search terms are generated from the current conversation and attachments. Filtering can miss personal names, organizations, project names and other sensitive details. Set `GENERAL_CHAT_PRIVATE_TERMS` to a comma-separated list of sensitive terms to exclude. Donsetch may send a query to multiple search engines and retain cache entries or logs outside Meridian. Deleting a chat cannot recall those requests. Do not submit material that must stay confidential with Web on. Web off still sends content to the configured model. Source links open external sites. Review linked passages before relying on an answer.

## Local development

Build the frontend with `npm run build` in `frontend/` and set `GENERAL_CHAT_STATIC` to the absolute path of the resulting `dist` directory in the isolated service. Rebuild after editing the UI. Use the separate General Chat origin and launch from Meridian. The main Vite development server proxies API calls to Meridian and cannot host an authenticated General Chat session.

## Verify before rollout

Use disposable data. Confirm the service cannot open a vault, mount the main database, reach a private API or use arbitrary internet destinations. Check that a synthetic product identifier from a quote informs a follow-up search, while private reference numbers, the full file and the transcript stay out of the Donsetch request. Confirm Web off produces no MCP calls, another account cannot read the thread, and deletion, logout and expiry end access. Verify a JavaScript-rendered source through the deployment's own Donsetch gateway. The test suite uses controlled services and cannot establish the network policy of a particular deployment.
