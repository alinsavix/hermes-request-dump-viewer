# Hermes Request Dump Viewer

A Hermes Agent plugin for inspecting captured LLM request dumps in Hermes Desktop or the web dashboard. If you want to see the *exact* back-and-forth between your clanker and your LLM provider, including the system prompt and tool calls, this is the tool for you!

Features, all available in the **Request Dumps** dashboard tab:
- Adds a real-time toggle for capturing LLM requests (equivalent to setting HERMES_DUMP_REQUESTS=true)
- And a button for deleting all `request_dump_*.json` files in Hermes' sessions directory
- See a quick overview of your sessions, showing character counts and estimated token usage, and the top sources of token use
- Study every bit of your session, message-by-message, including system prompt, user messages, LLM responses, tool calls and results, etc.
- Break down your system prompt, section-by-section, so that you can figure out that you have *waaaaay* too many skills enabled
- Show the schema of the various enabled tools
- See diffs between requests, so you can see if something is screwing up your prefix caching
- Supports both Chat Completion and Responses-style requests
- Download the raw JSON if the web UI just isn't detailed enough

## Requirements

- Hermes Agent with the general plugin system and web-dashboard plugin system
- Hermes Agent `>=0.21.5` providing the `pre_api_request` hook and
  `HERMES_DUMP_REQUESTS` request-capture path
- Python 3.11–3.14

## Installation

Install the published plugin directly from GitHub:

```bash
hermes plugins install alinsavix/hermes-request-dump-viewer --enable
```

For a reproducible installation, pin an exact 40-character commit SHA.
Replace `<FULL_COMMIT_SHA>` below with a commit SHA from this repository:

```bash
hermes plugins install alinsavix/hermes-request-dump-viewer \
  --ref "<FULL_COMMIT_SHA>" \
  --enable
```

Restart the Hermes gateway and dashboard after installation.

The plugin is opt-in. Verify that it is enabled:

```bash
hermes plugins
```

## Hermes Desktop

The installed package includes a native **Request Dumps** workspace page, not an embedded dashboard. Enable the agent plugin for the selected agent, then use the Desktop Plugins manager to rescan and enable **Request Dumps** separately. Open it from the sidebar or search for **Open Request Dumps** in the command palette. No separate web dashboard is needed. Desktop needs a build with the unified plugin SDK, `ctx.rest`, React Query and `ctx.files`.

- Use **Sessions** to show or hide the filterable list. Select a numbered bar to inspect a snapshot. Bar height represents estimated tokens; the header shows the change from the preceding request. **Diff** compares messages against that request, not a measurement of cache hits.
- In **Overview**, select a source, prompt section, schema or warning to inspect it. **Messages** indents each turn under its user prompt. **Group results** places results directly below the matching call, retaining original message numbers and JSONPaths. Choose **Request order** to see the original sequence. Open a message once to see its arguments. Expanded results show the original call without a separate navigation button. Prompt map includes both system and developer instructions, including structured text blocks and the top-level `system` field of Anthropic Messages and Bedrock Converse requests (shown in Messages as a **Top-level system** message). Each injected source gets its own entry: SOUL.md, each project context file (AGENTS.md, CLAUDE.md, .hermes.md, .cursorrules), MEMORY.md, USER.md and each plugin section. A file's own headings stay inside its entry. Use role filters or Enter / Shift+Enter to open matching rows. The stored session outcome is separate from the provider request. **Details** includes redacted request metadata, options, response and error information.
- **Capture** shows the requested setting, not gateway acknowledgement. Enable it only briefly, send a message, then **Refresh** and stop capture. The hook needs to run in the gateway process: an isolated plugin host cannot change the gateway environment.
- Exports use Desktop’s folder picker and never overwrite files. Folder grants can be revoked in the plugin manager. Raw export reads the original dump only after confirmation. **Delete all dumps** affects all matching files for that agent, not just filtered rows.

For development, edit `ui/desktop.mjs` and `ui/desktop.css`. Run `npm run build:desktop` to regenerate the checked-in `desktop/plugin.js` (including shared dashboard renderers), then `npm test` with Node 24. Desktop loads an app-level copy; rescan after editing an installed package. No build step is needed for users.

## Web dashboard usage

Open the **Request Dumps** tab in the Hermes web dashboard. Capture is disabled
at gateway startup. Turn on **Preflight capture** only when investigating a
request; it writes request dumps for subsequent requests until turned off or
the gateway process ends.

Capture is process-wide: in a multi-profile gateway, enabling it from one
profile can capture requests handled for other profiles sharing that gateway.
Turn it on only for the investigation window, then turn it off.

