#!/usr/bin/env bash
# AZMOON server management: install | update | backup | rollback
#
# Data safety:
#   - never drops the database, never deletes media or backups
#   - never overwrites /etc/azmoon/azmoon.env
#   - old code releases are pruned; data is not
#
# Environment (D-03):
#   AZMOON_ENV             production (default) | staging
#   AZMOON_APP_ROOT        default /opt/azmoon
#   AZMOON_DATA_ROOT       default /var/lib/azmoon
#   AZMOON_BACKUP_DIR      default /var/backups/azmoon
#   AZMOON_ETC_DIR         default /etc/azmoon
#   AZMOON_DB_NAME         default azmoon
#   HEALTH_URL             default http://127.0.0.1:8000/health/
#
# Production guard: if AZMOON_ENV=production, any of the path variables
# above that differs from its default makes the script stop immediately.
set -Eeuo pipefail

# ---------- settings (overridable, D-03) ----------
AZMOON_ENV="${AZMOON_ENV:-production}"
AZMOON_DOMAIN="${AZMOON_DOMAIN:-azmoon.razaviedu.ir}"
APP_ROOT="${AZMOON_APP_ROOT:-/opt/azmoon}"
DATA_ROOT="${AZMOON_DATA_ROOT:-/var/lib/azmoon}"
BACKUP_DIR="${AZMOON_BACKUP_DIR:-/var/backups/azmoon}"
ETC_DIR="${AZMOON_ETC_DIR:-/etc/azmoon}"
DB_NAME="${AZMOON_DB_NAME:-azmoon}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/health/}"

# Fixed values (not overridable)
APP_USER="azmoon"
PY_DIR="/opt/azmoon/python"
PY_VERSION="3.13"
DB_USER="azmoon_app"
KEEP_RELEASES=5

# Defaults used by the production guard
readonly DEFAULT_APP_ROOT="/opt/azmoon"
readonly DEFAULT_DATA_ROOT="/var/lib/azmoon"
readonly DEFAULT_BACKUP_DIR="/var/backups/azmoon"
readonly DEFAULT_ETC_DIR="/etc/azmoon"
readonly DEFAULT_DB_NAME="azmoon"
readonly DEFAULT_HEALTH_URL="http://127.0.0.1:8000/health/"
readonly DEFAULT_DOMAIN="azmoon.razaviedu.ir"

REPO_URL="${AZMOON_REPO_URL:-}"
REPO_BRANCH="${AZMOON_BRANCH:-main}"
LMS_IP="${LMS_IP:-}"
DB_PASSWORD="${DB_PASSWORD:-}"

export UV_PYTHON_INSTALL_DIR="$PY_DIR"

# ---------- helpers ----------
log()  { printf '[%s] %s\n' "$(date '+%F %T')" "$*" >&2; }
die()  { log "ERROR: $*"; exit 1; }
trap 'log "failed at line $LINENO (exit $?)"' ERR

require_root() { [[ $EUID -eq 0 ]] || die "run with sudo"; }
require_ubuntu26() {
  . /etc/os-release
  [[ "$ID" == "ubuntu" && "${VERSION_ID%%.*}" == "26" ]] || die "Ubuntu 26 required, found ${VERSION_ID:-unknown}"
}
require_repo() { [[ -n "$REPO_URL" ]] || die "set AZMOON_REPO_URL"; }

