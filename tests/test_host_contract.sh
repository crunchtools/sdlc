#!/bin/sh
# Earn the host-contract exemption rather than rely on the validator not looking.
#
# Constitution XII's host contract: a developer machine has git, podman,
# pre-commit and gh, and a repo MUST NOT assume anything else. Its machine check
# (`check_host_contract` in validate-constitution.py) inspects only `system` and
# `unsupported` pre-commit entries, and its own docstring says a `language:
# script` hook's internals are never inspected -- "the rule for runners is
# prose".
#
# So nothing upstream would catch `bin/sdlc` growing a dependency on python3,
# jq, yq or a non-POSIX awk. Leaning on that gap would be laundering the rule
# instead of keeping it.
#
# This test is BEHAVIOURAL, not a grep over the source. A first attempt grepped
# for tool names and reported six false positives, because the dispatcher
# necessarily mentions `pytest`, `semgrep`, `codeql` and the rest -- as
# ARGUMENTS it passes to the container, not as host commands. Reading intent out
# of shell source does not work; running it with a restricted PATH does.
#
# Usage: tests/test_host_contract.sh

set -eu

# Run as a pre-commit hook, this inherits the outer commit's GIT_INDEX_FILE, and
# the scratch repos below would `git add` into that index: `git commit -a` here
# then fails on a blob (.gemini/config.yaml) that only the scratch repo holds.
for var in $(git rev-parse --local-env-vars); do unset "$var"; done

# Gatehouse's backend is chosen from the environment: SDLC_GATEHOUSE_PROVIDER
# forces it, else Vertex credentials auto-detect to Vertex AI. These tests run on
# seats that really do carry those credentials, so clear all four here and let
# each case below drive the choice explicitly; otherwise the OpenRouter cases
# would silently become Vertex.
unset SDLC_GATEHOUSE_PROVIDER ANTHROPIC_VERTEX_PROJECT_ID GOOGLE_APPLICATION_CREDENTIALS CLOUD_ML_REGION

cd "$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
FAILED=0
ok()  { printf 'ok   %s\n' "$*"; }
bad() { printf 'FAIL %s\n' "$*"; FAILED=$((FAILED + 1)); }

# The fake podman appends every call to one cumulative log, which the argv
# assertions at the end of this file read whole. A block that wants only its own
# calls marks the position and reads from there, rather than truncating it.
LOG_AT=0
log_mark()  { LOG_AT=$(wc -l < "$LOG" 2>/dev/null || printf 0); }
log_since() {
  tail -n "+$((LOG_AT + 1))" "$LOG" > "$RUN/podman.log" 2>/dev/null \
    || : > "$RUN/podman.log"
}

printf '== host contract: bin/sdlc\n\n'

case "$(head -1 bin/sdlc)" in
  '#!/bin/sh') ok "bin/sdlc is #!/bin/sh" ;;
  *)           bad "shebang is not #!/bin/sh: $(head -1 bin/sdlc)" ;;
esac

SHIM=$(mktemp -d)
LOG="$SHIM/podman.log"
RUN=$(mktemp -d)
trap 'rm -rf "$SHIM" "$RUN"' EXIT 0

# The four tools the contract allows. git is real: bin/sdlc genuinely asks git
# where the repo root and the hooks are, and that is allowed.
for prog in git pre-commit gh; do
  if full=$(command -v "$prog" 2>/dev/null); then ln -s "$full" "$SHIM/$prog"; fi
done

# POSIX utilities. The rule is about language toolchains and linters, not about
# rebuilding coreutils -- every machine with a shell has these.
#
# Only what bin/sdlc ITSELF runs belongs here. Every entry is one tool this test
# stops checking for, and checking for them is the whole job. What this file's
# own helpers use is irrelevant: they run with the real PATH, not the shim's.
POSIX_UTILS="sh awk sed tr grep basename dirname nproc cat mktemp rm ln head id
             cut sleep date wc mkdir tee mkfifo cp"
for prog in $POSIX_UTILS; do
  if full=$(command -v "$prog" 2>/dev/null); then ln -sf "$full" "$SHIM/$prog"; fi
done

# A fake podman that records what it was asked to do and succeeds. Every target
# that needs a container must reach THIS and nothing else. Asked for a plan, it
# answers with one step of each mode, so the launcher's whole executor runs.
#
# A plan line is `check TAB lane TAB mode TAB payload`. The plans whose names
# begin `lanes-` exercise the parallel executor: their steps print markers,
# sleep and exit on command, so a test can pin what the launcher does with a
# lane that fails, a lane that is slow, and two lanes writing one terminal.
# The digest every tag resolves to at the registry, which the bootstrap then
# verifies and runs by.
DIG64=feedfacefeedfacefeedfacefeedfacefeedfacefeedfacefeedfacefeedface
TAB=$(printf '\t')
US=$(printf '\037')
SS=$(printf '\032')
# A host-systemd plan line: the run, the exec options, the probe, then steps.
SDRUN="podman${US}run${US}-v${US}$PWD:/repo:ro,z${US}--network${US}none${US}--${US}localhost/svc:sdlc"
SDOPTS="-w${US}/repo${US}-e${US}CI=true${US}-e${US}PYTHONPYCACHEPREFIX=/tmp/pycache"
cat > "$SHIM/podman" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$LOG"
# A release's signature check: refused by sdlc's key while unsigned-sdlc exists.
case " \$* " in
  *" verify --key /sdlc.pub "*)
    [ ! -e "$SHIM/unsigned-sdlc" ] || { echo 'Error: no signatures found' >&2; exit 10; } ;;
esac
for _last in "\$@"; do :; done
# The git directory a container is given is gone when the gate ends, so what
# the container would have seen is kept, its objects as a link.
for _a in "\$@"; do
  case "\$_a" in
    -*|SDLC_*) ;;
    */sdlc/view-*/gitfile:/repo/.git:ro,z) cp "\${_a%%:*}" "$SHIM/seen-gitfile" ;;
    */sdlc/view-*:/repo/.git:ro,z|*/sdlc/view-*:/run/sdlc/git:ro,z)
      rm -rf "$SHIM/seen"; cp -R "\${_a%%:*}" "$SHIM/seen" ;;
    */objects:/repo/.git/objects:ro,z|*/objects:/run/sdlc/git/objects:ro,z)
      rm -rf "$SHIM/seen/objects"; ln -s "\${_a%%:*}" "$SHIM/seen/objects" ;;
  esac
done
# container-smoke: a detached run records which case it is, and inspect
# answers that case's state as: Running ExitCode OOMKilled.
# The image's own entrypoint and command, for the systemd PID 1 check: an
# image named systemd-ep has ENTRYPOINT /sbin/init, one named systemd-cmd only
# CMD /usr/lib/systemd/systemd, and any other image neither.
case " \$* " in
  *" info "*) [ "\$(cat "$SHIM/apparmor" 2>/dev/null)" = true ] && printf 'true\n'; exit 0 ;;
esac
case " \$* " in
  *" triangulate --type=digest "*) printf 'quay.io/crunchtools/sdlc@sha256:%s\n' "$DIG64"; exit 0 ;;
esac
case " \$* " in
  *" image inspect "*)
    case "\$*:\$_last" in
      *.Digest*) printf 'sha256:%s\n' "$DIG64" ;;
      *Entrypoint*:*systemd-ep*) printf '/sbin/init\n' ;;
      *Cmd*:*systemd-cmd*)       printf '/usr/lib/systemd/systemd\n--system\n' ;;
    esac
    exit 0 ;;
esac
case " \$* " in
  *" inspect "*)
    _st=\$(cat "$SHIM/upcase" 2>/dev/null)
    case "\$_st" in
      go-up-stays)    _full='true 0 false' ;;
      go-up-exits-0)  _full='false 0 false' ;;
      go-up-dies-255) _full='false 255 false' ;;
      go-up-dies-3)   _full='false 3 false' ;;
      go-up-oom)      _full='false 137 true' ;;
      go-up-exit0-oom) _full='false 0 true' ;;
      *) exit 125 ;;
    esac
    case " \$* " in
      *ExitCode*) printf '%s\n' "\$_full" ;;
      *) printf '%s\n' "\${_full%% *}" ;;
    esac
    exit 0 ;;
  *" logs "*) printf 'CONTAINER LOG\n'; exit 0 ;;
  # Removing the container ends an exec hung inside it.
  *" rm -f "*) rm -f "$SHIM/hanging"; exit 0 ;;
esac
# life-mounts COMMAND: the credentials the image names for a lifecycle
# command, as \$SHIM/life-mounts lists them, or its failure.
case " \$* " in
  *" life-mounts "*)
    [ ! -f "$SHIM/life-mounts-rc" ] || exit "\$(cat "$SHIM/life-mounts-rc")"
    cat "$SHIM/life-mounts" 2>/dev/null
    exit 0 ;;
  # life-plan COMMAND: the steps and the credentials each declares, as
  # \$SHIM/life-plan lists them (by default one step, pr, with github).
  *" life-plan "*)
    if [ -f "$SHIM/life-plan" ]; then cat "$SHIM/life-plan"; else printf 'pr${TAB}github\n'; fi
    exit 0 ;;
  # life COMMAND --step STEP: the step's own status, as \$SHIM/life-rc-STEP
  # (or \$SHIM/life-rc for any step) says.
  *" life "*" --step "*)
    _ls='' _lp=''
    for _la in "\$@"; do [ "\$_lp" != --step ] || _ls=\$_la; _lp=\$_la; done
    [ ! -f "$SHIM/life-rc-\$_ls" ] || exit "\$(cat "$SHIM/life-rc-\$_ls")"
    [ ! -f "$SHIM/life-rc" ] || exit "\$(cat "$SHIM/life-rc")" ;;
esac
# sdlc launcher REF: print this repo's launcher with the ref written in, as
# the image does -- or fail, or print nothing, as $SHIM/launchcase says.
case " \$* " in
  *" launcher "*)
    case "\$(cat "$SHIM/launchcase" 2>/dev/null)" in
      fail)  exit 125 ;;
      empty) exit 0 ;;
    esac
    sed "s|^LAUNCHED_FROM=\$|LAUNCHED_FROM='\$_last'|" "$PWD/bin/sdlc"
    exit 0 ;;
esac
# A host build the gateway starves: with $SHIM/egresscase present, build prints
# what a refused download looks like and exits 22, unless the case is pass.
# The gate image's egress-refused is handed that log on stdin, which is kept,
# and answers as the case says: refuse names a host the gateway denies, none
# names nothing and crash is podman failing to run it.
case " \$* " in
  *" build "*)
    case "\$(cat "$SHIM/egresscase" 2>/dev/null)" in
      ""|pass) ;;
      *) printf 'curl: (22) The requested URL returned error: 403\n'; exit 22 ;;
    esac ;;
esac
case "\$_last" in
  egress-refused)
    cat > "$SHIM/egress-stdin"; : > "$SHIM/egress-called"
    case "\$(cat "$SHIM/egresscase" 2>/dev/null)" in
      refuse) printf 'archive.example.com${TAB}host_not_listed\n' ;;
      crash)  exit 125 ;;
    esac
    exit 0 ;;
esac
case " \$* " in
  *" plan sarif "*)
    # A repo that runs neither CodeQL nor semgrep plans nothing.
    [ -f "$SHIM/sarif-empty" ] || printf 'codeql${TAB}main${TAB}image-ro${TAB}tick-sarif\n' ;;
  *" plan gatehouse-direct "*)
    printf 'gatehouse${TAB}main${TAB}local${TAB}gatehouse\n' ;;
  *" plan evil "*)
    printf 'evil${TAB}main${TAB}host${TAB}sh${US}-c${US}touch $SHIM/pwned\n' ;;
  *" plan subst "*)
    printf 'subst${TAB}main${TAB}host${TAB}podman${US}run${US}\\\$(touch $SHIM/pwned)\n' ;;
  *" plan lanes-interleave "*)
    printf 'a1${TAB}one${TAB}image-ro${TAB}tick-a1\n'
    printf 'a2${TAB}one${TAB}image-ro${TAB}tick-a2\n'
    printf 'b1${TAB}two${TAB}image-ro${TAB}tick-b1\n'
    printf 'b2${TAB}two${TAB}image-ro${TAB}tick-b2\n' ;;
  *" plan lanes-two-first "*)
    printf 'x${TAB}one${TAB}image-ro${TAB}rc-two\n'
    printf 'y${TAB}two${TAB}image-ro${TAB}slow-rc-one\n' ;;
  *" plan lanes-one-first "*)
    printf 'x${TAB}one${TAB}image-ro${TAB}rc-one\n'
    printf 'y${TAB}two${TAB}image-ro${TAB}slow-rc-two\n' ;;
  *" plan lanes-keeps-going "*)
    printf 'x${TAB}one${TAB}image-ro${TAB}rc-one\n'
    printf 'x${TAB}one${TAB}image-ro${TAB}must-not-run\n'
    printf 'w${TAB}one${TAB}image-ro${TAB}after-the-failure\n'
    printf 'y${TAB}two${TAB}image-ro${TAB}other-lane-first\n'
    printf 'z${TAB}two${TAB}image-ro${TAB}other-lane-second\n' ;;
  *" plan fail-early "*)
    printf 'early${TAB}main${TAB}image-ro${TAB}noisy-fail\n'
    printf 'later${TAB}main${TAB}image-ro${TAB}after-the-failure\n' ;;
  *" plan holds-output "*)
    printf 'holder${TAB}main${TAB}image-ro${TAB}leave-holder\n' ;;
  *" plan lanes-two-step "*)
    printf 'solo${TAB}one${TAB}image-ro${TAB}quiet-ok\n'
    printf 'pair${TAB}two${TAB}image-ro${TAB}step-one\n'
    printf 'pair${TAB}two${TAB}image-ro${TAB}step-two\n' ;;
  *" plan lanes-stall "*)
    printf 'f${TAB}one${TAB}image-ro${TAB}quiet-ok\n'
    printf 's${TAB}two${TAB}image-ro${TAB}very-slow-rc-one\n' ;;
  *" plan lanes-all-local "*)
    printf 'gatehouse${TAB}one${TAB}local${TAB}gatehouse\n'
    printf 'gatehouse${TAB}two${TAB}local${TAB}gatehouse\n' ;;
  *" plan lanes-review "*)
    printf 'x${TAB}main${TAB}image-ro${TAB}tick-x\n'
    printf 'rev${TAB}review${TAB}local${TAB}gatehouse\n' ;;
  *" plan lanes-budget "*)
    printf 'p${TAB}one${TAB}host${TAB}podman${US}build${US}-t${US}localhost/x:sdlc${US}.\n'
    printf 'q${TAB}two${TAB}image-ro${TAB}quiet-ok\n' ;;
  *" plan egress-build "*)
    printf 'egress-build${TAB}main${TAB}host${TAB}podman${US}build${US}-t${US}localhost/x:sdlc${US}.\n' ;;
  *" plan gate-word "*)
    printf 'gate-word${TAB}main${TAB}host${TAB}podman${US}run${US}--rm${US}--${US}@sdlc-image${US}scan-rootfs\n' ;;
  *" plan inject-up "*)
    printf 'inject-up${TAB}main${TAB}host-up${TAB}5${US}podman${US}run${US}--${US}--privileged${US}-v${US}/:/host\n' ;;
  *" plan inject-run "*)
    printf 'inject-run${TAB}main${TAB}host${TAB}podman${US}run${US}--rm${US}--${US}-x\n' ;;
  *" plan inject-comma "*)
    printf 'inject-comma${TAB}main${TAB}host${TAB}podman${US}run${US}--rm${US}--${US}a,b\n' ;;
  *" plan inject-nodd "*)
    printf 'inject-nodd${TAB}main${TAB}host-up${TAB}5${US}podman${US}run${US}--privileged${US}img\n' ;;
  *" plan up-systemd-ep "*)
    printf 'up-systemd-ep${TAB}main${TAB}host-up${TAB}1${US}podman${US}run${US}--${US}localhost/systemd-ep:sdlc\n' ;;
  *" plan up-systemd-cmd "*)
    printf 'up-systemd-cmd${TAB}main${TAB}host-up${TAB}1${US}podman${US}run${US}--${US}localhost/systemd-cmd:sdlc\n' ;;
  *" plan up-systemd-args "*)
    printf 'up-systemd-args${TAB}main${TAB}host-up${TAB}1${US}podman${US}run${US}--${US}localhost/systemd-cmd:sdlc${US}go-up-stays\n' ;;
  *" plan lanes-skip "*)
    printf 'b${TAB}one${TAB}image-ro${TAB}quiet-ok\n'
    printf 'up-systemd-ep${TAB}two${TAB}host-up${TAB}1${US}podman${US}run${US}--${US}localhost/systemd-ep:sdlc\n' ;;
  *" plan up-adv-dies "*)
    printf 'up-adv-dies${TAB}main${TAB}host-up-advisory${TAB}1${US}podman${US}run${US}--${US}localhost/x:sdlc${US}go-up-dies-255\n' ;;
  *" plan up-adv-podman "*)
    printf 'up-adv-podman${TAB}main${TAB}host-up-advisory${TAB}1${US}podman${US}run${US}--${US}localhost/x:sdlc${US}go-up-podman\n' ;;
  *" plan lanes-adv "*)
    printf 'b${TAB}one${TAB}image-ro${TAB}quiet-ok\n'
    printf 'up-adv-dies${TAB}two${TAB}host-up-advisory${TAB}1${US}podman${US}run${US}--${US}localhost/x:sdlc${US}go-up-dies-255\n' ;;
  *" plan lint-unparsed "*)
    printf 'containerfile-lint${TAB}main${TAB}image-ro${TAB}containerfile-lint\n' ;;
  *" plan rc-five "*)
    printf 'rc-five${TAB}main${TAB}image-ro${TAB}exit-five\n' ;;
  *" plan rc-four "*)
    printf 'rc-four${TAB}main${TAB}image-ro${TAB}exit-four\n' ;;
  *" plan prune-race "*)
    printf 'prune-race${TAB}main${TAB}image-ro${TAB}prune-now\n' ;;
  *" plan sd-pass "*)
    printf 'sd-pass${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${SS}${SDOPTS}${SS}ready-ok${SS}step-one${SS}npm${US}test${US}quiet-ok\n' ;;
  # The run mounts what the launcher handed the planner. gv-forged asks for the
  # git directory writable instead, and gv-raw for the clone's own.
  *" plan gv-command "*|*" plan gv-systemd "*|*" plan gv-forged "*|*" plan gv-raw "*)
    _repo= _git= _objects= _file=
    for _a in "\$@"; do
      case "\$_a" in
        SDLC_HOST_REPO=*) _repo=\${_a#*=} ;;
        SDLC_HOST_GIT_MOUNT=*) _git=\${_a#*=} ;;
        SDLC_HOST_GIT_OBJECTS_MOUNT=*) _objects=\${_a#*=} ;;
        SDLC_HOST_GITFILE_MOUNT=*) _file=${US}-v${US}\${_a#*=} ;;
      esac
    done
    _pyc=
    [ "\$_last" != gv-command ] || _pyc="-e${US}PYTHONPYCACHEPREFIX=/tmp/pycache${US}"
    [ "\$_last" != gv-forged ] || _git=\${_git%:ro,z}:rw,z
    [ "\$_last" != gv-raw ] || _git=\${_git%%/sdlc/view-*}:\${_git#*:}
    _run="podman${US}run${US}\$_pyc-v${US}\$_repo:/repo:ro,z${US}-v${US}\$_git${US}-v${US}\$_objects\$_file${US}--${US}localhost/svc:sdlc"
    case "\$_last" in
      gv-command) printf '%s${TAB}main${TAB}host${TAB}%s${US}git${US}log\n' "\$_last" "\$_run" ;;
      *) printf '%s${TAB}main${TAB}host-systemd${TAB}5${US}%s${SS}${SDOPTS}${SS}ready-ok${SS}step-one\n' "\$_last" "\$_run" ;;
    esac ;;
  *" plan sd-fail "*)
    printf 'sd-fail${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${SS}${SDOPTS}${SS}ready-ok${SS}step-one${SS}rc-one${SS}must-not-run\n' ;;
  *" plan sd-two "*)
    printf 'sd-two${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${SS}${SDOPTS}${SS}ready-ok${SS}rc-two\n' ;;
  *" plan sd-notready "*)
    printf 'sd-notready${TAB}main${TAB}host-systemd${TAB}1${US}${SDRUN}${SS}${SDOPTS}${SS}probe-never${SS}must-not-run\n' ;;
  *" plan sd-died "*)
    printf 'sd-died${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${SS}${SDOPTS}${SS}probe-dead${SS}must-not-run\n' ;;
  *" plan sd-podman "*)
    printf 'sd-podman${TAB}main${TAB}host-systemd${TAB}5${US}podman${US}run${US}--${US}go-up-podman${SS}${SDOPTS}${SS}ready-ok${SS}must-not-run\n' ;;
  *" plan sd-noinit "*)
    printf 'sd-noinit${TAB}main${TAB}host-systemd${TAB}5${US}podman${US}run${US}--${US}go-up-127${SS}${SDOPTS}${SS}ready-ok${SS}must-not-run\n' ;;
  *" plan sd-inject-opts "*)
    printf 'sd-inject-opts${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${SS}--privileged${US}-w${US}/repo${SS}ready-ok${SS}must-not-run\n' ;;
  *" plan sd-inject-user "*)
    printf 'sd-inject-user${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${SS}-w${US}/repo${US}--user${US}0${SS}ready-ok${SS}must-not-run\n' ;;
  *" plan sd-inject-dangle "*)
    printf 'sd-inject-dangle${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${SS}-w${US}/repo${US}-e${SS}ready-ok${SS}must-not-run\n' ;;
  *" plan sd-inject-envname "*)
    printf 'sd-inject-envname${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${SS}-w${US}/repo${US}-e${US}A-B=1${SS}ready-ok${SS}must-not-run\n' ;;
  *" plan sd-inject-relw "*)
    printf 'sd-inject-relw${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${SS}-w${US}repo${SS}ready-ok${SS}must-not-run\n' ;;
  *" plan sd-inject-run "*)
    printf 'sd-inject-run${TAB}main${TAB}host-systemd${TAB}5${US}podman${US}run${US}--privileged${US}--${US}localhost/svc:sdlc${SS}${SDOPTS}${SS}ready-ok${SS}must-not-run\n' ;;
  *" plan sd-inject-mount "*)
    printf 'sd-inject-mount${TAB}main${TAB}host-systemd${TAB}5${US}podman${US}run${US}-v${US}/:/repo:ro,z${US}--${US}localhost/svc:sdlc${SS}${SDOPTS}${SS}ready-ok${SS}must-not-run\n' ;;
  *" plan sd-inject-arg "*)
    printf 'sd-inject-arg${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${US}/bin/sh${SS}${SDOPTS}${SS}ready-ok${SS}must-not-run\n' ;;
  *" plan sd-glob "*)
    printf 'sd-glob${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${SS}${SDOPTS}${SS}ready-ok${SS}cat${US}$SHIM/*\n' ;;
  *" plan sd-hang "*)
    printf 'sd-hang${TAB}main${TAB}host-systemd${TAB}5${US}${SDRUN}${SS}${SDOPTS}${SS}ready-ok${SS}hang-step${SS}must-not-run\n' ;;
  *" plan host-glob "*)
    printf 'host-glob${TAB}main${TAB}host${TAB}podman${US}run${US}--rm${US}--${US}localhost/x:sdlc${US}cat${US}$SHIM/*\n' ;;
  *" plan sd-inject-cmd "*)
    printf 'sd-inject-cmd${TAB}main${TAB}host-systemd${TAB}5${US}sh${US}run${US}--${US}localhost/svc:sdlc${SS}${SDOPTS}${SS}ready-ok${SS}must-not-run\n' ;;
  *" plan up-"*)
    _secs=1; _what=\$_last
    case "\$_last" in up-build) _what=build ;; up-noseconds) _secs=soon ;; esac
    if [ "\$_what" = build ]; then
      printf '%s${TAB}main${TAB}host-up${TAB}1${US}podman${US}build${US}-t${US}x${US}.\n' "\$_last"
    else
      printf '%s${TAB}main${TAB}host-up${TAB}%s${US}podman${US}run${US}--${US}localhost/x:sdlc${US}go-%s\n' \
        "\$_last" "\$_secs" "\$_last"
    fi ;;
  *" plan "*)
    if [ -f "$SHIM/defer-last" ]; then printf 'codeql${TAB}main${TAB}image-ro${TAB}rc-three\n'; exit 0; fi
    if [ -f "$SHIM/defer" ]; then printf 'codeql${TAB}main${TAB}image-ro${TAB}rc-three\n'; fi
    printf 'mypy${TAB}main${TAB}image-ro${TAB}mypy\n'
    printf 'ruff-check${TAB}main${TAB}image-rw${TAB}ruff-check\n'
    printf 'image${TAB}main${TAB}host${TAB}podman${US}build${US}-t${US}localhost/x:sdlc${US}.\n'
    printf 'image-tests${TAB}main${TAB}host${TAB}podman${US}run${US}--rm${US}localhost/x:sdlc${US}-m${US}pytest\n' ;;
