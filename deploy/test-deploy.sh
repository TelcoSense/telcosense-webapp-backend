#!/bin/bash
# Real Git and release switches, with service control and builds simulated.
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
export PATH="$tmp/bin:$PATH" HOME="$tmp/home"
mkdir -p "$tmp"/{bin,home,vm,origin/backend,origin/tests,origin/deploy}
sed -e "s|^cd /opt/telcosense-webapp$|cd $tmp/vm|" -e "s|^repo=.*|repo=$tmp/origin|" \
    -e "s|^frontend_repo=.*|frontend_repo=$tmp/web|" -e "s|^design_repo=.*|design_repo=$tmp/design|" \
    deploy/deploy.sh > "$tmp/deploy.sh"
cp .gitattributes "$tmp/origin/"
cd "$tmp"
cat > bin/python3 <<'PYTHON'
#!/bin/bash
set -eu
[[ "$*" == "-m venv .venv" ]]
mkdir -p .venv/bin
ln -s "$(command -v test-python)" .venv/bin/python
PYTHON
cat > bin/test-python <<'PYTHON'
#!/bin/bash
if [[ "$*" == "-m unittest "* && -f tests/broken ]]; then exit 1; fi
PYTHON
cat > bin/bun <<'BUN'
#!/bin/bash
set -eu
case "$*" in
    'run design:export') grep -qx pinned vendor/telcosense-design/source ;;
    'install --ignore-scripts --frozen-lockfile') test -f bun.lock ;;
    '--bun run build')
        [[ ! -e broken ]]
        mkdir dist
        cp version dist/index.html
        ;;
    *) exit 1 ;;
esac
BUN
cat > bin/sudo <<'SUDO'
#!/bin/bash
[[ "$*" == "-n /usr/bin/systemctl restart telcosense-webapp.service" ]] || exit 1
echo restart >> restarts
SUDO
cat > bin/systemctl <<'SYSTEMCTL'
#!/bin/bash
[[ "$*" == "is-active --quiet telcosense-webapp.service" && ! -f current/tests/inactive ]]
SYSTEMCTL
cat > bin/curl <<'CURL'
#!/bin/bash
if [[ -f current/tests/bad-http ]]; then exit 1; fi
if [[ -f current/tests/stale ]]; then echo old; exit 0; fi
cat current/REVISION
CURL
ln -s /bin/true bin/sleep
chmod +x bin/{sudo,systemctl,curl,python3,test-python,bun}
save() {
    git -C "$1" add .
    git -C "$1" -c user.name=Test -c user.email=test@example.org commit -qm "$2"
}
git init -q -b main design
echo pinned > design/source
save design pinned
git init -q -b main web
git clone -q "$tmp/design" web/vendor/telcosense-design
git -C web update-index --add --cacheinfo "160000,$(git -C design rev-parse HEAD),vendor/telcosense-design"
echo updated > design/source
save design newer
touch web/bun.lock
echo '$Format:%H$' > web/version
echo 'version export-subst' > web/.gitattributes
save web initial
git init -q -b main origin
touch origin/{db_check.py,config.ini.dist,requirements.txt,deploy/requirements.lock,serve.py,wsgi.py,register_user.py,backend/__init__.py,backend/tasks.py,tests/ok}
commit() {
    save origin "$1"
    revision=$(git -C origin rev-parse HEAD)-$(git -C web rev-parse HEAD)
}
reject() {
    if bash deploy.sh; then echo "Unexpected deployment success" >&2; exit 1; fi
}
touch origin/tests/bad-http
commit first-failure
reject
[[ ! -L vm/current && $(cat vm/failed) == "$revision" ]]
bash deploy.sh
[[ $(wc -l < vm/restarts) == 2 ]]
rm origin/tests/bad-http
commit first-good
bash deploy.sh
good=releases/$revision
[[ $(readlink vm/current) == "$good" && ! -e vm/failed && ! -e vm/current/backend/tasks.py ]]
[[ $(cat vm/current/public/index.html) == "$(git -C web rev-parse HEAD)" && ! -e vm/current/public/vendor ]]
bash deploy.sh
[[ $(wc -l < vm/restarts) == 3 ]]
touch origin/tests/broken
commit failed-tests
reject
[[ $(wc -l < vm/restarts) == 3 && $(readlink vm/current) == "$good" ]]
rm origin/tests/broken
for failure in inactive stale bad-http; do
    touch "origin/tests/$failure"
    commit "failed $failure"
    reject
    [[ $(readlink vm/current) == "$good" && ! -e vm/pending ]]
    rm "origin/tests/$failure"
done
echo "$good" > vm/pending
ln -sfn "releases/$revision" vm/current
bash deploy.sh
[[ $(readlink vm/current) == "$good" && ! -e vm/pending ]]
commit second-good
bash deploy.sh
[[ $(readlink vm/current) == "releases/$revision" && -d vm/$good ]]
touch web/broken
save web broken
reject
[[ $(readlink vm/current) == "releases/$revision" ]]
rm web/broken
touch web/new
save web frontend-only
bash deploy.sh
[[ $(cat vm/current/public/index.html) == "$(git -C web rev-parse HEAD)" ]]
[[ $(cat vm/current/REVISION) == "$(git -C origin rev-parse HEAD)" && -d vm/releases/$revision ]]
[[ $(find vm/releases -mindepth 1 -maxdepth 1 -type d | wc -l) == 2 ]]
echo "Deployment checks passed"
