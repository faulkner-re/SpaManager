#!/usr/bin/env bash
# Remove a SpaManager install made by basic_setup.sh or the README steps.
#
#   sudo bash basic_uninstall.sh            # keeps the backups and a final archive
#   sudo bash basic_uninstall.sh --purge    # deletes all data and backups too
#
# The final archive holds the data, .env, and the encryption key. If it cannot
# be written, nothing is deleted.
#
# It never edits the Caddyfile: Falcon-SSM manages that file. Python, Git, and
# Caddy are left installed.
set -euo pipefail
umask 077

APP_DIR="/opt/spa_manager"
BACKUP_DIR="/var/backups/spa_manager"
UNIT_DIR="/etc/systemd/system"
SERVICE_USER="spa_manager"
# The timer goes first, so it cannot start a backup during the removal.
UNITS=(spa_manager-backup.timer spa_manager-backup.service spa_manager.service)

log() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

confirm() {
    local purge="$1"
    printf 'This removes the SpaManager service, %s, and the user %s.\n' "${APP_DIR}" "${SERVICE_USER}"
    if [[ "${purge}" == "yes" ]]; then
        printf 'It also PERMANENTLY DELETES all records and every backup in %s.\n' "${BACKUP_DIR}"
    else
        printf 'Backups and a final archive stay in %s.\n' "${BACKUP_DIR}"
    fi
    local answer=""
    read -r -p 'Type "uninstall" to continue: ' answer || true
    [[ "${answer}" == "uninstall" ]] || die "cancelled; nothing was changed"
}

stop_services() {
    local unit
    for unit in "${UNITS[@]}"; do
        if [[ -f "${UNIT_DIR}/${unit}" ]]; then
            log "Stopping ${unit}"
            systemctl disable --quiet --now "${unit}"
        fi
    done
}

# The app is stopped, so a plain copy of the database is safe here.
save_final_archive() {
    local names=() name
    for name in data .env; do
        if [[ -e "${APP_DIR}/${name}" ]]; then
            names+=("${name}")
        fi
    done
    if [[ "${#names[@]}" -eq 0 ]]; then
        log "No data found in ${APP_DIR}"
        return 0
    fi
    # Not named like a daily archive, so a later install does not expire it.
    local archive
    archive="${BACKUP_DIR}/uninstalled-$(date +%F-%H%M%S).tar.gz"
    install -d -m 700 "${BACKUP_DIR}"
    tar -czf "${archive}" -C "${APP_DIR}" "${names[@]}" \
        || die "could not write ${archive}; nothing was deleted, but SpaManager is stopped"
    log "Saved ${archive}"
}

remove_files() {
    local unit
    for unit in "${UNITS[@]}"; do
        rm -f "${UNIT_DIR}/${unit}"
    done
    systemctl daemon-reload
    log "Deleting ${APP_DIR}"
    rm -rf "${APP_DIR}"
    if id "${SERVICE_USER}" >/dev/null 2>&1; then
        log "Deleting user ${SERVICE_USER}"
        userdel "${SERVICE_USER}"
    fi
}

main() {
    local purge="no"
    case "$*" in
        "") ;;
        --purge) purge="yes" ;;
        *) die "usage: sudo bash basic_uninstall.sh [--purge]" ;;
    esac
    [[ "${EUID}" -eq 0 ]] || die "run with sudo: sudo bash basic_uninstall.sh"
    # This script may be inside the directory it deletes.
    cd /

    confirm "${purge}"
    stop_services
    if [[ "${purge}" == "no" ]]; then
        save_final_archive
    fi
    remove_files
    if [[ "${purge}" == "yes" ]]; then
        log "Deleting ${BACKUP_DIR}"
        rm -rf "${BACKUP_DIR}"
    else
        printf '\nThe archive in %s can decrypt gate and lockbox codes. Keep it private.\n' "${BACKUP_DIR}"
    fi
    printf '\nSpaManager is removed. If it had a public site, remove its domain from the\nFalcon-SSM dashboard (or the Caddyfile) and its DNS record.\n'
}

# One line, so bash has read it all before the file is deleted.
main "$@"; exit
