#!/bin/sh
# The container stack end to end, through the real launcher and a real podman:
# a Containerfile-only repo's `sdlc ci` builds the image, smoke-runs it and
# scans it with grype through `podman run --mount type=image`. Then an image
# that dies on start must fail the smoke run. Planned argv is unit-tested in
# test_plan.py; this is the part only podman can prove.
#
# Usage: tests/test_container_stack.sh <image-ref>

set -eu

IMAGE=${1:?usage: tests/test_container_stack.sh <image-ref>}
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
FAILED=0
ok()  { printf 'ok   %s\n' "$*"; }
bad() { printf 'FAIL %s\n' "$*"; FAILED=$((FAILED + 1)); }

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

fixture() {           # name entrypoint-json
  mkdir -p "$WORK/$1"
  printf 'FROM quay.io/hummingbird/python:3.14\nUSER 65532\nENTRYPOINT %s\n' "$2" \
    > "$WORK/$1/Containerfile"
  # The fixture has no constitution manifest to validate.
  printf '[tool.sdlc.push]\nskip = ["constitution"]\n' > "$WORK/$1/sdlc.toml"
  git -C "$WORK/$1" init -q
  git -C "$WORK/$1" add -A
  git -C "$WORK/$1" -c user.email=t@t -c user.name=t commit -qm fixture
}

gate() {               # name: opt the fixture's smoke run into gating
  printf '[tool.sdlc.ci.container-smoke]\ngate = true\n' >> "$WORK/$1/sdlc.toml"
}

fixture serves '["python3", "-m", "http.server", "8080"]'
rc=0
(cd "$WORK/serves" && SDLC_IMAGE=$IMAGE "$HERE/bin/sdlc" ci) > "$WORK/serves.out" 2>&1 || rc=$?
if [ "$rc" -eq 0 ] \
   && grep -q 'container-smoke passed' "$WORK/serves.out" \
   && grep -q 'container-scan passed' "$WORK/serves.out"; then
  ok "sdlc ci builds, smokes and scans a service image (exit 0)"
else
  bad "sdlc ci on a service image exited $rc"
  tail -30 "$WORK/serves.out" | sed 's/^/       /'
fi

fixture crashes '["python3", "-c", "import missing_module"]'
# The build has to succeed, and the failure has to be the entrypoint's: a
# missing image is also a non-zero smoke run, and must not pass for this one.
rc=0
(cd "$WORK/crashes" && SDLC_IMAGE=$IMAGE "$HERE/bin/sdlc" container-build) > "$WORK/build.out" 2>&1 || rc=$?
if [ "$rc" -ne 0 ]; then
  bad "the crashing fixture did not build (exit $rc), so its smoke run proves nothing"
  tail -10 "$WORK/build.out" | sed 's/^/       /'
else
  # Ungated, the smoke run is advisory: the finding is printed, the exit is 0.
  rc=0
  (cd "$WORK/crashes" && SDLC_IMAGE=$IMAGE "$HERE/bin/sdlc" container-smoke) > "$WORK/crashes.out" 2>&1 || rc=$?
  if [ "$rc" -eq 0 ] \
     && grep -q "No module named 'missing_module'" "$WORK/crashes.out" \
     && grep -q '== container-smoke FOUND SOMETHING, ADVISORY' "$WORK/crashes.out"; then
    ok "ungated, an image that dies on start is an advisory finding (exit 0, printed)"
  else
    bad "advisory container-smoke on a crashing image exited $rc, want 0 with ADVISORY"
    tail -10 "$WORK/crashes.out" | sed 's/^/       /'
  fi
  gate crashes
  rc=0
  (cd "$WORK/crashes" && SDLC_IMAGE=$IMAGE "$HERE/bin/sdlc" container-smoke) > "$WORK/crashes.out" 2>&1 || rc=$?
  if [ "$rc" -eq 1 ] \
     && grep -q "No module named 'missing_module'" "$WORK/crashes.out" \
     && grep -q 'the container exited 1 within' "$WORK/crashes.out"; then
    ok "gated, an image that dies on start fails container-smoke (exit 1, its own error)"
  else
    bad "container-smoke on a crashing image exited $rc, want 1 from the entrypoint"
    tail -10 "$WORK/crashes.out" | sed 's/^/       /'
  fi
