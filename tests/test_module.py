"""Modul meet: Vertrag, Schema, Templates, Quadlets, Firewall, Proxy, Status.

Rendert wie havora-core (Jinja2, StrictUndefined, gleiche Globals und
Filter), aber ohne dessen Paket: Die CI darf das private freehold-core nicht
lesen. Gegen das echte havora-core rendert tests/render.py (lokal).
"""
import copy
import importlib.machinery
import importlib.util
import ipaddress
import json
import re
from pathlib import Path

import jinja2
import jsonschema
import pytest
import yaml


def core_at_least(control, minimum):
    """Mindestversion von havora-core in debian/control mindestens minimum (robust gegen Anhebungen)."""
    found = re.search(r"havora-core \(>= ([0-9.]+)\)", control)
    return bool(found) and tuple(map(int, found.group(1).split("."))) >= tuple(map(int, minimum.split(".")))


ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "module"
META = yaml.safe_load((MODULE / "module.yaml").read_text())
SCHEMA = json.loads((MODULE / "schema.json").read_text())
# Kernschema-Ausschnitt für $ref (secret_ref)
DEFS = {"secret_ref": {"type": "string", "pattern": "^secret:[a-z0-9_]+$"}}
DIALIN = {
    "enabled": True,
    "numbers": [{"number": "+49 30 1234567-77", "country": "DE", "toll_free": False}],
    "language": "de",
    "sip": {"registrar": "sip.example.net", "username": "4977", "password": "secret:sip_password",
            "transport": "tls"},
    "srtp": "optional",
    "rtp_ports": {"min": 22000, "max": 22099},
    "sources": [],
}
MEET = {
    "access": {"user_groups": ["havora-meet-users"]},
    "guests": {"enabled": True},
    "lobby": "always",
    "video": {"max_height": 1080, "p2p": False},
    "jvb": {"udp_port": 10000, "advertise_ips": []},
    "dialin": {"enabled": False, "numbers": [], "language": "de", "rtp_ports": {"min": 22000, "max": 22099},
               "sources": []},
    "brand": "Videokonferenz",
    "language": "de",
}
CONFIG = {
    "customer": {"id": "muster", "name": "Muster & Söhne", "timezone": "Europe/Berlin"},
    "domain": {"primary": "muster.de", "hostnames": {}},
    "server": {"provider": "generic"},
    "users": [{"username": "anna.muster"}, {"username": "bert"}],
    "access": {"wireguard": {"address": "10.77.0.1/24"}, "internal_networks": ["192.168.10.0/24"]},
    "proxy": {},
    "crowdsec": {},
    "turn": {"credential_lifetime": "24h", "tls_443": True},
    "meet": copy.deepcopy(MEET),
}
FACTS = {"service_ip": "192.168.10.5", "wireguard_ip": "10.77.0.1"}
RULES = ("Notify=healthy", "HealthOnFailure=kill", "Restart=on-failure", "RestartSec=10s", "MemoryHigh=",
         "MemoryMax=", "HealthCmd=", "AutoUpdate=registry", "LogDriver=journald", "ReadOnly=true",
         "NoNewPrivileges=true", "DropCapability=all")


