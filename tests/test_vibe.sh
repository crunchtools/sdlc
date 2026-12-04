#!/bin/sh
# bin/sdlc's half of `sdlc vibe`, against a fake podman in a scratch clone.
#
# The fake keeps containers and images as files, answers the image's plan by
# running this tree's own `sdlc` (so the planner under test is the real one),
# and can be told to behave like a machine whose containers.conf says
# netns = "host" -- where podman drops every -p without an error. Pinned:
#
#   - start makes vibe/<name> from origin's default branch, untracked, builds,
#     creates, reads the network back, then starts; and refuses (1) a name in use
#   - nothing starts on the host's network, with a binding off loopback, or with
#     a binding podman dropped; the container is removed, never started (2)
#   - the launcher refuses a plan that tries to publish off loopback or pass an
#     option the planner never writes, whatever the image says
#   - up rebuilds from the dirty tree and replaces the container
#   - promote renames, removes the container and image, and runs the commit
#     tier, whose verdict is promote's
#   - discard prints the last commit, refuses uncommitted work, removes all three
#   - a vibe/* ref is refused by the push hook, and by `sdlc push` by hand
#
# Usage: tests/test_vibe.sh

set -eu

# Run as a hook, this inherits the outer commit's GIT_INDEX_FILE and friends,
# which would point the scratch clone's git at this repo's index.
for var in $(git rev-parse --local-env-vars); do unset "$var"; done
unset SDLC_IMAGE PRE_COMMIT_LOCAL_BRANCH PRE_COMMIT_REMOTE_BRANCH

ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
FAILED=0
ok()  { printf 'ok   %s\n' "$*"; }
bad() { printf 'FAIL %s\n' "$*"; FAILED=$((FAILED + 1)); }

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
FAKE=$WORK/fake BIN=$WORK/bin
mkdir -p "$FAKE/c" "$FAKE/i" "$BIN"
export FAKE ROOT

cat > "$BIN/podman" <<'SHIM'
#!/bin/sh
echo "$*" >> "$FAKE/log"
key() { printf '%s' "$1" | tr '/:' '__'; }
last() { for _w; do :; done; printf '%s' "$_w"; }
case "$1" in
  info|volume) exit 0 ;;
  container) [ -e "$FAKE/c/$3" ]; exit ;;
  image) [ -e "$FAKE/i/$(key "$3")" ]; exit ;;
  build)
    [ ! -e "$FAKE/build-fails" ] || exit 1
    _p= _t=
    for _w; do [ "$_p" = -t ] && _t=$_w; _p=$_w; done
    : > "$FAKE/i/$(key "$_t")"; exit 0 ;;
  create)
    _p= _n= _net= _ips=
    for _w; do
      case $_p in --name) _n=$_w ;; --network) _net=$_w ;; -p) _ips="$_ips ${_w%%:*}" ;; esac
      _p=$_w
    done
    [ -n "$_net" ] || _net=${FAKE_NETNS:-pasta}
    # What podman does: the host's network has no port bindings to keep.
    [ "$_net" != host ] || _ips=
    [ -z "${FAKE_DROP_PORTS:-}" ] || _ips=
    [ -z "${FAKE_BIND:-}" ] || _ips=" $FAKE_BIND"
    printf '%s\n%s\n' "$_net" "$_ips" > "$FAKE/c/$_n"
    echo "$*" > "$FAKE/created"; exit 0 ;;
  inspect)
    case $3 in *NetworkMode*) sed -n 1p "$FAKE/c/$4" ;; *) sed -n 2p "$FAKE/c/$4" ;; esac
    exit 0 ;;
  start) echo "$2" >> "$FAKE/started"; exit 0 ;;
  rm) { [ -e "$FAKE/rm-fails" ] && [ -e "$FAKE/c/$(last "$@")" ]; } && exit 1; rm -f "$FAKE/c/$(last "$@")"; exit 0 ;;
  rmi) rm -f "$FAKE/i/$(key "$(last "$@")")"; exit 0 ;;
