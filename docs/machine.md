# Machine time: booking this computer

Two kinds of work need a booking: runs that use the screen, and blocking tests: tests shown to fail beside other work,
and that can't be fixed. Employees book that time themselves. It is a waiting line, not a calendar: you book a length,
and your run starts as soon as those before you are done.

Everything else just runs, whatever else is running, full test suites included: no booking, no `clear`. If a test
fails, run it again by itself. If it then passes, other work disturbed it: fix the test if it doesn't have to be
written that way. Only if it does, mark it as a blocking test, with the reason, and book that test (not its whole suite)
the next time it runs.

A booking gives time, not permission. Reviews, GOs and idle checks stay as they are.

## Use

    synthetics job start --work WORK --wait --max-seconds 21600 -- \
        synthetics machine run --minutes 25 --why screen -- COMMAND ARGS...
    synthetics machine place --minutes 25 --why timing --label TEXT     # for a command that needs an open session
    synthetics machine list
    synthetics machine cancel ID
    synthetics machine clear [--wait]

`python3 /path/to/synthetics/machine.py ...` does the same and needs only that one file (Python 3.9 or later).

- `run` joins the line, waits, runs COMMAND and frees the computer. The job then wakes its owner as usual. Its exit
  code is the command's, or 75 (left the line, place kept), 76 (cancelled), 124 (stopped at its limit), 143 (its job
  was stopped).
- `--why` is `screen`, or `timing` for a blocking test. `--minutes` is the limit; the command is stopped there.
- Use `--max-seconds 21600`: the job's time includes the waiting. If the line is so long that your turn may come too
  late for this job, `run` books anyway and writes a WARNING with both times in the job's log. Then either cancel and
  book later, or stay and use the `--rejoin` command when the job has left the line.
- `place` is for a command that must run in an open session, not in a job. Start it as a job like `run`, but without a
  command. At its turn the job ends with exit code 0, which wakes its owner, and the place is kept for 15 minutes.
  Meanwhile the bookings behind it don't start and `clear` says busy. One further ahead still can, if the manager allows
  or moves it in that time; `run --rejoin` then waits for it. The owner then runs `machine run --rejoin ID -- COMMAND`
  directly in the session, with `--own-lock` or `--quiet-marker` if the command needs them. Nobody comes: the place is
  skipped once another booking waits, and `--rejoin` is refused; book again. Exit code 75 means that the job had to
  leave before its turn: take the place again with `machine place --rejoin ID`, in a new job.
- `clear` tells a script whether the computer is free. It exits 0 when no booking runs, none is waiting that could
  start, and the screen lock and the quiet marker are both absent, else 1. A kept place counts as waiting until its
  time is over; a booking that still needs the manager's OK doesn't count. With `--wait` it waits for all of that, so
  behind a long line it can take hours. Inside the booking that runs now it always exits 0; a job that outlives its
  booking is treated like any other work.

Rules in the code: at most 60 minutes unless the manager allows more, and two open bookings per employee.

Two options for `run`:

- `--quiet-marker` puts up the quiet marker during the run and removes only its own. Don't use it for a script that
  itself stops when the marker exists, as many of our test scripts do: it would refuse to run in its own booking.
- `--own-lock` is for a command that takes the screen lock itself. The line still keeps other bookings out, but
  unbooked work can slip in just before and just after the command holds the lock.

## The manager

    synthetics machine setup --lock-script LOCK.SH --marker FILE --manager EMPLOYEE_ID
    synthetics machine move ID [--before ID]     # without --before: first in the line
    synthetics machine allow ID                  # let a booking be longer than 60 minutes
    synthetics machine cancel ID                 # any booking

The bookings are in one small database, `management/machine-time/bookings.sqlite3` beside the homes. `--root` or
`SYNTHETICS_MACHINE_DIR` names another folder. A session without its run ID counts as the owner, as everywhere else.
The rules guide colleagues; they are not a security boundary.

## Starting

A booking starts when it is first, the screen lock is free and the quiet marker is absent. It takes the same lock as
the screen kits, through their own lock script. A `screen` booking then starts at once. It needs the screen, not a
quiet processor, so nobody checks what else runs, and the result doesn't say.

A `timing` booking first waits up to 5 minutes until all other processes together use at most one processor core. If
they don't calm down, it runs anyway: the result says "not alone" and names the busiest programs, and the owner decides
whether it counts. Only the start is checked, not the whole run.

## Leaving, crashes and restarts

- **The job would end too soon, or is stopped while waiting:** the place is kept for 15 minutes.
  `machine run --rejoin ID -- COMMAND` takes it again. It keeps the label unless you give a new one.
- **The job is gone without a word (crash, restart):** the place is kept for 10 minutes from when another booking
  notices.
- **Nobody is there at its turn and the time is over:** the booking is skipped.
- **It was running when its job died:** it is marked `interrupted` and never started again by itself. The next command
  that changes the line stops what is left of it, frees its lock, and goes on.

## What it stops

Only the process group it started, checked by process ID and start time. It can't stop programs that leave that group,
such as apps started with `open` or a virtual machine; the booked command must close those itself. After a crash it
does not touch processes it can't prove to be its own. It then holds the line, and `machine list` names them by
process ID.

`machine cancel` can't end such a booking; it says so and names the processes. The manager looks at each one with
`ps -o pid,lstart,command -p PID` and asks the booking's owner whether it is theirs. The owner ends those that are, by
process ID. The line goes on by itself once none is left. If a process is not the owner's, leave it alone and tell the
maintainer of this tool.

It clears only a lock or marker with the booking's own tag. Anything else is left alone and shown in the list.

The command itself is never stored, because other employees can read the database. `--label` is what they see.
