# General Chat operator guide

General Chat is an optional conversation and project workspace with its own SQLite database, deletion ledger and offline parser. Inside Meridian it uses the local chat models already configured in **Settings → Models**. It cannot open a vault, search another Meridian tool, or import its conversations, projects and files into Meridian knowledge stores.

## Use General Chat inside Meridian

Sign in normally and choose **General Chat** in the left sidebar or **More → General Chat** on mobile. The page stays on the current site. Bookmark `/meridian/general-chat` when deployed under `/meridian`. Refreshing opens the workspace with a new scoped grant. Any signed-in active user can open it when the feature is enabled.

**Web · Auto** is the default when web access is ready. You can talk through a problem, draft a message, edit a document, or build something in the same conversation. Auto answers ordinary conversation and straightforward writing or coding requests locally. For a mixed request, such as drafting an announcement about a new release, it can research public details and still return the requested draft.

**Deep research** lets you review and edit a plan before public work begins. A plan marked `Research: no` skips search even if it still contains queries. **Web off** stops public research and saves a preference for your account. The local model can still use the conversation, its attachments and the project files you selected. Public queries are derived locally from this context. A short query can disclose a sensitive topic. Choose Web off before entering confidential material.

Auto handles ordinary conversation directly and can bring in public evidence when a fact might have changed. It uses the server clock, your time zone and any requested cutoff. It can refine searches when sources are stale, thin or conflicting. It limits simultaneous page reads to two. Open research activity and sources to check the queries, dates and supporting passages. A second local pass checks cited research prose against those passages before publication. It can withhold unsupported sentences. Check consequential claims yourself.

Use **Copy** beneath a completed reply to copy the whole response, including its Markdown and original spacing. Where available, choose **Export** to set a file format and title, or **Read aloud** for local narration. Press Escape in the export options to return to the button. The **+** menu explains which local media tools are unavailable.

Use **Copy code** or **Download code** on a completed code block. The language label only helps choose a filename extension. Unrecognized and unlabeled blocks download as plain text. If a reply ends partway through a block, you can recover the available text with **Copy partial code** or **Download partial text**. Open a complete block in Canvas to compare, edit, version and export it. Language tags do not authorize execution. A static review can suggest tests. To run checks, select the files of a saved version and choose a qualified offline profile. Inspect the recorded platform, fixture, checks and cleanup. A preview and a test run have separate outcomes.

In Meridian, **Activity** has its own space below the composer. Expand it to check background jobs. **Hide** returns focus to Activity. While reading earlier messages, use **Jump to latest message** to follow the response again.

General Chat screens the linked project name and recognized project labels before preparing a web query and again before sending it to Donsetch. The local assistant can still discuss the project and use selected files. Public terms from those files can be searched. A label in unstructured text may go unrecognized.

To mark a particular label as private, put it on its own line, for example `Private label: COBALT-ORCHID`. Quote a single value if it contains a comma or instruction-like punctuation. General Chat filters recognized labels from model context, research queries and streamed answers, including common changes of case, spaces and dashes. The original file remains in the thread. This safeguard cannot recognize every sensitive detail or paraphrase. Use Web off for confidential material.

If web research is unavailable, local chat remains usable. If chat itself is unavailable, retry after the service is restored. Sign out to revoke access. After expiry or revocation, reopen the workspace from Meridian.

### When an answer stops

General Chat warns you five minutes before your access expires. If Meridian rejects a request before accepting the question, you can edit the restored draft. If an accepted request fails, **Retry** sends the same question, model choice and research plan. It reuses the saved question. If the evidence or settings have changed, review them and start a new turn.

When the model reaches its output limit, General Chat automatically asks it to continue. One answer can span up to four model responses within five minutes and 100,000 characters. **Stop** remains available throughout.

If the model confirms a length stop and General Chat cannot start another segment within those limits, it saves only the text that passed its output checks and marks it **Incomplete**. A sourced answer needs at least one supported claim. General Chat omits unsupported claims and keeps code blocks alongside supported claims. Choose **Continue** on the latest eligible answer to resume with the saved evidence. Continuing makes no new web requests.

Choosing **Stop**, losing access, hitting a limit mid-stream or encountering a provider error discards unfinished output. Restarting the service never resubmits an interrupted question automatically. In a saved conversation, the original request can be retried if it is still the latest question.

If an incomplete answer used a draft selection, **Continue** needs the same project revision, lines and text. General Chat can reuse your selection while you stay in the conversation. After a reload, select the original text again in the project editor. General Chat checks that it matches without saving a copy of your unsaved selection.

### Save work or use a temporary chat

