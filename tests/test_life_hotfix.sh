#!/bin/sh
# bin/sdlc's half of `sdlc hotfix`, against a fake podman in a scratch clone.
#
# The fake runs the image's own guard, changelog and deploys words (this tree's
# sdlc_jobs/life/hotfix.py, pointed at the scratch clone) so the guard truly
# reads the working tree, and fakes everything that would need a forge: the
# plans, and the pr, checks, merged, release and deploy steps. Pinned:
#
#   - a change goes through the guard, onto fix/<item>-<slug>, with the
#     CHANGELOG line, one commit carrying the trailer, and a push, the last two
#     THROUGH the repo's hooks; then the steps run in order, release (with the
#     item) and, when the repo declares one, deploy (with the released version)
#   - --until pr|checks|merged stops there; --until released is the launcher's
#     own stop and never reaches the image
#   - a guard refusal writes nothing: no branch, no CHANGELOG line, no hook, no step
#   - an agent (JOSUI_NAME) without --item is refused before anything is written
#   - a refused commit or push stops there, with no step run
#   - --resume skips the host half entirely
#   - a step's 1 or 2 is the command's; a release that fails says the PR is merged
#   - a person's --step or --plan is refused (2)
#   - after a hook refused, the same command again from the pushed fix/ branch
#     starts at pr: no second branch, CHANGELOG line, commit or hook; a dirty
#     tree or a too-big branch is refused (1) with no step
#   - a release that ends 0 without a version is a 2, deploy not run, and the
#     launcher's scratch file is removed
#
# Usage: tests/test_life_hotfix.sh

set -eu

# Run as a hook, this inherits the outer commit's GIT_INDEX_FILE and friends,
# which would point the scratch clone's git at this repo's index.
for var in $(git rev-parse --local-env-vars); do unset "$var"; done
unset SDLC_IMAGE PRE_COMMIT_LOCAL_BRANCH PRE_COMMIT_REMOTE_BRANCH JOSUI_NAME

ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
FAILED=0 PASSED=0
ok()  { PASSED=$((PASSED + 1)); printf 'ok   %s\n' "$*"; }
bad() { printf 'FAIL %s\n' "$*"; FAILED=$((FAILED + 1)); }

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
FAKE=$WORK/fake BIN=$WORK/bin
mkdir -p "$FAKE" "$BIN" "$WORK/home"
# No hosts file on this machine, and no git config but the clone's own.
HOME=$WORK/home
unset XDG_CONFIG_HOME
export FAKE ROOT HOME

cat > "$BIN/podman" <<'SHIM'
#!/bin/sh
echo "$*" >> "$FAKE/log"
# Does podman's own part of the line pass JOSUI_NAME through?
_pass=
_p=
for _w; do
  case $_w in quay.io/crunchtools/sdlc:*) break ;; esac
  [ "$_p" = -e ] && [ "$_w" = JOSUI_NAME ] && _pass=yes
  _p=$_w
done
case "$1" in
  info|volume) exit 0 ;;
esac
# run_in_image: everything after the image is the in-image command.
_seen=
for _w; do
  shift
  if [ -n "$_seen" ]; then set -- "$@" "$_w"; continue; fi
  case $_w in quay.io/crunchtools/sdlc:*) _seen=yes ;; esac
done
[ -n "$_seen" ] || { echo "fake podman: unexpected $*" >&2; exit 125; }
_until() {   # the --until in the args, or nothing
  _u= _q=
  for _w; do
    [ "$_q" = --until ] && _u=$_w
    case $_w in --until=*) _u=${_w#*=} ;; esac
    _q=$_w
  done
  printf '%s' "$_u"
}
case "$1" in
  life-mounts) exit 0 ;;
  life-plan)
    _cmd=$2; shift 2
    case $_cmd in
      hotfix)
        _u=$(_until "$@")
        for _s in pr checks merged; do
          printf '%s\tgithub\n' "$_s"
          [ "$_s" != "$_u" ] || break
        done ;;
      release) printf 'image\tgithub\n' ;;
      deploy)  printf 'wait\trt\n' ;;
      *) echo "fake podman: unexpected plan $_cmd" >&2; exit 125 ;;
    esac
    exit 0 ;;
  life)
    case "$2:$3" in
      hotfix:guard|hotfix:changelog|hotfix:deploys)
        [ -n "$_pass" ] || unset JOSUI_NAME
        shift 2
        PYTHONPATH=$ROOT exec python3 -c 'import sys
