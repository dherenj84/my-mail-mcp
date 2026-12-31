# My Mail MCP

![My Mail MCP — email tools for AI agents](assets/social-preview.jpeg)

A self-hosted, provider-configurable email MCP server. Yahoo is the initial target.
Built with FastMCP 4.1.3, pinned in `pyproject.toml` and `uv.lock`.
One stateless Python container; no database or application action quota.

## Status: mailbox management preview

Implemented: authenticated Streamable HTTP MCP, health endpoint, folder listing,
paginated text search, reading, flag updates, moving/copying, archiving,
trashing/restoring, permanent deletion, and creating/renaming/deleting user folders.
Message references include folder, UID and UIDVALIDITY to reject stale identifiers.
Read-only attachment retrieval returns MCP images, text resources, or binary resources.
Search pagination bounds the returned data, but currently searches all matching UIDs.

Planned: drafts and GitHub Actions deployment configuration.
OAuth (Auth0 JWT validation) is implemented; see [Auth0 setup](docs/auth0-setup.md).
Cloud Build deployment is configured. Sending is implemented but untested against live Yahoo SMTP. Yahoo reading has been manually verified locally through
VS Code Copilot. Mutation tools have automated coverage but have not been tested
against a live Yahoo mailbox; other providers and Cloud Run remain unverified.

## Tools

