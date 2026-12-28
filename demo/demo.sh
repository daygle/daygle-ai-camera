#!/usr/bin/env bash
# Run the public demo. See README.md.
#
#   ./demo.sh start    build and start it (makes .env with new passwords first)
#   ./demo.sh reset    wipe everything visitors changed or recorded, start again
#   ./demo.sh check    reset if either demo login has stopped working
#   ./demo.sh logins   show what to enter in Play Console
#   ./demo.sh stop     stop it
set -euo pipefail
cd "$(dirname "$0")"

# Eight letters or digits plus one of each kind the server insists on.
password() { printf 'Demo-%s-%s' "$(random 8)" "$((RANDOM % 90 + 10))"; }
random() { (tr -dc 'a-hjkmnp-z2-9' < /dev/urandom || true) | head -c "$1"; }

make_env() {
  [ -f .env ] && return
  (
    umask 077
    cat > .env <<EOF
# Paste the token of the demo's own Cloudflare Tunnel here (README.md, step 2).
CLOUDFLARE_TUNNEL_TOKEN=
# The address visitors use, for example https://demo.example.com
DEMO_URL=

# Usernames nobody would guess: wrong guesses at a real one lock it for a while.
DEMO_ADMIN_USER=review-admin-$(random 4)
DEMO_ADMIN_PASSWORD=$(password)
DEMO_VIEWER_USER=review-viewer-$(random 4)
DEMO_VIEWER_PASSWORD=$(password)
DEMO_NTFY_TOPIC=daygle-demo-$(random 16)
EOF
  )
  echo "Made .env. Fill in CLOUDFLARE_TUNNEL_TOKEN and DEMO_URL, then run this again."
  exit 0
}

# Only one of these at a time: cron must not reset a demo that is starting.
exclusive() { exec 9> .lock; flock -w 1800 9; }

seed() { docker compose run --rm --no-deps -T seed "$@"; }

up() {
  docker compose up -d --remove-orphans --scale seed=0
  docker compose up -d --wait --no-deps daygle
  seed
}

reset() {
  # Everything but the clips and the model, which take a while to download.
  docker compose rm --stop --force daygle
  docker volume rm --force daygle-demo_data > /dev/null
  up
}

case "${1:-}" in
  start) make_env; exclusive; docker compose build daygle; up ;;
  reset) exclusive; reset ;;
  check) exclusive; seed_result=0; seed check || seed_result=$?; [ "$seed_result" = 0 ] || reset ;;
  logins)
    . ./.env
    cat <<EOF
Server address: ${DEMO_URL}
Admin login:    ${DEMO_ADMIN_USER} / ${DEMO_ADMIN_PASSWORD}
Viewer login:   ${DEMO_VIEWER_USER} / ${DEMO_VIEWER_PASSWORD}
EOF
    ;;
  stop) exclusive; docker compose down ;;
  *) sed -n '2,8s/^# \{0,1\}//p' "$0"; exit 1 ;;
esac
