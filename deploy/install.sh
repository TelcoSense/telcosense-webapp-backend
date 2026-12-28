#!/bin/bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
(( EUID == 0 )) || { echo "Run with sudo bash deploy/install.sh" >&2; exit 1; }
cd "$(dirname "$0")"
for tool in git curl tar python3 sudo visudo systemctl useradd runuser ssh-keygen; do
    command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; }
done
[[ -x /usr/local/bin/bun ]] || { echo "Install Bun in /usr/local/bin/bun first" >&2; exit 1; }
python3 -I -c 'import sys, venv, ensurepip; sys.exit(0 if (3, 10) <= sys.version_info[:2] <= (3, 13) else "Python 3.10 to 3.13 required")'

app=telcosense-webapp
updater=$app-deploy
visudo -cf "$updater.sudoers"
for user in "$app" "$updater"; do
    if ! id "$user" >/dev/null 2>&1; then
        useradd --system --user-group --home-dir "/var/lib/$user" --shell /usr/sbin/nologin "$user"
    fi
    [[ $(id -u "$user") != 0 && $(id -gn "$user") == "$user" ]]
done
install -d -o "$updater" -g "$updater" -m 0700 "/var/lib/$updater"
keys="/var/lib/$updater/.ssh"
install -d -o "$updater" -g "$updater" -m 0700 "$keys"
if [[ ! -f "$keys/id_ed25519" ]]; then
    runuser -u "$updater" -- ssh-keygen -q -t ed25519 -N '' -C "$updater" -f "$keys/id_ed25519"
fi
install -m 0644 github_known_hosts "/etc/$updater.github_known_hosts"
install -d -o "$updater" -g "$updater" -m 0755 "/opt/$app"
install -d -o root -g "$app" -m 0750 "/etc/$app"
install -m 0644 nginx-http.conf nginx-site.conf "/etc/$app/"
if [[ ! -e "/etc/$app/config.ini" ]]; then
    install -o root -g "$app" -m 0640 ../config.ini.dist "/etc/$app/config.ini"
fi
install -d -m 0755 /usr/local/libexec
install -m 0755 deploy.sh "/usr/local/libexec/$updater"
install -m 0440 "$updater.sudoers" "/etc/sudoers.d/$updater"
install -m 0644 "$app.service" "$updater.service" "$updater.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable "$app.service"
echo "Add this public key as a read-only deploy key on TelcoSense/telcosense-design"
cat "$keys/id_ed25519.pub"
echo "Edit /etc/$app/config.ini before starting $updater.service. See deploy/README.md."
