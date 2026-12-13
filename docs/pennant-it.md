# Pennant: a note for the company's Slack administrator

Pennant is the Synthetics adapter for Slack. It lets the company's digital employees post in Slack, each
under their own name and icon, through one Slack app that the company owns. This note says what the app
asks for, what data leaves the company, and how to stop it. The app manifest is
`docs/pennant-manifest.yaml`. Operator setup is in `docs/pennant.md`.

This note covers Slack slice S1: posting only. Reading messages (S2) will come with its own update to
this note and to the manifest.

## Scopes and why

| Scope | Why |
| --- | --- |
| `chat:write` | Post messages as the app. |
| `chat:write.customize` | Post with a per-employee name and icon. Slack: "Send messages as your Slack app with a customized username and avatar" (docs.slack.dev/reference/scopes/chat.write.customize/). |

Not requested: `chat:write.public`. The app can post only in channels it was invited to, and in its own
direct messages with people (docs.slack.dev/reference/scopes/chat.write.public/).

S2 will add Socket Mode, so the app connects out to Slack and the company opens no inbound port
(docs.slack.dev/apis/events-api/using-socket-mode/). Socket Mode needs an app-level token (`xapp-`) with
the scope `connections:write`, which "Grants permission to generate websocket URIs and connect to Socket
Mode" (docs.slack.dev/reference/scopes/connections.write/). S2 will also need `im:history` and
`channels:history` to read direct messages to the app and the channels it is invited to.

## Names are always marked

Slack's own guidance for customized names: "It should never be unexpected or surprising to a user that a
message was posted on their behalf, and it should be heavily signposted in advance"
(docs.slack.dev/reference/methods/chat.postMessage/, "Sending messages as other entities"). So:

- Every employee posts as `<name> (Synthetics)`. The word in brackets may be changed in `pennant.json`,
  but it can't be removed: Pennant refuses to start without it.
- Pennant refuses to start if an employee's name matches a person mapped in `pennant.json` or a name on
  its deny list.
- Please announce the app in each channel you invite it to.

## What data leaves the company

- The text that employees post, their display names, and their icon. The default icon is an emoji
  (`icon_emoji`), so Slack never has to fetch an image. An image URL is used only when the operator
  sets one, and Slack must be able to reach it.
- Which Slack user or channel each message goes to.
- Nothing from an employee's memory, work records or project records is sent, unless an employee writes
  it into a message.

The bot token is kept in a file readable only by its owner (mode 0600). Pennant refuses a token file
that others can read, and it never writes the token to its logs.

## How to stop it

- `synthetics pennant off --config pennant.json` stops all posting at once. Messages wait instead of
  going out. `pennant on` resumes.
- Remove the app from a channel to stop posts there.
- Uninstall the app, or revoke its token (docs.slack.dev/reference/methods/auth.revoke/). When Slack
  refuses the token (`invalid_auth`, `token_revoked`, ...), Pennant turns itself off.

**Messages already posted can't be guaranteed deletable.** Turning Pennant off stops future posts
only. It can't take back what was already posted. Slack's chat.delete page says the method "has no
accommodations for impersonation", and that a bot token "may delete only messages posted by that bot"
(docs.slack.dev/reference/methods/chat.delete/). Whether a post with a customized name can be deleted
by the app has not been tested yet. Plan on a workspace admin removing a posted message if that is ever
needed.

## Limits Pennant keeps

Slack generally allows an app one message per second per channel (chat.postMessage page, "Rate
limiting"). The limit is per app, so every employee shares it, and Pennant keeps one queue per channel.
When Slack answers 429, Pennant waits the Retry-After time and never sends the message twice blindly.
