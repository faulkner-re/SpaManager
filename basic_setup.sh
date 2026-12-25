#!/usr/bin/env bash
# First-time SpaManager deployment on the VM that already hosts Falcon-SSM.
#
#   sudo bash basic_setup.sh
#
# Installs SpaManager to /opt/spa_manager as a systemd service on
# 127.0.0.1:5280 (Falcon-SSM uses 5210) and enables the daily backup.
#
# It never edits the Caddyfile: Falcon-SSM manages that file. Add the public
# site from the Falcon-SSM dashboard after creating the first manager account;
# the steps are printed at the end.
#
# Safe to re-run: existing code, .env, and data are kept. It does not update an
# existing install; see "Updating" in README.md for that.
set -euo pipefail
umask 022

REPO_URL="${SPA_MANAGER_REPO_URL:-https://github.com/faulkner-re/SpaManager}"
APP_DIR="/opt/spa_manager" # Fixed: the systemd units use this path.
DATA_DIR="${APP_DIR}/data"
ENV_FILE="${APP_DIR}/.env"
VENV_PYTHON="${APP_DIR}/.venv/bin/python"
BACKUP_DIR="/var/backups/spa_manager"
SERVICE_USER="spa_manager"
SERVICE_UNIT="spa_manager.service"
BACKUP_SERVICE="spa_manager-backup.service"
BACKUP_TIMER="spa_manager-backup.timer"
START_ATTEMPTS=15

log() { printf '==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

check_host() {
    [[ "${EUID}" -eq 0 ]] || die "run with sudo: sudo bash basic_setup.sh"
    [[ -d /run/systemd/system ]] || die "systemd is required"

    local command_name
    for command_name in git python3 ss useradd; do
        command -v "${command_name}" >/dev/null || die "missing command: ${command_name}"
    done
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' \
        || die "Python 3.9 or newer is required"
    python3 -c 'import ensurepip, venv' 2>/dev/null \
        || die "Python venv support is missing (Debian/Ubuntu: apt install python3-venv)"

    systemctl cat falcon-ssm.service >/dev/null 2>&1 \
        || warn "falcon-ssm.service not found; is this the right VM? Continuing."
}

create_service_user() {
    if id "${SERVICE_USER}" >/dev/null 2>&1; then
        return 0
    fi
    log "Creating service user ${SERVICE_USER}"
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "${SERVICE_USER}"
}

install_code() {
    if [[ -d "${APP_DIR}/.git" ]]; then
        log "Keeping the existing code in ${APP_DIR}"
    else
        log "Cloning ${REPO_URL}"
        git clone --quiet "${REPO_URL}" "${APP_DIR}" || die "could not clone into ${APP_DIR}"
    fi

    log "Installing Python dependencies"
    [[ -x "${VENV_PYTHON}" ]] || python3 -m venv "${APP_DIR}/.venv"
    "${VENV_PYTHON}" -m pip install --quiet -r "${APP_DIR}/requirements.txt"

    # Only the data directory is writable by the app.
    install -d -m 700 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${DATA_DIR}"
    install -d -m 700 "${BACKUP_DIR}"
}

create_env_file() {
    if [[ -f "${ENV_FILE}" ]]; then
        log "Keeping the existing ${ENV_FILE}"
        return 0
    fi
    # A new key cannot decrypt gate and lockbox codes saved with another key.
    if [[ -n "$(ls -A "${DATA_DIR}")" ]]; then
        die "${DATA_DIR} has data but ${ENV_FILE} is missing; restore .env with the original key"
    fi

    log "Creating ${ENV_FILE} with a new encryption key"
    local data_key content
    data_key="$("${VENV_PYTHON}" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
    content="$(<"${APP_DIR}/example_data/example_env")"
    content="${content/SPA_MANAGER_DATA_KEY=/SPA_MANAGER_DATA_KEY=${data_key}}"
    [[ "${content}" == *"SPA_MANAGER_DATA_KEY=${data_key}"* ]] \
        || die "SPA_MANAGER_DATA_KEY not found in example_env"
    # Write then rename, so an interrupted run cannot leave a partial .env.
    (umask 077 && printf '%s\n' "${content}" > "${ENV_FILE}.tmp")
    mv "${ENV_FILE}.tmp" "${ENV_FILE}"
}

# Print the port from .env, or the application default.
configured_port() {
    local port
    port="$(sed -n 's/^SPA_MANAGER_PORT=\([0-9][0-9]*\)[[:space:]]*$/\1/p' "${ENV_FILE}" | tail -n 1)"
    printf '%s' "${port:-5280}"
}

start_service() {
    local port="$1"
    if ! systemctl is-active --quiet "${SERVICE_UNIT}" \
        && [[ -n "$(ss -Hltn "sport = :${port}")" ]]; then
        die "port ${port} is already in use; change SPA_MANAGER_PORT in ${ENV_FILE} and re-run"
    fi

    log "Installing and starting the systemd units"
    local unit
    for unit in "${SERVICE_UNIT}" "${BACKUP_SERVICE}" "${BACKUP_TIMER}"; do
        install -m 644 "${APP_DIR}/example_data/${unit}" "/etc/systemd/system/${unit}"
    done
    systemctl daemon-reload
    systemctl enable --quiet --now "${SERVICE_UNIT}" "${BACKUP_TIMER}"

    local attempt
    for ((attempt = 1; attempt <= START_ATTEMPTS; attempt++)); do
        if "${VENV_PYTHON}" - "${port}" 2>/dev/null <<'PY'
import sys
import urllib.request

urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/login", timeout=3)
PY
        then
            log "SpaManager is responding on 127.0.0.1:${port}"
            return 0
        fi
        sleep 1
    done
    journalctl -u "${SERVICE_UNIT}" -n 30 --no-pager >&2 || true
    die "SpaManager did not respond on 127.0.0.1:${port}; see the log above"
}

print_next_steps() {
    local port="$1"
    cat <<EOF

SpaManager is installed in ${APP_DIR}. It is not public yet.

Do these in order:
  1. Save the encryption key in a password manager. Backups do not include it,
     and gate and lockbox codes cannot be recovered without it:
       sudo grep '^SPA_MANAGER_DATA_KEY=' ${ENV_FILE}

  2. Create the first manager account BEFORE adding the public site. Whoever
     reaches /setup first owns the app. From your own computer:
       ssh -L 5280:127.0.0.1:${port} ${SUDO_USER:-you}@$(uname -n)
     then open http://localhost:5280/setup

  3. Point your DNS name at this VM. In the Falcon-SSM dashboard, add the
     domain as a reverse proxy to 127.0.0.1:${port}, then reload Caddy.
     Keep port ${port} closed in the firewall.
EOF
}

main() {
    check_host
    create_service_user
    install_code
    create_env_file
    local port
    port="$(configured_port)"
    start_service "${port}"
    print_next_steps "${port}"
}

main "$@"