New conversations are saved by default. Rename or pin a thread, branch an earlier exchange or export it from conversation options. Editing an older question starts a separate branch. **Start temporary chat** keeps messages and attachments in a session-specific memory database. It skips durable history and project linkage. End the chat explicitly to clear it immediately. A grant expiry, sign-out or service restart also ends access.

Use a project to keep working files across conversations. Link the chat deliberately, choose which files to include, and save edits before asking about a version. Sending a selection adds the chosen draft text to that turn. The project does not grant access to other conversations. If another window saved a version, compare with the new head before changing it. Restore creates another version. Deleting a project removes its files and versions. Save any needed exports first.

The [file and media guide](general-chat-media.md) explains local parsing, dictation, screenshots, voice and image operations. The [Office guide](general-chat-office.md) covers editable documents, workbooks and slides. Optional model actions appear only when their local service responds. The [isolated run guide](general-chat-runs.md) describes independent checks, interactive previews and controlled repairs. With no qualified guest you can still edit, review and export.

In the embedded deployment, use the sidebar or mobile menu. General Chat is omitted from the command palette because its availability depends on separate capability discovery. Deploy matching frontend, Meridian and chat service builds together. Refresh cached clients after switching modes.

Both standalone and embedded clients respect explicit no-search decisions. A blank Deep Research plan yields a local answer and a warning. A failed upload, plan or temporary network interruption leaves the session open for retry. Sign-out, revocation and confirmed authorization outages clear the view. A grant lasts up to 30 minutes and can outlive passive expiry of a Meridian session. Sign out explicitly on shared devices.

## Deploy on the existing site

Run a single General Chat service worker for each chat data directory. The worker holds a SQLite lock in `general-chat/service-owner.sqlite3` while it is active. A second worker stops before restart recovery can change live requests. Stop the first worker before a restart or upgrade. The operating system releases its lock on exit, including after a crash. Leave the lock file in place.

Use one overlay at a time. Keep the existing host, TLS, public listener, reverse proxy and deployment prefix. The existing-site overlay needs no `GENERAL_CHAT_ORIGIN`. Set the frontend base to the existing Meridian prefix as usual. Run the app and isolated services as Linux containers, one worker per service. Use disposable data and a separate Compose project for staging.

1. Check the existing Thinking and Instant configurations in **Settings → Models**. Configure at least one approved local endpoint. Unified mode can use one endpoint for both. General Chat needs no separate inference gateway, model list or embedder. Public model endpoints are unsupported. Disable provider-side tools, memory, prompt logging and external forwarding. Model traffic stays on the approved infrastructure even with Web off.
2. Layer `docker-compose.general-chat-embedded.yml` over `docker-compose.yml` and your site-specific internal service definitions. Verify with `docker compose -f docker-compose.yml -f docker-compose.general-chat-embedded.yml -f site.yml config --quiet`. Start only in the approved environment. Verify socket ownership after volume initialization. No chat service publishes a port. Meridian can open the chat socket but cannot mount the chat store. The data route accepts only defined chat operations and a live scoped bearer. It strips cookies and parent headers, forbids redirects, and serves JSON or streamed NDJSON with caching and sniffing disabled. The UI renders Markdown without raw HTML, omits remote images and only activates external HTTP(S) links from cited sources.
3. Connect only the research worker and the dedicated Donsetch service's MCP listener to the internal `general_research` network. For example, give that listener the network alias `donsetch`. The worker publishes no ports and cannot reach arbitrary external URLs. Only Donsetch has its own separate public internet access. Keep Meridian, inference, chat, parser, storage and shared services off this network. A remote MCP URL requires a site-provided dedicated route reachable from this isolated network.
4. In **Settings → Maintenance → General Chat**, enable General Chat and enter the exact Streamable HTTP endpoint, for example `http://donsetch:8081/mcp`. Enter an optional bearer key separately. Save and choose **Check saved connection**. A blank endpoint keeps chat available without research. Open a new chat to try Auto. A remembered Web off preference still takes precedence.

### Embedded inference

When upgrading, remove the old chat inference network attachment from any site overlay. Embedded mode ignores the standalone `GENERAL_CHAT_MODEL_URL` and `GENERAL_CHAT_MODELS`. Recreate both containers together. General Chat has networking disabled. Its API, parser, grant checks, inference and research use separate Unix sockets. The parent creates `inference.sock` beside `grants.sock` on the named grants volume. Keep the same application UID in both containers and mount the directory read-only in chat. Neither the parser nor the research worker receives this mount.

Meridian resolves each mode against current settings and sends only the supplied General Chat messages to its inference client. Credentials stay in Meridian. The socket accepts mode discovery, planning, citation checks and answering. Generation requires a live grant. Reopen the workspace after changing modes in Settings. Removing a mode blocks new requests for that mode. Readiness checks configuration and socket availability. Verify the provider with an actual turn. The main application's embedding health is a separate check.