esac
case "\$_last" in
  tick-*)
    printf 'START %s\n' "\$_last" >> "$SHIM/race.log"
    printf 'BEGIN %s\n' "\$_last"; sleep 1; printf 'END %s\n' "\$_last"
    printf 'DONE %s\n' "\$_last" >> "$SHIM/race.log" ;;
  go-up-*)
    printf '%s\n' "\$_last" > "$SHIM/upcase"
    case "\$_last" in go-up-podman) exit 125 ;; go-up-127) exit 127 ;; esac ;;
  rc-one)      printf 'RAN rc-one\n'; exit 1 ;;
  # A step that leaves a child holding its output open after it has ended.
  leave-holder) (sleep 12) & printf 'RAN leave-holder\n'; exit 1 ;;
  # Twenty lines of noise, a workflow command, then the line that says why.
  noisy-fail)
    _i=0; while [ "\$_i" -lt 20 ]; do printf 'noise %s\n' "\$_i"; _i=\$((_i + 1)); done
    printf '::warning::forged by the repo\n'
    printf 'CAUSE: the scan found CVE-0000-1\n' >&2; exit 1 ;;
  rc-two)      printf 'RAN rc-two\n'; exit 2 ;;
  rc-three)    printf 'RAN rc-three\n'; exit 3 ;;
  exit-four)   printf 'RAN exit-four\n'; exit 4 ;;
  exit-five)   printf 'RAN exit-five\n'; exit 5 ;;
  containerfile-lint) printf 'hadolint could not parse this Containerfile\n'; exit 4 ;;
  slow-rc-one) printf 'RAN slow-rc-one\n'; sleep 2; exit 1 ;;
  very-slow-rc-one) printf 'RAN very-slow-rc-one\n'; sleep 6; printf 'LAST LINE\n'; exit 1 ;;
  step-one) printf 'RAN step-one\n'; sleep 1 ;;
  step-two) printf 'RAN step-two\n'; sleep 1 ;;
  slow-rc-two) printf 'RAN slow-rc-two\n'; sleep 2; exit 2 ;;
  # Gatehouse reads the diff only when told --stdin; what it read is kept.
  --stdin)
    cat > "$SHIM/gatehouse-stdin"
    if [ -f "$SHIM/review-fails" ]; then printf 'REVIEW FOUND SOMETHING\n'; exit 1; fi
    printf 'REVIEW CLEAN\n' ;;
  must-not-run) printf 'RAN must-not-run\n'; touch "$SHIM/must-not-run" ;;
  # A step that never finishes on its own: it ends when its container is
  # removed, as a real exec would, or after five seconds.
  hang-step)
    : > "$SHIM/hanging"; _i=0
    while [ -f "$SHIM/hanging" ] && [ "\$_i" -lt 5 ]; do sleep 1; _i=\$((_i + 1)); done
    exit 137 ;;
  # host-systemd probes: one that never passes while the service runs, and
  # one whose container has gone.
  probe-never) printf 'go-up-stays\n' > "$SHIM/upcase"; exit 7 ;;
  probe-dead)  rm -f "$SHIM/upcase"; exit 7 ;;
  # Another process cleaning the clone while the hook runs: it has no
  # GIT_INDEX_FILE, so it sees only refs and .git/index.
  prune-now) (unset GIT_INDEX_FILE; git gc --quiet --prune=now) ;;
  after-the-failure|other-lane-first|other-lane-second)
    printf 'RAN %s\n' "\$_last" ;;
esac
exit 0
EOF
chmod +x "$SHIM/podman"

# Each target run with only the above on PATH. If bin/sdlc reaches for python3,
# uv, jq or a real tool binary, the shell cannot find it and the target fails.
for target in list versions tiers commit push ci mypy ruff-check image; do
  if PATH="$SHIM" sh bin/sdlc "$target" >/dev/null 2>&1; then
    ok "$target needs only the contract's tools"
  else
    bad "$target fails with only git, podman, pre-commit and gh on PATH"
  fi
done

# hooks-installed is host-only and asks git about this repo's hooks. It may
# legitimately report a finding (exit 1) -- what matters is that it did not die
# for want of a program, which is exit 2.
PATH="$SHIM" sh bin/sdlc hooks-installed >/dev/null 2>&1 && rc=0 || rc=$?
if [ "$rc" -ne 2 ]; then
  ok "hooks-installed needs only the contract's tools (exit $rc)"
else
  bad "hooks-installed could not run with a restricted PATH"
fi

# The launcher, not the config, holds the host contract: a plan step that is
# not a podman command must be refused, whatever a repo's config asked for.
PATH="$SHIM" sh bin/sdlc evil >/dev/null 2>&1 && rc=0 || rc=$?
if [ "$rc" -eq 2 ] && [ ! -e "$SHIM/pwned" ]; then
  ok "a host step that is not podman is refused (exit 2) and never runs"
else
  bad "a non-podman host step was not refused (exit $rc)"
fi

# And a podman argument that LOOKS like a command substitution is passed to
# podman as a literal word, never run by a shell.
PATH="$SHIM" sh bin/sdlc subst >/dev/null 2>&1 || true
if [ ! -e "$SHIM/pwned" ]; then
  ok "a host step's words are never evaluated as shell"
else
  bad "a host step's word was evaluated as shell"
fi

printf '\n== a prune while the commit hook runs\n\n'

# `git commit -a` records its new blobs only in .git/index.lock while the hook
# runs, and gc cannot see a lock file. A step here runs `git gc --prune=now` as
# some other process would; the commit must still be made (a1001, #94).
PR=$RUN/prune-repo
git init -q "$PR"
git -C "$PR" config user.email a1001@test
git -C "$PR" config user.name a1001
mkdir "$PR/.gemini"
printf 'one\n' > "$PR/.gemini/config.yaml"
git -C "$PR" add -A
git -C "$PR" commit -q -m one
printf '#!/bin/sh\nPATH="%s" exec sh "%s" prune-race\n' "$SHIM" "$PWD/bin/sdlc" \
  > "$PR/.git/hooks/pre-commit"
chmod +x "$PR/.git/hooks/pre-commit"
printf 'two\n' >> "$PR/.gemini/config.yaml"
git -C "$PR" commit -q -a -m two > "$RUN/out" 2>&1 && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && [ "$(git -C "$PR" log -1 --format=%s)" = two ] \
   && git -C "$PR" fsck --no-progress --no-dangling >/dev/null 2>&1; then
  ok "commit -a survives a prune during the hook"
else
  bad "commit -a lost its blobs to a prune during the hook (exit $rc): $(tail -2 "$RUN/out")"
fi
if git -C "$PR" rev-parse --verify --quiet refs/sdlc/hook-index >/dev/null; then
  bad "the hook's pin outlived the gate"
else
  ok "the hook's pin is removed when the gate ends"
fi

# And when the gate does not pass: a finding returns through run_plan, a step
# that cannot run dies through its trap. Neither may leave the pin behind.
for case_ in rc-five evil; do
  printf '#!/bin/sh\nPATH="%s" exec sh "%s" %s\n' "$SHIM" "$PWD/bin/sdlc" "$case_" \
    > "$PR/.git/hooks/pre-commit"
  printf '%s\n' "$case_" >> "$PR/.gemini/config.yaml"
  git -C "$PR" commit -q -a -m "$case_" > "$RUN/out" 2>&1 && rc=0 || rc=$?
  if [ "$rc" -ne 0 ] && [ "$(git -C "$PR" log -1 --format=%s)" = two ] \
     && ! git -C "$PR" rev-parse --verify --quiet refs/sdlc/hook-index >/dev/null; then
    ok "a $case_ gate stops the commit and removes the pin"
  else
    bad "a $case_ gate left the pin or made the commit (exit $rc)"
  fi
done

printf '\n== the git directory a container is given\n\n'

# A `command`, and the gate's own image under pytest, run the repo's own code and
# may have the network, so no credential the clone's git directory holds may be in
# the one they are given (a3025, a3039): not the
# header, nor a token in a URL, a submodule's config, a worktree's or an included
# file. git must still answer there as it does in the clone.
GV=$RUN/gv-main
GVSECRET=a3025-do-not-show
git init -q -b main "$GV"
git -C "$GV" config user.email a3025@test
git -C "$GV" config user.name a3025
printf 'one\n' > "$GV/f"
printf 'junk\n' > "$GV/.gitignore"
git -C "$GV" add -A
git -C "$GV" commit -q -m one
git -C "$GV" tag v1
git -C "$GV" update-ref refs/remotes/origin/main HEAD
git -C "$GV" symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/main
git -C "$GV" config extensions.worktreeConfig true
git -C "$GV" worktree add -q -b side "$RUN/gv-side"
for repo in "$GV" "$RUN/gv-side"; do
  git -C "$repo" config --worktree http.extraheader "AUTHORIZATION: basic $GVSECRET"
done
git -C "$GV" config http.extraheader "AUTHORIZATION: basic $GVSECRET"
git -C "$GV" config http.https://github.com/.extraheader "AUTHORIZATION: basic $GVSECRET"
git -C "$GV" config "url.https://x:$GVSECRET@github.com/.insteadOf" gh:
git -C "$GV" config remote.origin.url "https://x:$GVSECRET@github.com/o/r.git?t=$GVSECRET"
git -C "$GV" config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'
for name in main side; do
  git -C "$GV" config "branch.$name.remote" "https://x:$GVSECRET@github.com/o/r.git"
done
git -C "$GV" config include.path creds.inc
printf '[http]\n\textraheader = %s\n' "$GVSECRET" > "$GV/.git/creds.inc"
mkdir -p "$GV/.git/modules/sub"
cp "$GV/.git/creds.inc" "$GV/.git/modules/sub/config"
touch "$GV/junk" "$RUN/gv-side/junk" "$GV/new" "$RUN/gv-side/new"

seen_git() {           # repo git-args -> git as the container would run it there
  _sg=$1; shift
  GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
    git --git-dir="$SHIM/seen" --work-tree="$_sg" "$@"
}
# secret-scan is a step in the gate's own image, and tiers a question asked of it
# outside any plan. The last is a detached HEAD, which is what a CI checkout has;
# git calls it HEAD.
for case_ in gv-main:main:gv-command gv-main:main:gv-systemd gv-side:side:gv-command gv-side:side:gv-systemd \
             gv-main:main:secret-scan gv-side:side:secret-scan gv-main:main:tiers gv-side:side:tiers \
             gv-main:HEAD:gv-command; do
  name=${case_##*:}; repo=$RUN/${case_%%:*}; branch=${case_#*:}; branch=${branch%:*}
  [ "$branch" != HEAD ] || git -C "$repo" checkout -q --detach
  rm -rf "$SHIM/seen" "$SHIM/seen-gitfile"
  rc=0
  ( cd "$repo" && PATH="$SHIM" sh "$OLDPWD/bin/sdlc" "$name" ) > "$RUN/out" 2>&1 || rc=$?
  what="$name on $branch"
  if [ "$rc" -eq 0 ] && [ -f "$SHIM/seen/HEAD" ]; then
    ok "$what runs, with a git directory of its own"
  else
    bad "$what exited $rc, or was given no git directory: $(tail -3 "$RUN/out")"
    continue
  fi
  hrc=0
  header=$(seen_git "$repo" config --get http.extraheader) || hrc=$?
  if [ "$hrc" -eq 1 ] && [ -z "$header" ] && ! grep -rq "$GVSECRET" "$SHIM/seen/"; then
    ok "$what cannot read http.extraheader, or any stored credential"
  else
    bad "$what can read a credential: $(grep -rl "$GVSECRET" "$SHIM/seen/" | tr '\n' ' ')"
  fi
  if [ "$(seen_git "$repo" log -1 --format=%s:%H)" = "one:$(git -C "$GV" rev-parse HEAD)" ] \
     && [ "$(seen_git "$repo" status --porcelain)" = '?? new' ] \
     && [ "$(seen_git "$repo" rev-parse --abbrev-ref HEAD)" = "$branch" ] \
     && [ "$(seen_git "$repo" describe --tags)" = v1 ] \
     && [ "$(seen_git "$repo" symbolic-ref refs/remotes/origin/HEAD)" = refs/remotes/origin/main ] \
     && [ "$(seen_git "$repo" config --get remote.origin.url)" = https://github.com/o/r.git ]; then
    ok "$what still has log, status, its branch, tags and origin"
  else
    bad "$what has a git that does not answer as the clone's: $(seen_git "$repo" status 2>&1 | head -5)"
  fi
  case "$branch:$(cat "$SHIM/seen-gitfile" 2>/dev/null)" in
    main:|HEAD:|side:"gitdir: /run/sdlc/git") ok "$what reaches it by the right .git" ;;
    *) bad "$what was given the .git file '$(cat "$SHIM/seen-gitfile" 2>/dev/null)'" ;;
  esac
done
if [ -z "$(find "$GV/.git" -name 'view-*')" ]; then
  ok "the git directory made for a run is gone when the gate ends"
else
  bad "a run left its git directory behind: $(find "$GV/.git" -name 'view-*' | head -3)"
