# Access boundary checks (manual, macOS only)

Decision: can we keep Claude's native file tools when the shell is restricted
to an employee workspace and explicit grants? Require successful permitted
operations as well as refusals, including symlinks. Otherwise omit native
file tools. Neither check enables a mode or changes a running worker.

* From the repo root, with a clean environment and Python dependencies installed:
  `env -i PATH=/usr/bin:/bin PYTHONPATH=. "$(which python3)" tests/manual/access_shell.py`
  creates a temporary Store and tests nested sh before and after revocation.
  Expect 18 checks per phase. Revocation applies to a **new** process/profile.
  A pre-existing hard link in a writable folder can modify a shared inode.
  This checks path restrictions, not confidentiality, IPC or a production policy.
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
