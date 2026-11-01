#!/bin/sh
# Lint, Tests, Paketbau und Installationstest in Debian (als root, verändert
# das System: nur in einem Wegwerf-Container). Aufruf aus
# tests/run-in-container.sh (podman) oder direkt im CI-Container.
# $1: Quellverzeichnis (Standard: dieses Repo)
set -eu
src=$(cd "${1:-$(dirname "$0")/..}" && pwd)
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends \
	build-essential shellcheck pyflakes3 gitleaks python3-pytest python3-jinja2 python3-jsonschema \
	python3-yaml debhelper devscripts lintian fakeroot systemd iproute2 util-linux >/dev/null
cp -a "$src" /build && cd /build
sh tests/lint.sh
python3 -m pytest -q -p no:cacheprovider tests
dpkg-buildpackage -us -uc -b >/dev/null
lintian --fail-on error,warning ../havora-meet_*.deb
# Platzhalter für havora-core, havora-host, havora-proxy, havora-identity
# (eigene Repos) und podman (der Installationstest startet keinen
# Container). Version ist die Mindestversion aus debian/control
for p in havora-core havora-host havora-proxy havora-identity podman; do
	v=$(sed -n "s/.*$p (>= \([^)]*\)).*/\1/p" debian/control | head -n1)
	mkdir -p /tmp/$p/DEBIAN
	printf "Package: %s\nVersion: %s\nArchitecture: all\nMaintainer: Test <test@example.org>\nDescription: Platzhalter\n" $p "${v:-0.0.0}" > /tmp/$p/DEBIAN/control
	dpkg-deb -b /tmp/$p /tmp/$p.deb >/dev/null
done
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y /tmp/havora-core.deb /tmp/havora-host.deb /tmp/havora-proxy.deb \
	/tmp/havora-identity.deb /tmp/podman.deb >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y ../havora-meet_*.deb >/dev/null
m=/usr/share/havora/modules/meet
test -f $m/module.yaml && test -f $m/schema.json && test -f $m/crowdsec/hub.txt
python3 - "$m" <<'PY'
import sys, yaml
from pathlib import Path
m = Path(sys.argv[1])
meta = yaml.safe_load((m / "module.yaml").read_text())
for e in meta["files"]:
    assert (m / "templates" / e["template"]).is_file(), e["template"]
for q in meta["quadlets"]:
    assert (m / "quadlet" / q["file"]).is_file(), q["file"]
PY
test -x $m/bin/status && test -x $m/bin/meet-api
python3 -I $m/bin/meet-api 2>&1 | grep -q 'meet-api serve'
test -f /usr/lib/systemd/system/havora-meet-groups.service && test -f /usr/lib/systemd/system/havora-meet-groups.timer
systemd-analyze verify /usr/lib/systemd/system/havora-meet-groups.service /usr/lib/systemd/system/havora-meet-groups.timer
# Units aktiviert havora apply, nicht das Paket
test ! -e /etc/systemd/system/timers.target.wants/havora-meet-groups.timer
test -x /usr/sbin/havora-meet
test -f /usr/share/man/man8/havora-meet.8.gz
havora-meet 2>&1 | grep -q groups
echo "Installationstest OK"
