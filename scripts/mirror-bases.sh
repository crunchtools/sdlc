#!/bin/sh
# Mirror the upstream build roots that garbage-collect their old digests into
# quay.io/crunchtools, run daily by .github/workflows/mirror.yml (a2570).
# registry.fedoraproject.org and quay.io/centos drop a manifest soon after its
# tag moves, so a Containerfile pinned to upstream@<digest> stops building on
# the day upstream retags and every pull request that builds it turns red. A
# pin to the mirror outlives the retag.
#
# Each base is copied `--all --preserve-digests`, so the mirror's digest is
# upstream's, every platform included, and a pin moves registry, not digest.
# Every digest copied keeps a tag of its own, <tag>-<first 12 hex>, which is
# never moved, so Quay never collects it. <tag> itself follows upstream, so
# Renovate, watching quay.io/crunchtools/<name>:<tag>@<digest>, proposes each
# new digest as a pull request.
#
# Nothing is signed: these are build roots for checks, never an image job's
# parent (mirror-parent.sh mirrors and signs those), and the job holds no key.
#
# The quay login is QUAY_USERNAME and QUAY_PASSWORD from the environment. Both
# are unset before any child runs; skopeo login takes the password on stdin.
# One base that fails does not stop the others; the exit is 1 if any failed.
#
# Usage: QUAY_USERNAME=... QUAY_PASSWORD=... scripts/mirror-bases.sh
set -eu

die() { printf 'mirror-bases: %s\n' "$*" >&2; exit 1; }
warn() { printf 'mirror-bases: %s\n' "$*" >&2; }
# <upstream>:<tag> <mirror name>, one per line. Adding one is a reviewed change here.
BASES='registry.fedoraproject.org/fedora:43 fedora
registry.fedoraproject.org/fedora:45 fedora
quay.io/centos/centos:stream10 centos'

quay_user=${QUAY_USERNAME:?QUAY_USERNAME is not set}
quay_pass=${QUAY_PASSWORD:?QUAY_PASSWORD is not set}
unset QUAY_USERNAME QUAY_PASSWORD

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
AUTH=$work/config.json
printf '%s\n' "$quay_pass" \
  | skopeo login --authfile "$AUTH" -u "$quay_user" --password-stdin quay.io > /dev/null \
  || die "the quay login failed"
unset quay_user quay_pass

digest_of() { printf 'sha256:%s' "$(sha256sum < "$1" | cut -c1-64)"; }

# Prints the digest $1 names, nothing when it names none; fails when the
# registry cannot say.
mirror_digest() {
  if skopeo inspect --raw --authfile "$AUTH" "docker://$1" > "$work/m" 2> "$work/err"; then
    digest_of "$work/m"
  elif ! grep -q 'manifest unknown' "$work/err"; then
    warn "could not read $1: $(tail -n 1 "$work/err")"
    return 1
  fi
}

mirror_one() {
  _up=$1 _tag=${1##*:} _repo=quay.io/crunchtools/$2
  skopeo inspect --raw "docker://$_up" > "$work/up" \
    || { warn "could not read $_up"; return 1; }
  _d=$(digest_of "$work/up")
  _keep=$_tag-$(printf '%s' "${_d#sha256:}" | cut -c1-12)
  _src=${_up%:*}@$_d

  _now=$(mirror_digest "$_repo:$_keep") || return 1
  if [ -z "$_now" ]; then
    skopeo copy -q --all --preserve-digests --authfile "$AUTH" "docker://$_src" "docker://$_repo:$_keep" \
      || { warn "the copy of $_src to $_repo:$_keep failed"; return 1; }
    _now=$(mirror_digest "$_repo@$_d") || return 1
  fi
  # A kept tag is never moved: one naming another digest is a collision, refused.
  [ "$_now" = "$_d" ] || { warn "$_repo:$_keep names $_now, not $_d: refused"; return 1; }

  _now=$(mirror_digest "$_repo:$_tag") || return 1
  if [ "$_now" = "$_d" ]; then
    echo "$_repo:$_tag is $_d already"
    return 0
  fi
  skopeo copy -q --all --preserve-digests --authfile "$AUTH" "docker://$_repo@$_d" "docker://$_repo:$_tag" \
    || { warn "moving $_repo:$_tag to $_d failed"; return 1; }
  echo "mirrored $_src to $_repo:$_tag and $_repo:$_keep"
}

failed=0
while read -r upstream name; do
  mirror_one "$upstream" "$name" || failed=$((failed + 1))
done <<LIST
$BASES
LIST
[ "$failed" -eq 0 ] || die "$failed of the bases failed to mirror"