from pathlib import Path
import sdlc_jobs.life.hotfix as h
h.REPO_ROOT = Path.cwd()
sys.exit(h.main(sys.argv[1:]))' "$@" ;;
      hotfix:--step|release:--step|deploy:--step)
        _cmd=$2 _step=$4
        shift 6   # life <cmd> --step <s> --run <id>
        echo "$_cmd $_step $*" >> "$FAKE/steps"
        if [ -e "$FAKE/rc.$_cmd.$_step" ]; then
          echo "fake $_cmd $_step failed" >&2
          exit "$(cat "$FAKE/rc.$_cmd.$_step")"
        fi
        case "$_cmd:$_step" in
          hotfix:pr)
            case " $* " in
              *" --resume "*) ;;
              *) echo 'hotfix PR: https://github.com/crunchtools/demo/pull/7' ;;
            esac ;;
          release:image)
            if [ -e "$FAKE/release.noversion" ]; then echo 'release finished'; exit 0; fi
            printf '%s\n' '{"commit": "c0ffee", "digest": "sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd", "release_pr": "crunchtools/demo#8", "repo": "crunchtools/demo", "version": "1.2.4"}' ;;
        esac
        exit 0 ;;
    esac ;;
esac
echo "fake podman: unexpected $*" >&2
exit 125
SHIM
chmod +x "$BIN/podman"
PATH="$BIN:$PATH"
export PATH

# A clone of an origin with main: a CHANGELOG with an empty Unreleased, an app.
git init -q --bare -b main "$WORK/origin.git"
git clone -q "$WORK/origin.git" "$WORK/demo" 2>/dev/null
cd "$WORK/demo"
git config user.email t@example.org
git config user.name t
cat > CHANGELOG.md <<'EOF'
# Changelog

## [Unreleased]

## [1.2.3] - 2026-01-01

### Added

- the widget
EOF
i=1
: > app.py
while [ "$i" -le 10 ]; do printf 'line %s\n' "$i" >> app.py; i=$((i + 1)); done
git add -A && git commit -qm 'feat: demo' && git push -q origin main 2>/dev/null
git remote set-head origin -a >/dev/null 2>&1 || :
BASE=$(git rev-parse HEAD)
CHANGELOG_BASE=$(git show HEAD:CHANGELOG.md)

# The sdlc hooks' stand-ins: each records that it ran, and can be made to refuse.
for hook in pre-commit pre-push; do
  cat > ".git/hooks/$hook" <<EOF
#!/bin/sh
echo $hook >> "\$FAKE/hooks"
[ ! -e "\$FAKE/${hook#pre-}-fails" ] || exit 1
exit 0
EOF
  chmod +x ".git/hooks/$hook"
done
# sdlc.toml with a deploy, kept out of the guard's sight and out of `git add -A`.
printf 'sdlc.toml\n' >> .git/info/exclude

SDLC=$ROOT/bin/sdlc
OUT=$WORK/out
SUBJECT='fix: the widget is too wide'
BRANCH=fix/a7-the-widget-is-too-wide
DIGEST=sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd
PR=https://github.com/crunchtools/demo/pull/7

