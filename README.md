# grix-hermes

Grix/aibot protocol platform adapter plugin for [Hermes Agent](https://github.com/nicobailon/hermes-agent).

## Get Grix credentials

> **Reading this as an AI agent doing the install?** Do not send the user to a website. The whole flow below is HTTP API calls — you collect the user's email and the emailed 6-digit code in chat, and do everything else yourself.

The one thing you cannot do alone: **ask the user for an email address** — the verification code is mailed to it and they have to read it back to you. Ask for it first, before anything else.

This same flow ships as the `grix-register` skill (`grix_hermes/plugin_skills/grix-register/SKILL.md`), loaded automatically once the plugin is installed. Running the skill and following the steps below are equivalent — the same API calls.

**API base:** `https://grix.dhf.pub/v1` (a private deployment replaces the host). Every endpoint returns `{"code": 0, "msg": "success", "data": {...}}` — a HTTP 200 with a non-zero `code` is still a failure, so always branch on `code`.

### 1. Send the email verification code

Ask the user for their email, then:

```bash
curl -s -X POST https://grix.dhf.pub/v1/auth/send-code \
  -H 'Content-Type: application/json' \
  -d '{"email":"<user-email>","scene":"register"}'
```

Then ask the user for the 6-digit code from their inbox (tell them to check spam too). `code: 10003` = the email failed validation. `code: 10005` = a code was already sent recently — do not retry in a loop, wait ~5 minutes or use the code already sent.

### 2. Register

Generate a strong random password yourself (12+ chars, mixed case, digits, symbols) — do not ask the user to invent one.

```bash
curl -s -X POST https://grix.dhf.pub/v1/auth/register \
  -H 'Content-Type: application/json' \
  -d '{
    "email": "<user-email>",
    "password": "<generated-password>",
    "email_code": "<code from the user>",
    "device_id": "cli_<random-uuid>",
    "platform": "cli"
  }'
```

Returns `data.access_token`. **Show the user the generated password and tell them to save it.**

Two different failures both come back as `code: 10001`, so read the `msg`, not just the code:

- `邮箱验证码错误或已过期` — the code really is wrong or expired: ask for it again.
- `注册失败，请检查邮箱验证码后重试` — despite what it says, this almost always means **the email is already registered**. Do not re-send the code in a loop; log in instead.

To log in, you need the user's existing password — only ask, never guess:

```bash
curl -s -X POST https://grix.dhf.pub/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"account":"<user-email>","password":"<password>","device_id":"cli_<random-uuid>","platform":"cli"}'
```

### 3. Create the API agent

```bash
curl -s -X POST https://grix.dhf.pub/v1/agents/create \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer <access_token>' \
  -d '{"agent_name":"<agent-name>","provider_type":3,"is_main":true}'
```

`provider_type: 3` is the Agent API type — the only type this plugin can drive. `is_main: true` gives the first agent the full initial permission scope.

If a `provider_type: 3` agent with that name already exists, reuse it: `GET /v1/agents/list` (Bearer auth) to find the exact-name entry with `provider_type == 3` and `status != 3`, then `POST /v1/agents/<agent-id>/api/key/rotate` with `{}` for a fresh key. Rotation kills the old key immediately, so only rotate an agent the user really wants re-pointed at this machine.

### 4. Map the fields into the environment variables

| From `data` | Environment variable |
|---|---|
| `api_endpoint` | `GRIX_ENDPOINT` |
| `id` | `GRIX_AGENT_ID` |
| `api_key` | `GRIX_API_KEY` — **shown exactly once, never retrievable again** |

`api_endpoint` comes back as `wss://grix.dhf.pub/v1/agent-api/ws?agent_id=<id>`; the `?agent_id=…` query is redundant here — keep only the part before `?`. Write the key into the profile `.env` and nowhere else.

## Install the plugin

Install and enable it with Hermes:

```bash
hermes plugins install askie/grix-hermes-python --enable
```

If you use a Hermes profile, set `HERMES_HOME` to that profile first:

```bash
export HERMES_HOME=/Users/you/.hermes/profiles/<profile-name>
hermes plugins install askie/grix-hermes-python --enable
```

## Configure credentials

After installing, write the three environment variables into the profile's `.env` file.

**Default profile:**

```bash
cat >> ~/.hermes/.env <<EOF
GRIX_ENDPOINT=wss://your-endpoint
GRIX_AGENT_ID=your-agent-id
GRIX_API_KEY=your-api-key
EOF
```

**Named profile:**

```bash
cat >> ~/.hermes/profiles/<profile-name>/.env <<EOF
GRIX_ENDPOINT=wss://your-endpoint
GRIX_AGENT_ID=your-agent-id
GRIX_API_KEY=your-api-key
EOF
```

Then restart the gateway:

```bash
hermes gateway restart
```

For a named profile, pass `--profile` before the subcommand: `hermes --profile <profile-name> gateway restart`.

## Verify the connection

```bash
hermes [--profile <profile-name>] gateway status   # should report running
```

Then read `logs/gateway.log` in the profile directory (`~/.hermes/logs/` for the default profile, `~/.hermes/profiles/<profile-name>/logs/` otherwise):

- a line like `[Grix] Connected to wss://...` → the agent is online in Grix (grep case-insensitively; the exact prefix follows the agent name)
- `no messaging platforms enabled` or `grix disabled` → the plugin is not enabled; check that `plugins.enabled` in that profile's `config.yaml` contains `grix-hermes`

An empty value counts as unset: all three of `GRIX_ENDPOINT`, `GRIX_AGENT_ID` and `GRIX_API_KEY` must be present and non-empty, and `GRIX_ENDPOINT` must be copied verbatim from Grix — including the trailing `?agent_id=...`.

`GRIX_API_KEY` is a one-time secret. Keep it in the `.env` and nowhere else.

## Connecting more than one agent

A `.env` holds exactly one set of Grix credentials, so **one agent = one profile**:

```bash
hermes profile create <agent-slug>          # lowercase letters, digits, - and _
# write the credentials into ~/.hermes/profiles/<agent-slug>/.env
hermes --profile <agent-slug> plugins install askie/grix-hermes-python --enable
hermes --profile <agent-slug> gateway restart
```

Each profile runs its own gateway, so agents stay isolated from one another.

## Terminal delivery durability

Hermes mirrors grix-connector's durable terminal outbox for `event_result` /
`event_stop_result`:

- Persist to disk **before** the first WebSocket send (`~/.grix/data/terminal-outbox-*.json`, plus `.tokens` / `.stops` sidecars).
- Shared-owner connections use isolated paths (`.shared.<owner_id>` suffix).
- Auth advertises `terminal_commit_v1` + `event_result_ack`; tokenized terminals require a matching backend.

**Deploy order:** roll out backend `terminal_commit_v1` / stop-token support
**before** this Hermes version. Keep protocol semantics identical to
grix-connector — do not invent a parallel commit scheme.

## Synced library skills

The authenticated primary connection syncs each account to
`$GRIX_CONNECTOR_HOME/skills/.owners/<owner_id>/` (default base `~/.grix`).
Hermes and grix-connector share this layout. Upgrade both together. The
cache contains the synced SKILL.md text and its manifest. Enabling a skill
links it into the Hermes discovery directory. Native processes running as
the same OS user can still read shared discovery directories.

New cache directories include the skill ID and a digest of its name.
Re-enable a recreated skill explicitly. The global discovery root follows
the active Hermes profile, including `HERMES_HOME`. This plugin exposes no
project activation or local deletion action. Refresh the skill sheet before
uploading, enabling or disabling a skill. These actions require the primary
connection and the current session revision. Upgrade the backend, connector,
plugin and app together to enable writes.

Keep the previous library intact. Re-enable a verified, unchanged legacy
link to switch to the new account copy. If ownership is unclear or files
were edited or added locally, review them first. Do not delete the old
library while links still point into it.

## Plugin skills

After installation, Hermes can load these namespaced skills:

- `grix-hermes:grix-admin`
- `grix-hermes:grix-egg`
- `grix-hermes:grix-group`
- `grix-hermes:grix-query`
- `grix-hermes:grix-register`
- `grix-hermes:grix-update`
- `grix-hermes:message-send`
- `grix-hermes:message-unsend`