The viewer reads dumps from Hermes' sessions directory. Redacted views are the
default. **Raw downloads contain the original request object and may include
private prompts, authorization headers, cookies, tokens, URLs, tool arguments,
or other sensitive data.** Only use raw download and deletion controls when
you understand the local dashboard's access boundary.

## Limits

Token counts are estimates, redaction is best-effort, and individual dumps
larger than 32 MiB cannot be opened in the viewer.

## Screenshots

The viewer provides several ways to inspect a captured request without losing
the structure of the original conversation. Images are capped for readability
in the repository view; open one in a new tab to see the full-resolution image.

### Overview

<img src="assets/screenshots/01-overview.jpeg" alt="Request overview with composition and token estimates" width="800">

### Messages

<img src="assets/screenshots/02-messages.jpeg" alt="Messages view" width="800">

<img src="assets/screenshots/02-messages-detail.png" alt="Expanded message and tool result contents" width="800">

### Prompt map

<img src="assets/screenshots/05-prompt-map.jpeg" alt="Prompt map" width="800">

<img src="assets/screenshots/06-prompt-detail.jpeg" alt="Prompt detail" width="800">

### Schemas

<img src="assets/screenshots/04-schemas.jpeg" alt="Schema inspection" width="800">

### Request diffs

<img src="assets/screenshots/07-diff.png" alt="Request diff" width="800">

## Security notes

- The plugin runs Python in-process with Hermes and is not sandboxed.
- The plugin reads matching request dumps from Hermes' sessions directory and
  reads Hermes' `state.db` without modifying it to correlate messages with
  captured requests.
- The capture switch writes only its own state file under
  `<HERMES_HOME>/plugin-data/request-dump-viewer/` and, through its registered
  gateway hook, sets or clears `HERMES_DUMP_REQUESTS` for the current gateway
  process immediately before a provider request. That environment setting is
  process-wide, so a multi-profile gateway can capture requests from another
  profile while capture is enabled.
- It makes no network or shell calls, uses no telemetry, and never reads
  credential stores.
- Request dumps are local files, but dashboard access should still be treated as privileged.
- Redaction is best-effort and cannot recognize every secret embedded in arbitrary prompt text or tool payloads.
- Raw JSON download requires an explicit confirmation in the UI.
- Dump deletion is restricted to files matching `request_dump_*.json` in Hermes' sessions directory.
- Do not enable preflight capture in a shared or sensitive deployment unless the resulting data is acceptable to retain locally.

## Compatibility and versioning

The plugin follows semantic versioning. The plugin manifest and dashboard
manifest use the same release version. When Hermes changes the dashboard SDK,
API route contract, request-dump format, or `pre_api_request` hook, update the
compatibility notes and tests before releasing.

## Development checks

**Review fork changes before approving CI or running hooks locally.** PR checks execute code from the proposed revision, including tests and build scripts. The workflows use GitHub-hosted runners with read-only repository permissions; that does not prevent execution. To require review before runs from returning external contributors too, select **Require approval for all external contributors** under the repository’s **Settings → Actions → General**. This policy is separate from the workflow files.

Use a development clone, not your live plugin directory. With Git, uv, Node 24 and pre-commit 3.2+ installed, run:

```sh
npm ci --ignore-scripts
pre-commit install
pre-commit run --all-files
```

`pre-commit install` installs both hooks. Commit checks cover repository hygiene, staged secrets and captures, Python lint and formatting, Prettier for editable JS/CSS, JavaScript syntax and (when present) the generated Desktop bundle. In a checkout with Desktop support, after editing the Desktop source or shared dashboard code, run `npm run build:desktop` and stage the generated file. The privacy checks are best-effort; use synthetic fixtures only. They do not verify candidate secrets against external services.

Pre-push runs only pytest (`pre-commit run --hook-stage pre-push --all-files`). Its existing distribution test opens a temporary source archive to check the included files. Nothing is published. Run `npm test` manually for the React suite; browser and Desktop UI testing are manual.

CI runs on Linux for pull requests and pushes to `main`. It checks the bundle, JavaScript syntax, Python 3.11–3.14, manifests and wheel contents. Pull requests also run the official validator against pinned Hermes v1.0.8. The separate **Hermes Desktop compatibility** workflow runs on pull requests or manual dispatch. It runs offline checker fixtures in all checkouts. When `desktop/plugin.js` exists it also compares the shipped plugin’s required API names with Desktop source in v1.0.0, v1.0.8 and `main` (advisory). It does not run upstream code or verify runtime behavior. To run the source comparison locally:

```sh
node tests/checks/check-hermes-sdk.mjs /path/to/hermes-agent
```

## License

Copyright (C) 2026 TDV Alinsa.

This project is licensed under the GNU Affero General Public License, version 3
or any later version (AGPL-3.0-or-later). See [LICENSE](./LICENSE).