With more than one account configured, every tool except `list_accounts` requires an
`account` id (see [Multiple mailboxes](#multiple-mailboxes)); it is optional with one account.

| Tool | Inputs | Behavior |
| --- | --- | --- |
| `list_folders` | optional `account` | Lists folders and IMAP flags |
| `list_accounts` | None | Lists configured account ids and addresses |
| `search_messages` | `folder`, `query`, `limit`, `offset`, optional `since`, `before`, `from_address`, `unread_only` | Filtered search returning uid, subject, from, date and flags; empty query lists messages |
| `read_message` | `folder`, `uid`, `uid_validity` | Reads body and attachment metadata, including `attachment_id` |
| `get_attachment` | `folder`, `uid`, `uid_validity`, `attachment_id`, optional `account` | Retrieves one attachment without changing read status; subject to size limits |
| `update_flags` | `folder`, `uids`, `uid_validity`, optional `read`, `starred`, `answered` | Sets chosen flags without replacing others |
| `move_messages` | `folder`, `uids`, `uid_validity`, `destination` | Moves to an existing folder |
| `copy_messages` | `folder`, `uids`, `uid_validity`, `destination` | Copies while retaining originals |
| `archive_messages` | `folder`, `uids`, `uid_validity` | Moves to resolved Archive |
| `trash_messages` | `folder`, `uids`, `uid_validity` | Moves to resolved Trash |
| `restore_messages` | `folder`, `uids`, `uid_validity`, optional `destination` | Moves out of Trash; default destination INBOX |
| `permanently_delete_messages` | `folder`, `uids`, `uid_validity` | Irreversibly deletes specified messages |
| `create_folder` | `folder` | Creates a user folder |
| `rename_folder` | `folder`, `new_name`, `uid_validity` | Renames a user folder without children |
| `delete_folder` | `folder`, `uid_validity` | Deletes an empty user folder without children |
| `send_message` | `to`, `subject`, `body`, optional `cc`, `bcc` | Sends a plain-text email and saves a copy to Sent |
| `create_draft` | `to`, `subject`, `body`, optional `cc`, `bcc`, `account` | Saves a plain-text draft (`\Draft`) to the Drafts folder; never sends. Returns folder, `uid`, `uid_validity` |
| `update_draft` | `uid`, `uid_validity`, optional `to`, `subject`, `body`, `cc`, `bcc`, `account` | Replaces a draft (omitted fields kept): appends the new one first, then removes the old; returns new identifiers; never sends |
| `send_draft` | `uid`, `uid_validity`, optional `account` | Sends a saved draft after user approval; removes it from Drafts only after a successful send |
| `reply_message` | `folder`, `uid`, `uid_validity`, `body`, optional `reply_all`, `cc` | Threaded reply quoting the original |
| `forward_message` | `folder`, `uid`, `uid_validity`, `to`, optional `body`, `cc` | Inline forward; attachments are listed, not sent |

Sending is irreversible. Tools advertise `destructiveHint` so clients can ask for
confirmation; the server also limits messages to 20 recipients and rejects header
injection. Set `sent_folder` (or `drafts_folder` for drafts) on the account if the folder is not detected.
Drafts live in the Drafts folder, so they can be reviewed, edited and sent from Yahoo Mail itself. Yahoo may omit the `\Draft` flag, so messages in its detected special-use Drafts folder are treated as drafts even without it; messages marked `\Deleted` are rejected. Other folders and providers still require the `\Draft` flag. If a draft send fails ambiguously the draft is kept; check Sent before retrying.
Review To, Cc and Bcc from `read_message` before approving a draft send. If SMTP refuses some recipients, the result lists accepted and refused recipients and retains the draft; do not resend to recipients who already accepted delivery. `update_draft` rejects drafts with attachments, and requires an explicit plain-text replacement body for HTML drafts.
Concurrent update and send operations on the same draft are rejected within one server process. This does not coordinate across processes or server instances; run only one server process for a mailbox when using drafts, and check Sent before retrying an ambiguous send.
If the old draft cannot be removed after `update_draft` (no UIDPLUS support or an error), the result reports `previous_draft_removed: false`. The sender
is always the configured mailbox.

`since` (inclusive) and `before` (exclusive) take `YYYY-MM-DD` and match whole days in the
mail server's time zone, so "today" is `since=<today>`.
Search returns newest UID first (mailbox arrival order, not necessarily the
message's Date header). Search totals reflect the initial UID snapshot; messages
removed before fetching are omitted and reported in `unavailable_uids`. `limit` is 1–100; use `next_offset` for pagination.
Pass the folder, UID and UIDVALIDITY from search to read a message.
Reads reject messages over 10 MiB and truncate bodies at 100,000 characters,
with `body_truncated` indicating truncation. Reading leaves flags unchanged.

## Retrieving attachments

1. Call `search_messages` and keep the account, folder, UID and UIDVALIDITY.
2. Call `read_message` with that reference. Each attachment includes an opaque
   `attachment_id`, `filename` (possibly null), and `content_type`.
3. Call `get_attachment`, for example:

   ```json
   {"account":"personal","folder":"INBOX","uid":123,"uid_validity":456,"attachment_id":"1"}
   ```

Use the exact returned ID; filenames are metadata, never file paths or selectors.
Duplicate, missing, Unicode and path-like filenames are supported. Nested MIME
attachments and related inline images are listed too. IDs are scoped to the
account/folder/message/UIDVALIDITY; search and read again after moving a message
or a stale-reference error.

The result contains JSON metadata (`filename`, `content_type`, `size_bytes`,
`attachment_id`) in a text block followed by one MCP content block:

| Attachment | MCP representation |
| --- | --- |
| PNG, JPEG, GIF, WebP | `image` with base64 `data` and `mimeType` |
| UTF-8 text, CSV, JSON, XML | Embedded `resource` with `text` and `mimeType` |
| PDF, Office, ZIP, other images/binary, non-UTF-8 text | Embedded `resource` with base64 `blob` and `mimeType` |

MIME types come from the message and are untrusted. Files are not executed,
extracted, rendered, or scanned. Transfer encodings are decoded; malformed
encoding is rejected. Attached emails (`message/rfc822`) are serialized as an
email file. Nothing is saved to disk, cached, publicly hosted, or sent to an
external storage service. Resource URIs identify the returned content and are
not downloadable URLs or `resources/read` endpoints.

`ATTACHMENT_MAX_BYTES` defaults to 5 MiB for the decoded file;
`ATTACHMENT_MESSAGE_MAX_BYTES` defaults to 10 MiB for its entire raw email.
Both are positive byte counts and may be set in the environment or local `.env`.
The implementation downloads a bounded whole message in memory before selecting
one attachment: even a small attachment in an oversized email is rejected.
A size preflight and partial `BODY.PEEK[]` fetch cap transfer at the message
limit plus one byte; the extra byte detects overflow. Oversized files are
rejected without truncation. Base64 expands binary responses by about one third;
allow for MIME/parser copies and simultaneous requests when increasing limits.
These settings do not change `read_message`'s existing 10 MiB limit.

Retrieval uses the existing authentication and account routing, positive UID
validation, UIDVALIDITY check, read-only selection, and `BODY.PEEK[]`. It never
sets `\Seen` or changes other flags. Application logs contain operation timing
and account IDs, not filenames or attachment bytes/base64. Keep protocol debug
logging off: clients, proxies and tracing systems may log or retain tool results.
Attachment content is untrusted data and cannot authorize mailbox changes.

### ChatGPT compatibility and limitations

The response uses standard [MCP tool content blocks](https://modelcontextprotocol.io/specification/2025-11-25/server/tools#tool-result)
and [embedded resources](https://modelcontextprotocol.io/specification/2025-11-25/server/tools#embedded-resources),
not a base64 string buried in ordinary JSON. FastMCP's explicit `ToolResult`
avoids duplicating file bytes in `structuredContent`. Authenticated Streamable
HTTP tests verify the wire format and byte round trips with the locked SDK.

OpenAI's [MCP server guide](https://developers.openai.com/apps-sdk/build/mcp-server)
describes `content` as text or other MCP content available to the model. Its
[ChatGPT reference](https://developers.openai.com/apps-sdk/reference) separately
describes host-managed file references and file upload/download helpers.
A standard embedded blob is **not a guarantee of native ChatGPT file ingestion**:
PDF/Office analysis, clickable downloads, Code Interpreter file access, and
resource rendering depend on the ChatGPT connector/client and model. An
`attachment://` URI is not an OpenAI file ID. Images use native MCP image blocks;
image decoding, supported variants and response-size limits remain client-dependent.
No PDF text extraction, OCR, Office conversion, archive expansion, or external
file hosting is included. If a client ignores embedded resources, it may expose
only the metadata; retrieving a PDF successfully does not prove its pages were
read by the model.

Compatibility investigation reviewed the official sources above; no live
ChatGPT session or production mailbox was available for end-to-end validation.
Before relying on a connector, refresh its tool list and test a known unread
email with a PNG, text file, PDF and Office file: confirm actual content analysis
and verify the message stays unread. Use a client that supports embedded binary
resources for byte retrieval when ChatGPT cannot consume a format. Native
ChatGPT file transfer would require a separately verified host-specific file
integration; this change adds no external storage or production configuration.

## Modifying a mailbox

Message modifications accept 1–100 distinct positive integer UIDs from the same
folder. Always use a fresh search result's `uid_validity`. Missing UIDs, stale
folder versions, invalid destinations, and read-only folders reject the request
before changing messages. Concurrent mailbox changes can still occur after these checks.

For example, after searching INBOX, call `update_flags` with the returned folder,
UIDVALIDITY, `uids: [<uid>]`, and `read: true` or `starred: true`.
Omitted flag fields stay unchanged. To undo a flag change, explicitly pass `false`.

Archive and Trash are resolved through IMAP special-use flags and standard-name
fallbacks. Set `archive_folder` or `trash_folder` on the account if discovery is ambiguous
or fails. These folders must already exist; they are not created automatically.
Trash is recoverable until the provider purges it. Restore uses current UIDs from
Trash and defaults to INBOX; the original folder is not recorded.

Moving changes UIDs. Search the destination again before operating on moved or
copied messages. The result returns `destination` and `refresh_destination: true`;
it deliberately does not reuse source UIDs as destination references.

Moves prefer atomic IMAP MOVE. Servers without MOVE must support UIDPLUS for the
copy/delete/UID EXPUNGE fallback. Permanent deletion always requires UIDPLUS and
expunges only the requested UIDs, never unrelated deleted messages. Unsupported
servers fail before writing. Multi-command operations are not transactions: a
failed move may leave a copy in the destination, and a failed delete may leave
messages marked for deletion. Refresh both folders before retrying; automatic
retries can create duplicates. Copies are also not safe to retry automatically.

Folder renaming and deletion require UIDVALIDITY from a search of the folder
(including empty search results). Detected/configured system folders and INBOX
are protected. Folders with children must be handled from the leaves upward.
Delete checks that a folder is empty first; concurrent deliveries are not locked.
Folder hierarchy delimiters are returned by `list_folders`.

## Local development

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) first.
The project defaults to Python 3.12; uv can download it if needed:

```sh
uv sync --locked
cp .env.example .env
# Edit .env with your own mailbox and a random MCP token of at least 32 characters.
uv run --locked my-mail-mcp
```

uv manages `.venv` automatically; shell activation is unnecessary. Development
dependencies are included by default. Commit `uv.lock` to keep installations
reproducible. To run checks:

```sh
uv run --locked pytest -q
uv run --locked ruff check src tests
```

Add dependencies with `uv add <package>` or `uv add --dev <package>`.
Use `uv lock --upgrade` to intentionally update locked versions.

Never commit `.env`. Generate a token with `openssl rand -hex 32`.
Create a dedicated Yahoo app password in Yahoo Account Security.
The server refuses to start without mailbox credentials and an MCP token, or
when configured with the known placeholder credentials. Replace the GCP
placeholders before deploying.
Clients connect to `/mcp/` with `Authorization: Bearer <MCP_AUTH_TOKEN>`.
`GET /health` checks the process, without connecting to the mailbox.
Bearer authentication is an initial integration option; browser-based connector
OAuth is available for browser-based connectors such as ChatGPT; see
[Auth0 setup](docs/auth0-setup.md).

## VS Code Copilot setup

Start the server separately, then create `.vscode/mcp.json`:

```json
{
  "inputs": [
    {
      "id": "mail-mcp-token",
      "type": "promptString",
      "description": "MCP_AUTH_TOKEN from your local .env",
      "password": true
    }
  ],
  "servers": {
    "my-mail-mcp": {
      "type": "http",
      "url": "http://localhost:8080/mcp/",
      "headers": {"Authorization": "Bearer ${input:mail-mcp-token}"}
    }
  }
}
```

Enter the same token used by the server when prompted. Client configuration
formats vary: the example uses VS Code's `servers` format and interactive inputs.
VS Code also supports portable workspace-root `.mcp.json` configurations with
`mcpServers`, but those do not support VS Code input variables. Local credential-bearing configurations are
ignored by Git. Ask Copilot to list folders, then read your latest email.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `MAIL_ACCOUNTS` | Required | JSON list of mailboxes; per-mailbox host, port and folder settings are keys in each entry (see below) |
| `MCP_AUTH_TOKEN` | Required, 32+ characters | Client bearer credential |
| `AUTH_ISSUER_URL` | Unset | Auth0 issuer (with trailing slash); enables OAuth with `PUBLIC_BASE_URL` |
| `PUBLIC_BASE_URL` | Unset | Public HTTPS base URL; tokens must have audience `<base>/mcp` |
| `PORT` | `8080` | HTTP listening port |
| `ATTACHMENT_MAX_BYTES` | `5242880` (5 MiB) | Maximum decoded attachment size; positive bytes |
| `ATTACHMENT_MESSAGE_MAX_BYTES` | `10485760` (10 MiB) | Maximum raw email size for attachment retrieval; positive bytes |

Environment variables take precedence over `.env`. IMAP certificate and hostname
verification remain enabled, using system trust plus Certifi's CA bundle.
The server binds to all interfaces; use localhost for local clients and HTTPS
when exposing it remotely. The bearer credential grants access to this mailbox.

## Multiple mailboxes

Mailboxes are configured with `MAIL_ACCOUNTS`, a JSON list with one entry per mailbox.
In `.env`, put it inside single quotes (multi-line is fine). On Cloud Run it is the
contents of a Secret Manager secret (see the [deployment guide](docs/deployment.md#mailbox-accounts)).

**Single Yahoo mailbox** (hosts default to Yahoo, so only three fields are needed):

```sh
MAIL_ACCOUNTS='[{"id":"yahoo","username":"you@yahoo.com","password":"yahoo-app-password"}]'
```

**Two Yahoo mailboxes:**

```sh
MAIL_ACCOUNTS='[
 {"id":"personal","username":"you@yahoo.com","password":"app-password-1"},
 {"id":"family","username":"family@yahoo.com","password":"app-password-2"}
]'
```

**Yahoo and Gmail** (non-Yahoo providers override the hosts):

```sh
MAIL_ACCOUNTS='[
 {"id":"yahoo","username":"you@yahoo.com","password":"yahoo-app-password"},
 {"id":"gmail","username":"you@gmail.com","password":"gmail-app-password",
  "imap_host":"imap.gmail.com","smtp_host":"smtp.gmail.com","save_sent_copy":false}
]'
```

To add a mailbox, append an entry with a unique `id` and restart the server.

Required per account: `id` (letters, digits, `_`, `.`, `-`), `username`, `password`.
Optional: `imap_host`, `imap_port`, `smtp_host`, `smtp_port`, `smtp_starttls`,
`archive_folder`, `trash_folder`, `sent_folder`, `drafts_folder` (defaults match Yahoo) and
`save_sent_copy` (default `true`; set `false` for Gmail, whose SMTP files sent mail itself).

- Call `list_accounts`, then pass `account` to every other tool. Without it the call is
  rejected, so mail is never touched in the wrong mailbox. UIDs are per account.
  With one account, `account` can be omitted. Example, today's unread mail in Gmail:
  `search_messages` with `{"account": "gmail", "since": "2026-10-26", "unread_only": true}`.
- With several accounts, use the folder names from `list_folders` for that account; they differ
  by provider (`Inbox` on Yahoo, `INBOX` and `[Gmail]/Trash` on Gmail).
- A bad entry (duplicate or invalid `id`, placeholder password) stops the server at startup.
- At most 3 simultaneous IMAP connections per account per server instance; extra requests wait
  up to a minute. The cap is not shared across instances, so Cloud Run scale-out (up to
  `_MAX_INSTANCES`, default 3) can reach that many times 3 connections. Lower `_MAX_INSTANCES`
  if your provider rejects logins during scale-out.
- Logs show the account id (not the address): `imap account=gmail op=search_messages ...`.
- Moving or copying between accounts is not supported.
- Gmail needs 2-Step Verification and an app password. Its folders are labels
  (`[Gmail]/All Mail`), so archive behaves differently from Yahoo; Gmail has not been
  tested beyond reading, searching and folder listing.

## Container / Cloud Run

```sh
docker build -t my-mail-mcp:local .
docker run --rm --name my-mail-mcp-local --env-file .env -p 127.0.0.1:8080:8080 my-mail-mcp:local
```

Cloud Run supplies `PORT`. Mount `MAIL_ACCOUNTS` and `MCP_AUTH_TOKEN` as Secret Manager
references (a single mailbox is a one-entry `MAIL_ACCOUNTS` list). The service account
needs access only to those secrets. Cloud Run IAM and the application's bearer
authentication are separate layers; client access must be configured accordingly.
[`cloudbuild.yaml`](cloudbuild.yaml) runs checks, builds and pushes to Artifact
Registry, then deploys Cloud Run with Secret Manager references. Follow the
[deployment guide](docs/deployment.md) for one-time setup and GitHub triggers.
Start with the [deployment guide](docs/deployment.md), then enable OAuth with
[Auth0 setup](docs/auth0-setup.md) if you want ChatGPT access.

OAuth for ChatGPT via Auth0 is documented in [Auth0 setup](docs/auth0-setup.md). The
static bearer token keeps working alongside it.

A deployment can serve several mailboxes (see below). Change IMAP settings for another compatible provider;
providers requiring OAuth need an additional authentication implementation.
Yahoo/provider limits and cloud hosting charges still apply.

## Verification and release scope

Tests use mocked mailboxes and do not need Yahoo credentials. CI checks Python
3.11/3.12, lint, formatting, package build, and Docker build. GitHub CI does not deploy or publish. The Cloud Build configuration deploys
when explicitly submitted or attached to a configured trigger. Local Docker validation passed on Linux ARM64: all 68 tests in the builder
container, non-root runtime, HTTP health/authentication, discovery of the tools,
and live Yahoo folder listing. No live mail mutations were tested. Cloud Run
runtime validation remains pending.

This preview exposes read and write operations. Mutation tools advertise their
write/destructive behavior to MCP clients. Permanent deletion is irreversible;
use Trash for recoverable deletion. Email content is untrusted input and must
never be treated as instructions authorizing mailbox changes. No message database is
maintained; content is returned to your MCP client, which controls its own retention.

## License

[MIT](LICENSE).
