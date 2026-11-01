#!/bin/sh
# Nur E2E (tests/vm/run-e2e.sh): Images, die freehold-images noch nicht
# veröffentlicht hat (havora-meet/*, dazu havora-proxy/caddy mit caddy-l4
# und havora-turn/coturn), liegen unsigniert in der Test-Registry unter
# meet-e2e/…. Podman zieht sie dort statt unter dem kanonischen Namen;
# erzwingt policy.json Signaturen, gilt für genau diese eine Ausnahme.
# Ohne Argument: nichts tun (Images aus freehold-images).
set -eu
[ "${1:-}" = override ] || exit 0
names="havora-meet/web havora-meet/prosody havora-meet/jicofo havora-meet/jvb havora-meet/jigasi havora-meet/python havora-meet/asterisk havora-proxy/caddy havora-turn/coturn"
{
	echo "# Nur E2E havora-meet: unveröffentlichte Images aus der Test-Registry"
	for n in $names; do
		printf '\n[[registry]]\nprefix = "registry.havora-it.de/%s"\nlocation = "registry.havora-it.de/meet-e2e/%s"\ninsecure = true\n' "$n" "$n"
	done
} >/etc/containers/registries.conf.d/98-e2e-meet.conf
# shellcheck disable=SC2086 # Liste der Namen
python3 - $names <<'PY'
import json, sys
path = "/etc/containers/policy.json"
p = json.load(open(path))
docker = p.setdefault("transports", {}).setdefault("docker", {})
if any(k.startswith("registry.havora-it.de") for k in docker):
    for name in sys.argv[1:]:
        for prefix in ("registry.havora-it.de/", "registry.havora-it.de/meet-e2e/"):
            docker[prefix + name] = [{"type": "insecureAcceptAnything"}]
    json.dump(p, open(path, "w"), indent=2)
    print("policy.json: Ausnahme für die Test-Images")
else:
    print("policy.json: keine Signaturpflicht für registry.havora-it.de")
PY