fi

# An entrypoint that does not exist: podman's own 127. That is the image's
# defect -- exactly what a smoke run is for -- so a finding, not a 2.
fixture noentry '["/no/such/entrypoint"]'
rc=0
(cd "$WORK/noentry" && SDLC_IMAGE=$IMAGE "$HERE/bin/sdlc" container-build) > "$WORK/build.out" 2>&1 || rc=$?
if [ "$rc" -ne 0 ]; then
  bad "the missing-entrypoint fixture did not build (exit $rc)"
else
  gate noentry
  rc=0
  (cd "$WORK/noentry" && SDLC_IMAGE=$IMAGE "$HERE/bin/sdlc" container-smoke) > "$WORK/noentry.out" 2>&1 || rc=$?
  if [ "$rc" -eq 1 ] && grep -q 'could not start its entrypoint' "$WORK/noentry.out"; then
    ok "a missing entrypoint fails container-smoke (exit 1)"
  else
    bad "container-smoke on a missing entrypoint exited $rc, want 1"
    tail -10 "$WORK/noentry.out" | sed 's/^/       /'
  fi
fi

# A systemd PID 1 needs privileges a smoke run withholds, so the smoke check
# is SKIPPED with its reason -- read from the built image by real podman --
# while the build and the scan still run and judge it.
fixture systemd '["/sbin/init"]'
rc=0
(cd "$WORK/systemd" && SDLC_IMAGE=$IMAGE "$HERE/bin/sdlc" ci) > "$WORK/systemd.out" 2>&1 || rc=$?
if [ "$rc" -eq 0 ] \
   && grep -q 'systemd PID 1 needs privileges smoke cannot grant' "$WORK/systemd.out" \
   && grep -q '== container-smoke SKIPPED, not judged' "$WORK/systemd.out" \
   && ! grep -q 'container-smoke passed' "$WORK/systemd.out" \
   && grep -q 'container-build passed' "$WORK/systemd.out" \
   && grep -q 'container-scan passed' "$WORK/systemd.out"; then
  ok "a systemd image: smoke SKIPPED with its reason, build and scan still pass"
else
  bad "sdlc ci on a systemd image exited $rc"
  tail -20 "$WORK/systemd.out" | sed 's/^/       /'
fi