Embedded Auto answers that use structured public claims require the selected endpoint to accept the OpenAI-compatible `response_format` with type `json_schema`. Configuration readiness does not test this capability. Run a cited Auto question in each configured mode before enabling General Chat for users. If the endpoint rejects structured output, the sourced turn reports an error and does not retry as a free-form answer.

Embedded Auto gives the local planner up to 2,048 tokens per decision. It can ask for one more decision if a plan is unusable or a changing public question warrants a second look. The second attempt starts from the user's request and scoped context. It cannot send terms from a declined plan. Deep Research planning starts with 600 tokens. Only when the provider reports a length limit with no visible Deep plan does Meridian retry once with up to 2,048 tokens, on the same model and within the original deadline. A partial plan never authorizes a search. For each answer segment, the embedded service requests up to 8,192 tokens including reasoning. Smaller limits in Settings → Models still apply. The standalone service requests up to 2,048 tokens per segment. Automatic continuation shares the original five-minute answer budget across all segments.

For troubleshooting, the parent logs the operation, effective token budget, normalized finish reason, whether the provider supplied visible text and a status category. Inspect these fields before attributing an incomplete answer to token exhaustion. For a reasoning model that exhausts the planning budget, verify the model's reasoning controls in Settings. If necessary set a supported planner-only override on the parent with `GENERAL_CHAT_PLANNER_ENABLE_THINKING=false` or `GENERAL_CHAT_PLANNER_REASONING_EFFORT=none`. Check for a visible Auto query. Answer streaming retains the selected mode's reasoning controls.

### Research configuration and trust

The admin's saved endpoint is the only destination for embedded research. Remove the previous policy directory mount and duplicate endpoint variables from site overrides. Recreate the parent, chat and research containers with the updated overlay. No external monitor or approval file is required. Keep the same application UID across these containers. The dedicated `general_donsetch` volume carries a private configuration socket from Meridian to the worker. Only the worker receives the optional key. Chat, its model and the parser never receive it. Changing the destination requires entering the key for that destination again. Save changes and reopen General Chat to get a fresh grant.

Embedded chat receives an opaque configuration revision. Saving a new URL or rotating a key invalidates old grants and research requests. Each worker request checks the current revision. The worker fetches only URLs discovered by searches in the same job. The model cannot supply a fetch target or select other MCP tools. The browser does not load remote images and only enables links that match source records.

The administrator is trusting this service to process filtered queries and links. Use a dedicated instance whose deployment enforces public-only DNS, connections, redirects and browser subrequests, including IPv6. Keep rendering disabled unless its network isolation has been verified. Use TLS for credentials outside a trusted private network. Never put credentials, query strings or fragments in the endpoint.

**Check saved connection** initializes MCP and lists `web_search` and `web_fetch` without opening a public page. **Check public search and page read** makes a real synthetic query and reads a result using the saved settings. It sends no chat or file text. Neither operation certifies the service's network policy or answer quality. Routine readiness checks use private sockets. A worker outage disables research. A service failure during a turn can still leave a usable local answer with a warning.

### Acceptance and rollback

Upgrade the Meridian parent, General Chat, parser and research worker together using images from one revision. Drain active turns first. The parent must recognize the Auto planning operation, and the worker must accept both bounds of a dated query. A mixed deployment can show a planning or research outage. Do not retry against an older worker with the dates removed. Restore the previous matched images as a set if a smoke check fails.

After changing images, reopen an older saved conversation and start a dated public lookup in each configured model. Check its requested dates, visible sources and any warnings again after refresh. Existing answers do not acquire new claims or research results. New answers retain their original public research status and warnings alongside their citations.

In either deployment, set `GENERAL_CHAT_AUTO_POLICY=classic` in the Compose environment and recreate the `general-chat` service to restore the earlier Auto decision prompt and its handling of implicit declines. Verify the effective value inside that service. Remove the override or set it to `search-first` and recreate the service to restore the default. This switch leaves query screening, the local planning budget, source selection and the worker unchanged. For a full version rollback, use the tested prior images and preserve the General Chat data and deletion ledger.

Use two disposable non-admin accounts on the production-style prefixed build. Verify sidebar and mobile keyboard navigation, refresh, back/forward, anonymous denial, thread and file separation, and transcript removal after logout, account changes and broker loss. With synthetic public content, correlate a streamed cited answer with actual search and fetch calls. Compare worker counts before and after Web off, plan review, and an explicit no-search plan. Disconnect the worker and verify local chat. Record exact image revisions and check the merged revision separately from PR CI.

