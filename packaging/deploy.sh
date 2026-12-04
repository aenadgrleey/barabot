#!/usr/bin/env bash
# Deploy a git ref of barabot to the installation this script lives in and restart its service.
# Run on the server. Same scheme as tgmux/deploy/deploy.sh: dev is where work lands, a push deploys.
#
#   installation          branch  service                 installed as
#   /opt/barabot          prod    barabot.service         /usr/local/bin/barabot-deploy
#   /opt/barabot-stage    stage   barabot-stage.service   /usr/local/bin/barabot-stage-deploy
#
# Stage runs the debug bot and reads listings from prod's database (MIRROR_FROM), so any
# branch can be tried there with `git push -f origin HEAD:stage`.
#
#   barabot-deploy                 deploy the latest origin/prod
#   barabot-deploy REF             deploy a tag or commit: checkout, uv sync, validate, restart;
#                                  roll back on failure; nothing happens if REF is already deployed
#   barabot-deploy --dry-run [REF] print what would happen
#   barabot-deploy --check [REF]   validate the currently deployed commit without restarting
#   barabot-deploy --auto          what barabot-deploy.timer runs every minute: deploy origin/prod if it
#                                  moved; silent otherwise; skips a commit that already failed
#
# Dependencies come from uv.lock: `uv sync --locked` into the installation's .venv with the
# tgmux extra and without dev tools. Validation is `python -m barabot run --check`:
# offline, config and setup only.
# config/ and data/ are not in git, so checkouts never touch them. Results are
# logged to journald as barabot-deploy or barabot-stage-deploy (notice on success, error on failure); whatever reads
# the journal decides where they go.
set -Eeuo pipefail

# The checkout below rewrites this very file; bash reads scripts lazily, so run from a copy.
# The installation is where the script lives, through any symlink, so find it before copying.
if [[ -z ${BARABOT_DEPLOY_COPY-} ]]; then
    self=$(readlink -f -- "$0")
    export BARABOT_DEPLOY_ROOT=${self%/packaging/deploy.sh}
    copy=$(mktemp "${TMPDIR:-/tmp}/barabot-deploy.XXXXXX")
    cp -- "$0" "$copy"
    BARABOT_DEPLOY_COPY=$copy exec bash "$copy" "$@"
fi
trap 'rm -f -- "$BARABOT_DEPLOY_COPY"' EXIT

root=$BARABOT_DEPLOY_ROOT
case ${root##*/} in
    barabot) name=barabot branch=prod ;;
    barabot-stage) name=barabot-stage branch=stage ;;
    *) printf 'error: %s is neither /opt/barabot nor /opt/barabot-stage\n' "$root" >&2; exit 1 ;;
esac

usage() {
    printf 'Usage: %s-deploy [--check|--dry-run|--auto] [REF]   (REF defaults to origin/%s)\n' "$name" "$branch" >&2
}

mode=activate
case "${1-}" in
    --check|--dry-run|--auto) mode=${1#--}; shift ;;
    -h|--help) usage; exit 0 ;;
