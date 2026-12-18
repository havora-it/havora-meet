#!/bin/sh
# Messung von Bildqualität und Anlauf (tests/video/messung.py) als root auf
# einem Testrechner mit Podman (z. B. pvebuild bzw. der Proxmox der
# Sandbox; nicht in der CI). Die Browser laufen im Container
# mcr.microsoft.com/playwright/python mit einer 1080p-Kamera aus einer
# Y4M-Datei.
#
# messen.sh pod <konfig> <name> [teilnehmer] [dauer]
#   Jitsi-Testaufbau in einem Pod: prosody, jicofo, jvb und web aus den
#   Upstream-Images ghcr.io/jitsi/*:stable-$BUILD ohne Anmeldung, dazu die
#   von havora gerenderten custom-config.js und custom-jvb.conf aus <konfig>
#   (tests/video/render-konfig.py). Die Browser laufen im selben Pod
#   (http://localhost:8000 ist ein sicherer Kontext für getUserMedia); NETEM
#   verzögert den Verkehr auf lo.
# messen.sh ziel <url> <adresse> <name> [teilnehmer] [dauer]
#   gegen einen laufenden Server (E2E, tests/vm/run-e2e.sh): alle Namen auf
#   <adresse>, Zertifikat ungeprüft, JWT aus der Umgebung (JWT=…) für alle
#   Teilnehmer (keine Lobby).
#
# Umgebung: BUILD (11509-2), VIDEO (Y4M, Standard $WORK/1080p.y4m, wird
# erzeugt), WORK (/var/tmp/havora-video), NETEM ("delay 10ms": 20 ms RTT),
# PREJOIN (false; true wie in havora: Vorschaltseite, messung.py klickt),
# JVB_LOG (1: vollständiges Protokoll der Videobridge sichern), MESS_PODMAN
# (weitere podman-run-Optionen für den Browser-Container, z. B. --cpu-shares),
# MESS_ARGS (weitere Argumente für messung.py, z. B. Bandbreitenprofil:
# "--profil 20,5,3,1.5,0.8,3,20 --richtung down"; im Modus ziel mit
# "--tc ssh:root@<server>", dafür wird /root/.ssh eingebunden)
# Ergebnis: $WORK/<name>.txt (MESSUNG-Zeilen und Tabelle), $WORK/<name>.json
set -eu
mode=$1
shift
here=$(cd "$(dirname "$0")" && pwd)
BUILD=${BUILD:-11509-2}
WORK=${WORK:-/var/tmp/havora-video}
VIDEO=${VIDEO:-$WORK/1080p.y4m}
NETEM=${NETEM:-delay 10ms}
PW=mcr.microsoft.com/playwright/python:v1.49.1-noble
MESS=localhost/havora-video-messung:1.49.1-2
pod=havora-video
mkdir -p "$WORK"

if [ ! -s "$VIDEO" ]; then
	# 6 s Testbild 1920x1080 mit 30 fps und zeitlichem Rauschen (der Encoder
	# braucht dann Bitrate wie bei einer echten Kamera); etwa 560 MB
	podman run --rm -v "$(dirname "$VIDEO"):/out" docker.io/library/debian:trixie sh -c \
		"apt-get update -qq >/dev/null && apt-get install -y -qq ffmpeg >/dev/null 2>&1 &&
		ffmpeg -loglevel error -f lavfi -i testsrc2=s=1920x1080:r=30 -vf noise=alls=10:allf=t+u -t 6 \
		-pix_fmt yuv420p -y /out/$(basename "$VIDEO")"
fi
if ! podman image exists "$MESS"; then
	# iproute2 (tc) und ssh für die Bandbreitenprofile (messung.py --profil)
	printf 'FROM %s\nRUN apt-get update -qq && apt-get install -y -qq iproute2 openssh-client >/dev/null && rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir --break-system-packages playwright==1.49.1\n' "$PW" |
		podman build -q -t "$MESS" -f - >/dev/null
fi

# messung <name> <teilnehmer> <dauer> <url> [weitere Argumente von messung.py]
# Proxmox: das AppArmor-Profil containers-default verbietet Unix-Sockets
# (s6-overlay der Jitsi-Images, Chromium); nur Testcontainer
aa="--security-opt apparmor=unconfined"
# shellcheck disable=SC2086
messung() {
	m_name=$1 m_n=$2 m_dauer=$3 m_url=$4
	shift 4
	rc=0
	timeout $((m_dauer * 3 + 900)) podman run --rm $net $aa $CAPS $MOUNT_SSH ${MESS_PODMAN:-} -v "$here:/m:ro" -v "$(dirname "$VIDEO"):/v:ro" \
		-v "$WORK:/out" "$MESS" python3 /m/messung.py --url "$m_url" --raum "messung$(date +%s)" \
		--video "/v/$(basename "$VIDEO")" --teilnehmer "$m_n" --dauer "$m_dauer" --name "$m_name" \
		--json "/out/$m_name.json" "$@" $MESS_ARGS >"$WORK/$m_name.txt" 2>&1 || rc=$?
	grep -E '^(OK|FEHLER|MESSUNG)' "$WORK/$m_name.txt" || tail -20 "$WORK/$m_name.txt"
	return $rc
}

