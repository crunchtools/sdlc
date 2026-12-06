#!/bin/sh
# The host half of _openbao.mint: installed on the OpenBao host as the forced
# command of the key a release's [secrets] openbao names,
#   restrict,command="<this, installed>" ssh-ed25519 AAAA... sdlc-openbao-mint
# it reads <owner/name> from SSH_ORIGINAL_COMMAND (or $1, run by hand) and
# prints one Ashigaru App installation token scoped to that repo and nothing
# else. That key reaches nothing on the host but this. The App key is read
# out of OpenBao with the host's AppRole and stays on this host: it signs the
# App's JWT here, so only the token, which expires within the hour, crosses ssh.
# Never to a terminal, never to disk, never on argv: the role and secret ids go
# to jq by --rawfile, every bearer to curl as a header or config on stdin, the
# key to openssl on stdin. The files are the JWT's two halves and the token
# request's body, in a 0700 directory removed on exit.
#
# The same login and paths as scripts/local-release-secrets.sh: the gloval-host
# AppRole, kv/gloval/crunchtools' ASHIGARU_APP_KEY.
set -eu

# Under the forced command the client's whole command line is the repo.
repo=${SSH_ORIGINAL_COMMAND-${1:-}}
case $repo in
  [A-Za-z0-9]*/[A-Za-z0-9._-]*) ;;
  *) echo "openbao-token: not an owner/name: $repo" >&2; exit 2 ;;
esac
case $repo in
  */*/*|*/.|*/..|*[!A-Za-z0-9._/-]*) echo "openbao-token: not an owner/name: $repo" >&2; exit 2 ;;
esac
[ ! -t 1 ] || { echo "openbao-token: stdout is a terminal; sdlc release reads it" >&2; exit 2; }

# shellcheck source=/dev/null
. "${SDLC_OPENBAO_ENV:-/srv/openbao.crunchtools.com/config/openbao-tools-env}"
# Ashigaru's client id is public (any comment it makes names it); the key is not.
client=Iv23li5NqBVUWVPf9ONu
api=${SDLC_GITHUB_API:-https://api.github.com}

creds=$OPENBAO_CREDDIR/gloval-host
vault=$(jq -n --rawfile r "$creds.role_id" --rawfile s "$creds.secret_id" \
    '{role_id:($r|sub("\\s+$";"")), secret_id:($s|sub("\\s+$";""))}' \
  | curl -fsS --cacert "$OPENBAO_CA" -X PUT --data-binary @- "$OPENBAO_ADDR/v1/auth/approle/login" \
  | jq -er .auth.client_token) \
  || { echo "openbao-token: the gloval-host AppRole login failed" >&2; exit 2; }
key=$(printf 'X-Vault-Token: %s\n' "$vault" \
  | curl -fsS --cacert "$OPENBAO_CA" -H @- "$OPENBAO_ADDR/v1/$OPENBAO_KVMOUNT/data/$OPENBAO_PREFIX/crunchtools" \
  | jq -er .data.data.ASHIGARU_APP_KEY) \
  || { echo "openbao-token: $OPENBAO_PREFIX/crunchtools holds no ASHIGARU_APP_KEY" >&2; exit 2; }
unset vault

umask 077
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
trap 'exit 2' HUP INT TERM

# One GitHub API call; the bearer goes to curl as config on stdin, never argv.
ghapi() {
  _tok=$1 _method=$2 _path=$3
  shift 3
  printf 'header = "Authorization: Bearer %s"\n' "$_tok" \
    | curl -fsS -K - -X "$_method" -H 'Accept: application/vnd.github+json' \
        -H 'X-GitHub-Api-Version: 2022-11-28' "$@" "$api$_path"
}
b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }

now=$(date +%s)
printf '%s.%s' "$(printf '{"alg":"RS256","typ":"JWT"}' | b64url)" \
  "$(printf '{"iat":%s,"exp":%s,"iss":"%s"}' "$((now - 60))" "$((now + 540))" "$client" | b64url)" \
  > "$work/jwt"
# openssl's own status, not the pipeline's: tr's would hide a key that cannot sign.
printf '%s\n' "$key" | openssl dgst -sha256 -binary -sign /dev/stdin -out "$work/sig" "$work/jwt" \
  && [ -s "$work/sig" ] \
  || { echo "openbao-token: ASHIGARU_APP_KEY did not sign the App's JWT" >&2; exit 2; }
unset key
jwt=$(cat "$work/jwt").$(b64url < "$work/sig")
installation=$(ghapi "$jwt" GET "/repos/$repo/installation" | jq -er .id) \
  || { echo "openbao-token: the Ashigaru App is not installed on $repo" >&2; exit 2; }
# What `sdlc release` does with it: dispatch ci.yml, read runs, checks and the
# release, and merge the App's own release PR. Nothing more, and one repo.
jq -n --arg r "${repo#*/}" '{repositories: [$r], permissions: {
    actions: "write", contents: "write", pull_requests: "write",
    checks: "read", statuses: "read", metadata: "read"}}' > "$work/token.json"
# The body from a file: curl's stdin is the bearer's config.
ghapi "$jwt" POST "/app/installations/$installation/access_tokens" --data-binary "@$work/token.json" \
  | jq -er .token \
  || { echo "openbao-token: the App would not mint a token for $repo" >&2; exit 2; }