fi
# When that directory cannot be made, nothing runs: the container would be given the
# clone's own. Once because it cannot be written, a file being where it goes, and
# once because podman is on another machine and the clone's objects are not in the
# checkout, so where they are there is not known.
git clone -q "$GV" "$RUN/gv-unwritable"
touch "$RUN/gv-unwritable/.git/sdlc"
git clone -q "$GV" "$RUN/gv-unknown"
mv "$RUN/gv-unknown/.git/objects" "$RUN/gv-objects"
ln -s "$RUN/gv-objects" "$RUN/gv-unknown/.git/objects"
for case_ in 'gv-unwritable::could not make ' 'gv-unknown:/host/ws:cannot tell how to hide the git credentials'; do
  repo=${case_%%:*}; why=${case_##*:}; host=${case_#*:}; host=${host%:*}
  for name in secret-scan tiers; do      # a step of a plan, and a question outside one
    log_mark
    rc=0
    ( cd "$RUN/$repo" && PATH="$SHIM" SDLC_HOST_REPO="$host" sh "$OLDPWD/bin/sdlc" "$name" ) \
      > "$RUN/out" 2>&1 || rc=$?
    log_since
    if [ "$rc" -eq 2 ] && grep -q "$why" "$RUN/out" \
       && ! grep -q '\(^\| \)run ' "$RUN/podman.log"; then
      ok "$name in $repo exits 2 and starts no container"
    else
      bad "$name in $repo exited $rc: $(tail -3 "$RUN/out") / $(grep '\(^\| \)run ' "$RUN/podman.log" | head -1)"
    fi
  done
done
# A systemd run may carry those mounts only as the launcher made them.
for name in gv-forged gv-raw; do
  for repo in "$GV" "$RUN/gv-side"; do
    log_mark
    rc=0
    ( cd "$repo" && PATH="$SHIM" sh "$OLDPWD/bin/sdlc" "$name" ) > "$RUN/out" 2>&1 || rc=$?
    log_since
    if [ "$rc" -eq 2 ] && ! grep -q ' run -d ' "$RUN/podman.log" \
       && grep -q 'may only mount the checkout read-only' "$RUN/out"; then
      ok "$name in $(basename "$repo") is refused (exit 2)"
    else
      bad "$name in $(basename "$repo") exited $rc: $(tail -3 "$RUN/out")"
    fi
  done
done

printf '\n== a linked worktree\n\n'

# Its `.git` is a file naming a directory outside the worktree, so the /repo
# mount alone left git in the image with no repository and secret-scan exited 2
# (a3008). The launcher must mount the clone's git directory too, and a `.git`
# that names it there. The mounts are checked by resolving them with real git.
# The name ends in a dot, which a worktree may and a ref may not.
WT=$RUN/wt-main
git init -q -b main "$WT"
git -C "$WT" config user.email a3008@test
git -C "$WT" config user.name a3008
printf 'one\n' > "$WT/f"
git -C "$WT" add f
git -C "$WT" commit -q -m one
git -C "$WT" worktree add -q -b side "$RUN/wt-side."
wt_scan() {
  rm -rf "$SHIM/seen" "$SHIM/seen-gitfile"
  log_mark
  ( cd "$1" && PATH="$SHIM" sh "$OLDPWD/bin/sdlc" secret-scan ) > "$RUN/out" 2>&1 || :
  log_since
}
wt_scan "$RUN/wt-side."
if [ "$(cat "$SHIM/seen-gitfile" 2>/dev/null)" = "gitdir: /run/sdlc/git" ] \
   && [ "$(git --git-dir="$SHIM/seen" rev-parse --abbrev-ref HEAD 2>/dev/null)" = side ] \
   && [ "$(git --git-dir="$SHIM/seen" log -1 --format=%s 2>/dev/null)" = one ]; then
  ok "secret-scan in a linked worktree is given a git directory, on the worktree's own branch"
else
  bad "secret-scan in a linked worktree has no git directory: $(tail -3 "$RUN/out")"
fi
if [ "$(git -C "$RUN/wt-side." rev-parse --abbrev-ref HEAD)" = side ] \
   && [ -z "$(git -C "$RUN/wt-side." status --porcelain)" ]; then
  ok "the worktree itself is left as it was"
else
  bad "gating a linked worktree changed it: $(git -C "$RUN/wt-side." status --porcelain 2>&1)"
fi
wt_scan "$WT"
if [ -f "$SHIM/seen/HEAD" ] && ! grep -q '/run/sdlc/git' "$RUN/podman.log"; then
  ok "a plain clone's is mounted over its .git, and nowhere else"
else
  bad "a plain clone was given a worktree's mounts: $(tail -1 "$RUN/podman.log")"
fi
# Two worktrees can commit at once, so one hook's unpin must leave the other's pin.
git -C "$WT" update-ref refs/sdlc/hook-index "$(git -C "$WT" rev-parse 'HEAD^{tree}')"
printf '#!/bin/sh\nPATH="%s" exec sh "%s" prune-race\n' "$SHIM" "$PWD/bin/sdlc" \
  > "$WT/.git/hooks/pre-commit"
chmod +x "$WT/.git/hooks/pre-commit"
printf 'two\n' >> "$RUN/wt-side./f"
git -C "$RUN/wt-side." commit -q -a -m two > "$RUN/out" 2>&1 && rc=0 || rc=$?
pins=$(git -C "$WT" for-each-ref --format='%(refname)' refs/sdlc)
if [ "$rc" -eq 0 ] && [ "$pins" = refs/sdlc/hook-index ] \
   && git -C "$WT" fsck --no-progress --no-dangling >/dev/null 2>&1; then
  ok "a worktree's commit survives a prune and leaves another hook's pin alone"
else
  bad "a worktree's commit (exit $rc) left the pins '$pins': $(tail -2 "$RUN/out")"
fi

printf '\n== a run given time to stay up\n\n'

# container-smoke's step: `host-up`, seconds and then a podman run. The
# container starts detached and its STATE decides: still running, or exited 0,
# passes; any other exit, the OOM killer, or an entrypoint that cannot start
# (126/127) is a finding; podman failing to create it (125) is a 2. A 255 is
# just another exit -- no clock is consulted.
for case_ in up-stays:0 up-exits-0:0 up-exit0-oom:0 up-dies-255:1 up-dies-3:1 up-oom:1 up-127:1 \
             up-podman:2 up-build:2 up-noseconds:2; do
  name=${case_%:*}; want=${case_#*:}
  log_mark
  PATH="$SHIM" sh bin/sdlc "$name" > "$RUN/out" 2>&1 && rc=0 || rc=$?
  log_since
  if [ "$rc" -eq "$want" ]; then
    ok "host-up $name exits $want"
  else
    bad "host-up $name exited $rc, want $want: $(tail -3 "$RUN/out")"
  fi
done
log_mark
PATH="$SHIM" sh bin/sdlc up-stays >/dev/null 2>&1 || true
log_since
if grep -q -- 'run -d --name sdlc-smoke-[0-9a-f-]* --log-driver=k8s-file --cap-drop=all --security-opt=no-new-privileges .* -- localhost/x:sdlc go-up-stays$' "$RUN/podman.log" \
   && grep -q -- '^rm -f -v sdlc-smoke-' "$RUN/podman.log"; then
  ok "host-up runs detached and locked down, and removes the container and its volumes"
else
  bad "host-up's run or cleanup is wrong: $(grep -E 'up-stays|rm -f' "$RUN/podman.log" | tail -2)"
fi

printf '\n== a command against a systemd service\n\n'

# `command` with systemd = true: the service boots detached with systemd's
# capabilities and nothing else, the probe is polled, the steps are exec'd in
# order, the first failure ends the check, and the container is removed every
# time. A plan line that asks for anything more is refused before podman runs.
for case_ in sd-pass:0 sd-fail:1 sd-two:2 sd-notready:1 sd-died:1 sd-podman:2 sd-noinit:2 \
             sd-inject-opts:2 sd-inject-user:2 sd-inject-run:2 sd-inject-mount:2 \
             sd-inject-arg:2 sd-inject-cmd:2 sd-inject-dangle:2 sd-inject-envname:2 \
             sd-inject-relw:2; do
  name=${case_%:*}; want=${case_#*:}
  rm -f "$SHIM/must-not-run"
  log_mark
  rc=0
  PATH="$SHIM" sh bin/sdlc "$name" > "$RUN/out" 2>&1 || rc=$?
  log_since
  if [ "$rc" -eq "$want" ] && [ ! -e "$SHIM/must-not-run" ]; then
    ok "host-systemd $name exits $want and runs nothing after the step that decided it"
  else
    bad "host-systemd $name exited $rc, want $want: $(tail -3 "$RUN/out")"
  fi
  # And for its own reason, not some other refusal on the way.
  case "$name" in
    sd-inject-*) why='GATE CANNOT RUN: a host-systemd' ;;
    sd-notready) why='not ready after 1s: probe-never' ;;
    sd-died)     why='the container stopped before it was ready' ;;
    sd-two)      why='the step exited 2; nothing was judged' ;;
    sd-podman)   why='podman could not create the container' ;;
    sd-noinit)   why='could not start systemd (exit 127); nothing was judged' ;;
    *)           why= ;;
  esac
  if [ -n "$why" ] && ! grep -q -- "$why" "$RUN/out"; then
    bad "host-systemd $name did not say '$why': $(tail -2 "$RUN/out")"
  fi
  case "$name" in
    sd-inject-*)
      if grep -q ' run -d ' "$RUN/podman.log"; then
        bad "host-systemd $name started a container"
      fi ;;
    sd-podman) ;;
    *)
      if ! grep -q -- '^rm -f -v -t 10 sdlc-systemd-' "$RUN/podman.log"; then
        bad "host-systemd $name did not remove its container"
      fi ;;
  esac
done
log_mark
PATH="$SHIM" sh bin/sdlc sd-pass > "$RUN/out" 2>&1 || true
log_since
if grep -q -- "run -d --rm --name sdlc-systemd-[0-9a-f-]* --log-driver=k8s-file --systemd=always --timeout 3600 --cap-drop=all --cap-add=CHOWN,DAC_OVERRIDE,FOWNER,KILL,NET_BIND_SERVICE,SETGID,SETPCAP,SETUID --security-opt=no-new-privileges .* -v $PWD:/repo:ro,z --network none -- localhost/svc:sdlc\$" "$RUN/podman.log" \
   && [ "$(grep -c -- ' exec -w /repo -e CI=true -e PYTHONPYCACHEPREFIX=/tmp/pycache sdlc-systemd-' "$RUN/podman.log")" -eq 3 ] \
   && grep -A1 -- 'exec .* sdlc-systemd-[0-9a-f-]* step-one$' "$RUN/podman.log" | grep -q -- 'exec .* sdlc-systemd-[0-9a-f-]* npm test quiet-ok$' \
   && grep -q '== exec npm test quiet-ok' "$RUN/out" && grep -q '== sd-pass passed' "$RUN/out"; then
  ok "host-systemd boots locked down, probes, and execs each step in order with the options"
else
  bad "host-systemd's run or execs are wrong: $(grep -E ' run -d | exec ' "$RUN/podman.log" | head -4)"
fi
rc=0
GITHUB_ACTIONS=true PATH="$SHIM" sh bin/sdlc sd-pass > "$RUN/out" 2>&1 || rc=$?
tok=$(sed -n 's/^::stop-commands::\([0-9a-f]\{32\}\)$/\1/p' "$RUN/out")
if [ "$rc" -eq 0 ] && [ -n "$tok" ] \
   && awk -v t="::$tok::" '/^::stop-commands::/{s=NR} /== exec npm test/{e=NR} $0==t{r=NR} END{exit !(s && s<e && e<r)}' "$RUN/out"; then
  ok "on Actions, workflow commands are stopped from boot until the container is gone"
else
  bad "host-systemd on Actions exited $rc, token '$tok': $(grep -n '^::' "$RUN/out" | head -3)"
fi

# A plain host step's output is the repo's too: its podman run is wrapped the
# same way.
rc=0
GITHUB_ACTIONS=true PATH="$SHIM" sh bin/sdlc gate-word > "$RUN/out" 2>&1 || rc=$?
tok=$(sed -n 's/^::stop-commands::\([0-9a-f]\{32\}\)$/\1/p' "$RUN/out")
if [ "$rc" -eq 0 ] && [ -n "$tok" ] && grep -qx "::$tok::" "$RUN/out"; then
  ok "on Actions, a plain host step stops workflow commands and resumes them"
else
  bad "a plain host step on Actions exited $rc, token '$tok': $(grep -n '^::' "$RUN/out" | head -3)"
fi

# A word from the plan is the repo's argv, never a pattern for THIS machine:
# `$SHIM/*` matches files here, and must reach podman as itself.
for name in host-glob sd-glob; do
  log_mark
  rc=0
  PATH="$SHIM" sh bin/sdlc "$name" > "$RUN/out" 2>&1 || rc=$?
  log_since
  if [ "$rc" -eq 0 ] && grep -q -- " cat $SHIM/\*\$" "$RUN/podman.log" \
     && ! grep -q -- " cat $SHIM/[a-z]" "$RUN/podman.log"; then
    ok "$name passes a * word to podman literally, not expanded on the host"
  else
    bad "$name expanded or lost a * word (exit $rc): $(grep ' cat ' "$RUN/podman.log" | head -2)"
  fi
done

# A step that hangs is ended by the step budget, as a finding, and the
# container is removed; it does not hold the runner for conmon's hour.
log_mark
rc=0
rm -f "$SHIM/must-not-run"
SDLC_SYSTEMD_STEPS=2 PATH="$SHIM" sh bin/sdlc sd-hang > "$RUN/out" 2>&1 || rc=$?
log_since
if [ "$rc" -eq 1 ] && [ ! -e "$SHIM/must-not-run" ] \
   && grep -q 'the steps did not finish within 2s' "$RUN/out" \
   && grep -q -- '^rm -f -v -t 0 sdlc-systemd-' "$RUN/podman.log"; then
  ok "a hung host-systemd step is a finding at the step budget, and its container is removed"
else
  bad "a hung host-systemd step exited $rc: $(tail -2 "$RUN/out")"
fi

# Cancelled mid-step -- a TERM, as a cancelled job sends -- the gate stops, the
# container is removed, and on Actions workflow commands come back.
log_mark
rm -f "$SHIM/must-not-run" "$SHIM/hanging"
GITHUB_ACTIONS=true PATH="$SHIM" sh bin/sdlc sd-hang > "$RUN/out" 2>&1 &
sdpid=$!
_i=0
while [ ! -f "$SHIM/hanging" ] && [ "$_i" -lt 50 ]; do sleep 0.1; _i=$((_i + 1)); done
kill -TERM "$sdpid" 2>/dev/null || :
rc=0
wait "$sdpid" || rc=$?
log_since
tok=$(sed -n 's/^::stop-commands::\([0-9a-f]\{32\}\)$/\1/p' "$RUN/out")
if [ "$rc" -eq 2 ] && [ ! -e "$SHIM/must-not-run" ] \
   && grep -q -- '^rm -f -v -t 10 sdlc-systemd-' "$RUN/podman.log" \
   && [ -n "$tok" ] && grep -qx "::$tok::" "$RUN/out"; then
  ok "a host-systemd step cancelled by TERM removes its container and resumes workflow commands"
else
  bad "a cancelled host-systemd step exited $rc: $(grep -E '^rm|^::' "$RUN/podman.log" "$RUN/out" | head -3)"
fi

# A systemd PID 1 cannot boot under this run's lockdown, so container-smoke
# says SKIPPED -- never "passed" -- and starts nothing. Not for an image whose
# CMD a run argument replaces, and a 4 from anything else is still a finding.
for case_ in up-systemd-ep up-systemd-cmd; do
  log_mark
  rc=0
  PATH="$SHIM" sh bin/sdlc "$case_" > "$RUN/out" 2>&1 || rc=$?
  log_since
  if [ "$rc" -eq 0 ] && grep -q "SKIPPED: the image starts .* as PID 1, and systemd PID 1 needs privileges smoke cannot grant" "$RUN/out" \
     && grep -q "== $case_ SKIPPED, not judged" "$RUN/out" && ! grep -q 'passed in' "$RUN/out" \
     && ! grep -q ' run -d ' "$RUN/podman.log"; then
    ok "$case_: a systemd PID 1 is SKIPPED with its reason, never run and never a pass"
  else
    bad "$case_ exited $rc: $(tail -3 "$RUN/out")"
  fi
done
log_mark
rc=0
PATH="$SHIM" sh bin/sdlc up-systemd-args > "$RUN/out" 2>&1 || rc=$?
log_since
if [ "$rc" -eq 0 ] && grep -q ' run -d ' "$RUN/podman.log" && ! grep -q SKIPPED "$RUN/out"; then
  ok "a run argument that replaces a systemd CMD is run and judged"
else
  bad "up-systemd-args exited $rc: $(tail -2 "$RUN/out")"
fi
rc=0
PATH="$SHIM" SDLC_CPUS=4 SDLC_MEMORY=1g sh bin/sdlc lanes-skip > "$RUN/out" 2>&1 || rc=$?
if [ "$rc" -eq 0 ] && grep -q '== up-systemd-ep SKIPPED, not judged' "$RUN/out" \
   && grep -q '== b passed' "$RUN/out"; then
  ok "in a lane, the skip is printed as SKIPPED and the run still exits 0"
else
  bad "lanes-skip exited $rc: $(tail -4 "$RUN/out")"
fi
rc=0
PATH="$SHIM" sh bin/sdlc rc-four > "$RUN/out" 2>&1 || rc=$?
if [ "$rc" -eq 1 ] && grep -q 'rc-four FAILED' "$RUN/out" && ! grep -q SKIPPED "$RUN/out"; then
  ok "a 4 from a check in the image is a finding, not a skip"
else
  bad "rc-four exited $rc: $(tail -2 "$RUN/out")"
fi

# container-smoke is advisory unless a repo gates it: a finding is printed as
# FOUND SOMETHING, ADVISORY -- never "passed" -- and does not fail the command.
# Podman failing to create the container is still a 2.
rc=0
PATH="$SHIM" sh bin/sdlc up-adv-dies > "$RUN/out" 2>&1 || rc=$?
if [ "$rc" -eq 0 ] && grep -q '== up-adv-dies FOUND SOMETHING, ADVISORY: not gating' "$RUN/out" \
   && grep -q 'gate = true in \[tool.sdlc.ci.up-adv-dies\]' "$RUN/out" && ! grep -q 'passed in' "$RUN/out"; then
  ok "an advisory smoke finding is printed as ADVISORY and the command exits 0"
else
  bad "up-adv-dies exited $rc: $(tail -3 "$RUN/out")"
fi
rc=0
PATH="$SHIM" sh bin/sdlc up-adv-podman > "$RUN/out" 2>&1 || rc=$?
if [ "$rc" -eq 2 ]; then
  ok "an advisory smoke run podman could not create is still a 2"
else
  bad "up-adv-podman exited $rc, want 2"
fi
rc=0
PATH="$SHIM" SDLC_CPUS=4 SDLC_MEMORY=1g sh bin/sdlc lanes-adv > "$RUN/out" 2>&1 || rc=$?
if [ "$rc" -eq 0 ] && grep -q '== up-adv-dies FOUND SOMETHING, ADVISORY' "$RUN/out" \
   && grep -q '== b passed' "$RUN/out"; then
  ok "in a lane, an advisory finding is printed as ADVISORY and the run exits 0"
else
  bad "lanes-adv exited $rc: $(tail -4 "$RUN/out")"
fi
rc=0
PATH="$SHIM" sh bin/sdlc rc-five > "$RUN/out" 2>&1 || rc=$?
if [ "$rc" -eq 1 ] && ! grep -q ADVISORY "$RUN/out"; then
  ok "a 5 from a check in the image is a finding, not advisory"
else
  bad "rc-five exited $rc: $(tail -2 "$RUN/out")"
fi
rc=0
PATH="$SHIM" sh bin/sdlc lint-unparsed > "$RUN/out" 2>&1 || rc=$?
if [ "$rc" -eq 1 ] && grep -q 'containerfile-lint FAILED' "$RUN/out" && ! grep -q SKIPPED "$RUN/out"; then
  ok "a 4 from containerfile-lint (an older image) fails closed, never SKIPPED"
else
  bad "lint-unparsed exited $rc: $(tail -2 "$RUN/out")"
fi

# Every smoke cleanup, whatever the case, takes the anonymous volumes with it.
if grep -q -- '^rm -f -v sdlc-smoke-' "$LOG" && ! grep -q -- '^rm -f sdlc-smoke-' "$LOG"; then
  ok "every smoke container is removed with -v"
else
  bad "a smoke cleanup left its volumes: $(grep -- '^rm -f sdlc-smoke-' "$LOG" | head -1)"
fi

# A repo's config must never reach the host's podman as an option. The planner
# refuses such an image; the launcher refuses it again, here, on the host.
for case_ in inject-up inject-run inject-comma inject-nodd; do
  log_mark
  rc=0
  PATH="$SHIM" sh bin/sdlc "$case_" > "$RUN/out" 2>&1 || rc=$?
  log_since
  if [ "$rc" -eq 2 ] && ! grep -q -- '--privileged\|a,b\| -x$' "$RUN/podman.log"; then
    ok "$case_: an image word that is not an image is refused (exit 2) and never run"
  else
    bad "$case_ exited $rc: $(grep -E 'privileged|a,b| -x$' "$RUN/podman.log" | tail -1)"
  fi
done

printf '\n== a build the gateway starves\n\n'

