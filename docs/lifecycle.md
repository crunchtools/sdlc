# Lifecycle commands: hotfix, test, vibe, release, deploy

A design, not yet code. It proposes five `sdlc` subcommands that take a change
from an idea to a verified deploy, and a `/sdlc` Claude skill that does nothing
but call them, the way `/ashigaru` calls the `ashigaru` CLI. The build plan
at the end splits the work into pieces a seat can take one at a time.

## Why

A one-line CSS fix to Ashigaru took about 45 minutes to reach production on
2026-12-04, for three reasons, each of which a command here removes:

1. **The release ran from a hand script.** `josui-land-release` lived as an
   uncommitted copy on Prime's host, took a repository name it then prefixed a second
   time, and polled an empty status for twenty minutes before giving up. It has
   since been fixed and committed (josui `tools/land-release`), but it still
   finds the release PR by a title search, merges whatever matches without
   checking the author or branch, and stops waiting at the image tag, before
   `:latest` moves. `sdlc release` replaces it.
2. **The release reran a gate that had already passed.** A `version` dispatch
   runs every gate in `check` against the default branch's head (about eleven
   minutes), even when that tree is byte for byte the tree its merged pull
   request passed. A default-branch push already skips that (`gated_on_pr`); the
   dispatch does not. Rerunning a passed gate is never safer, only slower, and
   it gives a flaky test a second chance to fail a release that nothing changed.
   Phase 0 below closes this in CI, for the Desk's own release cuts as well.
3. **The deploy is done by hand.** Edit the pin in the service's unit under
   `/srv`, copy it into place, pull, `daemon-reload`, restart, look at it,
   commit `/srv`. The `/deploy` skill describes the steps but leaves out the pin
   edit, the rollback and the commit. `sdlc deploy` makes them one declared,
   checked command.

The aim is also a clean boundary between Scott driving and Josui Prime
driving: **both run the same commands, and the credential each holds decides
how far a command goes**, never a different tool or a different procedure.

## Shape

### Where the code lives

