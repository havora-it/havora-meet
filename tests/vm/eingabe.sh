#!/bin/sh
# Eingabe für tests/vm/run-e2e.sh zusammenstellen (lokal, mit podman):
# Pakete aus den Repos bauen (debian:trixie), Testdateien dazulegen.
#
# Aufruf: eingabe.sh <arbeitsbereich> <ziel>
#   <arbeitsbereich>: Verzeichnis mit freehold-core, freehold-firewall,
#     freehold-crowdsec, freehold-proxy, freehold-identity,
#     freehold-antivirus, freehold-turn, freehold-valkey, freehold-vm
#     (Git-Repos; havora-identity hängt von havora-valkey ab); gebaut
#     wird je REF_<REPO> (Standard origin/main), dieses Repo im aktuellen
#     Stand
#   REF_CORE, REF_FIREWALL, REF_CROWDSEC, REF_PROXY, REF_IDENTITY,
#     REF_ANTIVIRUS, REF_TURN, REF_VALKEY, REF_VM: andere Stände
set -eu
ws=$(cd "$1" && pwd)
mkdir -p "$2"
out=$(cd "$2" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
image=localhost/havora-debbuild:trixie-py

if ! podman image exists "$image"; then
	printf 'FROM docker.io/library/debian:trixie\nRUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends build-essential debhelper fakeroot dh-python python3 python3-jinja2 python3-jsonschema python3-yaml >/dev/null\n' |
		podman build -q -t "$image" -f - "$work" >/dev/null
fi

build() {
	mkdir -p "$work/deb-$1"
	podman run --rm -v "$2:/src:ro,Z" -v "$work/deb-$1:/out:Z" "$image" sh -c '
		set -e
		cp -a /src /b && cd /b
		# Weitere Build-Abhängigkeiten eines Repos nachinstallieren
		fehlt=$(dpkg-checkbuilddeps 2>&1 | sed -n "s/.*unmet build dependencies: //p")
		if [ -n "$fehlt" ]; then apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get satisfy -qq -y "$fehlt" >/dev/null; fi
		dpkg-buildpackage -us -uc -b >/tmp/bau.log 2>&1 || { tail -20 /tmp/bau.log; exit 1; }
		cp ../*.deb /out/'
	cp "$work/deb-$1"/*.deb "$out/"
}

export_ref() {
	d="$work/src-$1"
	mkdir -p "$d"
	git -C "$ws/$1" archive "$2" | tar -x -C "$d"
	echo "$d"
}

rm -f "$out"/*.deb
: >"$out/staende.txt"
for r in core firewall crowdsec proxy identity antivirus turn valkey vm; do
	case $r in
	core) ref=${REF_CORE:-origin/main} ;;
	firewall) ref=${REF_FIREWALL:-origin/main} ;;
	crowdsec) ref=${REF_CROWDSEC:-origin/main} ;;
	proxy) ref=${REF_PROXY:-origin/main} ;;
	identity) ref=${REF_IDENTITY:-origin/main} ;;
	antivirus) ref=${REF_ANTIVIRUS:-origin/main} ;;
	turn) ref=${REF_TURN:-origin/main} ;;
	valkey) ref=${REF_VALKEY:-origin/main} ;;
	vm) ref=${REF_VM:-origin/main} ;;
	esac
	src=$(export_ref "freehold-$r" "$ref")
	echo "freehold-$r $ref $(git -C "$ws/freehold-$r" rev-parse --short "$ref")" >>"$out/staende.txt"
	case $r in
	vm) cp "$src/proxmox/sut-prepare.sh" "$src/proxmox/bashclub-os-sut.sh" "$out/" ;;
	*) build "$r" "$src" ;;
	esac
	case $r in
	crowdsec)
		cp "$src/upstream/apt-source.sh" "$out/crowdsec-apt-source.sh"
		cp "$src/share/keyrings/havora-thirdparty.asc" "$out/"
		;;
	proxy) cp "$src/tests/vm/checks.sh" "$src/tests/vm/backend.py" "$out/" ;;
	identity) cp "$src/tests/vm/identity-e2e.py" "$src/tests/vm/smtp-sink.py" "$out/" ;;
	esac
done
build meet "$repo"
echo "freehold-meet Arbeitsstand $(git -C "$repo" rev-parse --short HEAD)" >>"$out/staende.txt"
cp "$here/havora.yaml" "$here/meet-e2e.py" "$here/images.sh" "$out/"
cp -r "$here/pbx" "$out/"
# Messung von Bildqualität und Anlauf (läuft auf dem Proxmox, nicht in der VM)
cp -R "$here/../video" "$out/"
ls "$out"
cat "$out/staende.txt"