esac
# run_in_image: everything after the image is the in-image command.
_seen=
for _w; do
  shift
  if [ -n "$_seen" ]; then set -- "$@" "$_w"; continue; fi
  case $_w in quay.io/crunchtools/sdlc:*) _seen=yes ;; esac
done
case "$1" in
  life)
    [ "$2" = vibe ] || { echo "fake podman: unexpected life $2" >&2; exit 125; }
    [ -z "${FAKE_PLAN:-}" ] || { cat "$FAKE_PLAN"; exit 0; }
    SDLC_REPO=$PWD SDLC_PROJECT=$(basename "$PWD") exec python3 "$ROOT/sdlc" "$@" ;;
  plan) printf 'hooks-installed\tmain\tlocal\thooks-installed\n'; exit 0 ;;
esac
echo "fake podman: unexpected $*" >&2
exit 125
SHIM
chmod +x "$BIN/podman"
PATH="$BIN:$PATH"
export PATH

# A clone of an origin with one commit on main, and the image's config.
git init -q --bare -b main "$WORK/origin.git"
git clone -q "$WORK/origin.git" "$WORK/demo" 2>/dev/null
cd "$WORK/demo"
git config user.email t@example.org
git config user.name t
printf 'FROM scratch\n' > Containerfile
printf '[tool.sdlc.vibe]\nports = [8080]\nargs = ["serve"]\n' > sdlc.toml
git add -A && git commit -qm 'feat: demo' && git push -q origin main 2>/dev/null
git remote set-head origin -a >/dev/null 2>&1 || :
SDLC=$ROOT/bin/sdlc
OUT=$WORK/out
# A budget set by hand is used as given, so the create line can be held to it.
SDLC_CPUS=3 SDLC_MEMORY=1536m
export SDLC_CPUS SDLC_MEMORY

run() {   # args -> RC, output in $OUT
  RC=0
  "$SDLC" "$@" > "$OUT" 2>&1 || RC=$?
}
has() { grep -q -- "$1" "$OUT"; }
gone() { [ ! -e "$FAKE/c/demo-vibe-$1" ] && [ ! -e "$FAKE/i/localhost_demo_vibe-$1" ]; }

# --- start ---
git commit -q --allow-empty -m 'feat: local only'   # main ahead of origin
run vibe start idea
if [ "$RC" -eq 0 ] && [ "$(git branch --show-current)" = vibe/idea ]; then
  ok "start: exit 0 on vibe/idea"
else bad "start: rc=$RC on $(git branch --show-current): $(cat "$OUT")"; fi
if [ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ]; then
  ok "start: branched from origin's default branch, not the local one"
else bad "start: HEAD is not origin/main"; fi
if [ -z "$(git config --get branch.vibe/idea.remote || :)" ]; then
  ok "start: the vibe tracks nothing"
else bad "start: vibe/idea tracks a remote"; fi
if grep -q -- '-p 127.0.0.1:8080:8080' "$FAKE/created" \
   && grep -q -- '^create --cpus 3 --memory 1536m ' "$FAKE/created" \
   && ! grep -q -- '--network' "$FAKE/created"; then
  ok "start: created with the gate's budget, default network, published on loopback"
else bad "start: created as $(cat "$FAKE/created")"; fi
if grep -qx demo-vibe-idea "$FAKE/started" \
   && has 'reach it at  http://127.0.0.1:8080/'; then
  ok "start: started, and says where to reach it"
else bad "start: $(cat "$OUT")"; fi
_order=$(grep -n '^build \|^create \|^inspect \|^start ' "$FAKE/log" | cut -d' ' -f1 | tr '\n' ' ')
case $_order in
  *build*create*inspect*inspect*start*) ok "start: build, create, read back, then start" ;;
  *) bad "start: order was $_order" ;;
esac

run vibe start idea
if [ "$RC" -eq 1 ] && has "'idea' is in use"; then
  ok "start: a name in use is refused (1)"
else bad "start again: rc=$RC $(cat "$OUT")"; fi

# --- up ---
printf 'changed\n' > idea.txt
: > "$FAKE/started"
run vibe up
if [ "$RC" -eq 0 ] && grep -qx demo-vibe-idea "$FAKE/started" && [ -e idea.txt ]; then
  ok "up: rebuilt and restarted from the dirty tree"