`bin/sdlc` stays what it is: POSIX shell that runs only `git` and `podman`
(constitution XII's host contract). Each lifecycle command is a short case in
its dispatcher that runs a module in the image, `sdlc_jobs/life/<command>.py`,
exactly as `tiers` and `versions` do today. The host half does only what needs
the host: the working tree, the developer's git identity, `git push` through the
repo's own hooks, and local `podman build` and `run`.

Everything that talks to GitHub, quay, the Desk or the deploy robot is Python
in the image, reusing what `check`, `write` and `_github` already have
(`Api`, `merged_head`, `pr_job`, `tree_of`, `_bump.release_edits`). One
implementation of "what is a release PR" and "did this tree pass" serves CI and
the command line both, so they cannot drift.

### Resumable, and reconstructed from the forge

Each of `hotfix`, `release` and `deploy` is a fixed sequence of steps, and
every step is idempotent: it first asks whether its result already exists (the
branch, the PR, the merge, the tag, the digest at `:latest`, the deploy
ticket) and goes on if so. State is read back from GitHub, quay and the Desk,
not from a local file, so **a command started on one machine can be finished on
another**: Scott starts a hotfix on his laptop and Prime resumes it on its own host by
naming the PR. A local journal at `<git-dir>/sdlc/life/` only records timings
and what was printed, like `last-push.json` does for `push`.

A step that fails ends the command at once, prints what failed, and prints
the one command that resumes it, for example:

```
sdlc hotfix: STOPPED at release: check failed on the release PR
  https://github.com/crunchtools/ashigaru/pull/512
  resume: sdlc hotfix --resume crunchtools/ashigaru#511
```

### Exit codes

The existing contract, unchanged and the same for every lifecycle command:

| Code | Meaning here |
|---|---|
| 0 | Done: every step this credential may take succeeded and was verified. |
| 1 | Refused, or something was found: a guard said no, a required check failed, Gatehouse left a finding, a deploy failed its health check and was rolled back. The tree, the forge and the host are in a known state. |
| 2 | Could not run: a missing credential, an API that refused or timed out, an ambiguous answer (two runs that could be the dispatch), a rollback that itself failed. Never to be worked around. |

Two rules carry over from the gates. A wait that runs out is a 2, never a 0
and never a 1: nothing was judged. And a 1 never hides a 2: a deploy whose
rollback also failed exits 2 and says `HOST LEFT BROKEN` first.

`--until <step>` stops early on purpose and exits 0 when everything up to that
step succeeded. It is how a seat, which may not merge, hands a change to Prime.

### Credentials and where each command runs

| Command | Runs on | Needs |
|---|---|---|
| `test` | a seat, Scott's laptop | nothing beyond podman |
| `vibe` | a seat, Scott's laptop | nothing beyond podman; it never pushes |
| `hotfix --until pr` | a seat, Scott's laptop, Prime | git push and PR create, as today |
| `release`, the rest of `hotfix` | Prime, Scott's laptop | GitHub: Actions write (dispatch) and merge on the release PR; the Desk's admin token for the lease |
| `deploy` | Prime, Scott's laptop | the Desk's RT token for the `Deploy` queue; for a `ssh` service, the host's ssh key and a Nagios login |

Seats never merge, release or deploy, so a seat never holds those credentials
and never needs to: it runs `--until pr` and reports. Prime and Scott hold the
same set and run the same commands. A missing credential is a 2 that names the
credential and the step that needed it, so "I can't do that here" is said, not
guessed.

Credentials reach the image as files, never as environment variables, argv
or anything written to the tree (constitution P1). The hosts file names, for
each credential, the path the machine's own secret store decrypts it to
(tmpfs, under `$XDG_RUNTIME_DIR`), never the credential itself. The launcher
mounts each one the next step needs read-only at `/run/secrets/<name>`
(`github`, `desk`, `rt`, `nagios`, `ssh`), and nothing else. When a credential a step needs is
missing, the command exits with status 2 and names the missing credential.
Each step runs in a container of its own and declares the credentials it
reads: the image plans the steps and their credentials (`sdlc life-plan`),
and the launcher mounts, for each step, only what that step declared, so a
step that runs the repo's code never shares a container with a credential it
does not need. Nothing a step holds in memory outlives it; what a later step
needs it reads back from the forge, as resuming already requires.

### Host data stays off this repo

Constitution P2 and P3: this public repo holds the shape of deploy
configuration and never a private host, address, port or path. A repo declares
*what* it deploys (`[tool.sdlc.deploy]`, below); *where* comes from a file on
the machine running the command, `~/.config/sdlc/hosts.toml`, mode 0600,
which this repo documents by example with reserved names only (P4):

```toml
# ~/.config/sdlc/hosts.toml, on Prime's host and Scott's laptop, never committed
[desk]
url = "https://desk.example.org"

[rt]
url = "https://rt.example.org"
queue = "Deploy"
robot = "deployer"              # the RT user the deploy robot comments as

[nagios]                        # a via = "ssh" deploy's downtime
url = "https://nagios.example.org/nagios/cgi-bin"
tz = "America/New_York"         # the Nagios server's own zone: cmd.cgi reads wall-clock

[host.web]                      # the name [tool.sdlc.deploy] uses
ssh = "deploy@web.example.org"  # resolved in the step's container: no ssh_config
srv = "/srv"                    # where the host's config record lives
port = 2222                     # optional
hostkey = "ssh-ed25519 AAAA..." # the host key; no known_hosts is read
carries = ["gateway.example.org"]   # services this machine's connection runs through

[secrets]                       # where this machine's secret store decrypts each
github = "/run/user/1000/sdlc/github"
desk = "/run/user/1000/sdlc/desk"
rt = "/run/user/1000/sdlc/rt"
nagios = "/run/user/1000/sdlc/nagios"   # user:password for the Nagios CGIs
ssh = "/run/user/1000/sdlc/ssh"         # the deploy key, for via = "ssh"
```

A repo names a host by its role (`host = "web"`), the file maps the role to a
machine. A command that needs a host the file does not name exits 2, naming
the missing key.

A machine that keeps no GitHub token names an `[openbao]` host instead of
`[secrets] github`, and `release` mints one at run time:

```toml
[host.vault]                    # the OpenBao host
ssh = "root@vault.example.org"
srv = "/srv"
hostkey = "ssh-ed25519 AAAA..."

[openbao]
host = "vault"                  # a [host.<role>] with its hostkey

[secrets]
openbao = "/path/to/the/mint/key"   # a key of its own, never the deploy key
```

The `openbao` key is not the `ssh` deploy key, and a release step is never
handed that one. The OpenBao host installs `sdlc_jobs/life/openbao-token.sh`
and forces the key to run it, so the key can mint a token and nothing else:

```sh
ssh vault 'install -m 0755 /dev/stdin /srv/openbao/sdlc-openbao-token' \
  < sdlc_jobs/life/openbao-token.sh
# then, in that user's authorized_keys:
restrict,from="<release machines>",command="/srv/openbao/sdlc-openbao-token" ssh-ed25519 AAAA... sdlc-openbao-mint
```

Each release step that reads `github` ssh's to that host with the key and
asks for its repo, which the script reads from `SSH_ORIGINAL_COMMAND`; a
change to the script is installed again by hand. It logs in to OpenBao with the host's AppRole, signs
the Ashigaru App's JWT with the key OpenBao keeps there, and prints one
installation token scoped to the repo (actions, contents and pull requests
write; checks and statuses read). The App key never leaves that host; the
token lives in the step's memory and is revoked when the step ends. A step
mints its own, because a token lives an hour and a release's waits can be
longer. Naming both `[openbao]` and `[secrets] github` is a 2.

### Recording to the Ashigaru Desk

The Desk already cuts releases itself (`release-cuts`): it takes a lease per
repo, dispatches `ci.yml` with `version`, `item` and `includes`, merges the
App's release PR when it is green, and files the Deploy ticket for the
services in its `deploy-services` mark. `sdlc release` must not race it, so it
uses the same lease rather than going around it:

- **Before dispatching**, `release` takes the lease (`POST /v1/releases`
  `{repo, version, item}`, what `ashigaru release <repo> <version> <item>`
  does). A 409 `release-in-flight` is a 1 that names the release holding it.
- **The lease ends itself** when the App's `ashigaru/release-X.Y.Z` merges or
  closes, so `release` does not end it on success. On a failure it leaves the
  lease in place and says so; ending it is `ashigaru release <repo> --end`.
- **`deploy` files the same ticket the Desk would**, with the same subject,
  after searching the queue for it, so a deploy the Desk already filed is
  adopted, never filed twice.
- **An item is optional** for Scott and required for an agent (with
  `JOSUI_NAME` set and no `--item`, `hotfix` and `release` refuse, 1). With one, `hotfix` puts
  `Ashigaru-Item: aN` in the commit and `(aN)` in the PR title, the dispatch
  carries it, and the Desk sees all of it through what it already reads.

Without a `[desk]` entry in the hosts file (a laptop without the Desk's token,
say), `release` prints `UNLEASED: the Desk will adopt this release` and goes
on, which is what `ashigaru release` documents for a release made outside it.

## The commands

### `sdlc test` — what the diff touches, in seconds

For the inner loop between edits. It is advice, not a gate: `sdlc push` stays
the verdict before a push and CI stays the authority.

Inputs: the working tree against `origin/<default>`, or `--staged`, or
`--base <ref>`. `--image` forces the container steps, `--no-image` skips them.

Steps:

1. **Map the changed files to tests**, deterministically and in this order:
   a changed test file runs itself; `src/pkg/mod.py` runs `tests/test_mod.py`
   and every test file that imports `pkg.mod` (a static `ast` scan of the test
   tree, no import executed); `[tool.sdlc.test] map` adds globs the repo knows
   about (`"static/**" = ["tests/test_ui.py"]`). A change to `conftest.py`,
   `pyproject.toml`, a lockfile or anything the map cannot place runs the whole
   suite. **A change never maps to no tests**: a source file with no test runs
   the suite and says why, because "ran nothing, passed" is the lie this
   tooling exists to prevent.
2. **Run them** as `sdlc pytest -- <files>` runs them: the image's Python, the
   repo's `uv.lock`.
3. **For an image repo**, when the diff touches anything the image is built
   from (or with `--image`): build it locally (`localhost/<repo>:test`), then
   run the repo's own `boot-command` and `contract-test` from
   `[tool.sdlc.image]` against it, the same commands the `boot` job runs on the
   published digest.

Exit: 0 every selected test and the boot passed; 1 a test or the boot failed;
2 the map, the build or podman could not run. Refusals: none. It runs on any
branch and any tree, dirty included.

### `sdlc vibe` — try an idea, keep it or throw it away

A sandbox for Scott to try something in a running build without a PR, a
release or anyone's review, and a one-step way to turn it into real work.

- `sdlc vibe start <name>` makes the local branch `vibe/<name>` from
  `origin/<default>`, builds the image as `localhost/<repo>:vibe-<name>` and
  runs it as `<repo>-vibe-<name>` with `[tool.sdlc.vibe]`'s parameters
  (ports bound to `127.0.0.1` only), then prints where to reach it.
- `sdlc vibe up` rebuilds and restarts it from the working tree, dirty included.
- `sdlc vibe promote <type>/<slug>` renames the branch to a real one
  (`feat/a123-dark-mode`), stops the container, and runs `sdlc commit` over the
  whole branch diff so the first real push finds nothing the commit hook
  would. From there it is ordinary work: `sdlc push`, a PR, or `sdlc hotfix`
  when it is small enough.
- `sdlc vibe discard [<name>]` stops and removes the container and image and
  deletes the branch, after printing the branch's last commit so it can be
  recovered from the reflog. Uncommitted work is in no commit, so it refuses
  that (1) rather than lose it.

```toml
[tool.sdlc.vibe]
ports = [8080, "9000:80"]       # each published on 127.0.0.1, and only there
env = { LOG_LEVEL = "debug" }   # committed config, never a secret (P1, P2)
args = ["serve"]                # the container's arguments, after the image
network = true                  # false: --network none, and no ports
containerfile = "Containerfile" # default: Containerfile, then Dockerfile
```

Parameters, never podman options, as `deploy`'s `health` is: nothing a repo
writes can add `--network host`, a mount, a capability or a port on any
address but loopback, and the launcher checks the planned argv again. Nor is
the machine's default network trusted: a containers.conf with `netns =
"host"` (a nested seat's) puts a container on the host's network, where podman
drops `-p` without an error and the app listens on every address. So the
launcher creates the container, reads its network and bindings back, and
starts it only when every binding is there and on 127.0.0.1; otherwise it
removes it and exits 2. The launcher gives it the gates' own CPU and memory
budget (O3).

Refusals (1): pushing a `vibe/*` ref. The push hook refuses it, so a vibe
branch can only reach the forge by being promoted. `start` on a name already
in use. Commits on a vibe branch still pass the commit hook: it is seconds and
offline, and it keeps `promote` from inheriting a pile of lint.

### `sdlc release` — the normal path to a published image

Replaces `josui-land-release` and every hand dispatch.

Inputs: run from a clone of the repo. `--version X.Y.Z` (default: derived),
`--item aN`, `--includes aX,aY`, `--until <step>`: any step below, most
often `pr`, `merged` or `image`.

Steps (`identify`, `preflight`, `lease`, `dispatch`, `pr`, `merged`,
`image`), each in its own container. Once the release PR exists its ref is the
resume point: `--resume owner/repo#N` reads the version from its branch, and
only it skips preflight, lease and dispatch. Without it, a release whose PR or
tag already exists is refused at preflight, never adopted as this run's.

1. **Identify the repo** from `origin`'s URL, parsed strictly
   (`github.com/<owner>/<name>`, nothing else), then confirmed with
   `GET /repos/<owner>/<name>`. A name that does not resolve is a 2 at once,
   not twenty minutes of polling nothing.
2. **Preflight, in seconds:** the default branch at `origin`'s head; the
   CHANGELOG's `Unreleased` section not empty, or a `changelog.d/` fragment
   (README.md, "The changelog entry"); the version. Without
   `--version`, it is derived from the Conventional Commit subjects since the
   newest `vX.Y.Z` tag: a breaking change (`!` or `BREAKING CHANGE:`) bumps
   MAJOR, or MINOR before 1.0.0 (constitution R1); a `feat` bumps MINOR; any
   other type bumps PATCH. Then `_bump.release_edits` runs on the tree, the
   same call `check`'s `release_refused` and `write` make, so its refusal is
   seen here before anything is dispatched.
3. **Take the Desk lease** (above).
4. **Dispatch** `ci.yml` on the default branch with `version`, `item` and
   `includes`, then identify the run: `workflow_dispatch`, this head sha,
   not among the runs listed just before the dispatch, and created no earlier
   than the dispatch, less a stated clock skew.
   More than one candidate is a 2. The step waits for that run, which opens
   the release PR; a run that fails is a 1 naming its failed jobs.
5. **Wait for the release PR**, found by its head branch
   `ashigaru/release-X.Y.Z` in this repo and authored by the Ashigaru App, never
   by a title search. Then wait for its required checks, reading each job's
   conclusion; a failure prints the failed job and stops (1).
6. **Merge it**, squash, pinned to the head it waited on
   (`--match-head-commit`), as the Desk's cut does, and refused as the Desk's
   cut refuses: a draft, a `needs-human` label, changes requested. The head
   must be the App's one commit whose tree is exactly `release_edits` on its
   parent (phase 0's tree equality), so nothing pushed after the cut ships.
   After the merge, the merge commit's tree must be the head's: a base that
   moved under the merge is a 1, said rather than shipped. A default branch that
   moved after the cut is a 1 naming what landed: merging over it would put
   those entries under a section about to be frozen. Close the PR and cut
   again.
7. **Wait for the release to land:** the push run on the merge commit runs
   `image`, `boot`, `write` (which tags `vX.Y.Z`) and `promote`. Done means
   the tag names the merge commit, the GitHub Release exists, and
   `quay.io/crunchtools/<repo>:X.Y.Z` and `:latest` are the same digest, signed.
   A PyPI or assets repo waits for those jobs instead of, or as well as, the
   image.
8. **Print the result** as its last line, one JSON object that `deploy` and
   `hotfix` consume: `{"repo", "version", "commit", "digest", "release_pr"}`.

Refusals (1): not on the default branch, or behind `origin`; an empty
`Unreleased` and no fragment; a version not newer than the newest tag; a lease held by another
release; a release PR not authored by the App or not on
`ashigaru/release-X.Y.Z`; a required check that failed; a default branch that
moved after the cut; a draft, a flag or changes requested; a release PR head
that is not exactly the App's cut; a release already cut, without `--resume`;
a landing that is not whole (tag, Release, digest,
signature). Could not run (2): the
repo does not resolve; a missing credential; no run, or two, for the dispatch;
a wait that ran out, with the wait and the URL it was watching.

### `sdlc deploy` — declared, verified, reversible

Inputs: a repo's `[tool.sdlc.deploy]`, and `--version X.Y.Z` (default: the
newest `vX.Y.Z` tag, when quay's `X.Y.Z` is the digest `:latest` names; never
an image label, which a base image's leaks into). A repo with no block refuses.

```toml
[tool.sdlc.deploy]
via = "robot"                 # "robot" | "ssh"
service = "acquacotta.crunchtools.com"   # the CONTAINER name, the robot's registry key
# for via = "ssh" only:
host = "web"                  # a role the machine's hosts.toml maps
unit = "acquacotta.service"
health = { port = 8080, path = "/health" }   # parameters, never a command
settle = 60                   # seconds the service must stay healthy
nagios = ["ctr-acquacotta.crunchtools.com"]  # optional: default ctr-<service> and <service>
```

Steps common to both:

1. **Resolve the artifact:** the digest `quay.io/crunchtools/<repo>:X.Y.Z`
   names, its cosign signature by the fleet's release signer, and its
   `org.opencontainers.image.revision` label equal to the commit `vX.Y.Z` tags.
   A deploy only ever names a digest that `promote` signed (constitution R3, S5):
   never `:main`, never a local build.

`via = "robot"`, for services in the deploy robot's registry:

2. File the `Deploy` ticket the robot reads: `service:`, `repo:`, `commit:`
   (all 40 characters), nothing else, under the Desk's subject (`Deploy
   <service> <version>`). A ticket in flight (`new` or `open`) whose body names
   this service and commit is adopted instead, the Desk's included; one naming
   another commit for the service is a refusal (1), whatever its subject,
   because the robot reads the body. A resolved or stalled ticket is history
   and never adopted, so a rollback, or a retry after a hand-closed ticket,
   files its own. The filed ticket must show in a search of the queue, or the
   token cannot see what is in flight (2).
3. Wait on the ticket this run filed or adopted, named in the run's journal.
   Resolved is a 0 only when the robot's newest comment, by the RT user
   `hosts.toml` names as `[rt] robot`, says "Deployed." of the commit's first
   12 characters with a digest that is the release's (or one of its platform
   manifests), or "Already deployed." of its first 7, which names no digest
   and leaves it unproven. Without `[rt] robot` nothing could prove a deploy,
   so the command files nothing and exits 2. A ticket resolved without that
   proof, closed by a person, is a 1: on 2026-12-04 a ticket filed with
   `acquacotta` where the registry's key is `acquacotta.crunchtools.com` was
   refused by the robot, closed by hand and mistaken for a deploy. Stalled is
   a 1 printing the robot's last comment, with a specific message when it
   refused a service not in its registry. A ticket still `new` after five
   minutes is a 2: the robot is not reading its queue. The wait gives up after
   30 minutes, also a 2.

Resolve (step 1) also checks the service against the robot's registry,
`crunchtools/deployer` `deploy/services.toml`, when it can be read, so a wrong
name fails before a ticket exists. What this does not do is read the running
service's revision from the deploying machine: no read-only check of it exists
off the host, so the robot's verified comment (unit active, the exact image,
the probe held) is the evidence.

`via = "ssh"`, the hand path made a command, for what the robot does not take
yet:

2. **Announce it** (constitution O7): a 60-minute Nagios downtime on the
   service's checks, cleared at the end only if they are green. The checks are
   every service of the Nagios hosts `nagios` names, or else of whichever of
   `ctr-<service>` and `<service>` Nagios knows; neither is a 2. The downtime
   is read back from `statusjson.cgi`, so a wrong `[nagios] tz` is a 2, not a
   window that missed. First, a robot ticket in flight for the service is a
   refusal.
3. **Keep the way back** (R5): tag the outgoing image
   `localhost/<repo>:rollback-<revision>`, keeping the newest two, and save the
   unit file as it is. The `/srv` copy must be clean in git, because its
   committed copy is the way back for the record.
4. **Pin and install:** rewrite the unit's one image reference (`Image=`, or the
   image `podman run` names) to the digest in
   `<srv>/<service>/config/<unit>`, install it into `/etc/systemd/system`,
   `restorecon`, `podman pull` the digest, `daemon-reload`, restart.
5. **Verify** for `settle` seconds: the unit active, the running container's
   revision label equal to the release's commit, and `health` passing every
   time it is asked. The probe is sdlc's own: an HTTP GET of `path` on the
   loopback `port`, a 2xx passing. `port` must be an integer and `path` must
   match `^/[A-Za-z0-9/._-]*$`, or the deploy refuses (1). A repo supplies
   parameters, never a command, so nothing a pull request changes runs as
   the deployer on the host.
6. **On success**, commit the `/srv` change on the host (`deploy <service>
   X.Y.Z (aN)`) and push it, so the host's record is the deploy and nothing
   drifts, then clear the downtime.
7. **On failure**, put the saved unit and the rollback image back, restart,
   and verify the old revision is healthy. The saved unit is pointed at the
   rollback tag, never its own reference, which a pull could move to the
   release just rolled back; `/srv` goes back to its pre-deploy commit, with a
   commit of its own if the record was already pushed; and the downtime ends.
   Once the record is pushed, `verify` is done, so a rerun never rolls back. That is a 1. A rollback that does
   not come back healthy is a 2, with `HOST LEFT BROKEN: <service>` first and
   the downtime left in place.

Refusals (1): no `[tool.sdlc.deploy]`; a version with no signed digest, or
whose revision label is another commit; a service with a robot ticket already
in flight; a `via = "ssh"` deploy of the gateway that carries the command (it
would cut its own connection), and of any service named in the robot's
registry, so one service never has two deployers. Could not run (2): the hosts
file lacks the role, RT or the host refused, a wait ran out.

`tests/test_life_deploy_ssh.py` drives every step against a stand-in for the
host, a temporary directory with fake `systemctl`, `podman` and `curl`; with
`SDLC_HOST_IMAGE=<image>` it also runs them in a container of that image,
which is how `scripts/self.sh` runs it against the image it just built.

The direction is one deployer. `ssh` exists for the services the robot cannot
take today (pinned units, the gateway, the proxy). Each one moved into the
robot's registry is one `via` line changed, and when the list is empty the
`ssh` path is deleted.

### `sdlc hotfix` — a small fix, merged, released and deployed

For the one-line fix that should take minutes. It is `release` and `deploy`
with a guard and a PR in front, nothing new.

Inputs: the uncommitted change in the working tree, on the default branch at
`origin`'s head (a local commit would ship unguarded, so it is refused);
`--message "fix: ..."` (a Conventional Commit subject, `fix` or `perf`);
`--item aN`; `--until pr|checks|merged|released`; `--resume <owner/repo#N>`.

Guard, before anything is written (each a refusal, 1, that says "use the
normal path"):

- at most `[tool.sdlc.hotfix] max-lines` changed lines (default 20, ceiling
  50) in at most 3 files;
- none of: a lockfile or other dependency manifest (`pyproject.toml`,
  `package.json`, `go.mod`, `Cargo.toml`, `requirements*.txt`), `sdlc.toml`
  (which holds this guard's own config, so a change never loosens its guard),
  a `Containerfile` or `Dockerfile`, anything under `.github/`, `.sdlc/` or
  `.pre-commit*`, a migration, or a repo's own `[tool.sdlc.hotfix] deny`
  globs (which may only add to the list), or a submodule pointer; a rename
  counts both paths, an untracked file counts, and a binary file, an
  untracked one over 64 KiB, or one that is not a regular file is refused;
- `Unreleased` already holding entries, or `changelog.d/` fragments, a hotfix
  would ship unreviewed as part of its release, unless `--with-unreleased` says that is meant. Asked again
  at the merge, of the PR's head, and of the default branch for a PR already
  merged, because the default branch can gain entries while a hotfix waits;
- a subject that is not `fix:` or `perf:`; a `feat` is not a hotfix.

Steps:

1. Branch `fix/<item>-<slug>`, add the CHANGELOG `Unreleased` line from the
   subject (not counted against the size), commit through the commit hook with
   the `Ashigaru-Item` trailer, push through the push hook.
2. Open the PR, title ending ` (aN)`, body ending `Ashigaru-Item: aN`.
   `--until pr` stops here: this is where a seat hands over.
3. Wait for the required checks and Gatehouse. A finding is a 1 that lists it;
   `hotfix` never answers a finding itself.
4. Merge, pinned to the head that passed.
5. `sdlc release`, which now reuses the PR's gate for the identical tree
   (phase 0), so the release costs the image build and boot, not the gates
   again.
6. `sdlc deploy`, when the repo declares one.
7. Done when the deploy verified. The last line names the PR, the version and
   the digest now running.

The target is under fifteen minutes from command to running, of which the
image build is most. `--resume` runs the same steps from the PR forward,
skipping each one whose result exists. Without it nothing is adopted: a branch
that already has a PR is a refusal naming it, and the later steps take only
the one PR whose head is this clone's HEAD, and a PR that a release tag
already holds is never carried on. The merge needs a head that holds the
default branch, so the squash is exactly the tree that was judged. When a
commit or push hook refuses, fix it, commit and push through the hooks, and
run the same command again from the hotfix's branch: the guard judges its
commits as it judged the change, and it starts at the PR.

As built, the image guards and plans (`sdlc_jobs/life/hotfix.py`: `guard`,
`changelog`, `deploys`) and runs the PR's steps (`pr`, `checks`, `merged`);
`bin/sdlc` makes the branch, commits and pushes through the hooks, then runs
`sdlc release` and `sdlc deploy` from the default branch as a person would.
A release that stops is carried on with the resume line it prints, then
`sdlc deploy`.

`hotfix` here is a new name next to an old one: sdlc's own break-glass release,
run from a host when the pipeline itself is broken, was `scripts/hotfix.sh`.
Phase 1 renamed it `scripts/break-glass.sh` so the two are never confused.

## The `/sdlc` skill

Thin on purpose. It maps what Scott or Prime says to one command, runs it,
and relays the result in plain words. It owns no step of its own, so every
behaviour is in code that is tested here and works without Claude.

- "try this", "spike", "let me see it running" → `sdlc vibe start`
- "keep it" / "throw it away" → `sdlc vibe promote` / `discard`
- "test this", "does it pass" → `sdlc test`
- "hotfix", "ship this one-liner" → `sdlc hotfix`, with `--until pr` on a seat
- "release", "cut a release" → `sdlc release`
- "deploy" → `sdlc deploy`

It reads the exit code, not the prose: 0 reports the last line's result; 1
reports what was refused or found and the resume command; 2 says the command
could not run and stops, never retrying around it. It never runs `gh`, a
dispatch, a merge, `ssh` or `podman` itself: if a command cannot do something,
the fix is in the command. The skill lives with the other fleet skills
(`josui-skills`), not here.

## Hard refusals

Whatever the flags and whoever runs it:

- a deploy of anything but a signed release digest whose revision is its tag's
  commit;
- a release from anything but the default branch at `origin`'s head;
- merging a release PR the Ashigaru App did not author, or a head other than
  the one whose checks passed;
- a hotfix that touches dependencies, workflows, the container build or the
  hooks;
- pushing a `vibe/*` branch;
- `--no-verify`, or any path around the commit and push hooks;
- two deployers for one service;
- reading host data from anywhere but the machine's own hosts file.

## Build plan

Each phase is one PR in this repo, sized for one seat, with its own tests.
Phases in the same wave touch different files and can run in parallel.

| Wave | Piece | Depends on | Size |
|---|---|---|---|
| 1 | **0. Gate reuse in CI.** A `version` dispatch whose default-branch head has the tree of a merged PR head that passed `sdlc / check` runs no gates (extend `gated_on_pr` to the dispatch). The App's release PR, whose tree is exactly `_bump.release_edits` applied to a gated base, runs only the version and changelog checks. Both are tree equality, not a heuristic. Helps the Desk's cuts on day one. | — | 3 |
| 1 | **1. Lifecycle skeleton.** `sdlc_jobs/life/` with the step runner (idempotent steps, `--until`, `--resume`, the stop-and-print-resume message, the exit-code mapping), the hosts-file reader, credential pass-through in `bin/sdlc`, the journal. Rename `scripts/hotfix.sh` to `break-glass.sh` (done). | — | 3 |
| 1 | **2. `sdlc test`.** The file-to-test map and the local build and boot. Needs nothing from the skeleton but the dispatcher case. | — | 3 |
| 1 | **3. `sdlc vibe`.** Branch, local build and run, promote, discard; the push hook's `vibe/*` refusal. | — | 2 |
| 2 | **4. `sdlc release`.** Repo identity, version derivation, the Desk lease, dispatch, PR wait and merge, landing checks, the result line. | 1 | 5 |
| 2 | **5. `sdlc deploy` via robot.** Artifact resolution and verification, ticket filing with the Desk's subject, the wait. | 1 | 3 |
| 3 | **6. `sdlc deploy` via ssh.** Downtime, rollback image, pin, install, verify, `/srv` commit, rollback. Tested against a container standing in for the host. | 5 | 5 |
| 3 | **7. `sdlc hotfix`.** The guard, branch, PR, waits, then `release` and `deploy`. | 4, 5 | 3 |
| 3 | **8. The `/sdlc` skill** in josui-skills, and retiring `josui-land-release` and the `/deploy` hand path's steps it replaces. | 4, 5, 7 | 2 |

Wave 1 is four seats at once. Phase 0 alone removes about eleven minutes from
every release the fleet cuts, including the Desk's, and needs none of the rest.
