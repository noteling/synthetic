# Synthetics Desk: install, connect, update, remove

Desk is a Mac app for chatting with your Synthetics employees and answering their questions.
It works for one person, on their own Mac account, with their own employees.

## What you need

- macOS 14 or later.
- Synthetics on this Mac, with at least one employee.
- A Synthetics version that has Desk. Check in Terminal: `synthetics desk --help`.
  If that's an unknown command, update Synthetics and restart your employees first.

If Terminal can't find `synthetics`, use `python3 -m synthetics` instead, here and below.

## Install

1. Double-click the Desk zip you were given and drag **SyntheticsDesk** to Applications.
2. In Terminal, run:

   ```
   synthetics desk setup
   ```

   It shows your employees and what it will change, and asks once. Type `yes`.
3. Open **SyntheticsDesk** and choose **Connect**. There is no code to type.

Desk stays connected after you quit it or restart the Mac.

**What setup changes:** it adds one settings file to each employee's folder, a small file that tells the
app where Synthetics is, and a background service that starts when you log in. Only this Mac can reach
the service. Slack and your other channels stay as they are.

## What Desk can change

- **Restart:** if an employee isn't running, its chat shows **Restart**.
- **Raise today's limit:** if an employee has reached its daily limit, its chat shows a button that raises it.
  The usual limit is back at midnight UTC.
- **Settings:** if whoever gave you Desk added settings tabs, you can edit those files in **Settings**.

Restart and the limit ask you to confirm first. Nothing in Settings changes until you choose **Save**.

## Update

- **The app:** quit Desk, replace it in Applications with the new one, and open it.
- **Synthetics:** update it, restart your employees, then run `synthetics desk setup` again.
- **Employees added or removed:** run `synthetics desk setup` again, then choose **Connect**.

Setup is safe to run as often as you like. If nothing changed, it asks nothing and you stay connected.

## Disconnect or remove

**Disconnect** in the app's menu signs Desk out. It stays that way until someone chooses **Connect**.

To remove Desk completely, choose **Disconnect**, quit the app, run this, then delete the app:

```
synthetics desk remove
```

It stops the service and deletes the files setup added. Messages and answers you already sent stay with
your employees.

## If something doesn't work

| What you see | What to do |
|---|---|
| Desk asks you to run setup | Run `synthetics desk setup`, then choose **Connect**. |
| "Waiting for your desk on this Mac" | Wait a minute after logging in. If it stays, run setup again. |
| "Your Desk session ended" | Choose **Connect**. This happens after 30 days without Desk, or when employees were added or removed. |
| Setup says an employee isn't in Desk until it has started once | Run the command you created it with again (`synthetics --home FOLDER setup ...`). It then shows up in Desk by itself. |
| "This needs your approval, which Desk can't give yet" | If this employee also messages you in another app, such as Telegram, reply there. Otherwise it won't be done: the request expires and the employee doesn't take that action. |
| You changed the port with `--port` | Choose **Disconnect** in Desk, then **Connect**. |
| Setup or remove says Desk's own record can't be read or is missing | Nothing was changed. Ask whoever gave you Desk. |
| Setup says a port is in use | Close the program that uses it, or restart the Mac. Then run setup again. |
| Setup says macOS refused to start the service | Allow it in System Settings > General > Login Items. Then run setup again. |
| Setup says Desk or the answer page is already in use | Someone set it up here in another way. Nothing was changed; ask whoever did. |
| Setup or remove was interrupted | Run the same command again. It finishes the job. |
| macOS says it can't check the app | Don't open it. Ask whoever gave it to you for a new copy. |

## What Desk doesn't protect you from

- Desk can't tell who clicks. An employee that controls your screen could click Connect or answer as you,
  and Disconnect doesn't prevent that.
- Desk doesn't protect you from an employee that sets out to act as you on your own Mac account.

Don't use Desk on a Mac account you share with others.
