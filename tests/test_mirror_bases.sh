#!/bin/sh
# scripts/mirror-bases.sh against a fake skopeo whose registry is a directory:
# a first run copies every base by digest to a kept tag and its moving tag, a
# rerun copies nothing, an upstream retag keeps the old digest's tag, and a
# kept tag naming another digest, an unreadable mirror or upstream fail that
# base alone.
#
# Usage: tests/test_mirror_bases.sh

set -eu

cd "$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
FAILED=0
ok()  { printf 'ok   %s\n' "$*"; }
bad() { printf 'FAIL %s\n' "$*"; FAILED=$((FAILED + 1)); }

printf '== scripts/mirror-bases.sh\n\n'

W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT
mkdir -p "$W/bin"

# The registry is $W/reg/<reference with / : @ as _>; a copy lands on the
# destination and on <repository>@<digest>. Every call logs its argv, and LEAK
# when a QUAY_* reaches its environment.
cat > "$W/bin/skopeo" <<FAKE
#!/bin/sh
printf 'skopeo %s\n' "\$*" >> "$W/log"
env | grep -q '^QUAY_' && echo LEAK >> "$W/log"
key() { printf '%s' "\${1#docker://}" | tr '/:@' '___'; }
for _last in "\$@"; do :; done
case "\$1" in
  login) cat > /dev/null; [ ! -e "$W/login-fails" ] ;;
  inspect)
    _k=\$(key "\$_last")
    if [ -e "$W/deny" ] && grep -qx "\${_last#docker://}" "$W/deny"; then
      echo 'reading manifest: unauthorized: access denied' >&2; exit 1
    elif [ -e "$W/reg/\$_k" ]; then cat "$W/reg/\$_k"
    else echo 'reading manifest: manifest unknown' >&2; exit 1; fi ;;
  copy)
    for _a in "\$@"; do case \$_a in docker://*) _src=\${_dst:-}; _dst=\$_a ;; esac; done
    _src=\${_src#docker://} _dst=\${_dst#docker://}
    _from=$W/reg/\$(key "\$_src")
    [ -e "\$_from" ] || { echo "no \$_src" >&2; exit 1; }
    _d=sha256:\$(sha256sum < "\$_from" | cut -c1-64)
    case \$_dst in *@*) _repo=\${_dst%@*} ;; *) _repo=\${_dst%:*} ;; esac
    for _to in "\$_dst" "\$_repo@\$_d"; do
      [ "\$_to" = "\$_src" ] || cp "\$_from" "$W/reg/\$(key "\$_to")"
    done ;;
  *) exit 99 ;;
esac
FAKE
chmod +x "$W/bin/skopeo"

key() { printf '%s' "$1" | tr '/:@' '___'; }
# upstream <ref> <content>: publish a manifest upstream, by tag and by digest.
upstream() {
  printf '%s\n' "$2" > "$W/reg/$(key "$1")"
  _d=sha256:$(sha256sum < "$W/reg/$(key "$1")" | cut -c1-64)
  cp "$W/reg/$(key "$1")" "$W/reg/$(key "${1%:*}@$_d")"
  printf '%s' "$_d"
}
reset() {
  rm -rf "$W/reg" "$W/log" "$W/login-fails" "$W/deny"
  mkdir -p "$W/reg"
  F43=$(upstream registry.fedoraproject.org/fedora:43 'f43 one')
  F45=$(upstream registry.fedoraproject.org/fedora:45 'f45 one')
  C10=$(upstream quay.io/centos/centos:stream10 'c10 one')
}
run() {
  RC=0
  OUT=$(PATH="$W/bin:$PATH" QUAY_USERNAME=${QU-u} QUAY_PASSWORD=${QP-p} sh scripts/mirror-bases.sh 2>&1) || RC=$?
}
has() { [ -e "$W/reg/$(key "$1")" ] && [ "sha256:$(sha256sum < "$W/reg/$(key "$1")" | cut -c1-64)" = "$2" ]; }
short() { printf '%s' "${1#sha256:}" | cut -c1-12; }
copies() { grep -c '^skopeo copy' "$W/log" || :; }

# 1. A first run: every base by digest, to its kept tag and its moving tag.
reset
run
if [ "$RC" -eq 0 ] \
   && has "quay.io/crunchtools/fedora:43" "$F43" && has "quay.io/crunchtools/fedora:43-$(short "$F43")" "$F43" \
   && has "quay.io/crunchtools/fedora:45" "$F45" && has "quay.io/crunchtools/fedora:45-$(short "$F45")" "$F45" \
   && has "quay.io/crunchtools/centos:stream10" "$C10" && has "quay.io/crunchtools/centos:stream10-$(short "$C10")" "$C10"; then
  ok "every base is mirrored to <tag> and <tag>-<12 hex>"
