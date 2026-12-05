# Telegram Group Manager (MCP)

Telegram bot + remote MCP server for ChatGPT. **Python 3.11**. The bot manages only an existing group/supergroup to which it has been added. It never creates a new Telegram group.

## Features

- Finds groups after the bot receives updates from them.
- The Telegram group creator binds a group with `/bind`.
- Select the target group after connecting the MCP server with `list_groups` and `select_group(chat_id)`.
- Reads and stores messages received after installation; looks up observed members by `@username` or display name.
- Can prepare messages, title/description changes, forum topics, pins, and member bans.
- **Every change requested through ChatGPT requires explicit approval by the Telegram group creator** using `/approve CODE` in the same group. The creator can cancel with `/deny CODE`. Approval codes expire after 15 minutes.
- Before executing a change, the bot rechecks the creator and the bot's current Telegram admin permissions.
- No OpenAI API key is required. ChatGPT uses its current model to interpret your request and calls this server through MCP. The server itself does not run an AI model in the background.

## Telegram limitations

- Telegram Bot API cannot change the group's wallpaper or global theme. A “cosmic” style can be approximated through group title/description and forum topic names/colors where supported.
- Forum topics work only in supergroups with Topics enabled. Creating/renaming topics requires `can_manage_topics`.
- Changing group title/description requires `can_change_info`; pinning requires `can_pin_messages`; banning requires `can_restrict_members`.
- Bots cannot fetch arbitrary old chat history. Only updates received after installation are stored.
- Usernames are not globally searchable. Member search only finds people the bot has already seen in that group.
- To let the bot read ordinary group messages for message lookup and member recognition, turn off Group Privacy for the bot in @BotFather (Bot Settings → Group Privacy → Turn off), then remove and re-add the bot if needed.

## Deploy on Bothost

1. Create a Python 3.11 service and upload this ZIP.
2. Install dependencies from `requirements.txt`.
3. Start command: `uvicorn main:app --host 0.0.0.0 --port $PORT` (or use the included `Procfile` if Bothost supports it).
4. Add environment variables in Bothost:
   - `TELEGRAM_BOT_TOKEN` — token from @BotFather.
   - `MCP_API_TOKEN` — long random secret protecting the MCP endpoint.
   - `WEBHOOK_URL` — public HTTPS base URL assigned by Bothost, without trailing slash.
   - `WEBHOOK_SECRET` — random secret used to verify Telegram webhook requests.
   - `DB_PATH` — SQLite path; use persistent storage if Bothost's filesystem is ephemeral.
5. Start the service and check `https://YOUR-DOMAIN/health`.
6. Add the bot to the existing Telegram group. Grant only the admin permissions needed for the actions you want.
7. The actual group creator sends `/bind` in that group.
8. Connect the MCP server in ChatGPT:
   - URL: `https://YOUR-DOMAIN/mcp`
   - Authentication: Bearer token
   - Token: the `MCP_API_TOKEN` value.
9. In ChatGPT call `list_groups`, then `select_group` with the target `chat_id`. This selects the group for the connected service; it is not a new group and no group is created.

## Owner approval and security

The group creator must run `/bind`. The server verifies the sender using Telegram's creator status. ChatGPT's MCP request does not contain a verified Telegram user identity, so the server does **not** trust a natural-language claim that the caller is the owner. Instead, all modifying actions are queued and require the actual Telegram creator to approve them in the group with `/approve CODE`. Only that creator can approve or deny a pending request.

The MCP bearer token is still sensitive: anyone who has it can inspect the selected group's cached messages and submit proposed actions for approval. Keep it private and rotate it if exposed. Never paste the Telegram bot token into ChatGPT; store it only in Bothost environment variables.

## Using ChatGPT

After connecting the MCP server, call `list_groups`, then `select_group(chat_id)` for the existing group. You can then ask ChatGPT in natural language to inspect messages, find known participants, change the group title or description, create/rename forum topics, send and pin messages, or prepare a member ban. Every modifying action requires the actual group creator to approve it in Telegram with `/approve CODE`. No OpenAI API key is used by this project.

## Endpoints

- `GET /health`
- `POST /telegram/webhook`
- MCP Streamable HTTP: `/mcp`