def load_script(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def env(directory, config, facts=FACTS):
    def hostname(name):
        return f"{config['domain']['hostnames'].get(name, name)}.{config['domain']['primary']}"

    e = jinja2.Environment(loader=jinja2.FileSystemLoader(str(directory)), undefined=jinja2.StrictUndefined,
                           keep_trailing_newline=True, autoescape=False)
    e.filters["network"] = lambda v: str(ipaddress.ip_interface(v).network)
    # wie havora-core: auch Netze (CIDR)
    e.tests["ipv4"] = lambda v: isinstance(v, str) and ipaddress.ip_network(v, strict=False).version == 4
    e.tests["ipv6"] = lambda v: isinstance(v, str) and ipaddress.ip_network(v, strict=False).version == 6
    e.globals.update(config=config, facts=facts, module=META, home="/srv/hv/meet", hostname=hostname,
                     secret=lambda n: f"geheim-{n}",
                     # visibility() aus havora-core 0.109.0 (ADR 0042): meet.web ist immer öffentlich
                     visibility=lambda label: {"meet": "public"}[label])
    return e


def configured(dialin=None, turn=True, **meet):
    config = copy.deepcopy(CONFIG)
    if dialin is not None:
        d = copy.deepcopy(DIALIN)
        for key, value in dialin.items():
            if isinstance(value, dict):
                d[key].update(value)
            else:
                d[key] = value
        config["meet"]["dialin"] = d
    if not turn:
        del config["turn"]
    for key, value in meet.items():
        if key in ("ipv4", "ipv6"):
            config["server"][key] = value
        elif isinstance(value, dict):
            config["meet"][key].update(value)
        else:
            config["meet"][key] = value
    return config


def render(name, config=None, quadlet=False):
    return env(MODULE / ("quadlet" if quadlet else "templates"), config or CONFIG).get_template(name).render()


def envfile(text):
    values = {}
    for line in text.splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            assert k not in values, f"{k} doppelt"
            values[k] = v
    return values


def condition(expr, config):
    return env(MODULE / "templates", config).compile_expression(expr)()


# --- Vertrag und Schema ---------------------------------------------------

def test_module_contract():
    assert META["name"] == "meet" and META["package"] == "havora-meet" and META["tier"] == "optional"
    assert META["user"] == "hv-meet" and META["requires"] == ["host", "identity", "proxy"]
    assert META["hostnames"] == []  # Name unter exposure (ADR 0042)
    client = META["oidc_clients"][0]
    assert client["id"] == "meet" and client["allowed_groups"] == "config.meet.access.user_groups"
    assert client["redirect_uris"] == ["https://{{ hostname('meet') }}/havora-auth/callback"]
    assert "groups" in client["scopes"]
    names = {s["name"] for s in META["secrets"]}
    assert names == {"meet_jwt", "meet_cookie", "meet_jicofo", "meet_jvb", "meet_jigasi", "meet_sip_local"}
    for entry in META["files"]:
        assert (MODULE / "templates" / entry["template"]).is_file(), entry["template"]
        if "{{ home }}" in entry["dest"]:
            assert entry.get("owner") == "hv-meet", entry["dest"]
    for entry in META["quadlets"]:
        assert (MODULE / "quadlet" / entry["file"]).is_file()
    assert {q["file"] for q in META["quadlets"]} == {f"{h}.container" for h in META["healthchecks"]}
    assert META["status_checks"] == [{"run": "bin/status"}]
    for script in ("status", "meet-api"):
        assert (MODULE / "bin" / script).stat().st_mode & 0o111
    assert (ROOT / "sbin" / "havora-meet").stat().st_mode & 0o111
    assert (MODULE / "crowdsec" / "hub.txt").read_text().count("collections crowdsecurity/asterisk") == 1


def test_secret_files_are_private():
    files = {e["dest"].split("/")[-1]: e for e in META["files"]}
    for name in ("prosody.env", "jicofo.env", "jvb.env", "jigasi.env", "api.json", "pjsip.conf"):
        assert files[name]["mode"] == "0600", name
    # ohne Secrets, für alle lesbar
    for name in ("web.env", "status.env", "extensions.conf"):
        assert files[name].get("mode", "0644") == "0644"


def test_dialin_parts_only_with_dialin():
    off, on = configured(), configured(dialin={})
    for entry in META["files"] + META["quadlets"]:
        name = entry.get("dest", entry.get("file"))
        if "asterisk" in name or "jigasi" in name or "-sip." in name:
            assert "when" in entry, name
            assert not condition(entry["when"], off) and condition(entry["when"], on), name
    acquis = next(e for e in META["files"] if e["template"] == "acquis.yaml.j2")
    assert not condition(acquis["when"], on | {"crowdsec": None} if False else configured())
    assert condition(acquis["when"], on)


def schema_validator():
    schema = copy.deepcopy(SCHEMA["properties"]["meet"])
    schema["$defs"] = {**SCHEMA["$defs"], **DEFS}
    return jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())


def test_schema():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)
    v = schema_validator()
    assert not list(v.iter_errors({}))
    assert not list(v.iter_errors({"dialin": copy.deepcopy(DIALIN)}))
    # dialin ohne Nummern bzw. ohne Zugang
    assert list(v.iter_errors({"dialin": {"enabled": True}}))
    assert list(v.iter_errors({"dialin": {"enabled": True, "numbers": [], "sip": DIALIN["sip"]}}))
    bad = copy.deepcopy(DIALIN)
    bad["sip"]["password"] = "klartext"
    assert list(v.iter_errors({"dialin": bad}))
    bad = copy.deepcopy(DIALIN)
    bad["numbers"] = [{"number": "030 1234567"}]
    assert list(v.iter_errors({"dialin": bad}))
    # Adressen der Telefonanlage (F11)
    for sources, ok in ((["185.88.84.0/24", "192.0.2.7", "2001:db8::/48"], True), (["sip.example.net"], False),
                        (["1.2.3.4 5"], False)):
        good = copy.deepcopy(DIALIN)
        good["sources"] = sources
        assert (not list(v.iter_errors({"dialin": good}))) is ok, sources
    for registrar in ("sip.example.net:5061", "192.0.2.7:5160", "[2001:db8::1]:5060", "pbx.example.net"):
        good = copy.deepcopy(DIALIN)
        good["sip"]["registrar"] = registrar
        assert not list(v.iter_errors({"dialin": good})), registrar
    for registrar in ("sip://x", "x y", "a;b"):
        bad = copy.deepcopy(DIALIN)
        bad["sip"]["registrar"] = registrar
        assert list(v.iter_errors({"dialin": bad})), registrar
    req = copy.deepcopy(DIALIN)
    req["srtp"] = "required"
    assert not list(v.iter_errors({"dialin": req}))
    req["sip"]["transport"] = "udp"
    assert list(v.iter_errors({"dialin": req}))
    assert list(v.iter_errors({"dialin": dict(DIALIN, srtp="ja")}))
    assert list(v.iter_errors({"jvb": {"udp_port": 80}}))
    assert list(v.iter_errors({"access": {"user_groups": []}}))
    assert list(v.iter_errors({"access": {"user_groups": ["a,b"]}}))
    props = SCHEMA["properties"]["meet"]["properties"]
    assert props["access"]["properties"]["user_groups"]["default"] == ["havora-meet-users"]
    assert props["guests"]["properties"]["enabled"]["default"] is True
    assert props["jvb"]["properties"]["udp_port"]["default"] == 10000
    assert props["dialin"]["properties"]["enabled"]["default"] is False
    rtp = props["dialin"]["properties"]["rtp_ports"]["properties"]
    assert (rtp["min"]["default"], rtp["max"]["default"]) == (22000, 22099)