# An image that declares a VOLUME gets an anonymous volume per run. The smoke
# run must take it away with the container, or every run leaks one: a fleet
# measurement once filled a seat's disk with 13 GB of them. Such a volume has no
# name or label to know it by, and other stacks make volumes while this one runs,
# so the image puts a file of this run's own in /data: podman copies it into each
# volume it makes there, and only a volume holding it is counted (a3045).
fixture volume '["python3", "-m", "http.server", "8080"]'
MARK=sdlc-${WORK##*/}
printf 'COPY sdlc.toml /data/%s\nVOLUME /data\n' "$MARK" >> "$WORK/volume/Containerfile"
git -C "$WORK/volume" -c user.email=t@t -c user.name=t commit -qam volume
own_volumes() {        # -> the anonymous volumes made from this run's image
  # By the name podman gives one: CI's podman has no filter for them.
  for _v in $(podman volume ls -q | grep -E '^[0-9a-f]{64}$'); do
    # One that another stack removes meanwhile is not ours: no export, no match.
    ! podman volume export "$_v" 2>/dev/null | tar -tf - 2>/dev/null | grep -q "$MARK" \
      || printf '%s\n' "$_v"
  done
}
rc=0
(cd "$WORK/volume" && SDLC_IMAGE=$IMAGE "$HERE/bin/sdlc" container-build \
   && SDLC_IMAGE=$IMAGE "$HERE/bin/sdlc" container-smoke) > "$WORK/volume.out" 2>&1 || rc=$?
leaked=$(own_volumes | wc -l | tr -d ' ')
if [ "$rc" -eq 0 ] && [ "$leaked" -eq 0 ]; then
  ok "a smoke run of an image with a VOLUME leaves no volume behind"
else
  bad "smoke run of a VOLUME image exited $rc and left $leaked volume(s)"
  tail -10 "$WORK/volume.out" | sed 's/^/       /'
fi
# A count of 0 is only worth something if one left behind is counted: `podman rm`
# without -v leaves it. Started, because that is when podman copies the file in.
podman rm -f -t 0 "$(podman run -d --network none localhost/volume:sdlc)" > /dev/null
own=$(own_volumes)
if [ "$(printf '%s\n' "$own" | grep -c .)" -eq 1 ]; then
  ok "a volume left behind by that image is counted"
else
  bad "one volume was left behind on purpose and these were counted: '$own'"
fi
for v in $own; do podman volume rm "$v" > /dev/null; done

# An extra image's broken Containerfile fails the check that builds it, not the
# release (a2449): container-build builds only the root one.
fixture extras '["python3", "-m", "http.server", "8080"]'
mkdir -p "$WORK/extras/extra"
printf 'FROM quay.io/hummingbird/python:3.14\nRUN ["python3", "-c", "raise SystemExit(3)"]\n' \
  > "$WORK/extras/extra/Containerfile"
printf '[[tool.sdlc.images]]\nname = "extras-broken"\ncontainerfile = "extra/Containerfile"\ncontext = "extra"\n' \
  >> "$WORK/extras/sdlc.toml"
git -C "$WORK/extras" add -A
git -C "$WORK/extras" -c user.email=t@t -c user.name=t commit -qm extras
rc=0
(cd "$WORK/extras" && SDLC_IMAGE=$IMAGE "$HERE/bin/sdlc" container-build-images) > "$WORK/extras.out" 2>&1 || rc=$?
# The build's own output is in the check's log, not on the console. Its RUN's
# status is the proof; how podman quotes the step differs between versions.
if [ "$rc" -eq 1 ] \
   && cat "$WORK"/extras/.git/sdlc/logs-container-build-images/*.log 2> /dev/null \
      | grep -q 'exit status 3'; then
  ok "container-build-images fails on an extra image's broken Containerfile (exit 1)"
else
  bad "container-build-images on a broken extra image exited $rc, want 1 and its RUN's exit status 3"
  tail -10 "$WORK/extras.out" | sed 's/^/       /'
  cat "$WORK"/extras/.git/sdlc/logs-container-build-images/*.log 2> /dev/null | tail -10 | sed 's/^/       /'
fi
podman rmi -f localhost/extras-broken:sdlc > /dev/null 2>&1 || true

# A repo's own `command` check, with the network and a credential stored in every
# place git keeps one, in a plain clone and in a linked worktree (a3025). Inside
# the real container git still answers and no file shows the credential, even
# after git on the host rewrites the clone's config while the check runs.
SECRET=a3025-do-not-show
git -C "$WORK" init -q lib
git -C "$WORK/lib" -c user.email=t@t -c user.name=t commit -q --allow-empty -m lib
fixture creds '["true"]'
cat > "$WORK/creds/probe.sh" <<'EOF'
set -u
echo "PROBE STARTED"
for _ in 1 2 3 4 5 6 7 8 9 10; do [ ! -e /repo/wait-for-host ] || break; sleep 1; done
[ -e /repo/wait-for-host ] || { echo "the host never rewrote the config"; exit 1; }
if git config --get http.extraheader; then echo "READ: http.extraheader"; exit 1; fi
# In two words, so that this file is not itself a match.
if grep -rl "a3025-do""-not-show" /repo /run/sdlc 2>/dev/null; then echo "READ: a file"; exit 1; fi
if touch /repo/.git/x 2>/dev/null; then echo "WROTE: .git"; exit 1; fi
[ "$(git log -1 --format=%s)" = creds ] || { echo "git log failed"; exit 1; }
git fsck --no-progress --no-dangling || { echo "git fsck failed"; exit 1; }
status=$(git status --porcelain) || { echo "git status failed"; exit 1; }
[ "$status" = '?? wait-for-host' ] || { echo "git status said: $status"; exit 1; }
echo "PROBE ENDED"
EOF
printf '[tool.sdlc.ci]\nchecks = ["probe"]\n[tool.sdlc.ci.probe]\nkind = "command"\nargv = ["bash", "probe.sh"]\nnetwork = true\n' \
  >> "$WORK/creds/sdlc.toml"
git -C "$WORK/creds" -c protocol.file.allow=always submodule --quiet add "$WORK/lib" lib
git -C "$WORK/creds" add -A
git -C "$WORK/creds" -c user.email=t@t -c user.name=t commit -qm creds
git -C "$WORK/creds" worktree add -q -b side "$WORK/creds-side"
git -C "$WORK/creds" config remote.origin.url "https://x:$SECRET@github.com/o/r"
git -C "$WORK/creds/lib" config http.extraheader "AUTHORIZATION: basic $SECRET"
for name in creds creds-side; do
  git -C "$WORK/creds" config http.extraheader "AUTHORIZATION: basic $SECRET"
  (cd "$WORK/$name" && SDLC_IMAGE=$IMAGE exec "$HERE/bin/sdlc" probe) > "$WORK/creds.out" 2>&1 &
  gate=$!
  _i=0
  until grep -q 'PROBE STARTED' "$WORK/creds.out" || [ "$_i" -ge 60 ] || ! kill -0 "$gate" 2>/dev/null; do
    sleep 1; _i=$((_i + 1))
  done
  git -C "$WORK/creds" config http.extraheader "AUTHORIZATION: basic $SECRET again"
  touch "$WORK/$name/wait-for-host"
  rc=0
  wait "$gate" || rc=$?
  if [ "$rc" -eq 0 ] && grep -q 'PROBE ENDED' "$WORK/creds.out"; then
    ok "a command check in $name runs git and cannot read a stored credential"
  else
    bad "the credential probe in $name exited $rc"
    tail -20 "$WORK/creds.out" | sed 's/^/       /'
  fi
  rm -f "$WORK/$name/wait-for-host"
done

# The same for a check in the gate's own image, which has the network: a repo's
# own test, run by `sdlc pytest`, reads the same places (a3039).
mkdir "$WORK/pycreds"
cat > "$WORK/pycreds/pyproject.toml" <<'EOF'
[project]
name = "pycreds"
version = "1.0.0"
requires-python = ">=3.12"
[dependency-groups]
dev = ["pytest"]
EOF
cat > "$WORK/pycreds/test_probe.py" <<'EOF'
import subprocess
from pathlib import Path

SECRET = b"a3025-do" + b"-not-show"  # in two words: this file is not a match


def git(*args):
    return subprocess.run(["git", "-C", "/repo", *args], capture_output=True, text=True)


def test_header_is_unreadable():
    assert git("config", "--get", "http.extraheader").stdout == ""


def test_no_file_shows_it():
    files = [f for d in ("/repo", "/run/sdlc") for f in Path(d).rglob("*") if f.is_file()]
    assert files
    assert [str(f) for f in files if SECRET in f.read_bytes()] == []


def test_git_still_answers():
    assert git("log", "-1", "--format=%s").stdout == "pycreds\n"
    assert (git("status", "--porcelain").returncode, git("status", "--porcelain").stdout) == (0, "")
EOF
podman run --rm --entrypoint="" -e HOME=/tmp -v "$WORK/pycreds:/w:rw,z" -w /w "$IMAGE" \
  uv lock -q
git -C "$WORK/pycreds" init -q
git -C "$WORK/pycreds" add -A
git -C "$WORK/pycreds" -c user.email=t@t -c user.name=t commit -qm pycreds
git -C "$WORK/pycreds" worktree add -q -b side "$WORK/pycreds-side"
git -C "$WORK/pycreds" config http.extraheader "AUTHORIZATION: basic $SECRET"
git -C "$WORK/pycreds" config remote.origin.url "https://x:$SECRET@github.com/o/pycreds"
for name in pycreds pycreds-side; do
  rc=0
  (cd "$WORK/$name" && SDLC_IMAGE=$IMAGE "$HERE/bin/sdlc" pytest) > "$WORK/pycreds.out" 2>&1 || rc=$?
  if [ "$rc" -eq 0 ] && grep -q '3 passed' "$WORK/pycreds.out"; then
    ok "a repo's own test in $name runs git and cannot read a stored credential"
  else
    bad "the credential tests in $name exited $rc"
    tail -20 "$WORK/pycreds.out" | sed 's/^/       /'
  fi
done

# And for container-scan, which has the network (a3045). grype cannot be asked what
# it could read, so a podman that runs probe.sh in its place, in the same container.
fixture scancreds '["true"]'
cat > "$WORK/scancreds/probe.sh" <<'EOF'
cd /repo && [ -f Containerfile ] || { echo "no checkout"; exit 1; }
if git config --get http.extraheader; then echo "READ: http.extraheader"; exit 1; fi
# In two words, so that this file is not itself a match.
if grep -rl "a3025-do""-not-show" /repo /run/sdlc 2>/dev/null; then echo "READ: a file"; exit 1; fi
echo "PROBE ENDED"
EOF
git -C "$WORK/scancreds" add -A
git -C "$WORK/scancreds" -c user.email=t@t -c user.name=t commit -qm scancreds
git -C "$WORK/scancreds" worktree add -q -b side "$WORK/scancreds-side"
git -C "$WORK/scancreds" config http.extraheader "AUTHORIZATION: basic $SECRET"
git -C "$WORK/scancreds" config remote.origin.url "https://x:$SECRET@github.com/o/scancreds"
mkdir "$WORK/shim"
cat > "$WORK/shim/podman" <<EOF
#!/bin/sh
for last in "\$@"; do :; done
if [ "\$last" = scan-rootfs ]; then
  for w in "\$@"; do
    shift
    case "\$w" in
      run) set -- "\$@" run --entrypoint sh ;;
      scan-rootfs) set -- "\$@" /repo/probe.sh ;;
      *) set -- "\$@" "\$w" ;;
    esac
  done
fi
exec "$(command -v podman)" "\$@"
EOF
chmod +x "$WORK/shim/podman"
for name in scancreds scancreds-side; do
  rc=0
  (cd "$WORK/$name" && export SDLC_IMAGE="$IMAGE" PATH="$WORK/shim:$PATH" \
     && "$HERE/bin/sdlc" container-build && "$HERE/bin/sdlc" container-scan) \
    > "$WORK/scancreds.out" 2>&1 || rc=$?
  if [ "$rc" -eq 0 ] && grep -q 'PROBE ENDED' "$WORK/scancreds.out"; then
    ok "container-scan in $name cannot read a stored git credential"
  else
    bad "the credential probe in container-scan in $name exited $rc"
    tail -20 "$WORK/scancreds.out" | sed 's/^/       /'
  fi
done

printf '\n'
[ "$FAILED" -eq 0 ] && { printf 'container stack PASSED\n'; exit 0; }
printf 'container stack FAILED: %s check(s)\n' "$FAILED"; exit 1