else bad "up: rc=$RC $(cat "$OUT")"; fi
if grep -q '^rm -f --ignore demo-vibe-idea' "$FAKE/log"; then
  ok "up: the old container is replaced"
else bad "up: no rm before create"; fi

# --- the network is read back, never trusted ---
for case in "host:FAKE_NETNS=host:where -p is dropped" \
            "drop:FAKE_DROP_PORTS=1:kept 0 of its 1" \
            "wide:FAKE_BIND=0.0.0.0:publish on 0.0.0.0"; do
  _name=${case%%:*} _rest=${case#*:}
  _env=${_rest%%:*} _why=${_rest#*:}
  : > "$FAKE/started"
  RC=0
  env "$_env" "$SDLC" vibe up > "$OUT" 2>&1 || RC=$?
  if [ "$RC" -eq 2 ] && has "$_why" && has 'never started' && [ ! -s "$FAKE/started" ] \
     && [ ! -e "$FAKE/c/demo-vibe-idea" ]; then
    ok "up ($_name): removed, never started (2)"
  else bad "up ($_name): rc=$RC started=$(cat "$FAKE/started") $(cat "$OUT")"; fi
done

# A refused container podman cannot remove is not called removed.
: > "$FAKE/rm-fails"
RC=0
FAKE_NETNS=host "$SDLC" vibe up > "$OUT" 2>&1 || RC=$?
if [ "$RC" -eq 2 ] && has 'could not remove it' && ! has 'was removed'; then
  ok "up (host, rm fails): says the container is still there (2)"
else bad "up (rm fails): rc=$RC $(cat "$OUT")"; fi
rm -f "$FAKE/rm-fails" "$FAKE/c/demo-vibe-idea"

# --- the launcher holds the line whatever the plan says ---
_plan=$WORK/plan
US=$(printf '\037')
for case in "off-loopback:-p${US}0.0.0.0:8080:80:127.0.0.1 only" \
            "host-network:--network${US}host:but none" \
            "privileged:--privileged:may not pass"; do
  _name=${case%%:*} _rest=${case#*:}
  _opt=${_rest%:*} _why=${_rest##*:}
  {
    printf 'branch\tvibe/idea\nimage\tlocalhost/demo:vibe-idea\ncontainer\tdemo-vibe-idea\n'
    printf 'build\tpodman%sbuild%s-t%slocalhost/demo:vibe-idea%s.\n' "$US" "$US" "$US" "$US"
    printf 'run\tpodman%screate%s%s%s--%slocalhost/demo:vibe-idea\n' "$US" "$US" "$_opt" "$US" "$US"
  } > "$_plan"
  RC=0
  FAKE_PLAN=$_plan "$SDLC" vibe up > "$OUT" 2>&1 || RC=$?
  if [ "$RC" -eq 2 ] && has "$_why"; then
    ok "launcher refuses a plan with $_name (2)"
  else bad "launcher: $_name rc=$RC $(cat "$OUT")"; fi
done

# --- push ---
RC=0
PRE_COMMIT_LOCAL_BRANCH=refs/heads/vibe/idea PRE_COMMIT_REMOTE_BRANCH=refs/heads/vibe/idea \
  "$SDLC" push > "$OUT" 2>&1 || RC=$?
if [ "$RC" -eq 1 ] && has 'vibe/idea is a vibe'; then
  ok "push hook: a vibe/* ref is refused (1)"
else bad "push hook: rc=$RC $(cat "$OUT")"; fi
RC=0
PRE_COMMIT_LOCAL_BRANCH=refs/heads/vibe/idea PRE_COMMIT_REMOTE_BRANCH=refs/heads/feat/x \
  "$SDLC" push > "$OUT" 2>&1 || RC=$?
if [ "$RC" -eq 1 ]; then
  ok "push hook: a vibe pushed under another name is refused (1)"
else bad "push hook renamed: rc=$RC"; fi
run push
if [ "$RC" -eq 1 ] && has 'vibe/idea is a vibe'; then
  ok "push by hand on a vibe branch is refused (1)"
else bad "push by hand: rc=$RC $(cat "$OUT")"; fi
RC=0
PRE_COMMIT_LOCAL_BRANCH=refs/heads/feat/x PRE_COMMIT_REMOTE_BRANCH=refs/heads/feat/x \
  "$SDLC" push > "$OUT" 2>&1 || RC=$?
if ! has 'is a vibe' \
   && grep -q '^--events-backend=none run .* plan push$' "$FAKE/log"; then
  ok "push hook: another branch goes on to its plan, from a vibe checkout too"
else bad "push hook feat/x: rc=$RC $(cat "$OUT")"; fi

# --- discard ---
run vibe discard
if [ "$RC" -eq 1 ] \
   && has 'uncommitted changes' \
   && [ "$(git branch --show-current)" = vibe/idea ]; then
  ok "discard: uncommitted work is refused (1), nothing touched"
else bad "discard dirty: rc=$RC"; fi
git add -A && git commit -qm 'feat: the idea'
_tip=$(git rev-parse HEAD)
run vibe discard
if [ "$RC" -eq 0 ] && has "git branch vibe/idea $_tip" && has 'feat: the idea' \
   && [ "$(git branch --show-current)" = main ] && [ -z "$(git branch --list 'vibe/*')" ] && gone idea; then
  ok "discard: prints the way back, removes branch, container and image"
else bad "discard: rc=$RC on $(git branch --show-current) $(cat "$OUT")"; fi
run vibe discard idea
if [ "$RC" -eq 1 ] && has "no vibe named 'idea'"; then
  ok "discard: a vibe that is not there is refused (1)"
else bad "discard twice: rc=$RC"; fi
run vibe up
if [ "$RC" -eq 1 ] && has 'not on a vibe'; then
  ok "up off a vibe branch is refused (1)"
else bad "up off: rc=$RC"; fi

# A vibe whose build failed still exists, and discard by name clears it.
: > "$FAKE/build-fails"
run vibe start broken
if [ "$RC" -eq 1 ] && [ "$(git branch --show-current)" = vibe/broken ]; then
  ok "start: a failed build is a 1, on the new branch"
else bad "start broken: rc=$RC"; fi
rm -f "$FAKE/build-fails"
git switch -q main
run vibe discard broken
if [ "$RC" -eq 0 ] && [ -z "$(git branch --list vibe/broken)" ]; then
  ok "discard <name>: from another branch"
else bad "discard by name: rc=$RC $(cat "$OUT")"; fi

# --- promote ---
run vibe start keep
printf 'kept\n' > keep.txt
run vibe promote feat/a1-keep
if [ "$RC" -eq 1 ] \
   && has 'pre-push' \
   && [ "$(git branch --show-current)" = feat/a1-keep ] \
   && gone keep; then
  ok "promote: renamed, container and image gone, commit tier's 1 is promote's"
else bad "promote: rc=$RC on $(git branch --show-current) $(cat "$OUT")"; fi
git switch -q -c vibe/again
: > .git/hooks/pre-push && printf '# pre-commit\n' > .git/hooks/pre-push
run vibe promote feat/a1-keep
if [ "$RC" -eq 1 ] \
   && has 'already exists' \
   && [ "$(git branch --show-current)" = vibe/again ]; then
  ok "promote: onto a branch that exists is refused (1)"
else bad "promote exists: rc=$RC"; fi
run vibe promote feat/a1-again
if [ "$RC" -eq 0 ] && [ "$(git branch --show-current)" = feat/a1-again ]; then
  ok "promote: a passing commit tier is a 0"
else bad "promote pass: rc=$RC $(cat "$OUT")"; fi
git switch -q -c vibe/bad
run vibe promote vibe/other
if [ "$RC" -eq 2 ] && [ "$(git branch --show-current)" = vibe/bad ]; then
  ok "promote: a target that is not <type>/<slug> cannot run (2)"
else bad "promote bad: rc=$RC"; fi

printf '\n'
[ "$FAILED" -eq 0 ] || { printf '%s failed\n' "$FAILED"; exit 1; }
printf 'all passed\n'
