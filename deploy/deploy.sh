#!/bin/bash
set -euo pipefail
umask 022
cd /opt/telcosense-webapp
repo=https://github.com/TelcoSense/telcosense-webapp-backend.git
frontend_repo=https://github.com/TelcoSense/telcosense-webapp-frontend.git
export GIT_TERMINAL_PROMPT=0 PIP_DISABLE_PIP_VERSION_CHECK=1
unit=telcosense-webapp.service
release_pattern='^releases/[0-9a-f]{40}(-[0-9a-f]{40})?$'

fetch_main() {
    if [[ ! -d "$1" ]]; then git init --quiet --bare "$1" || return 1; fi
    git -C "$1" fetch --quiet --no-tags "$2" '+refs/heads/main:refs/remotes/origin/main' || return 1
    git -C "$1" rev-parse --verify 'refs/remotes/origin/main^{commit}'
}

build_frontend() (
    # The public frontend archive includes the exported design files.
    umask 077
    local work
    work=$(mktemp -d)
    trap 'rm -rf -- "$work"' EXIT
    git -C frontend archive "$frontend_commit" | tar -x -C "$work"
    (
        cd "$work"
        bun install --ignore-scripts --frozen-lockfile
        bun --bun run build
        test -s dist/index.html
        [[ -z $(find dist -type l -print -quit) ]]
    )
    cp -R "$work/dist" "$release/public"
    chmod -R a+rX "$release/public"
)

activate() {
    if [[ -n "$1" ]]; then
        [[ "$1" =~ $release_pattern && -x "$1/.venv/bin/python" ]] || return 1
        ln -sfnT "$1" current.new || return 1
        mv -Tf current.new current || return 1
    else
        # The unit's path condition prevents startup after a failed first install.
        rm -f current || return 1
    fi
    sudo -n /usr/bin/systemctl restart "$unit"
}

healthy() {
    local attempt response expected=${1#releases/}
    for attempt in {1..20}; do
        if systemctl is-active --quiet "$unit" &&
            response=$(curl -q --noproxy '*' -fs --max-time 2 http://127.0.0.1:5001/healthz) &&
            [[ "$response" == "${expected%%-*}" ]]; then
            return 0
        fi
        sleep 1
    done
    return 1
}

rollback() {
    local previous
    previous=$(cat pending)
    echo "Restoring ${previous:-empty installation}" >&2
    activate "$previous"
    if [[ -n "$previous" ]]; then
        healthy "$previous" || { echo "Rollback health check failed" >&2; exit 1; }
    fi
    rm -f pending
}

# systemd serializes timer and manual starts. Recover interrupted switches first.
if [[ -f pending ]]; then rollback; fi
commit=$(fetch_main repository "$repo")
frontend_commit=$(fetch_main frontend "$frontend_repo")
[[ "$commit" =~ ^[0-9a-f]{40}$ && "$frontend_commit" =~ ^[0-9a-f]{40}$ ]]
pair=$commit-$frontend_commit
release=releases/$pair
previous=$(readlink current || true)
if [[ "$previous" == "$release" ]]; then exit 0; fi
if [[ -f failed && $(cat failed) == "$pair" ]]; then
    echo "Skipping failed $pair until main changes or the failed marker is cleared"
    exit 0
fi

echo "Preparing backend $commit and frontend $frontend_commit"
mkdir -p releases
if [[ -d "$release" ]]; then rm -rf -- "$release"; fi
mkdir "$release"
git -C repository archive "$commit" backend tests db_check.py config.ini.dist serve.py wsgi.py register_user.py requirements.txt deploy/requirements.lock |
    tar -x -C "$release"
(
    cd "$release"
    echo "$commit" > REVISION
    python3 -m venv .venv
    .venv/bin/python -m pip install --quiet --only-binary=:all: --require-hashes -r deploy/requirements.lock
    .venv/bin/python -m pip check
    .venv/bin/python -m unittest discover -s tests -v
)
build_frontend

echo "$previous" > pending.new
mv -T pending.new pending
if ! activate "$release" || ! healthy "$release"; then
    echo "$pair" > failed
    rollback
    exit 1
fi
rm -f pending failed
echo "Deployed $pair"
for old in releases/*; do
    if [[ "$old" =~ $release_pattern && "$old" != "$release" && "$old" != "$previous" ]]; then
        rm -rf -- "$old"
    fi
done