reset() {   # a clean main at origin, no leftovers, no knobs
  git switch -q -f main
  git reset -q --hard "$BASE"
  git clean -fdq
  rm -f sdlc.toml
  for _b in $(git for-each-ref --format='%(refname:short)' 'refs/heads/fix/*'); do
    git branch -q -D "$_b"
  done
  for _b in $(git --git-dir="$WORK/origin.git" for-each-ref --format='%(refname)' 'refs/heads/fix/*'); do
    git --git-dir="$WORK/origin.git" update-ref -d "$_b"
  done
  git fetch -q --prune origin
  rm -rf "$FAKE"
  mkdir -p "$FAKE"
  : > "$FAKE/log"
}
deploy_declared() { printf '[tool.sdlc.deploy]\nservice = "demo"\n' > sdlc.toml; }
change() {   # n -> n lines added to app.py
  _i=0
  while [ "$_i" -lt "$1" ]; do printf 'more %s\n' "$_i" >> app.py; _i=$((_i + 1)); done
}
run() {   # args -> RC, output in $OUT
  RC=0
  "$SDLC" "$@" > "$OUT" 2>&1 || RC=$?
}
has()  { grep -q -- "$1" "$OUT"; }
steps() { cut -d' ' -f1-2 "$FAKE/steps" 2>/dev/null | tr '\n' ',' || :; }
nothing_written() {   # main, no fix branch anywhere, CHANGELOG as it was, no hook, no step
  [ "$(git branch --show-current)" = main ] \
    && [ -z "$(git branch --list 'fix/*')" ] \
    && [ -z "$(git --git-dir="$WORK/origin.git" for-each-ref 'refs/heads/fix/*')" ] \
    && [ "$(cat CHANGELOG.md)" = "$CHANGELOG_BASE" ] \
    && [ "$(git rev-parse HEAD)" = "$BASE" ] \
    && [ ! -s "$FAKE/hooks" ] 2>/dev/null \
    && [ ! -s "$FAKE/steps" ] 2>/dev/null
}
on_origin() { git --git-dir="$WORK/origin.git" rev-parse --verify -q "refs/heads/$1" >/dev/null; }

# --- 1. the happy path ---
reset
change 3
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 0 ] && [ "$(git branch --show-current)" = main ]; then
  ok "happy: exit 0, and the clone ends on main"
else bad "happy: rc=$RC on $(git branch --show-current): $(cat "$OUT")"; fi
if on_origin "$BRANCH" \
   && [ "$(git --git-dir="$WORK/origin.git" rev-list --count "main..$BRANCH")" = 1 ]; then
  ok "happy: $BRANCH is on origin, one commit ahead of main"
else bad "happy: branch not as expected"; fi
_g="git --git-dir=$WORK/origin.git"
if [ "$($_g log -1 --format=%s "$BRANCH")" = "$SUBJECT" ] \
   && [ "$($_g log -1 --format='%(trailers:key=Ashigaru-Item,valueonly)' "$BRANCH" | tr -d '\n')" = a7 ]; then
  ok "happy: the commit is the subject plus the Ashigaru-Item trailer"
else bad "happy: commit message is $($_g log -1 --format=%B "$BRANCH")"; fi
if $_g show "$BRANCH:CHANGELOG.md" | sed '/^## \[1.2.3\]/,$d' \
     | awk '/^### Fixed/{f=1;next} f&&/^- the widget is too wide \(a7\)$/{ok=1} END{exit !ok}'; then
  ok "happy: the CHANGELOG line is under ### Fixed in Unreleased"
else bad "happy: CHANGELOG is $($_g show "$BRANCH:CHANGELOG.md")"; fi
if [ "$(sort -u "$FAKE/hooks" | tr '\n' ' ')" = 'pre-commit pre-push ' ]; then
  ok "happy: commit and push both went through the hooks"
else bad "happy: hooks ran: $(cat "$FAKE/hooks" 2>/dev/null)"; fi
if [ "$(steps)" = 'hotfix pr,hotfix checks,hotfix merged,release image,' ] \
   && grep -q '^release image --item a7$' "$FAKE/steps"; then
  ok "happy: pr, checks, merged, then release with --item a7, and no deploy"