# --- Quadlets -------------------------------------------------------------

def quadlets(config):
    return {q["file"]: render(q["file"], config, quadlet=True) for q in META["quadlets"]}


def test_quadlet_rules():
    for name, text in quadlets(configured(dialin={})).items():
        for rule in RULES:
            assert rule in text, f"{name}: {rule}"
        image = re.search(r"^Image=(.+)$", text, re.M).group(1)
        assert re.fullmatch(r"registry\.havora-it\.de/havora-meet/[a-z0-9-]+:[0-9.]+", image), image
        assert not image.endswith(":latest")
        assert re.search(r"^ContainerName=" + re.escape(name.removesuffix(".container")) + "$", text, re.M)
        for port in re.findall(r"^PublishPort=(.+)$", text, re.M):
            assert port.startswith("127.0.0.1:"), f"{name}: {port}"
        assert "CAP_SYS_TIME" not in text and "SYS_TIME" not in text
        mem_high = re.search(r"^MemoryHigh=(\d+)M$", text, re.M).group(1)
        mem_max = re.search(r"^MemoryMax=(\d+)M$", text, re.M).group(1)
        assert int(mem_high) < int(mem_max)


def test_edge_services_host_network():
    q = quadlets(configured(dialin={}))
    host = {n for n, t in q.items() if "\nNetwork=host\n" in t}
    assert host == {"havora-meet-jvb.container", "havora-meet-jigasi.container", "havora-meet-sip.container"}
    for name in host:
        assert "PublishPort" not in q[name]
    # Jicofo und meet-api erreichen den Host über pasta (169.254.1.3)
    for name in ("havora-meet-jicofo.container", "havora-meet-api.container"):
        assert "Network=pasta:--map-host-loopback,169.254.1.3" in q[name]
    assert "AddHost=sso.muster.de:169.254.1.3" in q["havora-meet-api.container"]


def test_quadlets_same_jitsi_release():
    q = quadlets(configured(dialin={}))
    tags = {re.search(r"havora-meet/(\w+):(\S+)", t).groups() for t in q.values()}
    jitsi = {tag for comp, tag in tags if comp in ("web", "prosody", "jicofo", "jvb", "jigasi")}
    assert len(jitsi) == 1, tags
    for name in ("web", "prosody", "jicofo", "jvb", "jigasi"):
        text = q[f"havora-meet-{name}.container"]
        assert "Tmpfs=/run:rw,exec,mode=1777" in text and "S6_READ_ONLY_ROOT=1" in text
        assert "UserNS=keep-id:uid=1000,gid=1000" in text


def test_java_heap_below_memory_max():
    q = quadlets(configured(dialin={}))
    for name, var in (("jicofo", "JICOFO_MAX_MEMORY"), ("jvb", "VIDEOBRIDGE_MAX_MEMORY"),
                      ("jigasi", "JIGASI_MAX_MEMORY")):
        text = q[f"havora-meet-{name}.container"]
        heap = int(re.search(rf"^Environment={var}=(\d+)m$", text, re.M).group(1))
        limit = int(re.search(r"^MemoryMax=(\d+)M$", text, re.M).group(1))
        assert heap + 192 <= limit, name


# --- Umgebung der Jitsi-Container -----------------------------------------

def test_prosody_env():
    e = envfile(render("prosody.env.j2"))
    assert e["ENABLE_AUTH"] == "1" and e["AUTH_TYPE"] == "jwt" and e["ENABLE_GUESTS"] == "1"
    assert e["JWT_APP_ID"] == "havora" and e["JWT_APP_SECRET"] == "geheim-meet_jwt"
    assert e["JWT_ALLOW_EMPTY"] == "0"
    assert e["JICOFO_AUTH_PASSWORD"] == "geheim-meet_jicofo" and e["JVB_AUTH_PASSWORD"] == "geheim-meet_jvb"
    assert "JIGASI_XMPP_PASSWORD" not in e
    assert e["TURN_CREDENTIALS"] == "geheim-turn_secret" and e["TURN_HOST"] == "turn.muster.de"
    assert e["TURN_TRANSPORT"] == "udp,tcp" and e["TURNS_PORT"] == "443" and e["TURN_TTL"] == "86400"
    e = envfile(render("prosody.env.j2", configured(dialin={}, guests={"enabled": False})))
    assert e["ENABLE_GUESTS"] == "0" and e["JIGASI_XMPP_PASSWORD"] == "geheim-meet_jigasi"
    config = configured()
    config["turn"] = {"credential_lifetime": "90m", "tls_443": False}
    e = envfile(render("prosody.env.j2", config))
    assert e["TURN_TTL"] == "5400" and e["TURNS_PORT"] == "5349"
    e = envfile(render("prosody.env.j2", configured(turn=False)))
    assert not [k for k in e if k.startswith("TURN")]