MESS_ARGS=${MESS_ARGS:-}
MOUNT_SSH=
# tc nur im eigenen Netz-Namensraum des Pods, nie im Netz des Hosts
CAPS=
if [ "$mode" = ziel ]; then
	MOUNT_SSH="-v /root/.ssh:/root/.ssh:ro"
	net="--network host --shm-size 2g"
	# shellcheck disable=SC2086
	messung "$3" "${4:-3}" "${5:-45}" "$1" --resolve "$2" ${JWT:+--jwt "$JWT"}
	exit $?
fi
[ "$mode" = pod ] || { echo "Aufruf: messen.sh pod|ziel …" >&2; exit 2; }
conf=$(cd "$1" && pwd)
name=$2
n=${3:-3}
dauer=${4:-45}
net="--pod $pod"
CAPS="--cap-add NET_ADMIN"
# XMPP über BOSH relativ zur Seite (http://localhost:8000; config.websocket
# und config.bosh des Images setzen wss:// bzw. https:// voraus)
{
	cat "$conf/custom-config.js"
	echo "// tests/video/messen.sh: Testaufbau ohne TLS"
	echo "config.bosh = '/http-bind';"
	echo "delete config.websocket;"
} >"$WORK/custom-config.js"
podman pod rm -f "$pod" >/dev/null 2>&1 || true
podman pod create --name "$pod" --shm-size 2g >/dev/null
common="-e TZ=UTC -e PUBLIC_URL=http://localhost:8000 -e XMPP_DOMAIN=meet.jitsi -e XMPP_AUTH_DOMAIN=auth.meet.jitsi
	-e XMPP_MUC_DOMAIN=muc.meet.jitsi -e XMPP_INTERNAL_MUC_DOMAIN=internal-muc.meet.jitsi
	-e XMPP_GUEST_DOMAIN=guest.meet.jitsi -e XMPP_SERVER=127.0.0.1 -e ENABLE_AUTH=0
	-e JICOFO_AUTH_PASSWORD=messung-jicofo -e JVB_AUTH_PASSWORD=messung-jvb
	--tmpfs /run:rw,exec,mode=1777 $aa"
# shellcheck disable=SC2086
{
	podman run -d --pod "$pod" --name "$pod-prosody" $common "ghcr.io/jitsi/prosody:stable-$BUILD" >/dev/null
	podman run -d --pod "$pod" --name "$pod-jicofo" $common "ghcr.io/jitsi/jicofo:stable-$BUILD" >/dev/null
	podman run -d --pod "$pod" --name "$pod-jvb" $common -e JVB_PORT=10000 -e JVB_DISABLE_STUN=1 \
		-e VIDEOBRIDGE_MAX_MEMORY=768m -v "$conf/custom-jvb.conf:/config/custom-jvb.conf:ro" \
		"ghcr.io/jitsi/jvb:stable-$BUILD" >/dev/null
	podman run -d --pod "$pod" --name "$pod-web" $common -e DISABLE_HTTPS=1 -e HTTP_PORT=8000 \
		-e XMPP_BOSH_URL_BASE=http://127.0.0.1:5280 -e ENABLE_XMPP_WEBSOCKET=0 -e ENABLE_PREJOIN_PAGE=${PREJOIN:-false} \
		-e ENABLE_WELCOME_PAGE=false -e ENABLE_THIRD_PARTY_REQUESTS=false \
		-v "$WORK/custom-config.js:/config/custom-config.js:ro" "ghcr.io/jitsi/web:stable-$BUILD" >/dev/null
}
infra=$(podman pod inspect -f '{{.InfraContainerID}}' "$pod")
pid=$(podman inspect -f '{{.State.Pid}}' "$infra")
# shellcheck disable=SC2086
[ -z "$NETEM" ] || nsenter -t "$pid" -n tc qdisc replace dev lo root netem $NETEM
# Bereit, wenn config.js ausgeliefert wird und die Videobridge gesund ist
# (custom-jvb.conf von havora: Gesundheit auf 127.0.0.1:8097)
for _ in $(seq 90); do
	podman exec "$pod-web" curl -fsS -o /dev/null http://127.0.0.1:8000/config.js 2>/dev/null &&
		podman exec "$pod-jvb" curl -fsS -o /dev/null http://127.0.0.1:8097/about/health 2>/dev/null && break
	sleep 2
done
podman exec "$pod-web" curl -fsS http://127.0.0.1:8000/config.js >"$WORK/$name-config.js"
sleep 10
rc=0
messung "$name" "$n" "$dauer" http://localhost:8000 || rc=$?
if [ "${JVB_LOG:-0}" = 1 ]; then
	podman logs "$pod-jvb" >"$WORK/$name-jvb.log" 2>&1 || true
else
	podman logs "$pod-jvb" 2>&1 | grep -E 'WARNING|SEVERE' | tail -5 >"$WORK/$name-jvb.log" || true
fi
podman pod rm -f "$pod" >/dev/null
exit $rc