# A host `podman build` that fails is a finding, whatever the image says about
# its log. A host the gateway denies is a note beside it: a deny-by-default
# gateway denies any host a log line can name, forged or not, so it is never a
# verdict. The image answering nothing, or not at all, notes nothing.
for case_ in refuse:1 none:1 crash:1 pass:0; do
  name=${case_%:*}; want=${case_#*:}
  printf '%s\n' "$name" > "$SHIM/egresscase"
  rm -f "$SHIM/egress-called" "$SHIM/egress-stdin"
  rc=0
  PATH="$SHIM" sh bin/sdlc egress-build > "$RUN/out" 2>&1 || rc=$?
  if [ "$rc" -eq "$want" ]; then
    ok "a build with egress case $name exits $want"
  else
    bad "a build with egress case $name exited $rc, want $want: $(tail -3 "$RUN/out")"
  fi
  case "$name" in
    refuse)
      if grep -q 'suspected gateway refusal: archive.example.com (the gateway denies it now: host_not_listed; this log mentions it)' "$RUN/out" \
         && ! grep -q 'COULD NOT RUN\|allowed\|allowlist' "$RUN/out" \
         && grep -q 'error: 403' "$RUN/out" \
         && grep -q 'error: 403' "$SHIM/egress-stdin"; then
        ok "a suspected refusal stays FAILED with a note naming the host, no allowlist advice, its own output, and the log handed to the image"
      else
        bad "a suspected refusal said the wrong thing: $(tail -4 "$RUN/out")"
      fi ;;
    none|crash)
      if [ -e "$SHIM/egress-called" ] && ! grep -q 'suspected gateway refusal\|COULD NOT RUN' "$RUN/out" \
         && grep -q 'error: 403' "$RUN/out"; then
        ok "a build the image does not call refused stays a finding, with its output"
      else
        bad "a $name answer from egress-refused noted something: $(tail -3 "$RUN/out")"
      fi
      # podman's 125 is run_in_image's die, a 2, inside the subshell.
      said=0; grep -q 'could not ask whether the gateway refused this build (exit 2); it stays FAILED' "$RUN/out" || said=$?
      if { [ "$name" = crash ] && [ "$said" -eq 0 ]; } || { [ "$name" = none ] && [ "$said" -ne 0 ]; }; then
        ok "an egress-refused that cannot run says so; one that answers nothing does not"
      else
        bad "the $name case said the wrong thing about asking the image: $(tail -3 "$RUN/out")"
      fi ;;
    pass)
      if [ ! -e "$SHIM/egress-called" ]; then
        ok "a passing build never asks the image about egress"
      else
        bad "a passing build invoked egress-refused"
      fi ;;
  esac
done
rm -f "$SHIM/egresscase"

printf '\n== a check deferred to CI\n\n'

# 3 is the image saying "could not run, and CI judges this commit". A push lets
# it through, loudly, so --no-verify is not the only door past a broken
# CodeQL; every other command must still treat it as a 2 (#33).
touch "$SHIM/defer"
log_mark
PATH="$SHIM" sh bin/sdlc push > "$RUN/out" 2>&1 && rc=0 || rc=$?
log_since
if [ "$rc" -eq 0 ] && grep -q 'codeql COULD NOT RUN -- DEFERRED TO CI' "$RUN/out" \
   && grep -q ' mypy$' "$RUN/podman.log"; then
  ok "a push lets a deferred check through, says so, and runs the rest"
else
  bad "a deferred check on push exited $rc or said nothing"
fi
if grep -q 'SDLC_MEMORY=' "$RUN/podman.log" && grep -q -- '-e SDLC_TIER' "$RUN/podman.log"; then
  ok "the image is told the memory budget and the tier"
else
  bad "the image was not given SDLC_MEMORY and SDLC_TIER"
fi
for target in ci codeql; do
  PATH="$SHIM" sh bin/sdlc "$target" > "$RUN/out" 2>&1 && rc=0 || rc=$?
  if [ "$rc" -eq 2 ] && ! grep -q 'DEFERRED' "$RUN/out"; then
    ok "$target treats a deferral as could-not-run (exit 2)"
  else
    bad "$target let a deferral through (exit $rc)"
  fi
done
rm -f "$SHIM/defer"
# Alone, so the deferral is the LAST status the executor saw.
touch "$SHIM/defer-last"
PATH="$SHIM" sh bin/sdlc push > "$RUN/out" 2>&1 && rc=0 || rc=$?
if [ "$rc" -eq 0 ]; then
  ok "a push whose only check deferred exits 0"
else
  bad "a push whose only check deferred exited $rc"
fi
rm -f "$SHIM/defer-last"

printf '\n== the CPU budget\n\n'

# Halving the machine protects the person at the keyboard. Two cases have no
# such person, and halving them throws away half a machine -- which is what
# made lanes a REGRESSION on a 4-vCPU GitHub runner: budget 2, two lanes at 1
# each, and trentina's `sdlc ci` went from 15m27s to 24m38s.
BUDGET="$RUN/budget.sh"
# shellcheck disable=SC2016
#   Deliberate throughout this block: the sed patterns match literal `$_best`
#   in bin/sdlc, and the echoed line must reach the generated script as source
#   rather than be expanded here.
{
  echo 'set -eu'
  echo 'die() { echo "$*" >&2; exit 2; }'
  sed -n '/^_cpus_in_list()/,/^}$/p' bin/sdlc
  sed -n '/^_cgroup_cpu_ceiling()/,/^  printf .%s. "$_best"$/p' bin/sdlc
  echo '}'
  sed -n '/^budget()/,/^}$/p' bin/sdlc
  echo 'printf "%s" "$(budget)"'
} > "$BUDGET"

machine=$(nproc --all 2>/dev/null || nproc)
half=$((machine / 2))
[ "$half" -lt 1 ] && half=1

got=$(env -u CI sh "$BUDGET")
if [ "$got" = "$half" ]; then
  ok "a developer machine still gets half of it ($got of $machine)"
else
  bad "an unconstrained machine budgeted $got, want $half of $machine"
fi

got=$(CI=true sh "$BUDGET")
if [ "$got" = "$machine" ]; then
  ok "CI gets the whole machine, having no desktop to protect ($got)"
else
  bad "CI budgeted $got, want all $machine"
fi

# A cpuset is the case the first version of this missed: `nproc` is already
# narrowed by it, so comparing the allowance against nproc found nothing.
if command -v taskset >/dev/null 2>&1 && [ "$machine" -ge 2 ]; then
  got=$(env -u CI taskset -c 0-1 sh "$BUDGET")
  if [ "$got" = 2 ]; then
    ok "a cpuset is someone else's decision, so it is taken whole ($got)"
  else
    bad "a 2-CPU cpuset budgeted $got, want 2"
  fi
else
  printf 'skip taskset unavailable or too few CPUs\n'
fi

printf '\n== the memory budget\n\n'

# An agent seat runs rootless podman inside a container, where `--memory` is
# dropped without a word. Every lane was "given" 8g in a 4g seat, CodeQL sized
# its heap from that, and beside an image build it was killed (a989). Pinned
# here as arithmetic, because no test can choose the cgroup it runs in.
MEMSH="$RUN/memory.sh"
{
  sed -n '/^_size_mb()/,/^}$/p' bin/sdlc
  sed -n '/^LANE_MEMORY_MIN=/p' bin/sdlc
  sed -n '/^lane_memory()/,/^}$/p' bin/sdlc
  # shellcheck disable=SC2016  # source for the generated script, not expanded here
  echo 'lane_memory "$3" "$2" "$(_size_mb "$1")"'
} > "$MEMSH"

mem() {                # expected gate-memory available lanes description
  _got=$(sh "$MEMSH" "$2" "$3" "$4")
  if [ "$_got" = "$1" ]; then ok "$5 ($_got)"; else bad "$5: got $_got, want $1"; fi
}
mem 0    8g 3072  2 "a 4g seat runs two CPU lanes in turn, not side by side"
mem 3072 8g 3072  1 "one lane on a 4g seat gets what the seat has, not 8g"
mem 8192 8g 16384 2 "16g available still gives two lanes 8g each"
mem 6144 8g 12288 2 "a smaller machine divides what it has between the lanes"
mem 1024 1g 3072  2 "a budget set below the minimum is the floor asked for"
mem 8192 8g 0     2 "memory that cannot be read changes nothing"
mem 4096 4096m 30000 3 "megabytes are read as megabytes"
mem 8192 08g 30000 2 "a leading zero is decimal, not a shell error"
mem 10240 010g 30000 2 "a leading zero is decimal, not octal"

# The ceiling itself, read from a cgroup tree and meminfo of the test's own.
# What a seat, a runner and a v1 host look like, without needing to be one.
CGSH="$RUN/cgroup.sh"
{
  sed -n '/^_cgroup_memory_ceiling()/,/^}$/p' bin/sdlc
  sed -n '/^memory_available()/,/^}$/p' bin/sdlc
  # shellcheck disable=SC2016  # source for the generated script, not expanded here
  echo 'memory_available "$@"'
} > "$CGSH"
CG="$RUN/cg"
echo 'MemTotal:       16365980 kB' > "$RUN/meminfo"
cgtree() {             # proc-cgroup-line root-max mid-max leaf-max
  rm -rf "$CG"
  mkdir -p "$CG/a/b"
  printf '%s\n' "$1" > "$RUN/proc-cgroup"
  [ -n "$2" ] && printf '%s\n' "$2" > "$CG/memory.max"
  [ -n "$3" ] && printf '%s\n' "$3" > "$CG/a/memory.max"
  [ -n "$4" ] && printf '%s\n' "$4" > "$CG/a/b/memory.max"
  return 0
}
avail() {              # expected meminfo description
  _got=$(sh "$CGSH" "$2" "$RUN/proc-cgroup" "$CG")
  if [ "$_got" = "$1" ]; then ok "$3 ($_got)"; else bad "$3: got $_got, want $1"; fi
}
cgtree 0::/ 4294967296 '' ''
avail 3072  "$RUN/meminfo" "a 4g seat at its namespace root keeps a quarter for the agent"
cgtree 0::/a/b max max 7516192768
avail 5376  "$RUN/meminfo" "a 7g leaf is read under an unlimited parent"
cgtree 0::/a/b max 4294967296 max
avail 3072  "$RUN/meminfo" "the smallest ceiling on the way to the root wins"
cgtree 0::/a/b max max max
avail 11987 "$RUN/meminfo" "max everywhere is MemTotal, less a quarter"
cgtree 0::/a/b max 25769803776 max
avail 11987 "$RUN/meminfo" "a slice larger than the machine changes nothing"
cgtree 0::/a/b '' '' ''
avail 11987 "$RUN/meminfo" "no memory.max files is MemTotal, less a quarter"
cgtree 4:memory:/a/b '' '' 4294967296
avail 11987 "$RUN/meminfo" "cgroup v1, with no unified line, is MemTotal, less a quarter"
cgtree 0::/../a max max 4294967296
avail 11987 "$RUN/meminfo" "a path outside the namespace is not walked"
cgtree 0::/a/b max max max
avail 0     "$RUN/no-such-meminfo" "nothing readable is 0, which changes nothing"
cgtree 0::/ 4294967296 '' ''
avail 3072  "$RUN/no-such-meminfo" "an unreadable MemTotal under a 4g ceiling is the ceiling, less a quarter"
cgtree 0::/a/b max max max
echo 'MemTotal:         786432 kB' > "$RUN/small-meminfo"
avail 256   "$RUN/small-meminfo" "a 768m machine keeps 512m of it, not a quarter"

# The whole chain on a runner VM, no cgroup ceiling, nothing faked but MemTotal:
# the 16G Exedore VM's four lanes filled it side by side and thrashed for 38
# minutes (a1809, gha-runner#71). With a quarter kept they take turns.
runner=$(sh "$CGSH" "$RUN/meminfo" "$RUN/proc-cgroup" "$CG")
mem 0    8g "$runner" 4 "a 16g runner VM runs four lanes in turn"
mem 3995 8g "$runner" 3 "a 16g runner VM still runs three lanes side by side"
echo 'MemTotal:       32617472 kB' > "$RUN/laptop-meminfo"
laptop=$(sh "$CGSH" "$RUN/laptop-meminfo" "$RUN/proc-cgroup" "$CG")
mem 5972 8g "$laptop" 4 "a 32g laptop still runs four lanes side by side"

printf '\n== the lanes\n\n'

# Steps of one lane run in sequence; lanes run at the same time. What has to
# hold is not the speed -- it is that the answer and the log do not depend on
# which lane happened to finish first.


lanes() {              # target [stall-seconds] -> exit status, output in $RUN/out
  rm -f "$SHIM/must-not-run"
  _rc=0
  # 1g, so two lanes fit on any machine this runs on -- an agent seat included.
  # Whether they fit at all is decided by the memory test, not by the host.
  PATH="$SHIM" SDLC_CPUS=4 SDLC_MEMORY=1g SDLC_LANE_STALL=${2:-3600} \
    sh bin/sdlc "$1" > "$RUN/out" 2>&1 || _rc=$?
  return "$_rc"
}

# A single-lane plan takes the sequential path: no lane banner, and the log is
# the one a repo without an image chain has always had.
lanes ci && rc=0 || rc=$?
if ! grep -q 'lanes at the same time' "$RUN/out"; then
  ok "a single-lane plan does not go through the lane executor"
else
  bad "a single-lane plan was split into lanes"
fi

# Two lanes, four checks, each step printing BEGIN and END a second apart. Run
# unbuffered the two lanes would alternate; what must come out is each check's
# block whole, in PLAN order -- a1 a2 b1 b2 -- however the lanes ran.
rm -f "$SHIM/race.log"
lanes lanes-interleave && rc=0 || rc=$?

# First: the lanes really did overlap, so the ordering assertion below is
# testing the buffering and not a sequential run that could not interleave if
# it tried. Each step records when it started and finished in one shared file;
# both lanes' first steps must have started before either had finished.
if [ "$(head -2 "$SHIM/race.log" | grep -c '^START ')" -eq 2 ]; then
  ok "both lanes were running at the same time"
else
  bad "the lanes ran one after another: $(tr '\n' ' ' < "$SHIM/race.log")"
fi

got=$(grep -E '^(BEGIN|END) ' "$RUN/out" | tr '\n' ' ')
want="BEGIN tick-a1 END tick-a1 BEGIN tick-a2 END tick-a2 BEGIN tick-b1 END tick-b1 BEGIN tick-b2 END tick-b2 "
if [ "$got" = "$want" ]; then
  ok "each check's block is printed whole, in plan order, never interleaved"
else
  bad "lane output interleaved or reordered: $got"
fi
if [ "$rc" -eq 0 ]; then
  ok "two passing lanes exit 0"
else
  bad "two passing lanes exited $rc"
fi
# And the blocks must carry a duration, because buffering collapses the
# timestamps people were reading the `== <step>` markers for.
if grep -q '^== a1 passed in [0-9]*s' "$RUN/out"; then
  ok "a block ends with how long its check took"
else
  bad "a block does not report its check's duration"
fi
if ! grep -q 'no check has finished for' "$RUN/out"; then
  ok "a healthy run never claims nothing is finishing"
else
  bad "a healthy run claimed no check had finished"
fi

# A check with MORE THAN ONE step gets ONE footer, carrying the time all of its
# steps took. `pytest-in-image` is two steps -- install the lock's pytest into
# the cache volume, then run the tests in the image -- and v0.3.0 gave it two
# footers, the first reading "passed in 0s", because the footer was written per
# step. trentina's first lane run is what showed it.
lanes lanes-two-step && rc=0 || rc=$?
footers=$(grep -c '^== pair passed in' "$RUN/out" || true)
if [ "$footers" = 1 ]; then
  ok "a two-step check gets exactly one footer"
else
  bad "a two-step check printed $footers footers, want 1"
  grep '^== ' "$RUN/out" | sed 's/^/       /'
fi
# Both steps took a second, so the one footer must report their sum, not the
# last step alone -- and never 0s.
if grep -qE '^== pair passed in [2-9][0-9]*s' "$RUN/out"; then
  ok "the footer reports the time every step took"
else
  bad "the footer does not sum the check's steps"
  grep '^== pair' "$RUN/out" | sed 's/^/       /'
fi
if grep -q 'RAN step-one' "$RUN/out" && grep -q 'RAN step-two' "$RUN/out"; then
  ok "both steps of the check ran"
else
  bad "a step of the two-step check did not run"
fi

# Nothing finishing for STALL_MAX seconds. The case worth guarding is a lane
# killed outright, which runs no EXIT trap and so never reports at all, leaving
# the printer polling for a marker that is never coming. At the threshold it
# gives up the ORDER -- and must still reap every lane for its real status, and
# still print the late block WHOLE rather than reading a file another process
# is writing. Reached here with a one-second threshold and a check that takes
# six, which is the OTHER way in and the cheaper one to arrange.
lanes lanes-stall 1 && rc=0 || rc=$?
if grep -q 'no check has finished for 1s' "$RUN/out"; then
  ok "the printer gives up the order and says what it measured"
else
  bad "the stall threshold was never reached"
fi
if [ "$rc" -eq 1 ]; then
  ok "a lane's status is still collected after the order is given up"
else
  bad "giving up on the order lost the lane's status (exit $rc)"
fi
if grep -q '^== f passed in [0-9]*s' "$RUN/out"; then
  ok "the block that did finish in time is still printed"
else
  bad "the finished block was dropped when the order was given up"
fi
# LAST LINE is written six seconds in, after the printer gave up at one. It can
# only be here if the block was printed after the lane was reaped.
if grep -q '^LAST LINE$' "$RUN/out" && grep -q 'sdlc: s FAILED after' "$RUN/out"; then
  ok "the late block is printed whole, after its lane was reaped"
else
  bad "the late block was read while its lane was still writing it"
  sed 's/^/       /' "$RUN/out"
fi

# A 2 anywhere wins over a 1, in either finishing order. Fast-2/slow-1 and
# fast-1/slow-2 are two different code paths through the aggregation, and the
# second is the one a naive "last writer wins" gets wrong.
lanes lanes-two-first && rc=0 || rc=$?
if [ "$rc" -eq 2 ]; then
  ok "a 2 that finishes first beats a 1 that finishes last"
else
  bad "fast 2 + slow 1 exited $rc, should be 2"
fi
lanes lanes-one-first && rc=0 || rc=$?
if [ "$rc" -eq 2 ]; then
  ok "a 2 that finishes last beats a 1 that finished first"
else
  bad "fast 1 + slow 2 exited $rc, should be 2"
fi

# A failed step ends its OWN check. The next check in that lane still runs, and
# so does everything in every other lane -- that rule is older than the lanes
# and the lanes must not quietly narrow it.
lanes lanes-keeps-going && rc=0 || rc=$?
if [ "$rc" -eq 1 ]; then
  ok "a lane that finds something exits 1 when nothing could not run"
else
  bad "a found-something run exited $rc, should be 1"
fi
if [ -e "$SHIM/must-not-run" ]; then
  bad "a failed check's remaining steps still ran"
else
  ok "a failed step ends its own check"
fi
for marker in after-the-failure other-lane-first other-lane-second; do
  if grep -q "RAN $marker" "$RUN/out"; then
    ok "$marker ran despite the failure in lane one"
  else
    bad "$marker was skipped because another check failed"
  fi
done

printf '\n== a failing run ends with what failed\n\n'

# The FAILED line is printed when a check fails, which on a long run is far
# above the end, and the readers that matter get only the tail. So the run's
# last lines name each failed check with its own last lines, and Actions' step
# summary gets the same (a2175).
if [ "$(tail -1 "$RUN/out")" = "sdlc: lanes-keeps-going FAILED: x" ] \
   && grep -q '^  | RAN rc-one$' "$RUN/out"; then
  ok "a failing lane run ends naming the failed check, with its output"
else
  bad "a failing lane run does not end with what failed: $(tail -3 "$RUN/out")"
fi