def test_web_env_and_config():
    e = envfile(render("web.env.j2"))
    assert e["TOKEN_AUTH_URL"] == "https://meet.muster.de/havora-auth/login?state={state}"
    assert e["DISABLE_HTTPS"] == "1" and e["ENABLE_THIRD_PARTY_REQUESTS"] == "false"
    assert e["P2P_STUN_SERVERS"] == "turn.muster.de:3478"
    assert e["XMPP_BOSH_URL_BASE"] == "http://127.0.0.1:5280"
    assert "DIALIN_NUMBERS_URL" not in e and "CONFCODE_URL" not in e
    e = envfile(render("web.env.j2", configured(dialin={})))
    assert e["DIALIN_NUMBERS_URL"] == "https://meet.muster.de/havora-dialin/numbers"
    assert e["CONFCODE_URL"] == "https://meet.muster.de/havora-dialin/conference"
    e = envfile(render("web.env.j2", configured(turn=False)))
    assert "P2P_STUN_SERVERS" not in e
    assert "config.p2p.stunServers = [];" in render("web/custom-config.js.j2", configured(turn=False))
    assert "stunServers" not in render("web/custom-config.js.j2")
    ic = render("web/custom-interface_config.js.j2")
    assert 'interfaceConfig.APP_NAME = "Videokonferenz";' in ic
    provider = re.search(r"^interfaceConfig.PROVIDER_NAME = (.+);$", ic, re.M).group(1)
    assert json.loads(provider) == "Muster & Söhne"
    config = configured()
    config["domain"]["hostnames"] = {"meet": "konferenz"}
    assert envfile(render("web.env.j2", config))["PUBLIC_URL"] == "https://konferenz.muster.de"


def test_lobby():
    e = envfile(render("prosody.env.j2"))
    assert e["XMPP_MODULES"] == "persistent_lobby" and e["XMPP_MUC_MODULES"] == "havora_lobby"
    assert envfile(render("jicofo.env.j2"))["JICOFO_ENABLE_AUTH"] == "0"
    off = configured(lobby="off")
    e = envfile(render("prosody.env.j2", off))
    assert "XMPP_MODULES" not in e and "XMPP_MUC_MODULES" not in e
    assert envfile(render("jicofo.env.j2", off))["JICOFO_ENABLE_AUTH"] == "1"
    q = render("havora-meet-prosody.container", quadlet=True)
    assert "Volume=/usr/share/havora/modules/meet/prosody:/prosody-plugins-custom:ro" in q
    lua = (MODULE / "prosody" / "mod_havora_lobby.lua").read_text()
    assert '"muc-occupant-pre-join"' in lua and "create-persistent-lobby-room" in lua and "auth_token" in lua
    v = schema_validator()
    assert not list(v.iter_errors({"lobby": "off"})) and list(v.iter_errors({"lobby": "manchmal"}))
    assert SCHEMA["properties"]["meet"]["properties"]["lobby"]["default"] == "always"


def test_jicofo_jvb_env():
    e = envfile(render("jicofo.env.j2", configured(lobby="off")))
    assert e["XMPP_SERVER"] == "169.254.1.3" and e["JICOFO_AUTH_TYPE"] == "jwt" and e["JICOFO_ENABLE_AUTH"] == "1"
    e = envfile(render("jvb.env.j2"))
    assert e["XMPP_SERVER"] == "127.0.0.1" and e["JVB_PORT"] == "10000" and e["JVB_DISABLE_STUN"] == "1"
    assert "JVB_ADVERTISE_IPS" not in e
    e = envfile(render("jvb.env.j2", configured(ipv4="203.0.113.10", ipv6="2001:db8::10")))
    assert e["JVB_ADVERTISE_IPS"] == "203.0.113.10,2001:db8::10"
    e = envfile(render("jvb.env.j2", configured(ipv4="203.0.113.10", jvb={"advertise_ips": ["198.51.100.7"],
                                                                        "udp_port": 10500})))
    assert e["JVB_ADVERTISE_IPS"] == "198.51.100.7" and e["JVB_PORT"] == "10500"
    conf = render("jvb/custom-jvb.conf.j2")
    assert 'videobridge.http-servers.private.host = "127.0.0.1"' in conf and "private.port = 8097" in conf