else bad "happy: steps $(steps): $(cat "$FAKE/steps")"; fi
if [ "$(tail -n 1 "$OUT")" = "sdlc hotfix: done: $PR released as 1.2.4, $DIGEST" ]; then
  ok "happy: the last line says what was released"
else bad "happy: last line is: $(tail -n 1 "$OUT")"; fi

# --- 2. a repo that deploys ---
reset
deploy_declared
change 3
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 0 ] \
   && [ "$(steps)" = 'hotfix pr,hotfix checks,hotfix merged,release image,deploy wait,' ] \
   && grep -q '^deploy wait --version 1.2.4$' "$FAKE/steps" \
   && [ "$(tail -n 1 "$OUT")" = "sdlc hotfix: done: $PR released and deployed as 1.2.4, $DIGEST" ]; then
  ok "deploy: runs with --version 1.2.4 and the last line says released and deployed"
else bad "deploy: rc=$RC steps $(steps) last: $(tail -n 1 "$OUT")"; fi

# --- 3. --until pr, checks, merged ---
reset
change 3
run hotfix --message "$SUBJECT" --item a7 --until pr
if [ "$RC" -eq 0 ] && [ "$(steps)" = 'hotfix pr,' ] \
   && [ "$(git branch --show-current)" = "$BRANCH" ] && on_origin "$BRANCH"; then
  ok "--until pr: exit 0, only pr ran, no release, the clone stays on the fix branch"
else bad "--until pr: rc=$RC steps $(steps) on $(git branch --show-current)"; fi
for until in checks merged; do
  reset
  change 3
  deploy_declared
  run hotfix --message "$SUBJECT" --item a7 --until "$until"
  case $until in
    checks) _want='hotfix pr,hotfix checks,' ;;
    merged) _want='hotfix pr,hotfix checks,hotfix merged,' ;;
  esac
  if [ "$RC" -eq 0 ] && [ "$(steps)" = "$_want" ] && [ "$(git branch --show-current)" = "$BRANCH" ]; then
    ok "--until $until: stops there, no release or deploy"
  else bad "--until $until: rc=$RC steps $(steps)"; fi
done

# --- 4. --until released is the launcher's stop ---
for form in '--until released' '--until=released'; do
  reset
  deploy_declared
  change 3
  # shellcheck disable=SC2086  # the form is one option, or two words
  run hotfix --message "$SUBJECT" --item a7 $form
  if [ "$RC" -eq 0 ] \
     && [ "$(steps)" = 'hotfix pr,hotfix checks,hotfix merged,release image,' ] \
     && [ "$(tail -n 1 "$OUT")" = "sdlc hotfix: done: $PR released as 1.2.4, $DIGEST" ]; then
    ok "$form: release runs, deploy does not, though declared"
  else bad "$form: rc=$RC steps $(steps) last: $(tail -n 1 "$OUT")"; fi
  if ! grep -q -e 'released' "$FAKE/log" && ! grep -q -e '--until' "$FAKE/log" \
     && grep -q -e '--message' "$FAKE/log"; then
    ok "$form: never reaches the image's argv, and the rest of the argv does"
  else bad "$form: the image saw: $(grep -e released -e '--until' "$FAKE/log")"; fi
done

# --- 5. a guard refusal writes nothing ---
reset
change 30
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 1 ] && has 'at most 20 lines'; then _r=ok; else _r=; fi
git checkout -q -- app.py   # the 30 lines are the person's; compare the rest
if [ -n "$_r" ] && nothing_written; then
  ok "guard: a 30-line change is refused (1), nothing written"