SUMMARY=$RUN/step-summary
: > "$SUMMARY"
rc=0
PATH="$SHIM" GITHUB_STEP_SUMMARY=$SUMMARY sh bin/sdlc fail-early > "$RUN/out" 2>&1 || rc=$?
STATE_DIR=$(git rev-parse --git-path sdlc)
tail -12 "$RUN/out" > "$RUN/tail"
if [ "$rc" -eq 1 ] && grep -q 'RAN after-the-failure' "$RUN/out" \
   && [ "$(tail -1 "$RUN/out")" = "sdlc: fail-early FAILED: early" ] \
   && grep -q '^sdlc: early FAILED after [0-9]*s; full output: ' "$RUN/tail" \
   && grep -q '^  | CAUSE: the scan found CVE-0000-1$' "$RUN/tail"; then
  ok "a sequential run ends with the failed check and the line that says why"
else
  bad "a sequential run does not end with what failed (exit $rc): $(tail -5 "$RUN/out")"
fi
if [ "$(grep -c '^  | ' "$RUN/tail")" -eq 8 ] && ! grep -q '^  | noise 1[01]$' "$RUN/tail" \
   && ! grep -q 'forged' "$RUN/tail"; then
  ok "only a check's last lines are repeated, and never a workflow command"
else
  bad "the summary's key lines are wrong: $(grep '^  | ' "$RUN/tail" | tr '\n' ' ')"
fi
if grep -q '^### sdlc fail-early: FAILED$' "$SUMMARY" \
   && grep -q '^  | CAUSE: the scan found CVE-0000-1$' "$SUMMARY" \
   && grep -q '^sdlc: fail-early FAILED: early$' "$SUMMARY" \
   && [ "$(tail -n +2 "$STATE_DIR/last-fail-early.failed")" = "$(tail -n 11 "$RUN/out")" ]; then
  ok "the step summary and the kept record carry the same summary"
else
  bad "the step summary or kept summary is missing: $(cat "$SUMMARY")"
fi
# A step that leaves something holding its output gets five seconds, and the
# tee keeping that output is stopped rather than left behind. This run's tee
# records its own pid, so the check sees no process but that one: a search of
# the machine by name also found a second copy of this suite.
mkdir "$RUN/teebin"
cat > "$RUN/teebin/tee" <<EOF
#!/bin/sh
printf '%s\n' "\$\$" >> "$RUN/tee.pids"
exec "$(command -v tee)" "\$@"
EOF
chmod +x "$RUN/teebin/tee"
: > "$RUN/tee.pids"
_t0=$(date +%s)
rc=0
PATH="$RUN/teebin:$SHIM" sh bin/sdlc holds-output > "$RUN/out" 2>&1 || rc=$?
_took=$(( $(date +%s) - _t0 ))
_left=
while read -r _pid; do
  if kill -0 "$_pid" 2>/dev/null; then _left="$_left $_pid"; fi
done < "$RUN/tee.pids"
if [ "$rc" -eq 1 ] && [ "$_took" -lt 11 ] && grep -q '^  | RAN leave-holder$' "$RUN/out" \
   && [ -s "$RUN/tee.pids" ] && [ -z "$_left" ]; then
  ok "a step that holds its output open is waited on for seconds, and leaves no tee"
else
  bad "a held output hung the run or left a tee (exit $rc, ${_took}s): $(tail -3 "$RUN/out") [started: $(tr '\n' ' ' < "$RUN/tee.pids"); left:$_left]"
fi
: > "$SUMMARY"
PATH="$SHIM" GITHUB_STEP_SUMMARY=$SUMMARY sh bin/sdlc ci > "$RUN/out" 2>&1 || true
if ! grep -q 'what failed' "$RUN/out" && [ ! -s "$SUMMARY" ] \
   && [ ! -e "$STATE_DIR/last-ci.failed" ]; then
  ok "a passing run prints, writes and keeps no failed summary"
else
  bad "a passing run printed a failed summary"
fi

# The CPU budget is for the whole gate, not for each container: two lanes out
# of a budget of 4 get 2 each, so a laptop running `sdlc ci` is no worse off
# than it was when the checks were sequential.
log_mark
lanes lanes-budget || true
log_since
if grep -q -- '--cpus 2 ' "$RUN/podman.log" \
   && grep -q -- '--cpu-quota 200000' "$RUN/podman.log"; then
  ok "a budget of 4 is split 2 and 2 between two lanes"
else
  bad "the lanes did not divide the CPU budget"
  grep -o -- '--cpus [0-9]*\|--cpu-quota [0-9]*' "$RUN/podman.log" | sort -u \
    | sed 's/^/       /'
fi
# And each lane's container is told its share of memory, not the whole of it.
# (The plan itself is asked for at the whole budget, before there are lanes.)
if grep -q -- '--memory 1024m' "$RUN/podman.log"; then
  ok "each lane's containers get the lane's memory"
else
  bad "the lanes did not pass their memory share to podman"
  grep -o -- '--memory [0-9a-z]*' "$RUN/podman.log" | sort -u | sed 's/^/       /'
fi

# A container that succeeds must report success, whatever the caller's last
# exit status was. Gatehouse runs right after `git diff --quiet`, which exits 1
# whenever there IS a diff to review; that 1 leaked through a shared variable
# and failed every push with a branch to review, after printing "No issues
# found". Checked here with a git shim that has a diff and a podman that passes.
GITSHIM=$(mktemp -d)
for prog in pre-commit gh; do
  [ -e "$SHIM/$prog" ] && ln -s "$SHIM/$prog" "$GITSHIM/$prog"
done
for prog in $POSIX_UTILS podman; do
  [ -e "$SHIM/$prog" ] && ln -s "$(readlink -f "$SHIM/$prog")" "$GITSHIM/$prog"
done
cat > "$GITSHIM/git" <<EOF
#!/bin/sh
case "\$*" in
  *--show-toplevel*) pwd ;;
  *"remote get-url"*) echo https://github.com/crunchtools/x ;;
  # Where the clone keeps its git directory: with no answer nothing is run.
  *--git-dir*|*"--git-path objects"*) exec "$(command -v git)" "\$@" ;;
  *symbolic-ref*) echo refs/remotes/origin/main ;;
  *"diff --quiet"*) exit 1 ;;
  *diff*) echo "+a change" ;;
  *) exit 0 ;;
esac
EOF
chmod +x "$GITSHIM/git"
ENVFILE="$GITSHIM/gatehouse.env"
: > "$ENVFILE"
PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" sh bin/sdlc gatehouse-direct >/dev/null 2>&1 && rc=0 || rc=$?
if [ "$rc" -eq 0 ]; then
  ok "a passing review after a non-empty diff reports success"
else
  bad "a passing review after a non-empty diff exited $rc"
fi
# Two lanes with no container between them have no memory to divide (a999).
PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" sh bin/sdlc lanes-all-local > "$RUN/out" 2>&1 && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && ! grep -q 'division' "$RUN/out"; then
  ok "lanes with no container in them run without dividing by zero"
else
  bad "lanes-all-local exited $rc: $(tail -2 "$RUN/out")"
fi

# a968: a key named by OPENROUTER_API_KEY_FILE is mounted read-only at its own
# path, so it stays a file inside the container and never an environment value.
KEYFILE="$GITSHIM/gatehouse-openrouter-key"
printf 'sk-or-v1-test\n' > "$KEYFILE"
printf 'GATEHOUSE_LLM_BASE_URL=https://openrouter.ai/api/v1\nOPENROUTER_API_KEY_FILE=%s\n' \
  "$KEYFILE" > "$GITSHIM/keyfile.env"
log_mark
PATH="$GITSHIM" GATEHOUSE_ENV="$GITSHIM/keyfile.env" sh bin/sdlc gatehouse-direct >/dev/null 2>&1 \
  && rc=0 || rc=$?
log_since
KEY_MOUNTS=$(grep ' gatehouse --stdin$' "$RUN/podman.log" | grep -o ' -v ' | wc -l)
if [ "$rc" -eq 0 ] && grep -qF -- "-v $KEYFILE:$KEYFILE:ro,z" "$RUN/podman.log" \
    && grep -qF -- "--env-file $GITSHIM/keyfile.env" "$RUN/podman.log" \
    && ! grep -q 'sk-or-v1-test' "$RUN/podman.log"; then
  ok "a key file named in gatehouse.env is mounted read-only, not passed as a value"
else
  bad "a key file named in gatehouse.env was not mounted (exit $rc)"
  sed 's/^/       /' "$RUN/podman.log"
fi

log_mark
PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" sh bin/sdlc gatehouse-direct >/dev/null 2>&1 || :
log_since
# Counted against the key-file run: exactly one -v fewer, whatever it was.
PLAIN_MOUNTS=$(grep ' gatehouse --stdin$' "$RUN/podman.log" | grep -o ' -v ' | wc -l)
if [ "$PLAIN_MOUNTS" -gt 0 ] && [ "$KEY_MOUNTS" -eq $((PLAIN_MOUNTS + 1)) ]; then
  ok "without OPENROUTER_API_KEY_FILE nothing extra is mounted"
else
  bad "a gatehouse.env with no key file still mounted one"
  sed 's/^/       /' "$RUN/podman.log"
fi

: > "$GITSHIM/a,b"
for bad_path in relative/key "$GITSHIM/missing-key" "$GITSHIM/a:b" "$GITSHIM/a,b"; do
  printf 'OPENROUTER_API_KEY_FILE=%s\n' "$bad_path" > "$GITSHIM/keyfile.env"
  log_mark
  PATH="$GITSHIM" GATEHOUSE_ENV="$GITSHIM/keyfile.env" sh bin/sdlc gatehouse-direct >/dev/null 2>&1 \
    && rc=0 || rc=$?
  log_since
  if [ "$rc" -ne 0 ] && ! grep -q ' gatehouse --stdin$' "$RUN/podman.log"; then
    ok "OPENROUTER_API_KEY_FILE=$bad_path is refused before Gatehouse runs"
  else
    bad "OPENROUTER_API_KEY_FILE=$bad_path reached Gatehouse (exit $rc)"
  fi
done

printf '\n== gatehouse: Vertex AI when the seat carries Vertex credentials\n\n'

# A2747. A seat with Vertex credentials reviews on Vertex AI: the ADC file is
# mounted read-only at its own path, the provider and the Vertex settings are
# passed BY NAME so no value lands on the command line, and no OpenRouter key is
# mounted, and the env file, which may hold OPENROUTER_API_KEY as a value, is
# not passed. ANTHROPIC_VERTEX_PROJECT_ID's value is a sentinel we check is absent.
ADC="$GITSHIM/vertex-adc.json"
printf '{"type":"service_account"}\n' > "$ADC"
log_mark
PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" \
  ANTHROPIC_VERTEX_PROJECT_ID=vtx-proj-sentinel GOOGLE_APPLICATION_CREDENTIALS="$ADC" \
  sh bin/sdlc gatehouse-direct > "$RUN/out" 2>&1 && rc=0 || rc=$?
log_since
if [ "$rc" -eq 0 ] && grep -q 'gatehouse over .* on Vertex AI' "$RUN/out" \
    && grep -q ' -e GATEHOUSE_PROVIDER=vertex ' "$RUN/podman.log" \
    && grep -q ' -e ANTHROPIC_VERTEX_PROJECT_ID ' "$RUN/podman.log" \
    && grep -q ' -e GOOGLE_APPLICATION_CREDENTIALS ' "$RUN/podman.log" \
    && grep -qF -- "-v $ADC:$ADC:ro,z" "$RUN/podman.log" \
    && ! grep -q -- '--env-file' "$RUN/podman.log" \
    && ! grep -q 'CLOUD_ML_REGION' "$RUN/podman.log" \
    && ! grep -q 'vtx-proj-sentinel' "$RUN/podman.log"; then
  ok "a Vertex seat reviews on Vertex AI: creds mounted read-only, settings by name, no env file"
else
  bad "Vertex auto-detect did not set up the Vertex review (exit $rc)"
  sed 's/^/       /' "$RUN/out" "$RUN/podman.log"
fi

# CLOUD_ML_REGION rides along only when it is set.
log_mark
PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" \
  ANTHROPIC_VERTEX_PROJECT_ID=vtx-proj-sentinel GOOGLE_APPLICATION_CREDENTIALS="$ADC" \
  CLOUD_ML_REGION=us-east5 \
  sh bin/sdlc gatehouse-direct >/dev/null 2>&1 && rc=0 || rc=$?
log_since
if [ "$rc" -eq 0 ] && grep -q ' -e CLOUD_ML_REGION ' "$RUN/podman.log" \
    && ! grep -q 'us-east5' "$RUN/podman.log"; then
  ok "CLOUD_ML_REGION is passed by name when set, and only then"
else
  bad "CLOUD_ML_REGION was not passed by name (exit $rc)"
  sed 's/^/       /' "$RUN/podman.log"
fi

# SDLC_GATEHOUSE_PROVIDER forces the backend: a seat with Vertex credentials
# still reviews on OpenRouter when told to, with no Vertex flags and no ADC mount.
log_mark
PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" SDLC_GATEHOUSE_PROVIDER=openrouter \
  ANTHROPIC_VERTEX_PROJECT_ID=vtx-proj-sentinel GOOGLE_APPLICATION_CREDENTIALS="$ADC" \
  sh bin/sdlc gatehouse-direct > "$RUN/out" 2>&1 && rc=0 || rc=$?
log_since
if [ "$rc" -eq 0 ] && grep -q 'gatehouse over .* on OpenRouter' "$RUN/out" \
    && ! grep -q 'GATEHOUSE_PROVIDER=vertex' "$RUN/podman.log" \
    && ! grep -qF -- "-v $ADC:$ADC:ro,z" "$RUN/podman.log"; then
  ok "SDLC_GATEHOUSE_PROVIDER=openrouter forces OpenRouter on a Vertex seat"
else
  bad "forced OpenRouter still used Vertex (exit $rc)"
  sed 's/^/       /' "$RUN/out" "$RUN/podman.log"
fi

# The ADC file is validated exactly as the OpenRouter key file is: absolute, no
# : or , and a readable regular file, or the review refuses to run.
: > "$GITSHIM/c,d"
for bad_cred in relative/adc.json "$GITSHIM/missing-adc.json" "$GITSHIM/c:d" "$GITSHIM/c,d"; do
  log_mark
  PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" SDLC_GATEHOUSE_PROVIDER=vertex \
    ANTHROPIC_VERTEX_PROJECT_ID=vtx-proj-sentinel GOOGLE_APPLICATION_CREDENTIALS="$bad_cred" \
    sh bin/sdlc gatehouse-direct >/dev/null 2>&1 && rc=0 || rc=$?
  log_since
  if [ "$rc" -ne 0 ] && ! grep -q ' gatehouse --stdin$' "$RUN/podman.log"; then
    ok "GOOGLE_APPLICATION_CREDENTIALS=$bad_cred is refused before Gatehouse runs"
  else
    bad "GOOGLE_APPLICATION_CREDENTIALS=$bad_cred reached Gatehouse (exit $rc)"
  fi
done

# Under Vertex the env file is not needed: a path that does not exist is fine,
# and the review still runs.
log_mark
PATH="$GITSHIM" GATEHOUSE_ENV="$GITSHIM/no-such.env" \
  ANTHROPIC_VERTEX_PROJECT_ID=vtx-proj-sentinel GOOGLE_APPLICATION_CREDENTIALS="$ADC" \
  sh bin/sdlc gatehouse-direct > "$RUN/out" 2>&1 && rc=0 || rc=$?
log_since
if [ "$rc" -eq 0 ] && grep -q ' gatehouse --stdin$' "$RUN/podman.log" \
    && ! grep -q -- '--env-file' "$RUN/podman.log"; then
  ok "under Vertex a missing env file is fine: the review runs"
else
  bad "a missing env file under Vertex did not behave (exit $rc)"
  sed 's/^/       /' "$RUN/out" "$RUN/podman.log"
fi

# An unknown SDLC_GATEHOUSE_PROVIDER is a mistake, not a silent fallback.
PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" SDLC_GATEHOUSE_PROVIDER=anthropic \
  sh bin/sdlc gatehouse-direct >/dev/null 2>&1 && rc=0 || rc=$?
if [ "$rc" -ne 0 ]; then
  ok "an unknown SDLC_GATEHOUSE_PROVIDER is refused"
else
  bad "an unknown SDLC_GATEHOUSE_PROVIDER was accepted"
fi

# Forced Vertex with no project id cannot run.
PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" SDLC_GATEHOUSE_PROVIDER=vertex \
  GOOGLE_APPLICATION_CREDENTIALS="$ADC" \
  sh bin/sdlc gatehouse-direct >/dev/null 2>&1 && rc=0 || rc=$?
if [ "$rc" -ne 0 ]; then
  ok "the Vertex provider refuses to run without ANTHROPIC_VERTEX_PROJECT_ID"
else
  bad "Vertex ran without a project id"
fi

printf '\n== gatehouse: EnMaaS when SDLC_GATEHOUSE_PROVIDER=enmaas\n\n'

# A2753. EnMaaS, Red Hat's gateway, is opt-in. Its key is a file, mounted
# read-only at its own path exactly as the Vertex ADC is, so the secret never
# lands on the command line; the provider and the key-file path are passed by
# name, and the env file (which may hold OPENROUTER_API_KEY as a value) is not.
ENMAAS_KEY="$GITSHIM/enmaas-key"
printf 'enmaas-secret-sentinel\n' > "$ENMAAS_KEY"
log_mark
PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" SDLC_GATEHOUSE_PROVIDER=enmaas \
  ENMAAS_API_KEY_FILE="$ENMAAS_KEY" \
  sh bin/sdlc gatehouse-direct > "$RUN/out" 2>&1 && rc=0 || rc=$?
log_since
if [ "$rc" -eq 0 ] && grep -q 'gatehouse over .* on EnMaaS' "$RUN/out" \
    && grep -q ' -e GATEHOUSE_PROVIDER=enmaas ' "$RUN/podman.log" \
    && grep -qF -- "-e ENMAAS_API_KEY_FILE=$ENMAAS_KEY" "$RUN/podman.log" \
    && grep -qF -- "-v $ENMAAS_KEY:$ENMAAS_KEY:ro,z" "$RUN/podman.log" \
    && ! grep -q -- '--env-file' "$RUN/podman.log" \
    && ! grep -q 'enmaas-secret-sentinel' "$RUN/podman.log"; then
  ok "EnMaaS reviews on EnMaaS: key file mounted read-only, provider by name, no env file"
else
  bad "EnMaaS provider did not set up the EnMaaS review (exit $rc)"
  sed 's/^/       /' "$RUN/out" "$RUN/podman.log"
fi

# The key file is validated exactly as the OpenRouter and Vertex ones are:
# absolute, no : or , and a readable regular file, or the review refuses to run.
: > "$GITSHIM/e,f"
for bad_key in relative/key "$GITSHIM/missing-enmaas-key" "$GITSHIM/e:f" "$GITSHIM/e,f"; do
  log_mark
  PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" SDLC_GATEHOUSE_PROVIDER=enmaas \
    ENMAAS_API_KEY_FILE="$bad_key" \
    sh bin/sdlc gatehouse-direct >/dev/null 2>&1 && rc=0 || rc=$?
  log_since
  if [ "$rc" -ne 0 ] && ! grep -q ' gatehouse --stdin$' "$RUN/podman.log"; then
    ok "ENMAAS_API_KEY_FILE=$bad_key is refused before Gatehouse runs"
  else
    bad "ENMAAS_API_KEY_FILE=$bad_key reached Gatehouse (exit $rc)"
  fi
done

# GATEHOUSE_MODEL rides along by name when set, so the review model is a runtime
# setting with no sdlc release; its value never lands on the command line.
log_mark
PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" SDLC_GATEHOUSE_PROVIDER=enmaas \
  ENMAAS_API_KEY_FILE="$ENMAAS_KEY" GATEHOUSE_MODEL=model-sentinel \
  sh bin/sdlc gatehouse-direct >/dev/null 2>&1 && rc=0 || rc=$?
log_since
if [ "$rc" -eq 0 ] && grep -q ' -e GATEHOUSE_MODEL ' "$RUN/podman.log" \
    && ! grep -q 'model-sentinel' "$RUN/podman.log"; then
  ok "GATEHOUSE_MODEL is passed by name when set, and only then"