def test_video_quality():
    js = render("web/custom-config.js.j2")
    assert "config.resolution = 1080;" in js
    assert "config.constraints.video.height = { ideal: 1080, max: 1080, min: 180 };" in js
    assert "config.constraints.video.width = { ideal: 1920, max: 1920, min: 320 };" in js
    assert "config.videoQuality.codecPreferenceOrder = ['VP8', 'VP9', 'H264', 'AV1'];" in js
    assert "config.p2p.enabled = false;" in js and "config.p2p.enabled = true;" not in js
    assert "config.videoQuality.minHeightForQualityLvl = { 180: 'standard', 360: 'ultra' };" in js
    for codec in ("vp8", "vp9", "h264", "av1"):
        line = re.search(rf"^config.videoQuality.{codec} = \{{ maxBitratesVideo: (\{{.*\}}) \}};$", js, re.M).group(1)
        rates = json.loads(re.sub(r"(\w+):", r'"\1":', line))
        assert set(rates) == {"low", "standard", "high", "fullHd", "ssHigh"}
        assert rates["low"] < rates["standard"] < rates["high"] < rates["fullHd"] <= rates["ssHigh"]
    # Zwischenstufe: Simulcast 1080p/540p/270p statt 1080p/360p/180p
    assert "S.prototype.havoraLayers = true;" in js
    assert "e[1].scaleResolutionDownBy = 2 * f[2];" in js and "e[0].scaleResolutionDownBy = 4 * f[2];" in js
    assert "low: 250000, standard: 900000, high: 1500000, fullHd: 2500000" in js
    conf = render("jvb/custom-jvb.conf.j2")
    assert "videobridge.cc.onstage-preferred-height-px = 1080" in conf
    assert "videobridge.cc.onstage-preferred-framerate = 30" in conf
    hd = configured(video={"max_height": 720, "p2p": True})
    js = render("web/custom-config.js.j2", hd)
    assert "config.constraints.video.height = { ideal: 720, max: 720, min: 180 };" in js
    assert "config.constraints.video.width = { ideal: 1280, max: 1280, min: 320 };" in js
    assert "{ 180: 'standard', 360: 'high' }" in js
    # 720p-Kamera: Faktoren 4/2/1 sind schon Vorgabe (180p/360p/720p)
    assert "havoraLayers" not in js
    assert "config.p2p.enabled = true;" in js and "config.p2p.enabled = false;" not in js
    assert "videobridge.cc.onstage-preferred-height-px = 720" in render("jvb/custom-jvb.conf.j2", hd)
    v = schema_validator()
    props = SCHEMA["properties"]["meet"]["properties"]["video"]["properties"]
    assert props["max_height"]["default"] == 1080 and props["p2p"]["default"] is False
    assert not list(v.iter_errors({"video": {"max_height": 720, "p2p": True}}))
    assert list(v.iter_errors({"video": {"max_height": 2160}}))
    assert list(v.iter_errors({"video": {"codec": "AV1"}}))


def test_api_json():
    a = json.loads(render("api.json.j2"))
    assert a["public_url"] == "https://meet.muster.de" and a["issuer"] == "https://sso.muster.de"
    assert a["client_id"] == "meet" and a["client_secret"] == "geheim-oidc_meet"
    assert a["allowed_groups"] == ["havora-meet-users"]
    assert a["jwt"] == {"app_id": "havora", "secret": "geheim-meet_jwt", "subject": "meet.jitsi", "lifetime": 3600}
    assert a["listen"] == {"public": 8096, "internal": 8099}
    assert a["dialin"] == {"enabled": False, "pin_digits": 8, "numbers": []}
    a = json.loads(render("api.json.j2", configured(dialin={})))
    assert a["dialin"]["enabled"] and a["dialin"]["numbers"][0]["number"] == "+49 30 1234567-77"


# --- Telefoneinwahl -------------------------------------------------------

def pjsip(config):
    """Abschnitte von pjsip.conf; gleichnamige (pbx: registration, aor, endpoint) als Liste."""
    sections = {}
    for block in re.split(r"^\[", render("asterisk/pjsip.conf.j2", config), flags=re.M)[1:]:
        head, _, body = block.partition("\n")
        name = head.strip("]")
        values = dict(line.split("=", 1) for line in body.splitlines() if "=" in line and not line.startswith(";"))
        sections.setdefault(name, []).append(values)
    return sections


def test_pjsip_tls():
    s = pjsip(configured(dialin={}))
    t = s["transport-pbx"][0]
    assert t["protocol"] == "tls" and t["bind"] == "0.0.0.0:5063" and t["verify_server"] == "yes"
    assert s["transport-local"][0]["bind"] == "127.0.0.1:5065"
    reg = next(x for x in s["pbx"] if x.get("type") == "registration")
    assert reg["server_uri"] == "sip:sip.example.net;transport=tls" and reg["client_uri"] == "sip:4977@sip.example.net"
    assert reg["line"] == "yes" and reg["endpoint"] == "pbx" and "outbound_proxy" not in reg
    ep = next(x for x in s["pbx"] if x.get("type") == "endpoint")
    assert ep["context"] == "from-pbx" and ep["direct_media"] == "no" and ep["language"] == "de"
    assert ep["media_encryption"] == "sdes"
    auth = s["pbx-auth"][0]
    assert auth["username"] == "4977" and auth["password"] == "geheim-sip_password"
    assert s["global"][0]["endpoint_identifier_order"] == "line,username"
    assert next(x for x in s["pbx"] if x.get("type") == "aor")["max_contacts"] == "0"
    assert t["verify_client"] == "no" and t["ca_list_file"] == "/etc/ssl/certs/ca-certificates.crt"
    jig = next(x for x in s["jigasi"] if x.get("type") == "endpoint")
    assert jig["context"] == "from-jigasi" and jig["permit"] == "127.0.0.1/255.255.255.255"
    assert next(x for x in s["jigasi"] if x.get("type") == "auth")["password"] == "geheim-meet_sip_local"