else
  bad "first run: exit $RC"; printf '%s\n' "$OUT"; cat "$W/log"
fi
if grep -q "^skopeo copy -q --all --preserve-digests --authfile .* docker://registry.fedoraproject.org/fedora@$F43 docker://quay.io/crunchtools/fedora:43-" "$W/log"; then
  ok "upstream is copied by the digest it was read at, every platform, digest kept"
else
  bad "copy arguments"; grep '^skopeo copy' "$W/log"
fi
if ! grep -q LEAK "$W/log"; then
  ok "no child sees QUAY_*"
else
  bad "QUAY_* reached a child"
fi

# 2. A rerun with upstream unchanged copies nothing.
rm -f "$W/log"
run
if [ "$RC" -eq 0 ] && [ "$(copies)" -eq 0 ] && printf '%s' "$OUT" | grep -q 'is sha256:.* already'; then
  ok "a rerun on unchanged upstreams copies nothing"
else
  bad "rerun: exit $RC, $(copies) copies"; printf '%s\n' "$OUT"
fi

# 3. Upstream retags: the moving tag follows, the old digest keeps its tag.
OLD=$F43
F43=$(upstream registry.fedoraproject.org/fedora:43 'f43 two')
rm -f "$W/reg/$(key "registry.fedoraproject.org/fedora@$OLD")"
rm -f "$W/log"
run
if [ "$RC" -eq 0 ] && has "quay.io/crunchtools/fedora:43" "$F43" \
   && has "quay.io/crunchtools/fedora:43-$(short "$F43")" "$F43" \
   && has "quay.io/crunchtools/fedora:43-$(short "$OLD")" "$OLD" \
   && has "quay.io/crunchtools/fedora@$OLD" "$OLD" && [ "$(copies)" -eq 2 ]; then
  ok "an upstream retag moves <tag>; the old digest stays under its kept tag"
else
  bad "retag: exit $RC, $(copies) copies"; printf '%s\n' "$OUT"
fi

# 4. One base failing fails the run, not the others.
reset
printf 'another manifest\n' > "$W/reg/$(key "quay.io/crunchtools/fedora:43-$(short "$F43")")"
run
if [ "$RC" -eq 1 ] && printf '%s' "$OUT" | grep -q "fedora:43-.* names sha256:.*refused" \
   && ! [ -e "$W/reg/$(key quay.io/crunchtools/fedora:43)" ] \
   && has quay.io/crunchtools/fedora:45 "$F45" && has quay.io/crunchtools/centos:stream10 "$C10" \
   && printf '%s' "$OUT" | grep -q '1 of the bases failed'; then
  ok "a kept tag naming another digest is refused; the other bases still mirror"
else
  bad "kept-tag collision: exit $RC"; printf '%s\n' "$OUT"
fi
reset
rm "$W/reg/$(key quay.io/centos/centos:stream10)"
run
if [ "$RC" -eq 1 ] && printf '%s' "$OUT" | grep -q 'could not read quay.io/centos/centos:stream10' \
   && has quay.io/crunchtools/fedora:43 "$F43"; then
  ok "an upstream it cannot read fails that base alone"
else
  bad "unreadable upstream: exit $RC"; printf '%s\n' "$OUT"
fi
reset
printf 'quay.io/crunchtools/fedora:45-%s\n' "$(short "$F45")" > "$W/deny"
run
if [ "$RC" -eq 1 ] && printf '%s' "$OUT" | grep -q 'could not read .*unauthorized' \
   && ! grep -q "^skopeo copy.*fedora@$F45" "$W/log"; then
  ok "a mirror tag it cannot read is refused, not taken for a new one"
else
  bad "unreadable mirror: exit $RC"; printf '%s\n' "$OUT"
fi

# 5. The login: missing or refused, nothing is read or copied.
for unset_one in QU QP; do
  reset
  eval "$unset_one=''"
  run
  QU=u QP=p
  if [ "$RC" -ne 0 ] && printf '%s' "$OUT" | grep -q 'is not set' && [ ! -e "$W/log" ]; then
    ok "an empty $unset_one stops it before skopeo runs"
  else
    bad "empty $unset_one: exit $RC"; printf '%s\n' "$OUT"
  fi
done
reset
: > "$W/login-fails"
run
if [ "$RC" -eq 1 ] && printf '%s' "$OUT" | grep -q 'login failed' && [ "$(grep -c '^skopeo' "$W/log")" -eq 1 ]; then
  ok "a refused login stops it before anything is read"
else
  bad "login: exit $RC"; printf '%s\n' "$OUT"
fi

printf '\n'
[ "$FAILED" -eq 0 ] || { printf '%d failed\n' "$FAILED"; exit 1; }
printf 'all passed\n'