else
  bad "GATEHOUSE_MODEL was not passed by name (exit $rc)"
  sed 's/^/       /' "$RUN/podman.log"
fi

# GATEHOUSE_MAX_CONCURRENCY rides along by name too, so a gateway that 503s above
# a few concurrent calls is tuned down with no sdlc release; its value never
# lands on the command line.
log_mark
PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" SDLC_GATEHOUSE_PROVIDER=enmaas \
  ENMAAS_API_KEY_FILE="$ENMAAS_KEY" GATEHOUSE_MAX_CONCURRENCY=7 \
  sh bin/sdlc gatehouse-direct >/dev/null 2>&1 && rc=0 || rc=$?
log_since
if [ "$rc" -eq 0 ] && grep -q ' -e GATEHOUSE_MAX_CONCURRENCY ' "$RUN/podman.log" \
    && ! grep -qE '(-e GATEHOUSE_MAX_CONCURRENCY=7|GATEHOUSE_MAX_CONCURRENCY 7)' "$RUN/podman.log"; then
  ok "GATEHOUSE_MAX_CONCURRENCY is passed by name when set, and only then"
else
  bad "GATEHOUSE_MAX_CONCURRENCY was not passed by name (exit $rc)"
  sed 's/^/       /' "$RUN/podman.log"
fi

printf '\n== gatehouse reviews the branch, never a stale local main\n\n'

# a2122: a clone whose local main is weeks behind origin once sent Gatehouse
# every commit since, because Gatehouse ignored the piped diff and ran its own
# `git diff main...HEAD`. Real git here: origin moves on, local main does not.
STALE=$(mktemp -d)
REALGIT="$STALE/bin"
mkdir "$REALGIT"
ln -s "$(command -v git)" "$REALGIT/git"
for prog in $POSIX_UTILS seq podman; do
  [ -e "$GITSHIM/$prog" ] && ln -s "$(readlink -f "$GITSHIM/$prog")" "$REALGIT/$prog"
done
(
  export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
  git init -q -b main "$STALE/origin"
  cd "$STALE/origin"
  printf 'old\n' > a; git add a; git commit -q -m old
  git clone -q "$STALE/origin" "$STALE/clone"
  i=0
  while [ "$i" -lt 50 ]; do
    printf 'drift %s\n' "$i" > "drift$i"; git add "drift$i"; git commit -q -m "drift $i"
    i=$((i + 1))
  done
  cd "$STALE/clone"
  git fetch -q origin
  git checkout -q -b fix/x origin/main
  printf 'the branch change\n' > mine; git add mine; git commit -q -m mine
) >/dev/null 2>&1
rm -f "$SHIM/gatehouse-stdin"
log_mark
( cd "$STALE/clone" && PATH="$REALGIT" GATEHOUSE_ENV="$ENVFILE" \
    PRE_COMMIT_REMOTE_URL=https://github.com/crunchtools/x \
    sh "$OLDPWD/bin/sdlc" gatehouse-direct ) > "$RUN/out" 2>&1 && rc=0 || rc=$?
log_since
if [ "$rc" -eq 0 ] && grep -q ' gatehouse --stdin$' "$RUN/podman.log" \
    && grep -q '^+the branch change$' "$SHIM/gatehouse-stdin" 2>/dev/null \
    && ! grep -q 'drift' "$SHIM/gatehouse-stdin"; then
  ok "with local main 50 commits stale, Gatehouse is told --stdin and reads only the branch"
else
  bad "a stale local main changed what Gatehouse reviewed (exit $rc)"
  sed 's/^/       /' "$RUN/out"
fi

# And a diff far larger than the branch's own commits is refused before any
# model sees it: the commits change 2 lines, the diff claims 5,000.
rm "$REALGIT/git"
cat > "$REALGIT/git" <<EOF
#!/bin/sh
case "\$*" in
  *"log --no-merges --numstat"*) printf '1\t1\tmine\n' ;;
  *"diff --numstat"*) printf '4000\t1000\tdrift\n' ;;
  *) exec "$GITSHIM/git" "\$@" ;;
esac
EOF
chmod +x "$REALGIT/git"
log_mark
PATH="$REALGIT" GATEHOUSE_ENV="$ENVFILE" sh bin/sdlc gatehouse-direct > "$RUN/out" 2>&1 \
  && rc=0 || rc=$?
log_since
if [ "$rc" -eq 2 ] && grep -q "own commits change only 2" "$RUN/out" \
    && ! grep -q ' gatehouse --stdin$' "$RUN/podman.log"; then
  ok "a diff far larger than the branch's own commits is refused before Gatehouse runs"
else
  bad "an oversized diff was not refused (exit $rc)"
  sed 's/^/       /' "$RUN/out"
fi
rm -rf "$STALE"

printf '\n== the first push to an empty remote reviews the whole tree\n\n'

# a2179: an empty remote has no default branch to diff against, so a new repo
# could only start with SDLC_SKIP. Its base is now the empty tree.
EMPTY=$(mktemp -d)
mkdir "$EMPTY/bin"
for prog in $POSIX_UTILS seq podman; do
  [ -e "$GITSHIM/$prog" ] && ln -s "$(readlink -f "$GITSHIM/$prog")" "$EMPTY/bin/$prog"
done
ln -s "$(command -v git)" "$EMPTY/bin/git"
(
  git init -q --bare "$EMPTY/origin.git"
  git clone -q "$EMPTY/origin.git" "$EMPTY/clone"
  cd "$EMPTY/clone"
  git config user.name t; git config user.email t@example.com
  git checkout -q -b main
  printf 'first file\n' > a; git add a; git commit -q -m first
  printf 'second file\n' > b; git add b; git commit -q -m second
) >/dev/null 2>&1
rm -f "$SHIM/gatehouse-stdin"
log_mark
( cd "$EMPTY/clone" && PATH="$EMPTY/bin" GATEHOUSE_ENV="$ENVFILE" \
    PRE_COMMIT_REMOTE_URL=https://github.com/crunchtools/x \
    sh "$OLDPWD/bin/sdlc" gatehouse-direct ) > "$RUN/out" 2>&1 && rc=0 || rc=$?
log_since
if [ "$rc" -eq 0 ] && grep -q 'gatehouse over the whole tree' "$RUN/out" \
    && grep -q '^+first file$' "$SHIM/gatehouse-stdin" 2>/dev/null \
    && grep -q '^+second file$' "$SHIM/gatehouse-stdin"; then
  ok "against an empty remote, Gatehouse reviews every commit HEAD holds"
else
  bad "an empty remote did not get a whole-tree review (exit $rc)"
  sed 's/^/       /' "$RUN/out"
fi
# The image's secret-scan is handed the empty tree as its base.
log_mark
( cd "$EMPTY/clone" && PATH="$EMPTY/bin" sh "$OLDPWD/bin/sdlc" secret-scan ) \
  > "$RUN/out" 2>&1 || :
log_since
if grep -q "SDLC_DEFAULT_BRANCH=$(git hash-object -t tree /dev/null)" "$RUN/podman.log"; then
  ok "against an empty remote, secret-scan is given the empty tree as its base"
else
  bad "secret-scan was not given the empty tree against an empty remote"
  sed 's/^/       /' "$RUN/out"
fi
# A remote with a branch this clone has not fetched is not empty: still a 2.
( cd "$EMPTY/clone" && git push -q origin main:main \
    && git update-ref -d refs/remotes/origin/main \
    && PATH="$EMPTY/bin" GATEHOUSE_ENV="$ENVFILE" \
      PRE_COMMIT_REMOTE_URL=https://github.com/crunchtools/x \
      sh "$OLDPWD/bin/sdlc" gatehouse-direct ) > "$RUN/out" 2>&1 && rc=0 || rc=$?
if [ "$rc" -eq 2 ] && grep -q 'cannot determine the default branch' "$RUN/out"; then
  ok "a remote with refs this clone has not fetched is not taken for an empty one"
else
  bad "a non-empty remote with no local refs exited $rc"
  sed 's/^/       /' "$RUN/out"
fi
# A remote that cannot be reached is no evidence it is empty: still a 2.
( cd "$EMPTY/clone" && git remote set-url origin "$EMPTY/gone.git" \
    && PATH="$EMPTY/bin" GATEHOUSE_ENV="$ENVFILE" \
      PRE_COMMIT_REMOTE_URL=https://github.com/crunchtools/x \
      sh "$OLDPWD/bin/sdlc" gatehouse-direct ) > "$RUN/out" 2>&1 && rc=0 || rc=$?
if [ "$rc" -eq 2 ] && grep -q 'cannot determine the default branch' "$RUN/out"; then
  ok "an unreachable remote is still a gate that cannot run, not an empty one"
else
  bad "an unreachable remote exited $rc"
  sed 's/^/       /' "$RUN/out"
fi
rm -rf "$EMPTY"

printf '\n== a lane that is not on a CPU\n\n'

# A reviewer waiting on an API is not competing for the machine, so it runs
# BESIDE the lane that is -- and the lane that is keeps the whole budget and
# keeps the terminal. Buffering the working lane too, as run_lanes does, would
# mean a push shows nothing for the length of the test suite.
review() {             # [fails] -> exit status, output in $RUN/out
  rm -f "$SHIM/review-fails"
  [ "${1:-}" = fails ] && touch "$SHIM/review-fails"
  # Not truncated: the argv assertions at the end of this file read the whole
  # log, so this run's lines are taken from where it was instead.
  log_mark
  _rc=0
  PATH="$GITSHIM" GATEHOUSE_ENV="$ENVFILE" SDLC_CPUS=4 \
    sh bin/sdlc lanes-review > "$RUN/out" 2>&1 || _rc=$?
  log_since
  rm -f "$SHIM/review-fails"
  return "$_rc"
}

review && rc=0 || rc=$?
if [ "$rc" -eq 0 ]; then
  ok "two lanes, one of them off the CPU, pass together"
else
  bad "a passing split run exited $rc"
  sed 's/^/       /' "$RUN/out"
fi

# The working lane streamed: its output is there, and the buffered lane's block
# comes after all of it rather than interleaved into it.
fg_end=$(grep -n 'END tick-x' "$RUN/out" | cut -d: -f1)
rev_at=$(grep -n 'REVIEW CLEAN' "$RUN/out" | cut -d: -f1)
if [ -n "$fg_end" ] && [ -n "$rev_at" ] && [ "$rev_at" -gt "$fg_end" ]; then
  ok "the lane off the CPU is printed whole, after the one that streamed"
else
  bad "the two lanes' output was not separated (fg=$fg_end review=$rev_at)"
  sed 's/^/       /' "$RUN/out"
fi

# Said up front, before the streaming starts, so nobody wonders what else is
# running. The check's name comes from the plan: no check is named in bin/sdlc.
if grep -q 'beside the rest: rev' "$RUN/out"; then
  ok "the run says what is going on beside it, and names it from the plan"
else
  bad "the split run did not say what was running beside the main lane"
fi

# The regression guard. Dividing the budget by the LANE count would have given
# the working lane 2 of 4 to make room for a lane that wants no CPU at all --
# which is how lanes were measured as a regression in the first place.
if grep -q -- '--cpus 4 ' "$RUN/podman.log" && grep -q -- '--cpus 1 ' "$RUN/podman.log"; then
  ok "the working lane kept the whole budget; the other took one CPU"
else
  bad "the budget was divided with a lane that runs no container"
  grep -o -- '--cpus [0-9]*' "$RUN/podman.log" | sort -u | sed 's/^/       /'
fi

# And the verdict is the worst of the two, whichever lane it came from.
review fails && rc=0 || rc=$?
if [ "$rc" -eq 1 ]; then
  ok "a finding in the lane off the CPU fails the command"
else
  bad "a failing review in a split run exited $rc, want 1"
  sed 's/^/       /' "$RUN/out"
fi

rm -rf "$GITSHIM"

# The targets that run a container must actually have tried to. Without this the
# loop above would also pass if every target silently did nothing.
if [ -s "$LOG" ]; then
  ok "container targets invoked podman ($(wc -l < "$LOG" | tr -d ' ') calls)"
else
  bad "no target invoked podman; the test above proved nothing"
fi

# And they must have invoked podman ONLY -- a second shim would have been
# created if anything else were reached, but assert the image name appears so we
# know it was a real run and not just `podman volume`.
if grep -q 'crunchtools/sdlc\|run --rm' "$LOG" 2>/dev/null; then
  ok "podman was asked to run the image"
else
  bad "podman was called but never asked to run the image"
fi

printf '\n== arguments for one check\n\n'

# `sdlc pytest tests/x.py` used to run the whole suite: the dispatcher read
# "$1" and dropped the rest without a word. Silently doing the most expensive
# possible thing is worse than refusing, so an argument that is not behind `--`
# is now an exit 2, and `--` on a tier is too.
args_case() {          # expect-rc target [args...]
  _want=$1; shift
  _what="$*"
  _got=0
  PATH="$SHIM" sh bin/sdlc "$@" >/dev/null 2>&1 || _got=$?
  if [ "$_got" -eq "$_want" ]; then
    ok "'$_what' exits $_got"
  else
    bad "'$_what' exits $_got, want $_want"
  fi
}

args_case 2 mypy tests/x.py
args_case 2 mypy --
args_case 2 push -- -x
args_case 2 commit -- -x
args_case 0 mypy -- -q

# Handed over in the ENVIRONMENT, not built into the argv: podman is told the
# variable's name and the kernel carries the value, so no word of it is ever a
# word of a command line here.
log_mark
PATH="$SHIM" sh bin/sdlc mypy -- --tb=short -n0 >/dev/null 2>&1 || true
log_since
if grep -q -- '-e SDLC_ARGS' "$RUN/podman.log" && ! grep -q -- '--tb=short' "$RUN/podman.log"
then
  ok "the check's arguments reach the container by name, not as argv words"
else
  bad "SDLC_ARGS was not passed, or its value leaked into the podman argv"
  grep -o -- '-e SDLC_[A-Z]*\|--tb=short' "$RUN/podman.log" | sort -u | sed 's/^/       /'
fi

# A tier clears it rather than refusing it, so an exported one cannot reach a
# tier's pytest by the back door.
log_mark
PATH="$SHIM" SDLC_ARGS="--lf" sh bin/sdlc push >/dev/null 2>&1 || true
log_since
if ! grep -q -- '-e SDLC_ARGS' "$RUN/podman.log"; then
  ok "an inherited SDLC_ARGS does not reach a tier"
else
  bad "a tier forwarded SDLC_ARGS from the environment"
fi

printf '\n== sdlc sarif\n\n'

# The check job names a HOST directory in SDLC_HOST_SARIF and the launcher turns
# it into a mount and SDLC_SARIF_DIR for the one target that writes SARIF. A
# `sdlc ci` runs the repo's own code (pytest, conftest) in the same image, so
# for any other target the path must be dropped, however it got into the
# environment.
args_case 2 sarif -- -x
args_case 2 sarif x
SARIF_HOST=$RUN/sarif-out
mkdir -p "$SARIF_HOST"
sarif_run() {          # target [args...]: the podman argv, SDLC_HOST_SARIF set
  log_mark
  PATH="$SHIM" SDLC_HOST_SARIF="$SARIF_HOST" sh bin/sdlc "$@" >/dev/null 2>&1 || true
  log_since
}
sarif_run sarif
if grep -q -- "-v $SARIF_HOST:/sarif:rw,z" "$RUN/podman.log" \
   && grep -q -- '-e SDLC_SARIF_DIR=/sarif' "$RUN/podman.log"; then
  ok "sarif mounts SDLC_HOST_SARIF at /sarif and says so"
else
  bad "sarif did not mount SDLC_HOST_SARIF: $(grep -c . "$RUN/podman.log") podman calls"
fi
if [ -s "$RUN/podman.log" ] && ! grep -q -- ':/cache' "$RUN/podman.log"; then
  ok "sarif gets no cache volume: every other target, the repo's code among them, writes it"
else
  bad "sarif was given the cache volume"
fi
# pytest and a repo's own `command` check are the targets that run repo code.
for target in ci push commit mypy pytest repo-command tiers codeql-baseline; do
  sarif_run "$target"
  if [ -s "$RUN/podman.log" ] && ! grep -q -- '/sarif\|SDLC_SARIF_DIR\|SDLC_HOST_SARIF' "$RUN/podman.log"; then
    ok "$target never gets the sarif mount, even when SDLC_HOST_SARIF is exported"
  else
    bad "$target was given the sarif mount"
  fi
done
log_mark
PATH="$SHIM" sh bin/sdlc sarif >/dev/null 2>&1 || true
log_since
if [ -s "$RUN/podman.log" ] && ! grep -q -- '/sarif\|SDLC_SARIF_DIR' "$RUN/podman.log"; then
  ok "with SDLC_HOST_SARIF unset nothing changes: no mount, no env"
else
  bad "sarif mounted something with SDLC_HOST_SARIF unset"
fi
# An empty plan is not a gate that could not run.
: > "$SHIM/sarif-empty"
log_mark
PATH="$SHIM" sh bin/sdlc sarif >/dev/null 2>&1 && rc=0 || rc=$?
log_since
rm -f "$SHIM/sarif-empty"
if [ "$rc" -eq 0 ] && ! grep -q 'tick-sarif' "$RUN/podman.log"; then
  ok "an empty sarif plan exits 0 and runs nothing"
else
  bad "an empty sarif plan exited $rc or ran a step"
fi
args_case 0 sarif

printf '\n== an image other than the pinned release\n\n'

# The inner loop runs a pull request's image. With no override, nothing about
# the argv may change: no pull flag, the pinned image. With one, the image is
# named on every run and a floating tag is pulled when newer.
pinned="quay.io/crunchtools/sdlc:$(tr -d ' \t\n\r' < IMAGE_TAG)"
last_run() { grep ' run --rm' "$RUN/podman.log" | tail -1; }

log_mark
PATH="$SHIM" sh bin/sdlc tiers > "$RUN/out" 2>&1 || true
log_since
if last_run | grep -q -- " $pinned tiers\$" && ! last_run | grep -q -- '--pull' \
   && ! grep -q 'NOT THE PINNED RELEASE' "$RUN/out"; then
  ok "no override: the pinned image, no pull flag, no banner"
else
  bad "no override changed the run: $(last_run)"
fi

log_mark
SDLC_IMAGE=main PATH="$SHIM" sh bin/sdlc tiers > "$RUN/out" 2>&1 || true
log_since
if last_run | grep -q -- '--pull=newer .* quay.io/crunchtools/sdlc:main tiers$' \
   && grep -q 'NOT THE PINNED RELEASE' "$RUN/out" && grep -q 'set by SDLC_IMAGE' "$RUN/out"; then
  ok "SDLC_IMAGE=main runs quay.io/crunchtools/sdlc:main, pulled when newer, and says so"
else
  bad "SDLC_IMAGE=main: $(last_run) / $(head -3 "$RUN/out")"
fi

log_mark
SDLC_IMAGE=localhost/sdlc:dev PATH="$SHIM" sh bin/sdlc tiers > "$RUN/out" 2>&1 || true
log_since
if last_run | grep -q -- ' localhost/sdlc:dev tiers$' && ! last_run | grep -q -- '--pull'; then
  ok "a local image is run as built, never pulled"
else
  bad "SDLC_IMAGE=localhost/...: $(last_run)"
fi

# The mount source is where the repo is on the machine podman runs on:
# SDLC_HOST_REPO when `sdlc event` set it (a nested container mounts host
# paths), the repo's own path when it is not.
log_mark
SDLC_HOST_REPO=/host/ws PATH="$SHIM" sh bin/sdlc tiers > "$RUN/out" 2>&1 || true
log_since
if last_run | grep -q -- ' -v /host/ws:/repo:ro,z ' \
   && last_run | grep -q -- ' -e SDLC_HOST_REPO=/host/ws '; then
  ok "SDLC_HOST_REPO is the mount source and is handed on"
else
  bad "SDLC_HOST_REPO was not the mount source: $(last_run)"
fi