def test_pjsip_variants():
    s = pjsip(configured(dialin={"sip": {"registrar": "192.0.2.7:5160", "transport": "udp",
                                         "auth_username": "kunde4977", "outbound_proxy": "proxy.example.net",
                                         "domain": "kunde.example.net"}}))
    assert s["transport-pbx"][0]["protocol"] == "udp" and s["transport-pbx"][0]["bind"] == "0.0.0.0:5062"
    reg = next(x for x in s["pbx"] if x.get("type") == "registration")
    assert reg["server_uri"] == "sip:192.0.2.7:5160" and reg["client_uri"] == "sip:4977@kunde.example.net"
    assert reg["outbound_proxy"] == "sip:proxy.example.net\\;lr"
    assert s["pbx-auth"][0]["username"] == "kunde4977"
    s = pjsip(configured(dialin={"sip": {"registrar": "192.0.2.7:5160", "transport": "udp"}}))
    assert next(x for x in s["pbx"] if x.get("type") == "registration")["client_uri"] == "sip:4977@192.0.2.7"
    # SRTP: optional (Vorgabe) bzw. Pflicht, nur mit TLS
    ep = lambda c: next(x for x in pjsip(c)["pbx"] if x.get("type") == "endpoint")
    e = ep(configured(dialin={}))
    assert e["media_encryption"] == "sdes" and e["media_encryption_optimistic"] == "yes"
    e = ep(configured(dialin={"srtp": "required"}))
    assert e["media_encryption"] == "sdes" and e["media_encryption_optimistic"] == "no"
    e = ep(configured(dialin={"sip": {"transport": "udp"}}))
    assert e["media_encryption"] == "no"
    assert "load => res_srtp.so" in render("asterisk/modules.conf.j2", configured(dialin={}))
    assert "res_srtp" not in render("asterisk/modules.conf.j2", configured(dialin={"sip": {"transport": "tcp"}}))
    # hinter NAT: öffentliche Adresse für Signalisierung und Sprache
    s = pjsip(configured(dialin={}, ipv4="203.0.113.10"))
    assert s["transport-pbx"][0]["external_media_address"] == "203.0.113.10"


def test_dialplan():
    text = render("asterisk/extensions.conf.j2", configured(dialin={}))
    assert "API=http://127.0.0.1:8099" in text
    assert "Read(PIN,${ANSAGE},12,,1,15)" in text and "Gosub(ansage,s,1(enter-pin))" in text
    assert "STAT(e,/var/lib/asterisk/sounds/${ANSAGE}.wav)" in text
    assert "HAVORA_SRTP=${CHANNEL(rtp,secure)}" in text and "CHANNEL(pjsip,secure)" in text
    # nur der eine Ablauf: kein Wählen nach außen, nur zu Jigasi
    assert re.findall(r"Dial\(([^,)]+)", text) == ["PJSIP/jigasi"]
    assert "PJSIP_HEADER(add,X-Room-Name)=${ARG1}" in text
    assert "Dial(PJSIP/jigasi,30,b(jigasi-room^s^1(${ROOM})))" in text
    assert "GotoIf($[${TRIES} < 3]?ask)" in text
    assert "Set(CHANNEL(language)=de)" in text
    # Jigasi wählt nie nach außen
    assert re.search(r"\[from-jigasi\]\nexten => _X\.,1,Hangup", text)
    modules = render("asterisk/modules.conf.j2", configured(dialin={}))
    for m in ("chan_pjsip", "res_pjsip_pubsub", "res_pjsip_outbound_registration", "func_curl", "app_read",
              "app_stack", "res_pjsip_header_funcs"):
        assert f"load => {m}.so" in modules
    assert "autoload = no" in modules
    loaded = re.findall(r"^load => (\S+)\.so$", modules, re.M)
    for m in ("app_exec", "func_env", "func_logic"):
        assert m in loaded
    # keine weiteren Kanaltreiber, kein AMI/ARI/HTTP, keine Konferenz/Voicemail
    assert [m for m in loaded if m.startswith("chan_")] == ["chan_pjsip"]
    for bad in ("res_ari", "res_http", "manager", "app_voicemail", "app_confbridge", "res_pjsip_endpoint_identifier_anonymous",
                "res_pjsip_endpoint_identifier_ip"):
        assert not [m for m in loaded if m.startswith(bad)], bad
    rtp = render("asterisk/rtp.conf.j2", configured(dialin={"rtp_ports": {"min": 24000, "max": 24099}}))
    assert "rtpstart=24000" in rtp and "rtpend=24099" in rtp
    assert "astdbdir => /var/spool/asterisk" in render("asterisk/asterisk.conf.j2", configured(dialin={}))


