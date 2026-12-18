# Access boundary checks (manual, macOS only)

Decision: can we keep Claude's native file tools when the shell is restricted
to an employee workspace and explicit grants? Require successful permitted
operations as well as refusals, including symlinks. Otherwise omit native
file tools. Neither check enables a mode or changes a running worker.

* The shell check now lives in `python3 -m unittest tests.test_boxed_shell`.
  It exercises the maintained policy with a temporary Store. Use clean,
  dedicated roots: don't hard-link files into a grant. A file already
  linked there can be read or changed through its allowed name. Revocation
  applies to the next invocation, not a command already running.
* With permission to run a local fake Messages endpoint, installed native
  Claude CLI, Python and cc: `python3 tests/manual/access_fixture.py`.
  The fixture process owns the ephemeral listener. Each trial first checks
  a disposable dummy Keychains path, Mach policy (not a live Keychain query),
  and allowed/denied connects (including a numeric TEST-NET destination).
  Stop on any preflight error. Only the disposable tree contains test data;
  CLI settings, HOME and environment are synthetic. No provider login needed.
  This profile isolates the fixture, **not** an authenticated production CLI.

On the tested Mac baseline Read returned all four markers. With an explicit
deny, direct and symlink reads errored but the unlisted sibling still read.
Workspace-scoped Read also blocked the unlisted sibling. Write failed even
inside the workspace with no deny rules (cause unknown). Therefore the gate
exits nonzero: omit native file tools. A future successful Write control
still needs denial and alias coverage, as do Edit, Glob and Grep. Do not
interpret a tool error alone as proof of enforcement or a successful Read
trial as proof for a whole tool set. Retire these checks when equivalent
maintained coverage replaces them.
