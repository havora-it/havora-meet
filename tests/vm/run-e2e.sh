#!/bin/sh
# Befehle für die Gegenseite werden bewusst lokal zusammengesetzt
# shellcheck disable=SC2029,SC2086,SC1111
# E2E havora-meet auf dem Proxmox der Sandbox (als root dort): frische VM
# mit bashclub OS aus der ISO (16 GB RAM), Minimalausstattung (core, host,
# firewall, crowdsec, identity, proxy, antivirus) plus havora-turn und
# havora-meet aus <eingabe>, havora apply, Container healthy. Dann von außen
# (Namespace extern, 192.0.2.7): Konferenz nach SSO-Anmeldung (Authelia mit
# TOTP → meet-api → JWT) anlegen, Gast ohne Konto, Videobridge per ICE,
# TURN-Zugang über XEP-0215 bei coturn, Telefoneinwahl (Asterisk meldet
# sich bei einer Test-Telefonanlage an, Anruf mit PIN landet über Jigasi in
# der Konferenz), kein offener SIP-Port, nmap, Neustart mit Tang. Danach VM
# löschen (--keep: behalten).
#
# Aufruf: run-e2e.sh <eingabe> [--keep]
# <eingabe>: aus tests/vm/eingabe.sh
# VMID, IP, MAC, PORT: Test-VM und Port des Antwortdatei-Servers
# IMAGES=override: Images aus registry.havora-it.de/meet-e2e/… (vor der
#   Veröffentlichung durch freehold-images, tests/vm/images.sh)
# SKIP_SETUP=1: VM aus einem früheren Lauf (--keep) weiterverwenden, nur
#   die Pakete aus <eingabe> neu installieren (Fehlersuche)
set -u
input=$(cd "$1" && pwd)
keep=${2:-}
vmid=${VMID:-9294}
ip=${IP:-10.91.0.194}
mac=${MAC:-52:54:00:91:01:94}
infra=10.91.0.20
domain=e2e.example.org
failed=0
out=/tmp/e2e-meet-$vmid
: >"$out-messung.txt"
ssh_opts="-o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5"
sut() { timeout 900 ssh $ssh_opts "root@$ip" "cd /; $*"; }
# Erstes apply zieht etwa 3,5 GB Images (Jitsi) aus der Test-Registry
sut_long() { timeout 3600 ssh $ssh_opts "root@$ip" "cd /; $*"; }
infra() { timeout 300 ssh $ssh_opts "debian@$infra" "$@"; }
check() {
	name=$1
	shift
	if "$@" >"$out-check.txt" 2>&1; then
		echo "OK     $name"
		grep '^OK ' "$out-check.txt" | sed 's/^OK /       /'
	else
		echo "FEHLER $name"
		sed 's/^/       /' "$out-check.txt" | tail -15
		failed=$((failed + 1))
	fi
	grep '^MESSUNG ' "$out-check.txt" | sed 's/^MESSUNG //' >>"$out-messung.txt"
}
wait_sut() {
	sleep 15
	for _ in $(seq 60); do sut true 2>/dev/null && return 0; sleep 5; done
	return 1
}
pc() { sut "E2E_DOMAIN=$domain bash /root/e2e/checks.sh $*"; }
id_e2e() { sut "python3 /root/identity-e2e.py $*"; }
# meet-e2e.py von außen (Namespace extern, Quelle 192.0.2.7) bzw. vom Server
ext() { sut "ip netns exec extern env MEET_ADDR=192.0.2.1 E2E_DOMAIN=$domain python3 /root/meet-e2e.py $*"; }
loc() { sut "env MEET_ADDR=127.0.0.1 E2E_DOMAIN=$domain python3 /root/meet-e2e.py $*"; }
as_meet="runuser -u hv-meet -- env XDG_RUNTIME_DIR=/run/user/\$(id -u hv-meet)"
ast() { sut "systemd-run --quiet --machine=hv-meet@ --user --pipe --wait podman exec havora-meet-sip asterisk -rx '$*'"; }
registered() {
	for _ in $(seq 36); do
		ast "pjsip show registrations" | grep -q Registered && ast "pjsip show contacts" | grep 'jigasi/' | grep -q Avail && break
		sleep 5
	done
	ast "pjsip show registrations" | grep 'pbx/'
	ast "pjsip show contacts" | grep 'Contact:  [jp]'
	ast "pjsip show registrations" | grep -q Registered || return 1
	ast "pjsip show contacts" | grep 'jigasi/' | grep -q Avail || return 1
	sut "podman exec e2e-pbx asterisk -rx 'pjsip show contacts'" | grep '4977/' | tee /dev/stderr | grep -q 'sip:4977@192.0.2.1'
}
containers_locked() {
	sut "$as_meet podman inspect -f '{{.Name}} {{.HostConfig.ReadonlyRootfs}} {{.EffectiveCaps}}' havora-meet-prosody havora-meet-jicofo havora-meet-jvb havora-meet-web havora-meet-api havora-meet-jigasi havora-meet-sip" >"$out-caps.txt" || return 1
	cat "$out-caps.txt"
	[ "$(grep -vc 'true \[\]' "$out-caps.txt")" -eq 0 ] && [ "$(wc -l <"$out-caps.txt")" -eq 7 ] &&
		sut "test \$(systemctl --user -M hv-meet@ show -P MemoryMax havora-meet-jvb.service) = 1342177280"
}
healthy() {
	sut "havora status --json" | python3 -c '
import json, sys
for c in json.load(sys.stdin)["containers"]:
    if c["service"] == sys.argv[1] and not c["oneshot"]:
        print(c["component"], c["active_state"], c["health"], c["image"])' "$1" >"$out-containers.txt" || return 1
	cat "$out-containers.txt"
	for c in $2; do
		grep -q "^$c active healthy registry.havora-it.de/havora-$1/" "$out-containers.txt" || return 1
	done
	[ "$(wc -l <"$out-containers.txt")" -eq "$(echo $2 | wc -w)" ]
}
# Ausdruck des Wiederherstellungsschlüssels (havora-core >= 0.12.0) macht
# der Test nicht: Diese WARN zählt hier nicht
recovery='"Havora Wiederherstellung"'
# Ohne Internet in der Sandbox scheitert fangfrisch (Zusatzsignaturen von
# havora-antivirus, WARN): zählt hier ebenfalls nicht
fangfrisch='"Havora Virensignaturen"'
status_green() {
	for _ in $(seq 24); do
		ssh $ssh_opts root@$ip "! /usr/lib/check_mk_agent/local/havora | grep -v 'Havora Backup' | grep -E '^[123] ' | grep -v '$recovery' | grep -v '$fangfrisch'" && return 0
		sleep 10
	done
	ssh $ssh_opts root@$ip /usr/lib/check_mk_agent/local/havora | grep -v 'Havora Backup' | grep -E '^[123] '
	return 1
}
memory() {
	sut "for c in prosody jicofo jvb web api jigasi sip; do echo MESSUNG Speicher \$c $1: \$((\$(systemctl --user -M hv-meet@ show -P MemoryCurrent havora-meet-\$c.service 2>/dev/null || echo 0) / 1048576)) MiB; done
		echo MESSUNG Speicher $1 gesamt: \$(LC_ALL=C free -m | awk '/^Mem:/ {print \$3 \" MiB belegt, \" \$7 \" MiB verfügbar von \" \$2}')"
}
# Messung erster Start: je Unit Start (systemd) → Pull fertig → create →
# start → READY, aus podman events (Uhrzeit) und den Zeitstempeln der Unit
startup_timing() {
	sut "cd /; u=\$(id -u hv-meet)
		runuser -u hv-meet -- env XDG_RUNTIME_DIR=/run/user/\$u podman events --since 3h --until 1s \
			--filter type=image --filter type=container --format '{{.Time}} {{.Type}} {{.Status}} {{.Name}}' 2>/dev/null |
			grep -E ' (pull|create|init|start) ' | sed 's/^/       ereignis /' | head -80
		for c in prosody jicofo jvb web api jigasi sip; do
			unit=havora-meet-\$c.service
			echo MESSUNG \$c Unit-Start \$(systemctl --user -M hv-meet@ show -P InactiveExitTimestamp \$unit) READY \$(systemctl --user -M hv-meet@ show -P ActiveEnterTimestamp \$unit)
		done
		runuser -u hv-meet -- env XDG_RUNTIME_DIR=/run/user/\$u podman system df 2>/dev/null | sed 's/^/       /'
		g=\$(runuser -u hv-meet -- env XDG_RUNTIME_DIR=/run/user/\$u podman info --format '{{.Store.GraphRoot}}' 2>/dev/null)
		echo MESSUNG Storage \$g: \$(du -sh \$g 2>/dev/null | cut -f1), Ebenen \$(ls \$g/overlay 2>/dev/null | wc -l)
		runuser -u hv-meet -- env XDG_RUNTIME_DIR=/run/user/\$u podman info --format 'MESSUNG Treiber {{.Store.GraphDriverName}} {{.Store.GraphOptions}} idmap={{.Host.IDMappings}}' 2>/dev/null | cut -c1-300
		true"
}
# Test-Telefonanlage (Asterisk aus dem Image havora-meet/asterisk, rootful)
# im Namespace extern: Registrar für die Nebenstelle 4977
pbx_start() {
	cert=${1:-pbx}
	sut "set -e
		# TLS: eigene Test-CA (im Host vertraut), Zertifikat für pbx.e2e-pbx.test,
		# Name per unbound auf 192.0.2.7 (Asterisk liest /etc/hosts nicht)
		d=/root/e2e-pbx-tls
		if [ ! -s \$d/ca.pem ]; then
			install -d -m 700 \$d
			openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 30 -subj '/CN=E2E PBX CA' \
				-addext 'basicConstraints=critical,CA:TRUE' -keyout \$d/ca.key -out \$d/ca.pem 2>/dev/null
			openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj '/CN=pbx.e2e-pbx.test' \
				-keyout \$d/pbx.key -out \$d/pbx.csr 2>/dev/null
			printf 'subjectAltName=DNS:pbx.e2e-pbx.test\\n' >\$d/ext
			openssl x509 -req -in \$d/pbx.csr -CA \$d/ca.pem -CAkey \$d/ca.key -CAcreateserial -days 30 \
				-extfile \$d/ext -out \$d/pbx.pem 2>/dev/null
			# Fremdes Zertifikat (unbekannte CA) für die Gegenprobe
			openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 30 -subj '/CN=pbx.e2e-pbx.test' \
				-addext 'subjectAltName=DNS:pbx.e2e-pbx.test' -keyout \$d/fremd.key -out \$d/fremd.pem 2>/dev/null
			cp \$d/ca.pem /usr/local/share/ca-certificates/e2e-pbx.crt
			update-ca-certificates >/dev/null
			install -d /etc/unbound/unbound.conf.d
			printf 'server:\\n  local-zone: \"e2e-pbx.test.\" static\\n  local-data: \"pbx.e2e-pbx.test. 60 IN A 192.0.2.7\"\\n' \
				>/etc/unbound/unbound.conf.d/e2e-pbx.conf
			! systemctl is-active -q unbound || systemctl restart unbound
		fi
		cert=$cert
		install -d /root/e2e/pbx/tls
		cp \$d/\$cert.pem /root/e2e/pbx/tls/pbx.pem
		cp \$d/\$cert.key /root/e2e/pbx/tls/pbx.key
		podman rm -f e2e-pbx >/dev/null 2>&1 || true
		chmod -R a+rX /root/e2e/pbx
		podman run -d --name e2e-pbx --network ns:/run/netns/extern -v /root/e2e/pbx:/etc/asterisk:ro \
			--tmpfs /var/spool/asterisk:rw,mode=1777 --tmpfs /var/log/asterisk:rw,mode=1777 \
			--tmpfs /var/run/asterisk:rw,mode=1777 registry.havora-it.de/havora-meet/asterisk:22 asterisk -f -n -q >/dev/null
		timeout 60 sh -c 'until podman exec e2e-pbx asterisk -rx \"core show uptime\" >/dev/null 2>&1; do sleep 2; done'
		echo OK Test-Telefonanlage pbx.e2e-pbx.test 192.0.2.7:5161 TLS im Namespace extern, Zertifikat \$cert"
}
# Gegenprobe: Telefonanlage mit Zertifikat einer unbekannten CA, Asterisk
# darf sich nicht anmelden; danach wieder das richtige
tls_untrusted() {
	pbx_start fremd || return 1
	ast "pjsip send register pbx" >/dev/null
	sut "timeout 120 sh -c 'until journalctl -q -t asterisk --since -2min | grep -q \"certificate is untrusted\"; do sleep 3; done'; journalctl -q -t asterisk --since -2min | grep -m1 'certificate is untrusted'" || return 1
	rc=0
	ast "pjsip show registrations" | grep 'pbx/' | tee /dev/stderr | grep -q ' Registered' && rc=1
	pbx_start || return 1
	ast "pjsip send register pbx" >/dev/null
	return $rc
}
# Bildqualität und Anlauf mit drei echten Browsern (Chromium, 1080p-Kamera aus
# einer Y4M-Datei) vom Proxmox aus (tests/video/messen.sh ziel), alle mit dem
# JWT von e2e-anna; VIDEO_MESSUNG=0 überspringt. Erwartet (meet.video
# Standard: 1080p, kein P2P): zu zweit empfangen beide spätestens nach
# 30 s 1080p, zu dritt mindestens 360p
video_quality() {
	jwt=$(sut "python3 -c 'import json; print(json.load(open(\"/root/meet-e2e.json\"))[\"jwt\"])'") || return 1
	JWT=$jwt WORK=/var/tmp/havora-video-$vmid sh "$input/video/messen.sh" ziel "https://meet.$domain" "$ip" e2e 3 45 || return 1
	python3 - "/var/tmp/havora-video-$vmid/e2e.json" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
two, three = r["phasen"][0]["streams"], r["phasen"][1]["streams"]
assert len(two) >= 2 and len(three) >= 6, (len(two), len(three))
late = [s for s in two if s["ab_1080p_s"] is None or s["ab_1080p_s"] > 30]
assert not late, f"zu zweit nicht nach 30 s in 1080p: {late}"
low = [s for s in three if s["hoehe_ende"] < 360]
assert not low, f"zu dritt unter 360p: {low}"
print("OK zu zweit 1080p nach " + ", ".join(f"{s['ab_1080p_s']:.1f}" for s in two) + " s")
PY
}
# Anpassung an die Bandbreite: tc auf dem Server drosselt den Empfang von B
# (Videobridge → Browser) auf 1,5 Mbit/s und gibt ihn wieder frei. Erwartet:
# Schritt auf eine Zwischenstufe (nicht 1080p → 270p/180p) und zurück
video_adapt() {
	jwt=$(sut "python3 -c 'import json; print(json.load(open(\"/root/meet-e2e.json\"))[\"jwt\"])'") || return 1
	JWT=$jwt WORK=/var/tmp/havora-video-$vmid MESS_ARGS="--profil 20,1.5,20 --phase-s 40 --richtung down --tc ssh:root@$ip" \
		sh "$input/video/messen.sh" ziel "https://meet.$domain" "$ip" e2e-anpassung 2 30 || return 1
	python3 - "/var/tmp/havora-video-$vmid/e2e-anpassung.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))["profil"]["stufen"]
voll, knapp, zurueck = s[0], s[1], s[2]
assert voll["hoehe_ende"] >= 720, f"ohne Grenze unter 720p: {voll}"
# Zwischenstufe: 540p (bei CPU-Last des Senders 360p), nicht die unterste Ebene
assert 360 <= knapp["hoehe_ende"] < voll["hoehe_ende"], f"1,5 Mbit/s nicht auf Zwischenstufe: {knapp}"
assert zurueck["hoehe_ende"] >= 720, f"nach Freigabe nicht zurück auf ≥ 720p: {zurueck}"
print(f"OK Anpassung {voll['hoehe_ende']:g}p → {knapp['hoehe_ende']:g}p bei 1,5 Mbit/s "
      f"({knapp['anpassung_s']} s) → {zurueck['hoehe_ende']:g}p ({zurueck['anpassung_s']} s)")
PY
}
# Namespace extern nach dem Neustart neu (wie checks.sh testnetz, ohne Pebble/Knot)
netns() {
	sut "set -e
		ip netns add extern
		ip link add hv-e2e type veth peer name hv-e2e-ns
		ip link set hv-e2e-ns netns extern
		ip addr add 192.0.2.1/24 dev hv-e2e
		ip link set hv-e2e up
		for a in 192.0.2.7/24 192.0.2.8/24; do ip -n extern addr add \$a dev hv-e2e-ns; done
		ip -n extern link set hv-e2e-ns up
		ip -n extern link set lo up
		ip -n extern route add default via 192.0.2.1
		# Die Videobridge bindet ihre Adressen beim Start: neu starten, damit
		# sie die Testadresse 192.0.2.1 wieder kennt (nur Test)
		systemctl --user -M hv-meet@ restart havora-meet-jvb.service
		echo OK Namespace extern, Videobridge neu gestartet"
}
# Gastgeber hält die Konferenz im Hintergrund; Gast und Telefon kommen dazu
dialin_round() {
	room=$1
	where=$2
	ice=$3
	sut "rm -f /root/meet-e2e-ready /root/meet-host.log; $where python3 /root/meet-e2e.py host $room $ice 400 jigasi >/root/meet-host.log 2>&1 &
		timeout 60 sh -c 'until test -f /root/meet-e2e-ready; do sleep 1; done'
		echo OK Gastgeber im Raum $room" || return 1
}
# Gast ohne Konto vor dem Gastgeber (Hintergrund): wartet in der Lobby
guest_early() {
	sut "rm -f /root/meet-e2e-lobby /root/meet-guest.log; ip netns exec extern env MEET_ADDR=192.0.2.1 E2E_DOMAIN=$domain python3 /root/meet-e2e.py guest $1 240 >/root/meet-guest.log 2>&1 &
		timeout 90 sh -c 'until test -f /root/meet-e2e-lobby; do sleep 1; done'; cat /root/meet-guest.log"
}
guest_result() {
	sut "timeout 240 sh -c 'while pgrep -f \"meet-e2e.py guest\" >/dev/null; do sleep 2; done'; cat /root/meet-guest.log; ! grep -q '^FEHLER' /root/meet-guest.log && grep -q 'hereingelassen' /root/meet-guest.log"
}
host_result() {
	sut "timeout 450 sh -c 'while pgrep -f \"meet-e2e.py host\" >/dev/null; do sleep 2; done'; cat /root/meet-host.log; ! grep -q '^FEHLER' /root/meet-host.log && grep -q 'Telefonteilnehmer im Raum' /root/meet-host.log && grep -q 'ICE-Prüfung' /root/meet-host.log"
}
call_pin() {
	sut "set -e
		pin=\$(python3 -c 'import json; print(json.load(open(\"/root/meet-e2e.json\"))[\"pin\"])')
		podman exec e2e-pbx asterisk -rx \"channel originate PJSIP/4977 extension \$pin@caller\" >/dev/null
		echo OK Test-Telefonanlage ruft die Nebenstelle 4977 an und wählt PIN \$pin#"
}
sip_closed() {
	sut "ip netns exec extern python3 - <<'PY'
import socket
msg = ('OPTIONS sip:4977@192.0.2.1 SIP/2.0\r\nVia: SIP/2.0/UDP 192.0.2.7:5999;branch=z9hG4bK-e2e\r\n'
       'From: <sip:scan@192.0.2.7>;tag=1\r\nTo: <sip:4977@192.0.2.1>\r\nCall-ID: e2e-scan\r\nCSeq: 1 OPTIONS\r\n'
       'Max-Forwards: 70\r\nContent-Length: 0\r\n\r\n').encode()
for port in (5060, 5062, 5063, 5065, 5070):
    for proto in ('udp', 'tcp'):
        try:
            if proto == 'udp':
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.settimeout(2)
                s.sendto(msg, ('192.0.2.1', port))
                data = s.recv(2048)
            else:
                s = socket.create_connection(('192.0.2.1', port), timeout=2)
                s.sendall(msg)
                data = s.recv(2048)
            raise SystemExit(f'FEHLER {proto}/{port} antwortet: {data[:60]!r}')
        except (socket.timeout, TimeoutError, ConnectionRefusedError, OSError) as e:
            if isinstance(e, SystemExit):
                raise
        finally:
            s.close()
print('OK SIP von außen: keine Antwort auf 5060, 5062, 5063, 5065, 5070 (UDP und TCP)')
PY"
}
https_pages() {
	sut "set -e
		c() { ip netns exec extern curl -s -o /dev/null -w '%{http_code}' --max-time 10 --cacert /root/e2e-acme-root.pem --resolve \$1.$domain:443:192.0.2.1 https://\$1.$domain\$2; }
		for x in 'meet / 200' 'meet /config.js 200' 'meet /teamrunde 200' 'meet /havora-auth/health 200' 'meet /havora-dialin/numbers 200' 'meet /http-bind 200' 'sso / 200' 'admin / 403' 'gibtsnicht / 404'; do
			set -- \$x
			got=\$(c \$1 \$2)
			echo \"OK https://\$1.$domain\$2: \$got\"
			[ \"\$got\" = \$3 ]
		done
		ip netns exec extern curl -s --max-time 10 --cacert /root/e2e-acme-root.pem --resolve meet.$domain:443:192.0.2.1 https://meet.$domain/config.js | grep -q \"tokenAuthUrl = 'https://meet.$domain/havora-auth/login?state={state}'\"
		echo 'OK config.js: tokenAuthUrl auf meet-api, Gast-Domain, Einwahl-URLs'"
}
nmap_extern() {
	sut "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -qq -y nmap >/dev/null
		ip netns exec extern nmap -n -Pn -sS -p- --min-rate 5000 -oG - -S 192.0.2.7 192.0.2.1 >/tmp/nmap4.txt 2>&1
		ip netns exec extern nmap -n -Pn -sU -p 3478,5060,5062,5063,5065,5070,10000,22000,22050,22100,123,88,389 -oG - 192.0.2.1 >/tmp/nmapu.txt 2>&1
		rc=0
		open=\$(grep -o '[0-9]*/open/tcp' /tmp/nmap4.txt | cut -d/ -f1 | sort -n | xargs)
		echo \"MESSUNG nmap IPv4 TCP offen: \$open\"
		[ \"\$open\" = '80 443 3478 5349' ] || rc=1
		udp=\$(grep -o '[0-9]*/[a-z|]*/udp' /tmp/nmapu.txt | xargs)
		echo \"MESSUNG nmap IPv4 UDP (Auswahl): \$udp\"
		echo \"\$udp\" | grep -q '3478/open/' || rc=1
		# offen ohne Antwort (Videobridge nur mit ICE-Zugang) bzw. gesperrt (SIP,
		# Jigasi, NTP, Kerberos, LDAP): keine Ablehnung
		for p in 10000 5060 5062 5063 5065 5070 22100 123 88 389; do echo \"\$udp\" | grep -q \"\$p/open|filtered/\" || rc=1; done
		# RTP-Bereich offen, aber außerhalb eines Gesprächs lauscht niemand:
		# Ablehnung (closed) statt Sperre
		for p in 22000 22050; do echo \"\$udp\" | grep -q \"\$p/closed/\" || rc=1; done
		exit \$rc"
}

if [ "${SKIP_SETUP:-}" = 1 ]; then
	echo "== VM $vmid ($ip) aus einem früheren Lauf"
	scp $ssh_opts -q -r "$input"/* "root@$ip:/root/e2e/"
	sut "cp /root/e2e/meet-e2e.py /root/"
	check "Pakete installieren" sut "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -qq -y --reinstall /root/e2e/*.deb"
else
	echo "== VM $vmid ($ip) mit bashclub OS aus der ISO"
	PORT=${PORT:-8194} sh "$input/bashclub-os-sut.sh" "$vmid" "$ip" "$mac" || { echo "Installation gescheitert"; exit 1; }
	# Referenz-Hardware: 16 GB RAM (bashclub-os-sut.sh legt 6 GB an)
	qm stop "$vmid" >/dev/null 2>&1
	qm set "$vmid" --memory 16384 --cores 4 >/dev/null
	qm start "$vmid"
	wait_sut || { echo "Testserver nicht erreichbar"; exit 1; }

	thp=$(infra "sudo tang-show-keys" | head -1)
	disk=$(sut "ls /dev/disk/by-id/ | grep -m1 'drive-scsi1$'")
	sut "mkdir -p /root/e2e"
	scp $ssh_opts -q -r "$input"/* "root@$ip:/root/e2e/"
	sut "cp /root/e2e/crowdsec-apt-source.sh /root/e2e/havora-thirdparty.asc /root/e2e/identity-e2e.py /root/e2e/smtp-sink.py /root/e2e/meet-e2e.py /root/"
	sut "cat /root/e2e/staende.txt" | sed 's/^/       Stand: /'
	check "Installer-Ersatz (rpool/hv, Tang, Test-Registry)" sut "sh /root/e2e/sut-prepare.sh /dev/disk/by-id/$disk http://$infra $thp $infra"
	check "Testnetz: Pebble, Knot, Namespace extern" pc testnetz
	sut "systemctl stop e2e-backend.service"
	sut "printf 'smtp_password: e2e-platzhalter-smtp\nsip_password: e2e-sip-geheim\n' >>/root/secrets.yaml && sed 's/__TANG_THP__/$thp/' /root/e2e/havora.yaml >/root/havora.yaml"
	check "Antwortdatei mit Wurzel der ACME-CA" pc antwortdatei
	check "Pakete installieren" sut "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -qq -y /root/e2e/*.deb"
	check "Images (${IMAGES:-freehold-images})" sut "sh /root/e2e/images.sh ${IMAGES:-}"
	check "Test-Telefonanlage (Registrar für die Nebenstelle)" pbx_start
fi
[ "$failed" -eq 0 ] || { echo "== Abbruch: Aufbau gescheitert ($failed Fehler)"; exit 1; }

echo "== Einrichtung"
check "havora validate (keine WARNUNG zu meet)" sh -c "ssh $ssh_opts root@$ip 'havora validate' 2>&1 | tee /dev/stderr | grep -q '^OK' && ! ssh $ssh_opts root@$ip 'havora validate' 2>&1 | grep -Eq 'WARNUNG (meet|turn|proxy)'"
check "havora apply -n: Quadlets, Firewall, Route, OIDC-Client" sut "havora apply -n >/tmp/plan.txt; for f in havora-meet-prosody.container havora-meet-jvb.container havora-meet-sip.container havora-meet-jigasi.container 50-meet.nft proxy.d/meet.caddy oidc_meet meet_jwt; do grep -q \"\$f\" /tmp/plan.txt || { echo \"fehlt: \$f\"; exit 1; }; done"
sut "cat /tmp/plan.txt" >"$out-plan.txt" 2>&1
check "havora apply" sut_long "havora apply"
check "Container der Videokonferenz nach dem ersten apply aktiv" sut "timeout 900 sh -c 'while :; do n=0; for c in prosody jicofo jvb web api jigasi sip; do systemctl --user -M hv-meet@ is-active -q havora-meet-\$c.service || n=1; done; [ \$n = 0 ] && exit 0; sleep 5; done'"
startup_timing >"$out-start.txt" 2>&1; cat "$out-start.txt"
check "Idempotenz: apply -n leer" sut "havora apply -n | grep -qx 'Keine Änderungen.'"
check "Prosody, Jicofo, Videobridge, Web, meet-api, Jigasi, Asterisk healthy" healthy meet "prosody jicofo jvb web api jigasi sip"
check "coturn healthy" healthy turn coturn
check "Caddy healthy" healthy proxy caddy
check "Zertifikat *.$domain von der ACME-CA" pc zertifikat
check "Wurzel der Test-CA im Host" sut "cp /root/e2e-acme-root.pem /usr/local/share/ca-certificates/e2e-acme.crt && update-ca-certificates >/dev/null"
check "AD-Gruppe havora-meet-users in OU=Groups,OU=Havora (havora-identity, directory)" sut "timeout 900 sh -c 'until samba-tool group show havora-meet-users 2>/dev/null | grep -q \"^dn: CN=havora-meet-users,OU=Groups,OU=Havora,\"; do systemctl start havora-identity-directory.service; sleep 10; done' && samba-tool group show havora-meet-users | grep -q 'Videokonferenzen eröffnen'"
check "Ports: 5222/5280/8095/8096/8097/8099 nur 127.0.0.1, UDP 10000 offen; Firewall-Snippet" sut "ss -Htln | awk '{print \$4}' | grep -E ':(5222|5280|8095|8096|8097|8099)\$' | sed 's/^\[::ffff:\(.*\)\]/\1/' | sort -u | tr '\\n' ' ' | tee /dev/stderr | grep -qx '127.0.0.1:5222 127.0.0.1:5280 127.0.0.1:8095 127.0.0.1:8096 127.0.0.1:8097 127.0.0.1:8099 ' && ss -Huln | grep -q ':10000 ' && nft get element inet host public_udp '{ 10000 }' >/dev/null && nft get element inet host public_udp '{ 22000, 22099 }' >/dev/null && ! nft list set inet host public_tcp | grep -Eq '506[0-9]'"
check "Container: read-only, keine Capabilities, Speichergrenzen" containers_locked
check "Secrets nur für hv-meet (0600)" sut "for f in prosody.env jicofo.env jvb.env jigasi.env api/api.json asterisk/pjsip.conf; do test \"\$(stat -c '%a %U' /srv/hv/meet/\$f)\" = '600 hv-meet' || { echo \$f; exit 1; }; done"
check "Nutzer aus der Antwortdatei (admin.test) in havora-meet-users" sut "timeout 300 sh -c 'until samba-tool group listmembers havora-meet-users 2>/dev/null | grep -qx admin.test; do sleep 10; done'"
check "Asterisk: Nebenstelle 4977 per TLS bei der Test-Telefonanlage angemeldet, Jigasi bei Asterisk" registered
check "Asterisk minimal: ein Kanaltreiber, kein AMI/ARI/HTTP, keine Registrierung von Telefonen" sut "m=\$(systemd-run --quiet --machine=hv-meet@ --user --pipe --wait podman exec havora-meet-sip asterisk -rx 'module show'); echo \"\$m\" | tail -1; test \"\$(echo \"\$m\" | grep -Eo '^chan_[a-z_]+' | xargs)\" = chan_pjsip && ! echo \"\$m\" | grep -Eq '^(res_ari|res_http_websocket|res_manager|app_voicemail|app_confbridge|res_pjsip_endpoint_identifier_ip|res_pjsip_endpoint_identifier_anonymous)'"
check "TLS: Telefonanlage mit Zertifikat einer fremden CA abgewiesen" tls_untrusted
check "Nebenstelle mit gültigem Zertifikat wieder angemeldet" registered
check "Prosody: Dienstkonten focus, jvb, jigasi" sut "ls /srv/hv/meet/prosody/data/auth%2emeet%2ejitsi/accounts/ | sort | xargs | grep -qx 'focus.dat jigasi.dat jvb.dat'"
check "Status ohne WARN/CRIT (Videokonferenz, Videobridge, Telefoneinwahl)" status_green
sut "havora status" >"$out-status.txt" 2>&1
sed 's/^/       /' "$out-status.txt" | grep -i -E 'video|telefon|turn|meet'
check "Status: Telefoneinwahl angemeldet (TLS); --json mit Metriken tls=1, srtp_required=0" sh -c "grep -q 'angemeldet (TLS), 0 Gespräch(e), davon 0 verschlüsselt' '$out-status.txt' && ssh $ssh_opts root@$ip 'havora status --json' | python3 -c 'import json,sys; c={x[\"id\"]: x for x in json.load(sys.stdin)[\"checks\"]}[\"module:meet/Telefoneinwahl\"]; print(c); m=c[\"metrics\"]; assert m[\"tls\"][\"value\"]==1 and m[\"srtp_required\"][\"value\"]==0'"
check "Speicher nach dem Start" memory "nach Start"

echo "== Anmeldung (SSO über Authelia → meet-api → JWT)"
sut "systemd-run --unit=e2e-smtp-sink python3 /root/smtp-sink.py 10.77.0.1 1025 /root/smtp-sink" >/dev/null 2>&1
check "AD-Nutzer e2e-anna, e2e-bert" id_e2e users
check "TOTP für e2e-anna (Code per Mail)" id_e2e totp
check "TOTP für e2e-bert (Code per Mail)" id_e2e totp-bert
check "e2e-anna in havora-meet-users, e2e-bert nicht" sut "samba-tool group addmembers havora-meet-users e2e-anna"
check "meet-api: Rückweg ohne Cookie abgewiesen, ungültiger Raum" ext api
check "e2e-bert (nicht in der Gruppe): Authelia verweigert, keine Konferenz" ext sso-denied e2e-bert teamrunde
check "e2e-anna: SSO mit TOTP, zurück in den Raum mit JWT" ext sso e2e-anna teamrunde
check "Android-App: Anmeldung im Browser, Rückkehr per org.jitsi.meet://…?jwt=" ext sso-app e2e-anna teamrunde android
check "Desktop-App (Electron): Rückkehr per jitsi-meet://…?jwt=" ext sso-app e2e-anna teamrunde electron
check "Endpunkte der Apps: config.js, external_api.js, XMPP über WebSocket" ext app-endpoints
check "Ohne JWT bzw. mit falscher Signatur keine Anmeldung" ext no-token teamrunde
[ "${VIDEO_MESSUNG:-1}" = 0 ] || check "Video: 3 Browser mit 1080p-Kamera, zu zweit 1080p nach höchstens 30 s" video_quality
[ "${VIDEO_MESSUNG:-1}" = 0 ] || check "Video: Bandbreite 20 → 1,5 → 20 Mbit/s, Zwischenstufe und zurück" video_adapt

echo "== Konferenz, Gast, Videobridge, TURN, Telefoneinwahl"
check "Gast ohne Konto kommt vor dem Gastgeber: wartet in der Lobby (Raum noch leer)" guest_early teamrunde
check "PIN der Konferenz teamrunde (meet-api), Nummern, PIN → Raum nur intern" sut "env MEET_ADDR=192.0.2.1 E2E_DOMAIN=$domain python3 /root/meet-e2e.py pin teamrunde"
check "Gastgeber (JWT) von außen: Konferenz anlegen, beitreten, Moderation" dialin_round teamrunde "ip netns exec extern env MEET_ADDR=192.0.2.1 E2E_DOMAIN=$domain" 192.0.2.1
check "Gast aus der Lobby vom Gastgeber hereingelassen, in der Konferenz" guest_result
check "Zweiter Gast (Gastgeber schon da): Lobby, hereingelassen" ext guest teamrunde 90
check "Anruf über die Test-Telefonanlage mit PIN" call_pin
check "Status während des Anrufs: Sprache per SRTP verschlüsselt" sut "timeout 90 sh -c 'until havora status 2>/dev/null | grep -q \"davon 1 verschlüsselt\"; do sleep 3; done'; havora status 2>/dev/null | grep 'Gespräch'; journalctl -q -t asterisk --since '-5min' | grep -q 'Signalisierung verschlüsselt ja' && journalctl -q -t asterisk --since '-5min' | grep -q 'Sprache verschlüsselt (SRTP) ja'"
check "Gastgeber: Videobridge 192.0.2.1:10000 antwortet auf ICE, Telefonteilnehmer (Jigasi) aus der Lobby im Raum" host_result
check "TURN-Zugang aus XEP-0215 bei coturn (Allocate UDP/TCP 3478, TLS 443)" ext turn 192.0.2.1
check "Asterisk-Log: PIN geprüft, an Jigasi weitergereicht" sut "journalctl -q -t asterisk --since '-10min' | grep -q 'PIN passt zu teamrunde@muc.meet.jitsi' && journalctl -q -t asterisk --since '-10min' | grep -q 'PJSIP/jigasi'"
check "Jigasi-Log: Raum aus X-Room-Name, Konferenz beigetreten" sut "journalctl -q -t jigasi --since '-10min' | grep -q 'Joined room: teamrunde@muc.meet.jitsi'"
check "Eigene Ansage (Datei unter /srv/hv/meet/ansagen) statt der eingebauten" sut "install -d -o hv-meet -g hv-meet /srv/hv/meet/ansagen/de && systemd-run --quiet --machine=hv-meet@ --user --pipe --wait podman exec havora-meet-sip cat /var/lib/asterisk/sounds/de/havora/invalid-pin.wav >/srv/hv/meet/ansagen/de/invalid-pin.wav && chmod 644 /srv/hv/meet/ansagen/de/invalid-pin.wav && test -s /srv/hv/meet/ansagen/de/invalid-pin.wav"
check "Falsche PIN: dreimal abgewiesen, keine Konferenz" sut "podman exec e2e-pbx asterisk -rx 'channel originate PJSIP/4977 extension 11111111@caller' >/dev/null; sleep 75; journalctl -q -t asterisk --since '-2min' | grep -c 'PIN ungültig' | grep -qx 3 && journalctl -q -t asterisk --since '-2min' | grep -q 'Playback.*eigene/de/invalid-pin'"
check "Gruppe nur ergänzt, einmalig: e2e-anna (von Hand) bleibt, herausgenommener admin.test bleibt draußen" sut "samba-tool group removemembers havora-meet-users admin.test >/dev/null && systemctl start havora-identity-directory.service && samba-tool group listmembers havora-meet-users | sort | xargs | tee /dev/stderr | grep -qx 'e2e-anna'"
check "SIP von außen nicht erreichbar (OPTIONS ohne Antwort)" sip_closed
check "Alle HTTPS-Seiten (meet, sso, admin 403, unbekannt 404)" https_pages
check "nmap von außen: TCP nur 80/443/3478/5349; UDP 10000, RTP-Bereich offen; SIP, Jigasi gesperrt" nmap_extern
check "CrowdSec: Collection crowdsecurity/asterisk, Erfassung aus dem Journal" sut "cscli collections list -o raw | grep -q 'crowdsecurity/asterisk' && test -f /etc/crowdsec/acquis.d/havora-meet.yaml && cscli metrics show acquisition 2>/dev/null | grep -q 'journalctl:journalctl-CONTAINER_NAME=havora-meet-sip'"
check "Keine Sperre für den Test-Client (192.0.2.7)" sut "! cscli decisions list -o raw | grep -q '192.0.2.7'"
check "Speicher nach den Prüfungen" memory "nach Prüfungen"
check "Idempotenz nach den Prüfungen" sut "havora apply -n | grep -qx 'Keine Änderungen.'"

echo "== Neustart"
sut "systemctl reboot" 2>/dev/null
check "Testserver wieder erreichbar" wait_sut
check "rpool/hv entsperrt (Tang)" sut "timeout 120 sh -c 'until test \$(zfs get -H -o value keystatus rpool/hv) = available; do sleep 3; done'"
check "Container der Videokonferenz nach Neustart aktiv" sut "timeout 900 sh -c 'while :; do n=0; for c in prosody jicofo jvb web api jigasi sip; do systemctl --user -M hv-meet@ is-active -q havora-meet-\$c.service || n=1; done; [ \$n = 0 ] && exit 0; sleep 5; done'"
check "Alle Container healthy nach Neustart" healthy meet "prosody jicofo jvb web api jigasi sip"
check "Namespace extern neu" netns
check "Test-Telefonanlage neu" pbx_start
check "Nebenstelle wieder angemeldet, Jigasi bei Asterisk" registered
check "Status nach Neustart ohne WARN/CRIT" status_green
check "apply -n nach Neustart leer" sut "havora apply -n | grep -qx 'Keine Änderungen.'"
check "Nach Neustart: SSO für e2e-anna" ext sso e2e-anna nachneustart
check "Nach Neustart: PIN" sut "env MEET_ADDR=192.0.2.1 E2E_DOMAIN=$domain python3 /root/meet-e2e.py pin nachneustart"
check "Nach Neustart: Gast vor dem Gastgeber in der Lobby" guest_early nachneustart
check "Nach Neustart: Gastgeber von außen" dialin_round nachneustart "ip netns exec extern env MEET_ADDR=192.0.2.1 E2E_DOMAIN=$domain" 192.0.2.1
check "Nach Neustart: Gast hereingelassen" guest_result
check "Nach Neustart: Anruf mit PIN" call_pin
check "Nach Neustart: Telefonteilnehmer, ICE, TURN" host_result
check "Speicher nach Neustart" memory "nach Neustart"

if [ "$keep" != --keep ]; then
	qm stop "$vmid" >/dev/null 2>&1
	qm destroy "$vmid" --purge >/dev/null
	echo "== VM $vmid gelöscht"
fi
echo "== Messwerte"
sed 's/^/       /' "$out-messung.txt"
echo "== Ergebnis: $failed Fehler"
[ "$failed" -eq 0 ]