def test_jigasi_env():
    e = envfile(render("jigasi.env.j2", configured(dialin={})))
    assert e["JIGASI_SIP_URI"] == "jigasi@127.0.0.1" and e["JIGASI_SIP_SERVER"] == "127.0.0.1"
    assert e["JIGASI_SIP_PORT"] == "5065" and e["JIGASI_SIP_PASSWORD"] == "geheim-meet_sip_local"
    assert e["JIGASI_XMPP_PASSWORD"] == "geheim-meet_jigasi"
    # lokaler Sprachbereich: weder öffentlich noch im Bereich von TURN oder Asterisk
    assert (int(e["JIGASI_PORT_MIN"]), int(e["JIGASI_PORT_MAX"])) == (22100, 22199)
    assert "SIP_PREFERRED_CLEAR_PORT=5070" in e["JIGASI_CONFIGURATION"]
    # Jigasi spricht nur lokal (dann darf ALWAYS_TRUST_MODE aus dem Image bleiben)
    assert e["XMPP_SERVER"] == "127.0.0.1" and e["JIGASI_SIP_TRANSPORT"] == "UDP"
    assert "ALWAYS_TRUST" not in e.get("JIGASI_CONFIGURATION", "")


# --- Firewall, Proxy, Status ------------------------------------------------

def test_firewall():
    # Freigaben aus exposure (30-exposure.nft von havora-core): ohne sources keine eigene Regel
    def rules(config=None):
        text = render("meet.nft.j2", config)
        assert "5060" not in text and "5061" not in text and "public_" not in text
        return [line for line in text.splitlines() if line and not line.startswith("#")]
    assert rules() == [] and rules(configured(dialin={})) == []
    # F11: RTP nur von den Adressen der Telefonanlage
    assert rules(configured(dialin={"sources": ["185.88.84.0/24", "2001:db8:5::7"]})) == [
        'add rule inet host allow ip saddr { 185.88.84.0/24 } udp dport 22000-22099 accept comment '
        '"havora-meet: Telefonanlage"',
        'add rule inet host allow ip6 saddr { 2001:db8:5::7 } udp dport 22000-22099 accept comment '
        '"havora-meet: Telefonanlage"']


def test_exposure():
    """ADR 0042: meet.web muss öffentlich (F7), braucht SSO und TURN; Einwahl öffentlich bzw. nur
    von der Telefonanlage (F11)."""
    assert META["hostnames"] == []
    entries = {e["id"]: e for e in META["exposure"]}
    assert set(entries) == {"web", "dialin", "dialin-pbx"}
    web = entries["web"]
    assert web["class"] == "required" and web["hostnames"] == ["meet"]
    assert web["needs"] == ["identity.sso", "turn.turn"]
    assert web["ports"] == [{"proto": "udp", "port": "{{ config.meet.jvb.udp_port }}"}]
    assert entries["dialin"]["class"] == "required" and entries["dialin-pbx"]["class"] == "internal"
    assert not entries["dialin-pbx"].get("ports")
    off, public, pbx = CONFIG, configured(dialin={}), configured(dialin={"sources": ["185.88.84.0/24"]})
    for config, dialin, only_pbx in ((off, False, False), (public, True, False), (pbx, False, True)):
        assert bool(condition(entries["dialin"]["when"], config)) is dialin
        assert bool(condition(entries["dialin-pbx"]["when"], config)) is only_pbx
    notice = next(n for n in META["notices"] if n["path"] == "meet/dialin/sources")
    assert condition(notice["when"], public) and not condition(notice["when"], pbx)
    assert not condition(notice["when"], off)
    for entry in entries.values():
        assert entry["label"]["de"] and entry["label"]["en"] and entry["reason"]["de"] and entry["reason"]["en"]


def test_ports_do_not_collide():
    jvb = 10000
    turn_relay = range(20000, 22000)
    rtp = range(22000, 22100)
    jigasi = range(22100, 22200)
    assert jvb not in turn_relay and not set(rtp) & set(turn_relay) and not set(jigasi) & set(rtp)
    assert not {7881, 7882, 3478, 5349} & ({jvb} | set(rtp) | set(jigasi))


def test_proxy():
    text = render("proxy.caddy.j2")
    assert text.count("meet.muster.de {") == 1 and "meet.muster.de {\n\timport havora-public\n" in text
    assert "@meet_xmpp path /http-bind /http-bind/* /xmpp-websocket /xmpp-websocket/*" in text
    assert "reverse_proxy 127.0.0.1:5280" in text and "reverse_proxy 127.0.0.1:8095" in text
    api = re.search(r"@meet_api path (.+)", text).group(1).split()
    assert api == ["/havora-auth/*", "/havora-dialin/conference", "/havora-dialin/numbers"]
    # PIN → Raum nie über den Proxy
    rules = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "8099" not in rules and "/room" not in rules