else bad "guard 30 lines: rc=$RC on $(git branch --show-current): $(cat "$OUT")"; fi
for path in pyproject.toml .github/workflows/ci.yml; do
  reset
  change 3
  mkdir -p "$(dirname "$path")"
  printf 'x = 1\n' > "$path"
  run hotfix --message "$SUBJECT" --item a7
  if [ "$RC" -eq 1 ] && has 'never touches'; then _r=ok; else _r=; fi
  rm -rf pyproject.toml .github
  git checkout -q -- app.py
  if [ -n "$_r" ] && nothing_written; then
    ok "guard: a change to $path is refused (1), nothing written"
  else bad "guard $path: rc=$RC: $(cat "$OUT")"; fi
done

# --- 6. an agent hotfixes under an item ---
reset
change 3
RC=0
JOSUI_NAME=x "$SDLC" hotfix --message "$SUBJECT" > "$OUT" 2>&1 || RC=$?
if [ "$RC" -eq 1 ] && has 'pass --item aN' && grep -q 'life hotfix guard' "$FAKE/log" \
   && grep -q -e '-e JOSUI_NAME .*life hotfix guard' "$FAKE/log"; then _r=ok; else _r=; fi
git checkout -q -- app.py
if [ -n "$_r" ] && nothing_written; then
  ok "agent: JOSUI_NAME without --item is refused (1) through the launcher, nothing written"
else bad "agent: rc=$RC: $(cat "$OUT")"; fi
reset
change 3
RC=0
JOSUI_NAME=x "$SDLC" hotfix --message "$SUBJECT" --item a7 > "$OUT" 2>&1 || RC=$?
if [ "$RC" -eq 0 ] && on_origin "$BRANCH"; then
  ok "agent: with --item it proceeds"
else bad "agent with item: rc=$RC: $(cat "$OUT")"; fi
reset
change 3
run hotfix --message "$SUBJECT"
if [ "$RC" -eq 0 ] && on_origin fix/the-widget-is-too-wide \
   && ! grep -q -e '-e JOSUI_NAME' "$FAKE/log"; then
  ok "person: no JOSUI_NAME, no --item needed, none passed to the image"
else bad "person: rc=$RC: $(cat "$OUT")"; fi

# --- 7. the hooks are not bypassed ---
reset
change 3
: > "$FAKE/commit-fails"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 1 ] && has 'STOPPED at commit' \
   && ! on_origin "$BRANCH" && [ ! -s "$FAKE/steps" ] \
   && [ "$(git rev-parse HEAD)" = "$BASE" ] && grep -qx pre-commit "$FAKE/hooks" \
   && ! grep -qx pre-push "$FAKE/hooks"; then
  ok "commit hook refuses: exit 1, STOPPED at commit, nothing pushed, no step"
else bad "commit refused: rc=$RC steps $(steps): $(cat "$OUT")"; fi
reset
change 3
: > "$FAKE/push-fails"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 1 ] && has 'STOPPED at push' \
   && ! on_origin "$BRANCH" && [ ! -s "$FAKE/steps" ] \
   && [ "$(git log -1 --format=%s)" = "$SUBJECT" ] && grep -qx pre-push "$FAKE/hooks"; then
  ok "push hook refuses: exit 1, STOPPED at push, commit kept locally, no step"
else bad "push refused: rc=$RC steps $(steps): $(cat "$OUT")"; fi

# --- 8. --resume skips the host half ---
reset
run hotfix --resume crunchtools/demo#7
if [ "$RC" -eq 0 ] \
   && ! grep -q 'life hotfix guard\|life hotfix changelog' "$FAKE/log" \
   && [ -z "$(git branch --list 'fix/*')" ] && [ ! -s "$FAKE/hooks" ] \
   && [ "$(steps)" = 'hotfix pr,hotfix checks,hotfix merged,release image,' ] \
   && [ "$(tail -n 1 "$OUT")" = "sdlc hotfix: done: crunchtools/demo#7 released as 1.2.4, $DIGEST" ] \
   && [ "$(git branch --show-current)" = main ]; then
  ok "--resume: no guard, no branch, no hooks; the steps and the release run"