Treat healthy startup, network-policy approval, and rollback after accepted writes as separate gates. Before rollout rehearse disabling the feature, draining turns and reverting the app and service images against disposable data. Preserve the previous image digests. After live writes, quiesce writes and establish data compatibility before reverting. Do not drop volumes or restore an old identity database over new user data. Keep the feature disabled if the rollback rehearsal fails.

For migration and recovery, record the identity database, General Chat database and independently retained deletion ledger as a set. Quiesce writes and back up SQLite consistently, including pending journal state. Verify the ledger binding before admitting readers. Keep the current deletion ledger outside the restoration of historical chat data. Startup replays deletions against the data before serving it. A missing or mismatched ledger on a bound database prevents startup. Never replace it with a fresh file. A backup taken before binding needs independent deletion evidence. Keep versions with saved work off older service images until you have rehearsed how those images handle the data and confirmed retention and deletion on restore.

Run the [synthetic replay](general-chat-acceptance/README.md) before a live qualification. Check local model availability under the ordinary three-GPU workload, including the other chat mode, embeddings and reranking. Record actual source support, simultaneous-user pressure, file and media fidelity, failure recovery, isolation and rollback on the exact candidate. A green fixture run cannot establish those deployment results.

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

Meridian issues a random, 30-minute bearer grant after authentication and CSRF validation. The single application worker keeps the grant digest and its scope in memory. The isolated controller resolves that digest over a dedicated Unix socket. The subject binds to a Meridian installation and the lifetime of an account. Reusing a numeric user ID does not transfer ownership. A missing broker denies access. This deployment requires Linux containers and one Meridian worker. Reopen General Chat from Meridian after expiry. Signing out revokes the user's grants across tabs.

The browser sends its scoped refresh cookie to `POST /api/auth/refresh/logout`. A signed-in user can sign out even when a password change is required. Meridian pauses new General Chat grants for that account while it removes the session and revokes its grants. Signing out in one tab clears the chat in other tabs for the same account. Other accounts can continue working.

If renewal replaces a cookie, a verified access token can still identify its own session. An expired token must name the same session as the refresh cookie. An account hint can prevent a mismatch but never authorizes sign-out. The older `/api/auth/logout` route cannot confirm sign-out without a refresh cookie.

If sign-out cannot be confirmed, the initiating tab clears General Chat and warns that sign-out is incomplete. A tab still signed in to that account can offer **Retry sign-out**. The sign-in page also offers recovery when this tab can identify its own unfinished attempt. Allow 15 seconds for an attempt still in progress. Retry in the same browser. A fresh interactive sign-in restores access after confirmed sign-out.

The isolated store retains saved threads, queries, cited passages, original attachment bytes, extracted representations and project history. Earlier expiring conversations keep their existing expiry unless the owner explicitly saves one. Earlier uploads with no original bytes can supply only their retained extracted text. Temporary session content stays outside the saved store. Each account has up to 50 threads with 100 messages each. A thread accepts eight attachments of up to 5 MiB each. A project holds up to 100 files and 20 MiB per snapshot with up to 100 versions. Account and history quotas can cap storage earlier. Large model inputs may be excerpted. Deleting active records cannot erase prior recipient logs, separate exports, snapshots or underlying storage. Protect the database and backup volumes accordingly.

Search terms are generated from the current conversation and attachments. Filtering can miss personal names, organizations, project names and other sensitive details. Set `GENERAL_CHAT_PRIVATE_TERMS` to a comma-separated list of sensitive terms to exclude. Donsetch may send a query to multiple search engines and retain cache entries or logs outside Meridian. Deleting a chat cannot recall those requests. Do not submit material that must stay confidential with Web on. Web off still sends content to the configured model. Source links open external sites. Review linked passages before relying on an answer.

## Local development

Build the frontend with `npm run build` in `frontend/` and set `GENERAL_CHAT_STATIC` to the absolute path of the resulting `dist` directory in the isolated service. Rebuild after editing the UI. Use the separate General Chat origin and launch from Meridian. The main Vite development server proxies API calls to Meridian and cannot host an authenticated General Chat session.

## Verify before rollout

Use disposable data. Confirm the service cannot open a vault, mount the main database, reach a private API or use arbitrary internet destinations. Check that a synthetic product identifier from a quote informs a follow-up search, while private reference numbers, the full file and the transcript stay out of the Donsetch request. Confirm Web off produces no MCP calls, another account cannot read the thread, and deletion, logout and expiry end access. Verify a JavaScript-rendered source through the deployment's own Donsetch gateway. The test suite uses controlled services and cannot establish the network policy of a particular deployment.