# D-03 production guard
check_environment() {
  case "$AZMOON_ENV" in
    production|staging) ;;
    *) die "AZMOON_ENV must be 'production' or 'staging', got '$AZMOON_ENV'" ;;
  esac
  if [[ "$AZMOON_ENV" == "production" ]]; then
    local drift=()
    [[ "$APP_ROOT"    != "$DEFAULT_APP_ROOT"    ]] && drift+=("AZMOON_APP_ROOT")
    [[ "$DATA_ROOT"   != "$DEFAULT_DATA_ROOT"   ]] && drift+=("AZMOON_DATA_ROOT")
    [[ "$BACKUP_DIR"  != "$DEFAULT_BACKUP_DIR"  ]] && drift+=("AZMOON_BACKUP_DIR")
    [[ "$ETC_DIR"     != "$DEFAULT_ETC_DIR"     ]] && drift+=("AZMOON_ETC_DIR")
    [[ "$DB_NAME"     != "$DEFAULT_DB_NAME"     ]] && drift+=("AZMOON_DB_NAME")
    [[ "$HEALTH_URL"  != "$DEFAULT_HEALTH_URL"  ]] && drift+=("HEALTH_URL")
    [[ "$AZMOON_DOMAIN" != "$DEFAULT_DOMAIN"    ]] && drift+=("AZMOON_DOMAIN")
    if (( ${#drift[@]} > 0 )); then
      die "production refuses non-default settings: ${drift[*]}. Use AZMOON_ENV=staging for tests."
    fi
  fi
  log "environment: $AZMOON_ENV (domain=$AZMOON_DOMAIN app=$APP_ROOT data=$DATA_ROOT db=$DB_NAME)"
}

# ---------- install steps ----------
install_packages() {
  log "installing system packages"
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
    postgresql-18 redis-server pgbouncer nginx ufw git curl ca-certificates libpq-dev
  if ! command -v uv >/dev/null; then
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
  fi
  uv python install "$PY_VERSION"
}

ensure_user_and_dirs() {
  id -u "$APP_USER" &>/dev/null || \
    useradd --system --home-dir "$APP_ROOT" --shell /usr/sbin/nologin "$APP_USER"
  install -d -m 755 -o "$APP_USER" -g "$APP_USER" "$APP_ROOT" "$APP_ROOT/releases"
  install -d -m 755 -o "$APP_USER" -g "$APP_USER" "$DATA_ROOT" "$DATA_ROOT/media"
  install -d -m 750 -o root -g "$APP_USER" "$ETC_DIR"
  install -d -m 700 -o root -g root "$BACKUP_DIR"
  install -d -m 755 "$PY_DIR"
}

deploy_release() {
  # Prints the new release path on stdout; all logs go to stderr.
  local rel="$APP_ROOT/releases/$(date +%Y%m%d%H%M%S)"
  log "cloning $REPO_BRANCH into $rel"
  git clone --depth 1 --branch "$REPO_BRANCH" "$REPO_URL" "$rel" >&2
  chown -R "$APP_USER:$APP_USER" "$rel"
  (cd "$rel/backend" && sudo -u "$APP_USER" uv sync --frozen --no-dev --python "$PY_VERSION") >&2
  echo "$rel"
}

ensure_env_file() {
  local rel="$1"
  if [[ ! -f "$ETC_DIR/azmoon.env" ]]; then
    local tmp; tmp="$(mktemp)"
    sed -e "s|__DOMAIN__|$AZMOON_DOMAIN|g" -e "s|__DATA_ROOT__|$DATA_ROOT|g" \
      "$rel/infrastructure/env/.env.example" > "$tmp"
    install -m 640 -o root -g "$APP_USER" "$tmp" "$ETC_DIR/azmoon.env"
    rm -f "$tmp"
    die "created $ETC_DIR/azmoon.env from template. Fill in the secrets, then run install again"
  fi
  chown root:"$APP_USER" "$ETC_DIR/azmoon.env"
  chmod 640 "$ETC_DIR/azmoon.env"
}

ensure_database() {
  systemctl enable --now postgresql
  if [[ "$(sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='${DB_USER}'")" != "1" ]]; then
    [[ -n "$DB_PASSWORD" ]] || die "DB_PASSWORD is required on first install"
    sudo -u postgres psql -v ON_ERROR_STOP=1 -v pw="$DB_PASSWORD" <<'SQL'
CREATE ROLE azmoon_app LOGIN PASSWORD :'pw';
SQL
  fi
  if [[ "$(sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'")" != "1" ]]; then
    sudo -u postgres createdb -O "$DB_USER" "$DB_NAME"
  fi
}

install_systemd_units() {
  cat >/etc/systemd/system/azmoon-api.service <<UNIT
[Unit]
Description=AZMOON API
After=network-online.target postgresql.service redis-server.service pgbouncer.service
Wants=postgresql.service redis-server.service pgbouncer.service

[Service]
User=azmoon
Group=azmoon
WorkingDirectory=$APP_ROOT/current/backend
EnvironmentFile=$ETC_DIR/azmoon.env
ExecStart=$APP_ROOT/current/backend/.venv/bin/gunicorn config.asgi:application -k uvicorn.workers.UvicornWorker -w 8 -b 127.0.0.1:8000 --timeout 60 --graceful-timeout 30
Restart=on-failure
RestartSec=3
CPUQuota=2200%
MemoryMax=12G
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=$DATA_ROOT
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
UNIT

  cat >/etc/systemd/system/azmoon-celery-exam.service <<UNIT
[Unit]
Description=AZMOON Celery worker (exam and notifications)
After=redis-server.service postgresql.service
Wants=redis-server.service

[Service]
User=azmoon
Group=azmoon
WorkingDirectory=$APP_ROOT/current/backend
EnvironmentFile=$ETC_DIR/azmoon.env
ExecStart=$APP_ROOT/current/backend/.venv/bin/celery -A config worker -Q exam -c 4 --loglevel=info
Restart=on-failure
RestartSec=3
CPUQuota=400%
MemoryMax=4G
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=$DATA_ROOT
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
UNIT

  # OCR is CPU-capped so it can never starve the exam path.
  cat >/etc/systemd/system/azmoon-celery-ocr.service <<UNIT
[Unit]
Description=AZMOON Celery worker (OCR and OMR, CPU-capped)
After=redis-server.service postgresql.service
Wants=redis-server.service

[Service]
User=azmoon
Group=azmoon
WorkingDirectory=$APP_ROOT/current/backend
EnvironmentFile=$ETC_DIR/azmoon.env
ExecStart=$APP_ROOT/current/backend/.venv/bin/celery -A config worker -Q ocr -c 8 --loglevel=info
Restart=on-failure
RestartSec=3
CPUQuota=1000%
MemoryMax=16G
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=$DATA_ROOT
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
UNIT

  systemctl daemon-reload
}

install_edge_configs() {
  local rel="$1"
  [[ -f /etc/ssl/azmoon/fullchain.pem && -f /etc/ssl/azmoon/privkey.pem ]] || \
    die "TLS files missing in /etc/ssl/azmoon (fullchain.pem and privkey.pem)"
  install -m 644 "$rel/infrastructure/nginx/azmoon-proxy.inc" /etc/nginx/azmoon-proxy.inc
  sed -e "s|__DOMAIN__|$AZMOON_DOMAIN|g" -e "s|__APP_ROOT__|$APP_ROOT|g" -e "s|__DATA_ROOT__|$DATA_ROOT|g" \
    "$rel/infrastructure/nginx/azmoon.conf" > /etc/nginx/sites-available/azmoon.conf
  chmod 644 /etc/nginx/sites-available/azmoon.conf
  ln -sfn /etc/nginx/sites-available/azmoon.conf /etc/nginx/sites-enabled/azmoon.conf
  nginx -t
  install -m 640 -o postgres -g postgres "$rel/infrastructure/pgbouncer/pgbouncer.ini" /etc/pgbouncer/pgbouncer.ini
  log "pgbouncer userlist.txt is NOT managed here; create it manually with the hashed password"
}

configure_firewall() {
  ufw default deny incoming
  ufw default allow outgoing
  ufw allow OpenSSH          # consider restricting to admin IPs
  ufw allow 443/tcp
  if [[ -n "$LMS_IP" ]]; then
    ufw allow from "$LMS_IP" to any port 443 proto tcp comment 'LMS to AZMOON'
  fi
  ufw --force enable
}

# ---------- runtime steps ----------
# sudo -E is not allowed on this system (env is reset), so the env file is
# sourced inside the target user's shell instead.
run_app_cmd() {
  local rel="$1"; shift
  (cd "$rel/backend" && sudo -u "$APP_USER" bash -c \
    'set -a; . "$1"; set +a; shift; exec .venv/bin/python manage.py "$@"' _ "$ETC_DIR/azmoon.env" "$@")
}

backup_db() {
  local ts f
  ts="$(date +%Y%m%d%H%M%S)"
  f="$BACKUP_DIR/${DB_NAME}-${ts}.dump"
  log "backing up database to $f"
  sudo -u postgres pg_dump -Fc "$DB_NAME" > "$f"
  sha256sum "$f" > "$f.sha256"
  install -m 600 "$ETC_DIR/azmoon.env" "$BACKUP_DIR/env-${ts}.bak"
  log "backup OK"
}

switch_release() { ln -sfnT "$1" "$APP_ROOT/current"; }

restart_services() {
  systemctl restart azmoon-api azmoon-celery-exam azmoon-celery-ocr
  for _ in $(seq 1 30); do
    if curl -fsS -o /dev/null "$HEALTH_URL"; then
      log "health check OK"
      return 0
    fi
    sleep 2
  done
  return 1
}

prune_releases() {
  # Removes old code only. Never touches DATA_ROOT, the database or backups.
  ls -1dt "$APP_ROOT"/releases/*/ 2>/dev/null | tail -n +$((KEEP_RELEASES + 1)) | while read -r d; do
    [[ "$d" == "$APP_ROOT/releases/"* ]] && rm -rf -- "$d"
  done
}

rollback() {
  local prev
  prev="$(ls -1dt "$APP_ROOT"/releases/*/ | sed -n '2p' | sed 's:/*$::')"
  [[ -n "$prev" ]] || die "no previous release to roll back to"
  log "rolling back code to $prev"
  log "NOTE: the database is not reverted. If migrations ran, restore from the latest backup."
  switch_release "$prev"
  restart_services || die "rollback restarted but health check still fails"
}

# ---------- credential sync (one password, three places) ----------
# Changes the password of the application database role and writes the same value to
# /etc/azmoon/azmoon.env (DATABASE_URL), /etc/pgbouncer/userlist.txt (SCRAM hash), then
# restarts PgBouncer and the application, and verifies a real login through PgBouncer.
# Run it when no exam is in progress: the application restarts.
sync_db_credentials() {
  [[ -f "$ETC_DIR/azmoon.env" ]] || die "missing $ETC_DIR/azmoon.env; run install first"
  grep -q '^DATABASE_URL=' "$ETC_DIR/azmoon.env" || die "DATABASE_URL line missing in azmoon.env"
  [[ -f /etc/pgbouncer/userlist.txt ]] || die "missing /etc/pgbouncer/userlist.txt"

  local pw env_tmp ul_tmp hash
  pw="$(openssl rand -base64 30 | tr -d '/+=')"

  log "setting a new password for role $DB_USER in PostgreSQL"
  sudo -u postgres psql -v ON_ERROR_STOP=1 -v pw="$pw" -v role="$DB_USER" >/dev/null <<'SQL'
ALTER ROLE :"role" PASSWORD :'pw';
SQL

  log "updating DATABASE_URL in $ETC_DIR/azmoon.env"
  env_tmp="$(mktemp)"
  sed -E "s|^DATABASE_URL=.*|DATABASE_URL=postgres://${DB_USER}:${pw}@127.0.0.1:6432/${DB_NAME}|" \
    "$ETC_DIR/azmoon.env" > "$env_tmp"
  grep -q "^DATABASE_URL=postgres://${DB_USER}:" "$env_tmp" || die "failed to write DATABASE_URL"
  install -m 640 -o root -g "$APP_USER" "$env_tmp" "$ETC_DIR/azmoon.env"
  rm -f "$env_tmp"

  log "updating PgBouncer userlist from the PostgreSQL SCRAM hash"
  hash="$(sudo -u postgres psql -tAc "SELECT rolpassword FROM pg_authid WHERE rolname='${DB_USER}';")"
  [[ "$hash" == SCRAM-SHA-256* ]] || die "unexpected password hash format for $DB_USER"
  ul_tmp="$(mktemp)"
  printf '"%s" "%s"\n' "$DB_USER" "$hash" > "$ul_tmp"
  install -m 640 -o postgres -g postgres "$ul_tmp" /etc/pgbouncer/userlist.txt
  rm -f "$ul_tmp"

  log "restarting PgBouncer and application services"
  systemctl restart pgbouncer
  systemctl restart azmoon-api azmoon-celery-exam azmoon-celery-ocr

  log "verifying a real login through PgBouncer"
  if ! PGPASSWORD="$pw" psql -h 127.0.0.1 -p 6432 -U "$DB_USER" -d "$DB_NAME" -tAc 'select 1' >/dev/null 2>&1; then
    unset pw hash
    die "verification through PgBouncer failed; see journalctl -u pgbouncer -n 30"
  fi
  unset pw hash
  log "credentials synchronized: PostgreSQL, azmoon.env, userlist and PgBouncer agree"
}

# ---------- commands ----------
install_all() {
  require_root; require_ubuntu26; require_repo; check_environment
  install_packages
  ensure_user_and_dirs
  local rel
  rel="$(deploy_release)"
  ensure_env_file "$rel"
  ensure_database
  install_systemd_units
  install_edge_configs "$rel"
  configure_firewall
  run_app_cmd "$rel" migrate --noinput
  run_app_cmd "$rel" collectstatic --noinput
  switch_release "$rel"
  systemctl enable --now redis-server pgbouncer nginx azmoon-api azmoon-celery-exam azmoon-celery-ocr
  restart_services || die "services started but health check failed; see journalctl -u azmoon-api"
  log "install finished"
}

update_all() {
  require_root; require_ubuntu26; require_repo; check_environment
  [[ -L "$APP_ROOT/current" ]] || die "not installed; run install first"
  backup_db
  local rel
  rel="$(deploy_release)"
  ensure_env_file "$rel"
  run_app_cmd "$rel" migrate --noinput
  run_app_cmd "$rel" collectstatic --noinput
  switch_release "$rel"
  if ! restart_services; then
    log "health check failed after update; reverting code"
    rollback
    die "update failed and code was rolled back"
  fi
  prune_releases
  log "update finished: $rel"
}

case "${1:-}" in
  install)  install_all ;;
  update)   update_all ;;
  backup)   require_root; check_environment; backup_db ;;
  sync-db-credentials) require_root; check_environment; sync_db_credentials ;;
  rollback) require_root; check_environment; rollback ;;
  *) echo "usage: sudo $0 {install|update|backup|rollback|sync-db-credentials}" >&2; exit 2 ;;
esac