else bad "--resume: rc=$RC steps $(steps): $(cat "$OUT")"; fi

# --- 9. a step's status is the command's ---
reset
change 3
deploy_declared
echo 1 > "$FAKE/rc.hotfix.checks"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 1 ] && [ "$(steps)" = 'hotfix pr,hotfix checks,' ]; then
  ok "checks exit 1: hotfix exits 1, merged and release not run"
else bad "checks 1: rc=$RC steps $(steps)"; fi
reset
change 3
deploy_declared
echo 1 > "$FAKE/rc.release.image"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 1 ] && has 'STOPPED at release' && has "$PR is merged" \
   && [ "$(steps)" = 'hotfix pr,hotfix checks,hotfix merged,release image,' ]; then
  ok "release exit 1: exit 1, STOPPED at release, says the PR is merged, no deploy"
else bad "release 1: rc=$RC steps $(steps): $(cat "$OUT")"; fi
reset
change 3
echo 2 > "$FAKE/rc.hotfix.checks"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 2 ] && [ "$(steps)" = 'hotfix pr,hotfix checks,' ]; then
  ok "checks exit 2: hotfix exits 2"
else bad "checks 2: rc=$RC steps $(steps)"; fi
reset
change 3
deploy_declared
echo 2 > "$FAKE/rc.deploy.wait"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 2 ] && has 'STOPPED at deploy' && has 'released as 1.2.4' \
   && has 'deploy --version 1.2.4'; then
  ok "deploy exit 2: exit 2, STOPPED at deploy, says how to carry it on"
else bad "deploy 2: rc=$RC: $(cat "$OUT")"; fi

# --- 10. a person never names the launcher's options ---
for opt in '--step pr' '--plan'; do
  reset
  change 3
  # shellcheck disable=SC2086  # the option is one or two words
  run hotfix --message "$SUBJECT" --item a7 $opt
  if [ "$RC" -eq 2 ] && [ ! -s "$FAKE/steps" ]; then _r=ok; else _r=; fi
  _wrote=$(git branch --list 'fix/*' | tr -d ' *')
  if [ -n "$_r" ] && [ -z "$_wrote" ]; then
    ok "hotfix $opt: refused (2), nothing written"
  else bad "hotfix $opt: rc=$RC steps $(steps): $(cat "$OUT")"; fi
done
reset
run hotfix --resume crunchtools/demo#7 --step merged
if [ "$RC" -eq 2 ] && [ ! -s "$FAKE/steps" ]; then
  ok "hotfix --resume ... --step merged: refused (2), no step run"
else bad "resume --step: rc=$RC steps $(steps)"; fi

# --- 11. recovery after a refused hook: the same command, again, from the branch ---
count_line() { git show "$BRANCH:CHANGELOG.md" | grep -c -x -- '- the widget is too wide (a7)' || :; }
reset
change 3
: > "$FAKE/commit-fails"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 1 ] && has 'STOPPED at commit' && has 'run this same' && has "$BRANCH"; then
  ok "recovery: a refused commit says to run this same command again from the branch"
else bad "recovery commit msg: rc=$RC: $(cat "$OUT")"; fi
rm -f "$FAKE/commit-fails"
git commit -q -m "$SUBJECT" -m 'Ashigaru-Item: a7'
git push -q -u origin "$BRANCH" 2>/dev/null
: > "$FAKE/hooks"
rm -f "$FAKE/steps"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 0 ] && [ "$(steps)" = 'hotfix pr,hotfix checks,hotfix merged,release image,' ] \
   && [ ! -s "$FAKE/hooks" ] && [ "$(count_line)" = 1 ] \
   && [ "$(git --git-dir="$WORK/origin.git" rev-list --count "main..$BRANCH")" = 1 ] \
   && [ "$(tail -n 1 "$OUT")" = "sdlc hotfix: done: $PR released as 1.2.4, $DIGEST" ]; then
  ok "recovery: after the commit hook, the rerun starts at pr, one CHANGELOG line, no hook again"