def test_status_env():
    e = envfile(render("status.env.j2"))
    assert e == {"MEET_HOST": "meet.muster.de", "JVB_PORT": "10000", "DIALIN": "0"}
    e = envfile(render("status.env.j2", configured(dialin={})))
    assert e["DIALIN"] == "1" and e["SIP_USER"] == "4977" and e["SIP_REGISTRAR"] == "sip.example.net"
    assert e["SIP_TRANSPORT"] == "tls" and e["SRTP"] == "optional"


def test_acquis():
    a = yaml.safe_load(render("acquis.yaml.j2", configured(dialin={})))
    assert a == {"source": "journalctl", "journalctl_filter": ["CONTAINER_NAME=havora-meet-sip"],
                 "labels": {"type": "syslog"}}


@pytest.fixture
def st(tmp_path, monkeypatch):
    mod = load_script(MODULE / "bin" / "status", "meet_status")
    monkeypatch.setattr(mod, "HOME", tmp_path)
    return mod


REGS_OK = """
 <Registration/ServerURI..............................>  <Auth....................>  <Status.......>
==========================================================================================

 pbx/sip:sip.example.net;transport=tls                   pbx-auth                    Registered        (exp. 234s)

Objects found: 1
"""
CONTACTS_OK = """
  Contact:  <Aor/ContactUri..............................> <Hash....> <Status> <RTT(ms)..>
==========================================================================================

  Contact:  jigasi/sip:jigasi@127.0.0.1:5070;transport=udp ece1ae3b87 Avail         3.429
  Contact:  pbx/sip:sip.example.net;transport=tls          0d39dfd7f9 Avail         1.761
"""


def test_status_dialin(st, tmp_path, monkeypatch):
    (tmp_path / "status.env").write_text(render("status.env.j2", configured(dialin={})))
    answers = {"pjsip show registrations": REGS_OK, "pjsip show contacts": CONTACTS_OK,
               "core show channels concise": ""}
    monkeypatch.setattr(st, "asterisk", lambda cmd: answers[cmd])
    assert st.dialin() == (0, "angemeldet (TLS), 0 Gespräch(e), davon 0 verschlüsselt",
                           "calls=0|calls_encrypted=0|tls=1|srtp_required=0")
    answers["core show channels concise"] = ("PJSIP/pbx-00000001!ivr!s!12!Up!Dial!PJSIP/jigasi!!!3!30!x!y\n"
                                             "PJSIP/jigasi-00000002!jigasi-room!s!1!Up!AppDial!(Outgoing Line)!!!3!29!y!x\n")
    answers["core show channel PJSIP/pbx-00000001"] = "Variables:\nHAVORA_SRTP=1\n"
    assert st.dialin()[1:] == ("angemeldet (TLS), 1 Gespräch(e), davon 1 verschlüsselt",
                               "calls=1|calls_encrypted=1|tls=1|srtp_required=0")
    answers["pjsip show registrations"] = REGS_OK.replace("Registered        (exp. 234s)", "Rejected")
    state, text = st.dialin()
    assert state == 2 and "nicht angemeldet (Rejected)" in text
    answers["pjsip show registrations"] = REGS_OK
    answers["pjsip show contacts"] = CONTACTS_OK.replace("  Contact:  jigasi/sip:jigasi@127.0.0.1:5070;transport=udp ece1ae3b87 Avail         3.429\n", "")
    assert st.dialin()[0] == 2
    answers["pjsip show contacts"] = CONTACTS_OK.replace("ece1ae3b87 Avail ", "ece1ae3b87 Unavail")
    assert st.dialin()[0] == 1


def test_status_conference_down(st, tmp_path, monkeypatch, capsys):
    (tmp_path / "status.env").write_text(render("status.env.j2"))
    for key in st.PORTS:
        monkeypatch.setitem(st.PORTS, key, 9)  # nichts lauscht auf Port 9
    st.main()
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith('2 "Videokonferenz" - meet.muster.de: Web:')
    assert out[1].startswith('2 "Videobridge" - nicht gesund')
    assert len(out) == 2


def test_status_one_line(st, tmp_path, monkeypatch, capsys):
    (tmp_path / "status.env").write_text(render("status.env.j2", configured(dialin={})))

    def broken(cmd):
        raise OSError("Fehler\nzweite Zeile")
    monkeypatch.setattr(st, "asterisk", broken)
    st.check("Telefoneinwahl", st.dialin)
    assert capsys.readouterr().out == '3 "Telefoneinwahl" - nicht prüfbar: Fehler zweite Zeile\n'


def test_directory_groups():
    """AD-Gruppen legt havora-identity an (ADR 0052), kein eigener Timer mehr."""
    (group,) = META["directory"]["groups"]
    assert group["name"] == {"config": "meet.access.user_groups"}
    assert group["kind"] == "access" and group["initial_members"] == "all_users"
    assert group["description"].startswith("Havora: ")
    assert "havora-meet-groups.timer" not in META.get("enable", [])
    assert not any("groups" in f["template"] for f in META["files"])
    assert not (ROOT / "debian" / "havora-meet.havora-meet-groups.timer").exists()
    control = (ROOT / "debian" / "control").read_text()
    assert core_at_least(control, "0.165.0") and "havora-identity (>= 0.55.0)" in control