esac
[[ $# -le 1 ]] || { usage; exit 2; }
[[ $mode != auto || $# -eq 0 ]] || { printf 'error: --auto always deploys origin/%s\n' "$branch" >&2; exit 2; }
ref=${1:-origin/$branch}
[[ $ref != -* ]] || { printf 'error: REF must not begin with a dash\n' >&2; exit 2; }

python="$root/.venv/bin/python"
uv=$(command -v uv || printf /usr/local/bin/uv)
unit=$name.service
units=("$name.service" "$name-deploy.service" "$name-deploy.timer")
settle=10              # seconds the service must stay up after a restart
state_dir=/root/.local/state/$name
failed_file=$state_dir/deploy-failed   # commit the timer must not retry

# barabot.service hides /root, so the venv must run on the system python3, never on a
# python uv downloads into /root/.local/share/uv. The timer's unit has no HOME, so the
# cache location is explicit. Bytecode is compiled here: the service cannot write .venv.
export UV_NO_MANAGED_PYTHON=1 UV_PYTHON_DOWNLOADS=never UV_CACHE_DIR=${UV_CACHE_DIR:-/root/.cache/uv}
sync=("$uv" sync --directory "$root" --locked --extra tgmux --no-dev --compile-bytecode --quiet)

if [[ $mode == dry-run ]]; then
    printf 'DRY RUN: git -C %q fetch, checkout --detach %q\n' "$root" "$ref"
    printf 'DRY RUN: %s, install changed systemd units, then barabot run --check\n' "${sync[*]}"
    printf 'DRY RUN: systemctl restart %q, require it active after %ss; on failure restore the previous commit\n' \
        "$unit" "$settle"
    exit 0
fi

[[ -d $root/.git ]] || { printf 'error: %s is not a git work tree\n' "$root" >&2; exit 1; }
[[ -x $python ]] || { printf 'error: missing %s (%s)\n' "$python" "${sync[*]}" >&2; exit 1; }
[[ -f $root/config/.env ]] || { printf 'error: missing %s/config/.env\n' "$root" >&2; exit 1; }
mkdir -p -m 700 "$state_dir"

# One deploy at a time: the timer gives way, a manual run waits for it.
exec 9>"/run/lock/$name-deploy.lock"
if [[ $mode == auto ]]; then
    flock -n 9 || exit 0
else
    flock -w 300 9 || { printf 'error: another deploy is still running\n' >&2; exit 1; }
fi

log_event() {   # $1: syslog priority (notice, err), $2: text
    logger -t "$name-deploy" -p "user.$1" -- "$2" 2>/dev/null || printf '%s\n' "$2" >&2
}

git_root=(git -C "$root")
if ! "${git_root[@]}" fetch --quiet --prune --tags origin; then
    [[ $mode == auto ]] && exit 0   # network blip: try again next minute
    printf 'warning: git fetch failed, using local refs\n' >&2
fi
target=$("${git_root[@]}" rev-parse --verify --end-of-options "${ref}^{commit}") || {
    printf 'error: REF does not resolve to a commit: %s\n' "$ref" >&2
    exit 1
}
old_ref=$("${git_root[@]}" rev-parse --verify HEAD)

if [[ $mode == auto ]]; then
    [[ $target != "$old_ref" ]] || exit 0
    if [[ -f $failed_file && $(<"$failed_file") == "$target" ]]; then
        exit 0   # already failed and rolled back; waits for the next push to the branch
    fi
    if ! systemctl is-active --quiet "$unit"; then
        printf 'skip: %s is not running (stopped on purpose?); deploy by hand: %s-deploy\n' "$unit" "$name"
        exit 0
    fi
fi

# Work lands on dev and is promoted with `git push origin dev:prod`; show what is still waiting.
if [[ $mode != auto && $branch == prod && $ref == origin/prod ]] \
        && waiting=$("${git_root[@]}" rev-list --count origin/prod..origin/dev 2>/dev/null) \
        && (( waiting > 0 )); then
    printf 'note: dev is %s commit(s) ahead of prod (promote: git push origin dev:prod)\n' "$waiting" >&2
fi

"${git_root[@]}" diff --quiet -- && "${git_root[@]}" diff --cached --quiet -- || {
    printf 'error: %s has local modifications\n' "$root" >&2
    exit 1
}

install_units() {
    local changed=0 file
    for file in "${units[@]}"; do
        [[ -f $root/packaging/systemd/$file ]] || continue
        if ! cmp -s "$root/packaging/systemd/$file" "/etc/systemd/system/$file"; then
            cp -- "$root/packaging/systemd/$file" "/etc/systemd/system/$file"
            changed=1
        fi
    done
    if (( changed )); then
        systemctl daemon-reload
        systemctl enable --quiet "$unit" "$name-deploy.timer" 2>/dev/null || true
        systemctl start "$name-deploy.timer" 2>/dev/null || true
    fi
}

install() {
    if [[ -f $root/uv.lock ]]; then
        "${sync[@]}"
    else
        # A commit from before the move to uv, reached by rolling back across it.
        # Drop this branch once prod's previous commit has uv.lock as well.
        "$uv" pip install --quiet --python "$python" --compile-bytecode -r "$root/requirements-tgmux.txt"
    fi && install_units
}

if [[ $mode == check ]]; then
    [[ $# -eq 0 || $target == "$old_ref" ]] || {
        printf 'error: --check REF must be the deployed commit (%s)\n' "$old_ref" >&2
        exit 1
    }
    (cd "$root" && "$python" -m barabot run --check)
    exit 0
fi

(( EUID == 0 )) || { printf 'error: activation must run as root\n' >&2; exit 1; }
[[ -x $uv ]] || { printf 'error: uv is not installed (see the first install in README.md)\n' >&2; exit 1; }

if [[ $target == "$old_ref" ]] && systemctl is-active --quiet "$unit"; then
    printf '%s is already at %s (%s) and running; nothing to do\n' "$unit" "${target:0:7}" "$ref"
    exit 0
fi
changes=$("${git_root[@]}" log --oneline --no-decorate "$old_ref..$target" -- 2>/dev/null | head -10 || true)
printf 'deploying %s: %s -> %s\n' "$ref" "${old_ref:0:7}" "${target:0:7}"
[[ -z $changes ]] || printf '%s\n' "$changes" | sed 's/^/  /'

restore() {
    "${git_root[@]}" checkout --detach --quiet "$old_ref"
    install
}

started_ok() {
    systemctl restart "$unit" || return 1
    sleep "$settle"
    systemctl is-active --quiet "$unit"
}

failed() {   # $1: what failed
    printf '%s\n' "$target" > "$failed_file"
    log_event err "❌ ${name}: деплой ${target:0:7} (${ref}) не прошёл: $1. Откат на ${old_ref:0:7}. Автодеплой ждёт следующего push в ${branch}."
}

# Stage has no Telegram session: a commit from before the mirror scraper would start without one.
if [[ $branch == stage ]] && ! "${git_root[@]}" cat-file -e "$target:barabot/domains/scraper/mirror.py" 2>/dev/null; then
    printf 'error: %s has no mirror scraper; rebase it on dev first\n' "${target:0:7}" >&2
    failed "в коммите нет mirror-скрейпера, нужен rebase на dev"
    exit 1
fi

"${git_root[@]}" checkout --detach --quiet "$target"
if ! install || ! (cd "$root" && "$python" -m barabot run --check); then
    printf 'error: candidate validation failed; restoring %s\n' "$old_ref" >&2
    restore
    failed "проверка (install / run --check)"
    exit 1
fi

if started_ok; then
    rm -f -- "$failed_file"
    printf '%s is active at %s\n' "$unit" "$target"
    log_event notice "🚀 ${name}: выкачено ${target:0:7} (${ref}, было ${old_ref:0:7})${changes:+$'\n'$changes}"
    exit 0
fi

printf 'error: %s did not stay up; restoring %s and restarting once\n' "$unit" "$old_ref" >&2
journalctl -u "$unit" -n 20 --no-pager >&2 || true
restore
if started_ok; then
    printf 'rollback restored %s\n' "$old_ref" >&2
    failed "сервис не поднялся"
else
    printf 'error: rollback restored code but the service did not recover\n' >&2
    failed "сервис не поднялся, и после отката тоже не работает, нужна ручная проверка"
fi
exit 1