else bad "recovery commit rerun: rc=$RC steps $(steps) hooks '$(cat "$FAKE/hooks")' lines $(count_line): $(cat "$OUT")"; fi

reset
change 3
: > "$FAKE/push-fails"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 1 ] && has 'STOPPED at push' && has 'run this same' && has "$BRANCH"; then
  ok "recovery: a refused push says to run this same command again from the branch"
else bad "recovery push msg: rc=$RC: $(cat "$OUT")"; fi
rm -f "$FAKE/push-fails"
git push -q -u origin "$BRANCH" 2>/dev/null
: > "$FAKE/hooks"
rm -f "$FAKE/steps"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 0 ] && [ "$(steps)" = 'hotfix pr,hotfix checks,hotfix merged,release image,' ] \
   && [ ! -s "$FAKE/hooks" ] && [ "$(count_line)" = 1 ] \
   && [ "$(git --git-dir="$WORK/origin.git" rev-list --count "main..$BRANCH")" = 1 ]; then
  ok "recovery: after the push hook, the rerun starts at pr, one CHANGELOG line, no hook again"
else bad "recovery push rerun: rc=$RC steps $(steps) hooks '$(cat "$FAKE/hooks")' lines $(count_line): $(cat "$OUT")"; fi

reset
change 3
: > "$FAKE/commit-fails"
run hotfix --message "$SUBJECT" --item a7
rm -f "$FAKE/commit-fails"
git commit -q -m "$SUBJECT"
git push -q -u origin "$BRANCH" 2>/dev/null
change 2
rm -f "$FAKE/steps"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 1 ] && has 'uncommitted' && [ ! -s "$FAKE/steps" ] \
   && [ "$(git branch --show-current)" = "$BRANCH" ]; then
  ok "recovery: on the fix branch with uncommitted changes: refused (1), no step"
else bad "recovery dirty: rc=$RC steps $(steps): $(cat "$OUT")"; fi

reset
git switch -q -c "$BRANCH"
change 30
git add -A
git commit -q -m "$SUBJECT"
git push -q -u origin "$BRANCH" 2>/dev/null
rm -f "$FAKE/steps"
run hotfix --message "$SUBJECT" --item a7
if [ "$RC" -eq 1 ] && has 'at most 20 lines' && [ ! -s "$FAKE/steps" ] \
   && [ "$(git branch --show-current)" = "$BRANCH" ]; then
  ok "recovery: a branch whose commits change too much is refused (1), no step"
else bad "recovery too big: rc=$RC steps $(steps): $(cat "$OUT")"; fi

# --- 12. a release that ends 0 with no version ---
reset
change 3
deploy_declared
: > "$FAKE/release.noversion"
mkdir "$WORK/tmp"
RC=0
TMPDIR=$WORK/tmp "$SDLC" hotfix --message "$SUBJECT" --item a7 > "$OUT" 2>&1 || RC=$?
if [ "$RC" -eq 2 ] && has 'STOPPED at release' && has 'version unread' \
   && [ "$(steps)" = 'hotfix pr,hotfix checks,hotfix merged,release image,' ]; then
  ok "no version: exit 2, STOPPED at release, version unread, deploy not run"
else bad "no version: rc=$RC steps $(steps): $(cat "$OUT")"; fi
if [ -z "$(ls -A "$WORK/tmp")" ]; then
  ok "no version: the launcher's scratch file is removed"
else bad "no version: left behind: $(ls -A "$WORK/tmp")"; fi
rm -rf "$WORK/tmp"

printf '\n%s passed\n' "$PASSED"
[ "$FAILED" -eq 0 ] || { printf '%s failed\n' "$FAILED"; exit 1; }
printf 'all passed\n'
