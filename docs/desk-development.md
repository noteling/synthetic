# Desk development mode

For trying new Desk versions without a code. **Temporary**, off by default, and separate from the normal Desk service, which keeps its login and doesn't change.

You choose who you are (David, Juniper or Codex). Nobody checks it, so **nothing sent here counts as an instruction or an approval.**

- It reaches at most two employees, and only those whose home registered the `desk-dev` key.
- Each message arrives from `desk-dev`, starting with `[Desk, development mode, test only, says it's David, not verified]`. It can't carry the verified owner mark.
- It shows only messages sent through it and the replies to them, plus status lights. It can't read other chats, answer questions or send files.
- Any program running on this Mac could connect to it. Web pages can't.

## Set up once

The operator registers one key in the two homes. Replies to `desk-dev` are delivered through the same channel.

    python3 -m synthetics channel provision desk-dev --source-prefix desk-dev: --route desk-dev --home HOME_A --home HOME_B

## Run

    python3 -m synthetics.desk_dev --home HOME_A --home HOME_B --key-file KEY --state FOLDER

It listens on port 8767 until you stop it with Control-C. Then open Desk with development mode on:

    open -n SyntheticsDesk.app --args --development

## Employees

Reply normally so the person testing sees it work. Don't start real work from these messages.

## Remove

Delete `synthetics/desk_dev.py`, `tests/test_desk_dev.py` and this file, remove `--development` from the app, and end the key: delete the key file, run the setup command again so both homes take a new key, then delete that one too.