log_mark
env -u SDLC_HOST_REPO PATH="$SHIM" sh bin/sdlc tiers > "$RUN/out" 2>&1 || true
log_since
if last_run | grep -q -- " -v $PWD:/repo:ro,z " \
   && last_run | grep -q -- " -e SDLC_HOST_REPO=$PWD "; then
  ok "no SDLC_HOST_REPO: the repo's own path is the mount source"
else
  bad "no SDLC_HOST_REPO did not fall back to the repo: $(last_run)"
fi

rc=0
SDLC_IMAGE='main;touch' PATH="$SHIM" sh bin/sdlc tiers > "$RUN/out" 2>&1 || rc=$?
if [ "$rc" -eq 2 ]; then
  ok "a bare SDLC_IMAGE that is not a tag is refused (exit 2)"
else
  bad "SDLC_IMAGE='main;touch' exited $rc"
fi

CREPO=$(mktemp -d)
git -C "$CREPO" init -q
printf '[project]\nname = "x"\n\n[tool.sdlc]\nimage = "0.8.0"\n' > "$CREPO/pyproject.toml"
log_mark
(cd "$CREPO" && CI='' GITHUB_ACTIONS='' PATH="$SHIM" sh "$OLDPWD/bin/sdlc" tiers) > "$RUN/out" 2>&1 || true
log_since
if last_run | grep -q -- 'SDLC_CONFIG_IMAGE .*quay.io/crunchtools/sdlc:0.8.0 tiers$' \
   && grep -q 'set by \[tool.sdlc\] image in pyproject.toml' "$RUN/out"; then
  ok "[tool.sdlc] image = \"0.8.0\" runs that tag and tells the image what it read"
else
  bad "[tool.sdlc] image: $(last_run) / $(head -4 "$RUN/out")"
fi
log_mark
(cd "$CREPO" && CI='' GITHUB_ACTIONS='' SDLC_IMAGE=main PATH="$SHIM" sh "$OLDPWD/bin/sdlc" tiers) > "$RUN/out" 2>&1 || true
log_since
if last_run | grep -q -- 'quay.io/crunchtools/sdlc:main tiers$'; then
  ok "SDLC_IMAGE beats [tool.sdlc] image"
else
  bad "SDLC_IMAGE did not beat the repo's image: $(last_run)"
fi
# The image is the judge, so a pull request must not pick it: CI and `sdlc ci`
# refuse the repo's key outright. The planner cannot hold this line, because
# it runs inside whichever image was chosen.
for how in 'CI=true' 'GITHUB_ACTIONS=true' 'ci'; do
  rc=0
  case "$how" in
    ci) (cd "$CREPO" && CI='' GITHUB_ACTIONS='' PATH="$SHIM" sh "$OLDPWD/bin/sdlc" ci) > "$RUN/out" 2>&1 || rc=$? ;;
    *)  (cd "$CREPO" && CI='' GITHUB_ACTIONS='' env "$how" PATH="$SHIM" sh "$OLDPWD/bin/sdlc" tiers) > "$RUN/out" 2>&1 || rc=$? ;;
  esac
  if [ "$rc" -eq 2 ] && grep -q 'cannot choose the image that judges it' "$RUN/out"; then
    ok "[tool.sdlc] image is refused under $how (exit 2)"
  else
    bad "[tool.sdlc] image under $how exited $rc"
  fi
done
printf '[tool.sdlc]\nimage = "../../evil"\n' > "$CREPO/sdlc.toml"
rm "$CREPO/pyproject.toml"
rc=0
(cd "$CREPO" && CI='' GITHUB_ACTIONS='' PATH="$SHIM" sh "$OLDPWD/bin/sdlc" tiers) > "$RUN/out" 2>&1 || rc=$?
if [ "$rc" -eq 2 ] && grep -q 'must be a tag such as' "$RUN/out"; then
  ok "a repo's image that is not a plain tag is refused (exit 2)"
else
  bad "[tool.sdlc] image = ../../evil exited $rc: $(tail -2 "$RUN/out")"
fi
rm -rf "$CREPO"

printf '\n== the floating launcher, from the image (bin/sdlc-bootstrap)\n\n'

# A repo with no `rev:` runs the launcher the image prints. The bootstrap is the
# whole of what such a repo carries, so it is held to the same host contract:
# this PATH has podman and POSIX utilities and nothing else.
# It verifies each digest's signature before it runs anything from it, and
# runs by that digest (tests/test_bootstrap.sh); this fake podman says every
# digest is signed. The cache of verified digests is this test's own.
boot() { PATH="$SHIM" XDG_CACHE_HOME="$RUN/cache" sh "$PWD/bin/sdlc-bootstrap" "$@"; }
PINNED=quay.io/crunchtools/sdlc@sha256:$DIG64

log_mark
boot tiers > "$RUN/out" 2>&1 || true
log_since
if grep -q -- " verify --key /sdlc.pub --insecure-ignore-tlog=true $PINNED\$" "$RUN/podman.log" \
   && ! grep -q -- ' verify --key /fleet.pub ' "$RUN/podman.log" \
   && grep -q -- "--security-opt=no-new-privileges --pull=never -- $PINNED launcher $PINNED\$" "$RUN/podman.log" \
   && last_run | grep -q -- " $PINNED tiers\$" && ! last_run | grep -q -- '--pull' \
   && ! grep -q 'NOT THE PINNED RELEASE' "$RUN/out"; then
  ok "no SDLC_IMAGE: :latest is verified by sdlc's key and runs by its digest, no banner"
else
  bad "bootstrap on :latest: $(last_run) / $(head -3 "$RUN/out")"
fi

log_mark
rc=0
SDLC_IMAGE=main boot tiers > "$RUN/out" 2>&1 || rc=$?
log_since
if [ "$rc" -eq 2 ] && ! grep -q -- ' launcher \| verify ' "$RUN/podman.log" \
   && grep -q 'SDLC_IMAGE=main: :main is no longer published' "$RUN/out"; then
  ok "SDLC_IMAGE=main is a 2: :main is retired, nothing is verified or run"
else
  bad "bootstrap on main exited $rc: $(head -3 "$RUN/out")"
fi

# A digest signed by the fleet key alone (a release up to 0.15.1): under the
# same PATH, the launcher asks sdlc's key, then the fleet key, which vouches
# for it, and runs it. A release such as :latest never asks the fleet key, and
# refusing it is a 2.
: > "$SHIM/unsigned-sdlc"
log_mark
rm -rf "$RUN/cache"
SDLC_IMAGE="@${PINNED#*@}" boot tiers > "$RUN/out" 2>&1 || true
log_since
if grep -q -- ' verify --key /sdlc.pub ' "$RUN/podman.log" \
   && grep -q -- " verify --key /fleet.pub --insecure-ignore-tlog=true $PINNED\$" "$RUN/podman.log" \
   && last_run | grep -q -- " $PINNED tiers\$"; then
  ok "a digest signed by the fleet key alone verifies with podman and POSIX sh"
else
  bad "fleet-signed digest: $(last_run) / $(head -3 "$RUN/out")"
fi
log_mark
rm -rf "$RUN/cache"
rc=0
boot tiers > "$RUN/out" 2>&1 || rc=$?
log_since
if [ "$rc" -eq 2 ] && ! grep -q -- ' verify --key /fleet.pub ' "$RUN/podman.log" \
   && grep -q "could not be verified as signed by sdlc's key\$" "$RUN/out"; then
  ok ":latest signed by the fleet key alone is a 2"
else
  bad "fleet-signed :latest exited $rc: $(tail -1 "$RUN/out")"
fi
rm -f "$SHIM/unsigned-sdlc"
rm -rf "$RUN/cache"

