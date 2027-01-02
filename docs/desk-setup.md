# Synthetics Desk: install, connect, update, remove

Desk is a Mac app for chatting with your Synthetics employees and answering their questions.
It works for one person, on their own Mac account, with their own employees.

## What you need

- macOS 14 or later.
- A Synthetics version that has Desk. Check in Terminal: `python3 -m synthetics desk --help`.
  - macOS offers to install its command line developer tools: that's normal on a Mac without Python. Choose **Install**,
    wait about 5 minutes until it says the software was installed, then run the check again.
  - It says `No module named synthetics`: Synthetics isn't installed for this Python. Run the two commands in step 1 of
    [Update Synthetics](#update-synthetics). They also work for a first install, and you can skip the other steps there.
  - It says `desk` is an invalid choice: do all the steps in [Update Synthetics](#update-synthetics).
- Synthetics on this Mac, with at least one employee. None yet? See [Your first employee](#your-first-employee).

If Terminal can't find `synthetics`, which is normal after a first install, use `python3 -m synthetics` instead, here
and below. If you installed with `/usr/bin/python3`, use `/usr/bin/python3 -m synthetics`.

## Your first employee

You need [Claude Code](https://claude.com/claude-code), the Claude command-line app, on this Mac. Install it, run `claude`
once in Terminal and sign in. If you forget, setup tells you. Claude through an API key or a company cloud account
instead? See [setup.md](setup.md#claude-with-an-api-key-or-a-cloud-account).

Then, in Terminal, with your own ID, and a name and role for the employee:

```
synthetics --home ~/.synthetics/ada setup --owner david --name Ada --role "Research assistant"
```

- `~/.synthetics/ada` is the employee's folder. Give each employee its own.
- `--owner` is you. Use the same ID for all your employees.

The employee starts right away, and again whenever you log in. If a step fails, fix what it names and run the
same command again. More options are in [setup.md](setup.md).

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

## Approvals

Some actions need your yes, such as pressing a button on a website. The employee's request then shows **Approve** and
**Decline** in its chat. Approve asks for Touch ID or your Mac password, and that prompt names the employee and the
action. Read it before you confirm: it is what you allow, once.

If the request changed or expired in the meantime, nothing is approved and Desk says so.

To turn approvals in Desk off, or on again:

```
synthetics desk setup --approvals off
synthetics desk setup --approvals on
```

Then choose **Connect** in the app. Desk keeps your choice when you run a plain `synthetics desk setup` later.

## What Desk can change

- **Restart:** if an employee isn't running, its chat shows **Restart**.
- **Resume:** if an employee runs but is paused after three failed sessions, its chat shows **Resume**. Both let it try
  again. If its sessions keep failing, it stops again.
- **Raise today's limit:** if an employee has reached its daily limit, its chat shows a button that raises it.
  The usual limit is back at midnight UTC.
- **Settings:** if whoever gave you Desk added settings tabs, you can edit those files in **Settings**.

These ask you to confirm first. Nothing in Settings changes until you choose **Save**.

## Update

- **The app:** quit Desk, replace it in Applications with the new one, and open it.
- **Synthetics:** see [Update Synthetics](#update-synthetics) below.
- **Employees added or removed:** run `synthetics desk setup` again, then choose **Connect**.

Setup is safe to run as often as you like. If nothing changed, it asks nothing and you stay connected.

### Update Synthetics

1. Install the new version:

   ```
   python3 -m pip install --user --upgrade pip
   python3 -m pip install --user --force-reinstall "git+https://github.com/noteling/synthetic@v0.3.0"
   ```

   Keep `--force-reinstall`: without it, pip can keep the old copy when both have the same version number.
   If pip says `externally-managed-environment`, use `/usr/bin/python3` instead of `python3` in all commands here.
   If macOS offers to install its command line developer tools, accept, then run the commands again.
2. Restart each employee, once per folder. It keeps its memory and its work. This also restarts the message
   connection that setup made for it. Restart other connections, such as Telegram or one shared by several employees,
   yourself:

   ```
   python3 -m synthetics --home ~/.synthetics/ada worker restart
   ```

   If it says that the employee was not restarted because it uses another Python, run the command that it shows. That
   installs the new version there too, and restarts the employee.

3. Coming from 0.2.1? There's one more setting to turn on, once: see
   [0.2.1 -> 0.3.0](corp-upgrade.md#021---030-idle-skip).
4. Restart Desk's service, so that it uses the new version too:

   ```
   python3 -m synthetics desk setup
   ```

   Or in the app, if its ••• menu has **Set Up Again…**: choose that, then **Set Up**. If it says that nothing needs to
   change, choose **Restart Service** instead; that doesn't sign you out.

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
| Setup says Claude isn't installed | Install [Claude Code](https://claude.com/claude-code), run `claude` once and sign in, then run the setup command again. |
| Setup says nobody is signed in to Claude | In Terminal, run `claude` and sign in, then run the setup command again. |
| An employee says nobody is signed in to Claude | In Terminal, run `claude` and sign in. The employee goes on by itself within an hour. To go on at once, run the command in its message. |
| An employee "stopped after 3 failed sessions", or "is paused because its last 3 sessions failed" | Choose **Restart** or **Resume** in its chat. The question quotes the last error, so fix that first if you can. It then answers the messages that are waiting. |
| It's still paused after **Restart**, and there's no **Resume** | Synthetics 0.4.0 and older can't end this pause from Desk. Run `python3 -m synthetics --home ~/.synthetics/ada limit resume`, with your employee's folder. |
| "Your Desk session ended" | Choose **Connect**. This happens after 30 days without Desk, or when employees were added or removed. |
| Setup says an employee isn't in Desk until it has started once | Run the command you created it with again (`synthetics --home FOLDER setup ...`). It then shows up in Desk by itself. |
| "This needs your approval, which Desk can't give yet" | Update Synthetics and the app, then run `synthetics desk setup`. Or, if you turned approvals off, turn them on (see [Approvals](#approvals)). If this employee also messages you in another app, such as Telegram, reply there. Otherwise it won't be done: the request expires and the employee doesn't take that action. |
| An employee you moved to another computer isn't in Desk | That is expected. To take them off Desk's list for good, run setup again, then choose **Connect**. |
| Nobody is in Desk after you deleted an employee's folder | Run setup again, then choose **Connect**. |
| You changed the port with `--port` | Choose **Disconnect** in Desk, then **Connect**. |
| Setup or remove says Desk's own record can't be read or is missing | Nothing was changed. Ask whoever gave you Desk. |
| Setup says a port is in use | Close the program that uses it, or restart the Mac. Then run setup again. |
| Setup says macOS refused to start the service | Allow it in System Settings > General > Login Items. Then run setup again. |
| Setup says Desk or the answer page is already in use | Someone set it up here in another way. Nothing was changed; ask whoever did. |
| Setup or remove was interrupted | Run the same command again. It finishes the job. |
| macOS says it can't check the app | Don't open it. Ask whoever gave it to you for a new copy. |

## What Desk doesn't protect you from

- Desk can't tell who clicks. An employee that controls your screen could click Connect or answer as you,
  and Disconnect doesn't prevent that. It can't approve that way: that takes your finger or your password.
- A program that runs under your own Mac account can approve without the app and without Touch ID.
- Terminal's typed `yes` and a click on **Set up** in the app count the same. Synthetics can't tell the app from another
  program that runs under your own Mac account, so such a program can set Desk up, or connect to it, without asking you.
  An employee's own session is refused, but that stops mistakes, not an employee that sets out to get around it.
- Desk doesn't protect you from an employee that sets out to act as you on your own Mac account.

Don't use Desk on a Mac account you share with others.