# What the bootstrap runs is what it pulls, so it pulls from one repository:
# quay.io/crunchtools/sdlc at latest, a release or a digest.
D64=0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
for good in "0.9.0:$PINNED" \
            "@sha256:$D64:quay.io/crunchtools/sdlc@sha256:$D64" \
            "quay.io/crunchtools/sdlc@sha256:$D64:quay.io/crunchtools/sdlc@sha256:$D64"; do
  case "$good" in
    @sha256:*|quay.io/crunchtools/sdlc@*) value=${good%:quay.io/*}; want=${good#"$value":} ;;
    *) value=${good%%:quay.io/*}; want=${good#"$value":} ;;
  esac
  log_mark
  SDLC_IMAGE=$value boot tiers > "$RUN/out" 2>&1 || true
  log_since
  if grep -q -- "-- $want launcher $want\$" "$RUN/podman.log" && last_run | grep -q -- " $want tiers\$"; then
    ok "SDLC_IMAGE=$value pulls and runs $want"
  else
    bad "SDLC_IMAGE=$value: $(last_run) / $(tail -1 "$RUN/out")"
  fi
done
for bad_ in localhost/sdlc:dev quay.io/evil/sdlc:latest quay.io/crunchtools/sdlcx:latest \
            1.2 v1.2.3 1.2.3.4 1..3 @sha256:abc "@sha256:$(printf '%s' "$D64" | tr a G)" \
            'main;id' '--privileged' quay.io/crunchtools/sdlc \
            quay.io/crunchtools/sdlc1.2.3 quay.io/crunchtools/sdlcmain; do
  log_mark
  rc=0
  SDLC_IMAGE=$bad_ boot tiers > "$RUN/out" 2>&1 || rc=$?
  log_since
  if [ "$rc" -eq 2 ] && grep -q 'is not latest, X.Y.Z or @sha256' "$RUN/out" \
     && ! [ -s "$RUN/podman.log" ]; then
    ok "SDLC_IMAGE='$bad_' is refused (exit 2) before podman runs"
  else
    bad "SDLC_IMAGE='$bad_' exited $rc"
  fi
done

# Nothing printed must never become nothing run and exit 0.
for case_ in fail empty; do
  printf '%s\n' "$case_" > "$SHIM/launchcase"
  rc=0
  boot tiers > "$RUN/out" 2>&1 || rc=$?
  if [ "$rc" -eq 2 ]; then
    ok "an image that cannot print its launcher ($case_) is a 2"
  else
    bad "launcher $case_: bootstrap exited $rc"
  fi
done
rm -f "$SHIM/launchcase"

# The launcher's verdict is the bootstrap's: a 1 stays a 1.
rc=0
rm -f "$SHIM/must-not-run"
boot lanes-keeps-going > "$RUN/out" 2>&1 || rc=$?
if [ "$rc" -eq 1 ] && grep -q 'RAN rc-one' "$RUN/out"; then
  ok "the launcher's exit code comes back through the bootstrap"
else
  bad "a failing check through the bootstrap exited $rc"
fi

# Floating, the launcher needs no clone of this repo: no IMAGE_TAG beside it.
FLOAT=$(mktemp -d)
sed "s|^LAUNCHED_FROM=\$|LAUNCHED_FROM='quay.io/crunchtools/sdlc:latest'|" bin/sdlc > "$FLOAT/sdlc"
log_mark
PATH="$SHIM" sh "$FLOAT/sdlc" tiers > "$RUN/out" 2>&1 || true
log_since
if last_run | grep -q -- ' quay.io/crunchtools/sdlc:latest tiers$'; then
  ok "a printed launcher runs with no IMAGE_TAG and no clone"
else
  bad "printed launcher alone: $(last_run) / $(head -2 "$RUN/out")"
fi
rm -rf "$FLOAT"

# A converted repo carries the bootstrap as .sdlc/bin/sdlc, and its hooks start
# that file -- a script in the repo, which is what XII's host contract lets a
# `system` hook run -- and nothing else. CI runs sdlc-bootstrap's `event` on the
# runner's podman.
if grep -q '^        entry: \.sdlc/bin/sdlc commit$' examples/pre-commit-floating.yaml \
   && grep -q '^        entry: \.sdlc/bin/sdlc push$' examples/pre-commit-floating.yaml \
   && grep -q '^    steps: &event$' examples/ci.yml \
   && grep -Eq '^          quay\.io/crunchtools/sdlc-bootstrap@sha256:[0-9a-f]{64} event$' examples/ci.yml; then
  ok "the floating hooks run .sdlc/bin/sdlc, and the fleet file runs sdlc-bootstrap's event by digest"
else
  bad "examples/ do not run .sdlc/bin/sdlc as the hooks, or sdlc-bootstrap's event by digest as CI"
fi

# container-scan runs the gate's own image as a host step, and only the
# launcher knows which image that is: the plan names it `@sdlc-image`.
log_mark
SDLC_IMAGE=main PATH="$SHIM" sh bin/sdlc gate-word >/dev/null 2>&1 || true
log_since
if grep -q -- '--cap-drop=all .* quay.io/crunchtools/sdlc:main scan-rootfs$' "$RUN/podman.log" \
   && ! grep -q '@sdlc-image' "$RUN/podman.log"; then
  ok "a host step's @sdlc-image is the image this run is on"
else
  bad "@sdlc-image was not replaced: $(grep scan-rootfs "$RUN/podman.log" | tail -1)"
fi

printf '\n== what the containers are given\n\n'

# The worktree is the developer's, so its __pycache__ is the laptop's. Every
# container that mounts it must keep its bytecode somewhere else, or a module
# compiled on the host decides a verdict in here -- four of the five pushes on
# trentina#706. tests/test_pycache_prefix.py tests the property; this asserts
# the env var reaches every such container.
# A systemd service is the exception that proves it: PID 1 is the image's, and
# what runs the repo's code is each `exec`, so the execs are what carry it.
mounts=$(grep ':/repo:' "$LOG" 2>/dev/null | grep -vc -- '--systemd=always' || true)
prefixed=$(grep ':/repo:' "$LOG" 2>/dev/null | grep -v -- '--systemd=always' \
           | grep -c 'PYTHONPYCACHEPREFIX=/tmp/pycache' || true)
execs=$(grep -c ' exec -w ' "$LOG" 2>/dev/null || true)
if [ "${execs:-0}" -gt 0 ] \
   && [ "$(grep ' exec -w ' "$LOG" | grep -c 'PYTHONPYCACHEPREFIX=/tmp/pycache')" = "$execs" ]; then
  ok "all $execs exec(s) into a systemd service got their own bytecode cache"
else
  bad "an exec into a systemd service did not set PYTHONPYCACHEPREFIX"
fi
if [ "${mounts:-0}" -gt 0 ] && [ "$prefixed" = "$mounts" ]; then
  ok "all $mounts container(s) mounting the worktree got their own bytecode cache"
else
  bad "$prefixed of ${mounts:-0} containers mounting the worktree set PYTHONPYCACHEPREFIX"
fi

# And none of them sees the clone's own `.git`, which may hold a credential: each
# container given the checkout is given a git directory made for the run over it
# (a3039). SDRUN's fixed plan lines are this file's own and name no such mount.
# Nor does a run at /host/ws when this file runs in a linked worktree: where the
# clone is there is not known, and the worktree's `.git` is a file with only a path.
pathonly='^$'
[ ! -f .git ] || pathonly=' -v /host/ws:/repo:'
bare=$(grep -- ' -v [^ ]*:/repo:r[ow],z ' "$LOG" | grep -v -- '--systemd=always' \
       | grep -v -- "$pathonly" \
       | grep -v -- '/sdlc/view-[^ ]*:\(/repo/.git\|/run/sdlc/git\):ro,z ' || true)
raw=$(grep -- '/.git:\(/repo/.git\|/run/sdlc/git\):' "$LOG" || true)
if [ -z "$bare" ] && [ -z "$raw" ]; then
  ok "no container was given the clone's own git directory"
else
  bad "a container can read the clone's own .git: $(printf '%s\n' "$bare" "$raw" | grep . | head -2)"
fi

# A gate runs the repo's own code, so its containers get no capabilities and no
# way to acquire one. Asserted over every `run` the launcher itself builds --
# `podman volume` lines and a repo's own host steps are not it.
runs=$(grep -c 'run --rm' "$LOG" 2>/dev/null || true)
locked=$(grep 'run --rm' "$LOG" 2>/dev/null \
  | grep 'cap-drop=all' | grep -c 'no-new-privileges' || true)
if [ "${runs:-0}" -gt 0 ] && [ "$locked" = "$runs" ]; then
  ok "all $runs gate container(s) ran with no capabilities"
else
  bad "$locked of ${runs:-0} gate containers dropped capabilities"
fi

printf '\n== gatehouse: only a crunchtools GitHub push is reviewed\n\n'

# Gatehouse sends the diff to an external model, so at the push tier it runs
# only when the remote is a crunchtools repo on GitHub. The functions are lifted
# out of bin/sdlc and run with a shell function standing in for git, which is
# how the remote lookup is pinned without a remote.
GH_FUNCS="$RUN/gh-funcs.sh"
sed -n '/^gatehouse_remote_url()/,/^t_gatehouse()/p' bin/sdlc | sed '$d' > "$GH_FUNCS"
# A seat runs this with its own gateway set; every check below sets it itself.
unset TRENTINA_GIT_URL

matches() {            # URL -> 0 when it is a crunchtools GitHub repo
  sh -c '. "$1"; is_crunchtools_github "$2"' sh "$GH_FUNCS" "$1"
}
for url in \
  https://github.com/crunchtools/sdlc \
  https://github.com/crunchtools/sdlc.git \
  https://github.com/CrunchTools/sdlc \
  https://user:token@github.com/crunchtools/sdlc \
  git@github.com:crunchtools/sdlc \
  git@github.com:crunchtools/sdlc.git \
  ssh://git@github.com/crunchtools/sdlc \
  http://trentina:8019/proxy/git/github/crunchtools/developer \
  https://trentina.crunchtools.com/proxy/git/github/crunchtools/josui \
  HTTPS://GITHUB.COM/crunchtools/x \
  https://github.com/crunchtools/x/ \
  https://github.com/crunchtools/x.git/ \
  https://Trentina.CrunchTools.com/proxy/git/github/crunchtools/x
do
  if matches "$url"; then ok "crunchtools: $url"; else bad "not matched, should be: $url"; fi
done
for url in \
  git@gitlab.cee.redhat.com:foo/bar \
  https://gitlab.com/redhat/hummingbird/containers.git \
  ssh://breetai/~/Projects/MarketLens \
  https://github.com/someoneelse/x \
  https://github.com/crunchtools-fork/x \
  https://github.com/crunchtools/x/y \
  https://github.com/crunchtools \
  https://github.com@evil.example/crunchtools/x \
  http://trentina:8019/proxy/git/gitlab/crunchtools/x \
  https://attacker.example/proxy/git/github/crunchtools/x \
  http://trentina.evil.example:8019/proxy/git/github/crunchtools/x \
  https://trentina.crunchtools.com/x/proxy/git/github/crunchtools/y \
  git@github.com:someoneelse/crunchtools \
  'https://evil.example#@github.com/crunchtools/x' \
  'http://evil.example?@trentina/proxy/git/github/crunchtools/x' \
  'http://trentina:8019/proxy/git/github/crunchtools/..%2fother%2fx' \
  https://github.com/crunchtools/.. \
  https://github.com/crunchtools/. \
  'https://github.com/crunchtools/x%2fy' \
  https://github.com:evil/crunchtools/x \
  'https://trentina:80x/proxy/git/github/crunchtools/x' \
  https://user@evil.example@github.com/crunchtools/x \
  'https://github.com/crunchtools/x\y' \
  'https://github.com/crunchtools/x y' \
  https://github.com/crunchtools/x// \
  https://github.com/crunchtools/.git \
  git@evil.example:crunchtools/x \
  git@github.com:/crunchtools/x \
  http://github.com/crunchtools/x
do
  if matches "$url"; then bad "matched, should not be: $url"; else ok "not crunchtools: $url"; fi
done
# A seat's origin is its own gateway by address (TRENTINA_GIT_URL), not by
# name; only that exact prefix is trusted, and only when it is itself plain.
gw_matches() {         # GATEWAY URL -> 0 when URL is crunchtools under GATEWAY
  TRENTINA_GIT_URL=$1 sh -c '. "$1"; is_crunchtools_github "$2"' sh "$GH_FUNCS" "$2"
}
GW=http://192.0.2.55:8019/proxy/git
for url in \
  $GW/github/crunchtools/sdlc \
  $GW/github/crunchtools/sdlc.git \
  $GW/github/CrunchTools/x/
do
  if gw_matches "$GW" "$url"; then ok "seat gateway: $url"; else bad "not matched, should be: $url"; fi
  if gw_matches "$GW/" "$url"; then ok "seat gateway with a trailing slash: $url"; else bad "trailing slash broke: $url"; fi
done
for url in \
  $GW/github/someoneelse/x \
  $GW/gitlab/crunchtools/x \
  $GW/github/crunchtools/x/y \
  $GW/github/crunchtools/.. \
  'http://192.0.2.55:8019/proxy/git/github/crunchtools/..%2fx' \
  http://192.0.2.55:80/proxy/git/github/crunchtools/x \
  http://192.0.2.56:8019/proxy/git/github/crunchtools/x \
  http://192.0.2.55:8019/proxy/gitx/github/crunchtools/x \
  https://192.0.2.55:8019/proxy/git/github/crunchtools/x \
  http://user@192.0.2.55:8019/proxy/git/github/crunchtools/x
do
  if gw_matches "$GW" "$url"; then bad "matched, should not be: $url"; else ok "not under the seat gateway: $url"; fi
done
if matches $GW/github/crunchtools/x; then bad "a gateway address matched with no TRENTINA_GIT_URL"; else ok "no TRENTINA_GIT_URL: a gateway address is not trusted"; fi
for gw in 'http://evil.example@192.0.2.55:8019/proxy/git' 'ftp://192.0.2.55/proxy/git' \
          'http:///proxy/git' 'http://192.0.2.55:8019/proxy/git?x' "http://192.0.2.55:8019/p q"
do
  if gw_matches "$gw" "$gw/github/crunchtools/x"; then bad "a malformed TRENTINA_GIT_URL was trusted: $gw"; else ok "malformed TRENTINA_GIT_URL not trusted: $gw"; fi
done

NL='
'
for url in "https://github.com/crunchtools/x${NL}" "https://evil.example/${NL}https://github.com/crunchtools/x" \
           "https://github.com/crunchtools/x$(printf '\t')"
do
  if matches "$url"; then bad "matched with a newline or tab in it"; else ok "not crunchtools: URL with an embedded newline or tab"; fi
done

# The decision, with git faked: $GH_UPSTREAM is the branch's remote, and a
# remote named in $GH_REMOTES resolves to its URL.
decide() {             # [TIER] -> exit status; output in $RUN/gh-out
  SDLC_TIER=${1:-} sh -c '
    . "$1"; ME=sdlc
    git() {
      case "$*" in
        "symbolic-ref --quiet --short HEAD") echo topic ;;
        "config --get branch.topic.remote") [ -z "$GH_UPSTREAM" ] || echo "$GH_UPSTREAM" ;;
        "remote get-url --push origin") [ -z "$GH_ORIGIN" ] || echo "$GH_ORIGIN" ;;
        "remote get-url --push fork")   [ -z "$GH_FORK" ] || echo "$GH_FORK" ;;
        *) return 1 ;;
      esac
    }
    gatehouse_skipped
  ' sh "$GH_FUNCS" > "$RUN/gh-out" 2>&1
}

unset PRE_COMMIT_REMOTE_URL PRE_COMMIT_REMOTE_NAME GH_UPSTREAM GH_ORIGIN GH_FORK
export GH_UPSTREAM GH_ORIGIN GH_FORK

PRE_COMMIT_REMOTE_URL=https://github.com/crunchtools/x decide push && rc=0 || rc=$?
if [ "$rc" -ne 0 ]; then ok "a crunchtools remote is reviewed at the push tier"; else bad "crunchtools push was skipped"; fi

PRE_COMMIT_REMOTE_URL=https://u:pw@gitlab.com/redhat/x.git decide push && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && grep -q 'GATEHOUSE SKIPPED' "$RUN/gh-out" \
   && grep -q 'https://\*\*\*@gitlab.com/redhat/x.git' "$RUN/gh-out" && ! grep -q 'pw' "$RUN/gh-out"; then
  ok "another remote is skipped, loudly, with its credentials stripped"
else
  bad "a non-crunchtools push was not skipped loudly (rc=$rc)"; sed 's/^/       /' "$RUN/gh-out"
fi

export TRENTINA_GIT_URL=http://192.0.2.55:8019/proxy/git
GH_ORIGIN=http://192.0.2.55:8019/proxy/git/github/crunchtools/sdlc decide push && rc=0 || rc=$?
unset TRENTINA_GIT_URL
# 1 with nothing printed is the guard's one "run Gatehouse" answer; an error
# would print, or exit with something else.
if [ "$rc" -eq 1 ] && [ ! -s "$RUN/gh-out" ]; then
  ok "a seat push through its gateway's git proxy is reviewed"
else
  bad "a seat push through the git proxy was skipped (rc=$rc)"; sed 's/^/       /' "$RUN/gh-out"
fi

# Every tier is guarded, a hand run included.
unset SDLC_GATEHOUSE_ANY_REMOTE
GH_ORIGIN=git@gitlab.cee.redhat.com:foo/bar decide && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && grep -q 'GATEHOUSE SKIPPED' "$RUN/gh-out"; then
  ok "a hand run against a non-crunchtools remote skips, loudly"
else
  bad "a hand run was not skipped (rc=$rc)"
fi
GH_ORIGIN=https://github.com/crunchtools/x decide && rc=0 || rc=$?
if [ "$rc" -ne 0 ]; then ok "a hand run against crunchtools runs"; else bad "a hand run against crunchtools was skipped"; fi
for tier in commit pre-commit gatehouse; do
  GH_ORIGIN=git@gitlab.com:a/b decide "$tier" && rc=0 || rc=$?
  if [ "$rc" -eq 0 ]; then ok "tier $tier is guarded too"; else bad "tier $tier was not guarded"; fi
done

PRE_COMMIT_REMOTE_URL=https://github.com/crunchtools/x GH_ORIGIN=git@gitlab.com:a/b decide && rc=0 || rc=$?
if [ "$rc" -ne 0 ]; then ok "PRE_COMMIT_REMOTE_URL wins over origin (crunchtools)"; else bad "origin beat PRE_COMMIT_REMOTE_URL"; fi
PRE_COMMIT_REMOTE_URL=git@gitlab.com:a/b GH_ORIGIN=https://github.com/crunchtools/x decide && rc=0 || rc=$?
if [ "$rc" -eq 0 ]; then ok "PRE_COMMIT_REMOTE_URL wins over origin (other)"; else bad "origin beat PRE_COMMIT_REMOTE_URL"; fi

# The override: exactly 1, loud, never anything else.
SDLC_GATEHOUSE_ANY_REMOTE=1 GH_ORIGIN=git@gitlab.com:a/b decide && rc=0 || rc=$?
if [ "$rc" -ne 0 ] && grep -q 'GATEHOUSE GUARD OVERRIDDEN' "$RUN/gh-out"; then
  ok "SDLC_GATEHOUSE_ANY_REMOTE=1 runs it, loudly"
else
  bad "the override did not apply loudly (rc=$rc)"
fi
for v in 0 true yes 11 ' 1' ''; do
  SDLC_GATEHOUSE_ANY_REMOTE=$v GH_ORIGIN=git@gitlab.com:a/b decide && rc=0 || rc=$?
  if [ "$rc" -eq 0 ]; then ok "SDLC_GATEHOUSE_ANY_REMOTE='$v' is not the override"; else bad "override accepted '$v'"; fi
done

# By hand: no pre-commit variables, so the upstream remote, then origin.
GH_UPSTREAM=fork GH_FORK=git@github.com:crunchtools/x decide push && rc=0 || rc=$?
if [ "$rc" -ne 0 ]; then ok "no URL given: the branch's upstream remote decides"; else bad "upstream remote was not used"; fi

GH_UPSTREAM=fork GH_FORK=git@gitlab.com:a/b GH_ORIGIN=https://github.com/crunchtools/x decide push && rc=0 || rc=$?
if [ "$rc" -eq 0 ]; then ok "the upstream remote wins over origin"; else bad "origin was used over the upstream"; fi

GH_ORIGIN=https://github.com/crunchtools/x decide push && rc=0 || rc=$?
if [ "$rc" -ne 0 ]; then ok "no upstream: origin decides"; else bad "origin was not used"; fi

PRE_COMMIT_REMOTE_NAME=fork GH_FORK=https://gitlab.com/a/b decide push && rc=0 || rc=$?
if [ "$rc" -eq 0 ]; then ok "pre-commit's remote name is looked up when its URL is absent"; else bad "remote name ignored"; fi

decide push && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && grep -q 'GATEHOUSE SKIPPED: no remote URL' "$RUN/gh-out"; then
  ok "no URL anywhere is a loud skip, not a failure"
else
  bad "no remote found did not skip loudly (rc=$rc)"; sed 's/^/       /' "$RUN/gh-out"
fi

printf '\n== no-new-privileges, and no AppArmor profile, on every run\n\n'

# AppArmor hosts get no-new-privileges dropped (it blocks the profile
# transition) and no apparmor= option at all; elsewhere it stays on. Four sites
# build a run: a gate (rc-five), host-up (up-stays), host-systemd (sd-pass), and
# a plain host step (gate-word).
nnp_sites() {            # on|off
  _mode=$1
  for _t in rc-five up-stays sd-pass gate-word; do
    log_mark
    PATH="$SHIM" sh bin/sdlc "$_t" >/dev/null 2>&1 || true
    log_since
    _run=$(grep -E '(^| )run ' "$RUN/podman.log" | grep -- '--cap-drop=all' | head -1)
    if [ -z "$_run" ]; then
      bad "AppArmor $_mode: $_t made no locked-down run"
    elif grep -q 'apparmor=' "$RUN/podman.log"; then
      bad "AppArmor $_mode: $_t passed an apparmor= option"
    elif [ "$_mode" = on ]; then
      case "$_run" in
        *no-new-privileges*) bad "AppArmor on: $_t still passed no-new-privileges" ;;
        *) ok "AppArmor on: $_t runs with --cap-drop=all, no no-new-privileges, no apparmor=" ;;
      esac
    else
      case "$_run" in
        *--security-opt=no-new-privileges*) ok "AppArmor off: $_t runs with --cap-drop=all and no-new-privileges, no apparmor=" ;;
        *) bad "AppArmor off: $_t lost no-new-privileges" ;;
      esac
    fi
  done
}
printf 'true\n' > "$SHIM/apparmor"
nnp_sites on
rm -f "$SHIM/apparmor"
nnp_sites off

printf '\n== lifecycle commands: one step at a time, each with its own credentials\n\n'

# The image plans a command's steps and the credentials each declares
# (`life-plan`), and names the machine's credential files (`life-mounts`); the
# launcher runs each step in a container of its own, mounting read-only at
# /run/secrets/<name> only what that step declared and the machine has, never
# in the environment or an argv.
LIFE_CFG="$RUN/xdg"
LIFE_SECRETS="$RUN/secrets"
mkdir -p "$LIFE_CFG/sdlc" "$LIFE_SECRETS"
printf 'life-token-value\n' > "$LIFE_SECRETS/github"
printf 'desk-token-value\n' > "$LIFE_SECRETS/desk"
printf '[desk]\nurl = "https://desk.example.org"\n' > "$LIFE_CFG/sdlc/hosts.toml"
chmod 600 "$LIFE_CFG/sdlc/hosts.toml"
life() { PATH="$SHIM" XDG_CONFIG_HOME="$LIFE_CFG" sh bin/sdlc "$@" > "$RUN/out" 2>&1; }
step_run() { grep -- " life release --step $1 " "$RUN/podman.log" || :; }

printf 'github\t%s\ndesk\t%s\nrt\t%s\n' "$LIFE_SECRETS/github" "$LIFE_SECRETS/desk" "$LIFE_SECRETS/rt" \
  > "$SHIM/life-mounts"
printf 'lease\tdesk\ncheck\t\nmerge\tgithub,rt\n' > "$SHIM/life-plan"
log_mark
life release --until merge && rc=0 || rc=$?
log_since
_ask=$(grep -- ' life-mounts release$' "$RUN/podman.log" || :)
case "$rc:$_ask" in
  0:*"-v $LIFE_CFG/sdlc/hosts.toml:/run/sdlc/hosts.toml:ro,z "*) ok "the image is asked which credentials the machine has, with the hosts file read-only" ;;
  *) bad "release did not ask life-mounts (exit $rc): $_ask" ;;
esac
if grep -q -- ' life-plan release --until merge$' "$RUN/podman.log"; then
  ok "the image plans the command's steps from the person's own arguments"
else
  bad "release was not planned: $(cat "$RUN/podman.log")"
fi
_lease=$(step_run lease); _check=$(step_run check); _merge=$(step_run merge)
case "$_lease" in
  *"-v $LIFE_SECRETS/desk:/run/secrets/desk:ro,z "*" life release --step lease --run "*" --until merge") ;;
  *) _lease="BAD $_lease" ;;
esac
case "$_lease" in
  "BAD "*|*/run/secrets/github*) bad "the lease step does not have desk, and desk alone: $_lease" ;;
  *) ok "a step's declared credential is mounted read-only at /run/secrets/<name>, and no other" ;;
esac
case "$_check" in
  "") bad "the check step did not run: $(cat "$RUN/podman.log")" ;;
  */run/secrets/*) bad "a step that declares no credential was given one: $_check" ;;
  *) ok "a step that declares no credential has no /run/secrets mount at all" ;;
esac
case "$_merge" in
  *"/run/secrets/github:ro,z "*) ok "a step declaring two credentials gets each one the machine has" ;;
  *) bad "the merge step does not have github: $_merge" ;;
esac
case "$_merge" in
  *"/run/secrets/rt"*) bad "a declared credential with no file behind it was mounted: $_merge" ;;
  *) ok "a declared credential with no file behind it is not mounted" ;;
esac
case "$_lease" in
  *":/run/sdlc/journal:rw,z "*" --step lease --run "*) ok "every step shares the run's journal directory and name" ;;
  *) bad "the journal directory or the run's name is missing: $_lease" ;;
esac
if [ -d "$(git rev-parse --git-path sdlc/life)" ]; then
  ok "the journal directory is made under the git directory"
else
  bad "no <git-dir>/sdlc/life after a lifecycle command"
fi
if grep -q 'life-token-value\|desk-token-value' "$RUN/podman.log"; then
  bad "a credential's value reached podman's argv"
else
  ok "no credential's value is ever in podman's argv"
fi

# Whether an agent runs it is the one name a step container is told by
# environment, so release can refuse an agent with no --item; it is no credential.
log_mark
JOSUI_NAME="Example Seat" life release --until merge || :
log_since
case "$(step_run lease)" in
  *" -e JOSUI_NAME "*) ok "a step is told JOSUI_NAME, by name, when the launcher has one" ;;
  *) bad "a step was not told JOSUI_NAME: $(step_run lease)" ;;
esac
log_mark
(unset JOSUI_NAME; life release --until merge) || :
log_since
case "$(step_run lease)" in
  *JOSUI_NAME*) bad "a step was told JOSUI_NAME the launcher does not have: $(step_run lease)" ;;
  *) ok "a step is told no JOSUI_NAME when the launcher has none" ;;
esac

# The first step that does not exit 0 ends the command with its status; a
# container that ended any other way (killed: 137, 143) is a 2.
for case_ in 1:1 2:2 137:2 143:2; do
  got=${case_%:*}; want=${case_#*:}
  printf '%s\n' "$got" > "$SHIM/life-rc-check"
  log_mark
  life release && rc=0 || rc=$?
  log_since
  if [ "$rc" -eq "$want" ] && [ -z "$(step_run merge)" ]; then
    ok "a step's exit $got is the command's $want, and no later step runs"
  else
    bad "a step's exit $got gave $rc (want $want), or a later step ran"
  fi
done
rm -f "$SHIM/life-rc-check"

for case_ in 'colon:github	/tmp/a:b' 'comma:github	/tmp/a,ro' 'dotdot:github	/tmp/../etc/shadow' \
             'relative:github	tmp/x' 'unknown:aws	/tmp/x'; do
  name=${case_%%:*}; printf '%s\n' "${case_#*:}" > "$SHIM/life-mounts"
  log_mark
  life release && rc=0 || rc=$?
  log_since
  if [ "$rc" -eq 2 ] && ! grep -q -- ' life release' "$RUN/podman.log"; then
    ok "a $name credential line is refused (exit 2) before any step runs"
  else
    bad "a $name credential line was not refused before running (exit $rc)"
  fi
done
: > "$SHIM/life-mounts"

for case_ in 'step:Bad Step	' 'name:pr	aws' 'none:'; do
  name=${case_%%:*}; printf '%s\n' "${case_#*:}" > "$SHIM/life-plan"
  log_mark
  life release && rc=0 || rc=$?
  log_since
  if [ "$rc" -eq 2 ] && ! grep -q -- ' life release --step' "$RUN/podman.log"; then
    ok "a plan with a bad $name is refused (exit 2) before any step runs"
  else
    bad "a plan with a bad $name was not refused before running (exit $rc)"
  fi
done
rm -f "$SHIM/life-plan"

for word in --step --step=merge --run --plan; do
  log_mark
  life release "$word" merge && rc=0 || rc=$?
  log_since
  if [ "$rc" -eq 2 ] && ! grep -q -- ' life' "$RUN/podman.log"; then
    ok "a person's $word is refused (exit 2) before anything runs"
  else
    bad "a person's $word was not refused (exit $rc)"
  fi
done

printf '2\n' > "$SHIM/life-mounts-rc"
log_mark
life deploy && rc=0 || rc=$?
log_since
rm -f "$SHIM/life-mounts-rc"
if [ "$rc" -eq 2 ] && ! grep -q -- ' life deploy' "$RUN/podman.log"; then
  ok "a hosts file the image cannot trust is a 2, and nothing runs"
else
  bad "an untrusted hosts file did not stop the command (exit $rc)"
fi

# A directory or a link to nothing is a hosts file gone wrong: a 2 naming it.
rm -f "$LIFE_CFG/sdlc/hosts.toml"
for kind in directory dangling; do
  if [ "$kind" = directory ]; then mkdir "$LIFE_CFG/sdlc/hosts.toml"; else ln -s "$RUN/nowhere" "$LIFE_CFG/sdlc/hosts.toml"; fi
  log_mark
  life release && rc=0 || rc=$?
  log_since
  if [ "$rc" -eq 2 ] && grep -q "hosts.toml is not a file" "$RUN/out" && ! grep -q -- ' life' "$RUN/podman.log"; then
    ok "a $kind hosts file is a 2 that names it, and nothing runs"
  else
    bad "a $kind hosts file was not refused (exit $rc): $(cat "$RUN/out")"
  fi
  rm -rf "$LIFE_CFG/sdlc/hosts.toml"
done

# hotfix's own host half (the guard, the branch, the hooks) is
# tests/test_life_hotfix.sh's; --resume with --until pr goes straight to its steps.
for cmd in hotfix release deploy; do
  log_mark
  if [ "$cmd" = hotfix ]; then
    set -- --resume crunchtools/demo#1 --until pr
  else
    set -- --until x
  fi
  life "$cmd" "$@" && rc=0 || rc=$?
  log_since
  if [ "$rc" -eq 0 ] && grep -q -- " life $cmd --step pr --run [0-9-]* $*\$" "$RUN/podman.log" \
     && ! grep -q -- 'life-mounts\|/run/secrets/\|hosts.toml' "$RUN/podman.log"; then
    ok "with no hosts file, $cmd runs its steps with no credentials and no hosts file"
  else
    bad "with no hosts file, $cmd did not run cleanly in the image (exit $rc): $(cat "$RUN/podman.log")"
  fi
done

printf '\n'
if [ "$FAILED" -eq 0 ]; then
  printf 'host contract PASSED\n'; exit 0
fi
printf 'host contract FAILED: %s check(s)\n' "$FAILED"; exit 1
