#!/usr/bin/python3
"""E2E havora-meet (tests/vm/run-e2e.sh), auf dem Testserver als root.

Ein XMPP-Client über BOSH wie Jitsi Meet im Browser (nur Standardbibliothek):
Anmeldung per SSO (Authelia mit Passwort und TOTP, identity-e2e.py aus
freehold-identity) über meet-api zum JWT, Konferenz bei Jicofo anlegen, dem
Raum beitreten, das Jingle-Angebot der Videobridge annehmen und die
Videobridge per STUN (ICE) prüfen; Gäste ohne Konto; TURN-Zugangsdaten über
XEP-0215 und eine Zuteilung bei coturn damit; PIN der Telefoneinwahl.

Umgebung: MEET_ADDR (Adresse von havora-proxy, Standard 192.0.2.1),
E2E_DOMAIN. Zustand (JWT, PIN) in /root/meet-e2e.json.

Aufruf: meet-e2e.py <schritt> [argumente], Schritte siehe main().
"""
import base64
import hashlib
import hmac
import html
import http.client
import importlib.util
import json
import os
import re
import secrets
import socket
import ssl
import struct
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

ROOT_PEM = "/root/e2e-acme-root.pem"
ADDR = os.environ.get("MEET_ADDR", "192.0.2.1")
STATE = Path(os.environ.get("MEET_E2E_STATE", "/root/meet-e2e.json"))
MUC = "muc.meet.jitsi"
NS = {"b": "http://jabber.org/protocol/httpbind", "c": "jabber:client"}
FOCUS = "focus.meet.jitsi"
MAGIC = 0x2112A442


def fail(text):
    print(f"FEHLER {text}")
    sys.exit(1)


def ok(text):
    print(f"OK {text}", flush=True)


def domain():
    return os.environ.get("E2E_DOMAIN", "e2e.example.org")


def host(name):
    return f"{name}.{domain()}"


def state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(**values):
    data = state()
    data.update(values)
    STATE.write_text(json.dumps(data))
    STATE.chmod(0o600)


def identity():
    spec = importlib.util.spec_from_file_location("identity_e2e", "/root/identity-e2e.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def context():
    return ssl.create_default_context(cafile=ROOT_PEM) if os.path.exists(ROOT_PEM) else ssl.create_default_context()


class Connection(http.client.HTTPSConnection):
    def connect(self):
        sock = socket.create_connection((ADDR, 443), timeout=self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class Browser:
    """Cookies je Rechnername, Weiterleitungen von Hand."""

    def __init__(self):
        self.cookies = {}

    def request(self, method, url, body=None, headers=None):
        u = urllib.parse.urlsplit(url)
        conn = Connection(u.hostname, 443, timeout=60, context=context())
        h = {"Accept": "application/json, text/html", "User-Agent": "havora-e2e"}
        jar = self.cookies.setdefault(u.hostname, {})
        if jar:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        if body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        conn.request(method, u.path + (("?" + u.query) if u.query else ""), body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        for name, value in r.getheaders():
            if name.lower() == "set-cookie":
                key, _, rest = value.partition("=")
                val = rest.split(";", 1)[0]
                if "max-age=0" in value.lower():
                    jar.pop(key, None)
                else:
                    jar[key] = val
        return r.status, {k.lower(): v for k, v in r.getheaders()}, data

    def json(self, method, url, body=None, expect=200):
        status, _, data = self.request(method, url, body)
        if status != expect:
            fail(f"{method} {url.split('?')[0]}: HTTP {status} {data[:300]!r}")
        return json.loads(data or b"{}")


def jwt_claims(token):
    return json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=" * (-len(token.split(".")[1]) % 4)))


# --- SSO: Konferenz eröffnen wie Jitsi Meet (tokenAuthUrl) ------------------

def sso_login(user, room, expect_denied=False, client=None):
    """Authelia (Passwort + TOTP), dann tokenAuthUrl von Jitsi Meet bis zur Rückkehr mit JWT."""
    idm = identity()
    sso = f"https://{host('sso')}"
    b = Browser()
    a = b.json("POST", f"{sso}/api/firstfactor", {"username": user, "password": idm.state()["users"][user],
                                                   "keepMeLoggedIn": False})
    if a.get("status") != "OK":
        fail(f"Authelia, erster Faktor: {a}")
    a = b.json("POST", f"{sso}/api/secondfactor/totp", {"token": idm.fresh_totp(idm.state()[f"totp_{user}"])})
    if a.get("status") != "OK":
        fail(f"Authelia, TOTP: {a}")
    state = {"room": room, "roomSafe": room.lower(), "config.prejoinConfig.enabled": False}
    if client:
        # wie die Apps: Jitsi Meet setzt android/ios bzw. electron im state
        state[client] = True
    st = json.dumps(state)
    url = f"https://{host('meet')}/havora-auth/login?state=" + urllib.parse.quote(st)
    notes = []
    for _ in range(15):
        u = urllib.parse.urlsplit(url)
        if u.hostname == host("sso") and "/consent" in u.path:
            flow = urllib.parse.parse_qs(u.query)["flow_id"][0]
            b.json("GET", f"{sso}/api/oidc/consent?flow_id={flow}")
            url = b.json("POST", f"{sso}/api/oidc/consent", {"flow_id": flow, "client_id": "meet", "consent": True,
                                                              "pre_configure": True})["data"]["redirect_uri"]
            notes.append("Zustimmung")
            continue
        status, h, data = b.request("GET", url)
        if status in (301, 302, 303, 307):
            url = urllib.parse.urljoin(url, h["location"])
            if url.startswith(f"https://{host('meet')}/") and "jwt=" in url:
                break
            continue
        page = data.decode(errors="replace")
        if client and status == 200 and u.hostname == host("meet") and "/havora-auth/callback" in u.path:
            return page, ", ".join(notes)
        if expect_denied and u.hostname == host("meet") and status == 403:
            text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page))).strip()
            return None, text
        fail(f"{u.hostname}{u.path}: HTTP {status} {page[:300]!r}")
    else:
        fail("zu viele Weiterleitungen bei der Anmeldung")
    if expect_denied:
        fail(f"{user} bekam ein JWT, erwartet: abgewiesen")
    target = urllib.parse.urlsplit(url)
    if target.path != "/" + urllib.parse.quote(room, safe=""):
        fail(f"Rückkehr in den falschen Raum: {target.path}")
    if "config.prejoinConfig.enabled=false" not in target.fragment:
        fail(f"Einstellungen aus dem state fehlen: #{target.fragment}")
    token = urllib.parse.parse_qs(target.query)["jwt"][0]
    return token, ", ".join(notes)


def step_sso(user, room):
    token, notes = sso_login(user, room)
    c = jwt_claims(token)
    if c.get("room") != "*" or c.get("iss") != "havora" or c["context"]["user"]["id"] != user:
        fail(f"JWT: {c}")
    if not 0 < c["exp"] - time.time() <= 3600:
        fail(f"JWT läuft in {c['exp'] - time.time():.0f} s ab")
    save(jwt=token, room=room)
    ok(f"{user}: SSO über Authelia (Passwort + TOTP{', ' + notes if notes else ''}) → meet-api → zurück nach "
       f"https://{host('meet')}/{room} mit JWT (iss havora, room *, {c['context']['user']['name']}, "
       f"{int(c['exp'] - time.time())} s gültig)")


def step_sso_app(user, room, client):
    """Anmeldung aus der App: Seite mit Deep Link (org.jitsi.meet:// bzw. jitsi-meet://) und JWT."""
    page, notes = sso_login(user, room, client=client)
    scheme = {"android": "org.jitsi.meet", "ios": "org.jitsi.meet", "electron": "jitsi-meet"}[client]
    m = re.search(r'id="app" href="([^"]+)"', page)
    if not m:
        fail(f"keine Rückkehr in die App: {page[:300]!r}")
    link = html.unescape(m.group(1))
    prefix = f"{scheme}://{host('meet')}/{room}?jwt="
    if not link.startswith(prefix) or f'url={m.group(1)}' not in page:
        fail(f"Deep Link {link[:80]}…, erwartet {prefix}…")
    token = urllib.parse.parse_qs(urllib.parse.urlsplit(link.replace(scheme + "://", "https://")).query)["jwt"][0]
    if jwt_claims(token)["context"]["user"]["id"] != user:
        fail("JWT für den falschen Nutzer")
    # Das JWT aus dem Deep Link gilt bei Prosody wie im Browser
    b = Bosh("meet.jitsi", token=token, room=room)
    good, jid = b.login()
    if not good:
        fail(f"JWT aus dem Deep Link abgewiesen: {jid}")
    b.close()
    ok(f"{client}: Anmeldung im Browser des Systems, Rückkehr per {scheme}://{host('meet')}/{room}?jwt=… "
       f"(Weiterleitung und Knopf), JWT gilt bei Prosody")


def step_app_endpoints():
    """Was die Apps vom Server laden: config.js, external_api.js (Electron), XMPP über WebSocket und BOSH."""
    b = Browser()
    status, _, data = b.request("GET", f"https://{host('meet')}/config.js")
    js = data.decode(errors="replace")
    want = [f"config.websocket = 'wss://{host('meet')}/xmpp-websocket'", f"config.bosh = 'https://{host('meet')}/http-bind'",
            "config.hosts.domain = 'meet.jitsi'", "config.hosts.anonymousdomain = 'guest.meet.jitsi'",
            f"config.tokenAuthUrl = 'https://{host('meet')}/havora-auth/login?state={{state}}'"]
    missing = [w for w in want if w not in js]
    if status != 200 or missing:
        fail(f"config.js: HTTP {status}, fehlt {missing}")
    status, _, data = b.request("GET", f"https://{host('meet')}/external_api.js")
    if status != 200 or b"JitsiMeetExternalAPI" not in data:
        fail(f"external_api.js: HTTP {status}")
    # XMPP über WebSocket (Apps nutzen config.websocket)
    sock = socket.create_connection((ADDR, 443), timeout=10)
    tls = context().wrap_socket(sock, server_hostname=host("meet"))
    key = base64.b64encode(os.urandom(16)).decode()
    tls.sendall((f"GET /xmpp-websocket?room=apptest HTTP/1.1\r\nHost: {host('meet')}\r\nUpgrade: websocket\r\n"
                 f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                 "Sec-WebSocket-Protocol: xmpp\r\n\r\n").encode())
    head = tls.recv(1024).decode(errors="replace")
    accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
    if not head.startswith("HTTP/1.1 101") or accept not in head or "xmpp" not in head.lower():
        fail(f"WebSocket /xmpp-websocket: {head.splitlines()[0] if head else 'keine Antwort'}")
    # Stream öffnen (RFC 7395) und Antwort lesen
    frame = "<open xmlns='urn:ietf:params:xml:ns:xmpp-framing' to='guest.meet.jitsi' version='1.0'/>".encode()
    mask = os.urandom(4)
    tls.sendall(bytes([0x81, 0x80 | len(frame)]) + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(frame)))
    data = b""
    end = time.time() + 10
    while b"mechanism" not in data and time.time() < end:
        data += tls.recv(4096)
    tls.close()
    if b"ANONYMOUS" not in data:
        fail(f"XMPP über WebSocket: keine SASL-Angebote: {data[:200]!r}")
    ok(f"Apps: config.js (WebSocket, BOSH, Gast-Domain, tokenAuthUrl), external_api.js, XMPP über "
       f"wss://{host('meet')}/xmpp-websocket (101, Stream mit SASL ANONYMOUS auf der Gast-Domain)")


def step_sso_denied(user, room):
    token, text = sso_login(user, room, expect_denied=True)
    ok(f"{user} (nicht in havora-meet-users): Authelia verweigert, meet-api zeigt „{text[:90]}“")


def step_api_checks():
    b = Browser()
    # Ohne Cookie zurück: abgewiesen, kein JWT
    status, _, data = b.request("GET", f"https://{host('meet')}/havora-auth/callback?code=x&state=y")
    if status != 400 or b"jwt" in data:
        fail(f"callback ohne Cookie: HTTP {status}")
    # Login ohne gültigen Raum: Startseite statt Authelia
    status, h, _ = b.request("GET", f"https://{host('meet')}/havora-auth/login?state=" +
                             urllib.parse.quote(json.dumps({"room": "a/b"})))
    if status != 302 or h.get("location") != f"https://{host('meet')}":
        fail(f"login mit ungültigem Raum: HTTP {status} {h.get('location')}")
    ok("meet-api: callback ohne Cookie abgewiesen (400), ungültiger Raum → Startseite")


# --- BOSH/XMPP ---------------------------------------------------------------

class Bosh:
    def __init__(self, xmpp_domain, token=None, room=None):
        self.domain = xmpp_domain
        q = {}
        if room:
            q["room"] = room
        if token:
            q["token"] = token
        self.path = "/http-bind" + ("?" + urllib.parse.urlencode(q) if q else "")
        self.rid = secrets.randbelow(10 ** 9) + 10 ** 6
        self.sid = None
        self.queue = []
        self.kept = []
        self.jid = None
        # Gastgeber: Lobby des Raums (JID) und Raum, in den hereingelassen wird
        self.lobby = None
        self.main_room = None
        self.admitted = []
        # Gastgeber: Raum, dessen Lobby beobachtet wird (sie entsteht ggf. erst
        # mit dem ersten Gast), und Zeit der letzten Nachfrage
        self.watch_room = None
        self.lobby_checked = 0
        self.conn = None

    def _conn(self):
        if self.conn is None:
            local = os.environ.get("MEET_BOSH_LOCAL")
            # MEET_BOSH_LOCAL=host:port: Prosody direkt ohne havora-proxy (Entwicklung)
            self.conn = (http.client.HTTPConnection(*local.split(":"), timeout=70) if local else
                         Connection(host("meet"), 443, timeout=70, context=context()))
        return self.conn

    def post(self, inner="", attrs=None):
        a = {"rid": str(self.rid), "xmlns": NS["b"]}
        self.rid += 1
        if self.sid:
            a["sid"] = self.sid
        a.update(attrs or {})
        body = "<body " + " ".join(f"{k}='{html.escape(v, quote=True)}'" for k, v in a.items()) + ">" + inner + "</body>"
        for attempt in range(2):
            try:
                c = self._conn()
                c.request("POST", self.path, body=body.encode(), headers={"Content-Type": "text/xml; charset=utf-8"})
                r = c.getresponse()
                data = r.read()
                break
            except (OSError, http.client.HTTPException):
                self.conn = None
                if attempt:
                    raise
        if r.status != 200:
            fail(f"BOSH: HTTP {r.status} {data[:200]!r}")
        root = ET.fromstring(data)
        if root.get("type") == "terminate":
            fail(f"BOSH beendet: {root.get('condition')} {data[:300]!r}")
        self.queue.extend(list(root))
        return root

    def start(self):
        root = self.post(attrs={"content": "text/xml; charset=utf-8", "hold": "1", "to": self.domain, "ver": "1.6",
                                "wait": "20", "xml:lang": "en", "xmpp:version": "1.0",
                                "xmlns:xmpp": "urn:xmpp:xbosh"})
        self.sid = root.get("sid")
        if not self.sid:
            fail(f"BOSH ohne sid: {ET.tostring(root)[:300]!r}")
        mechs = [m.text for m in root.iter("{urn:ietf:params:xml:ns:xmpp-sasl}mechanism")]
        while not mechs:
            mechs = [m.text for m in self.wait_any().iter("{urn:ietf:params:xml:ns:xmpp-sasl}mechanism")]
        self.queue = [x for x in self.queue if not x.tag.endswith("features")]
        return mechs

    def wait_any(self, timeout=30):
        end = time.time() + timeout
        while not self.queue:
            if time.time() > end:
                fail("keine Antwort über BOSH")
            self.post()
        return self.queue.pop(0)

    def login(self):
        mechs = self.start()
        if "ANONYMOUS" not in mechs:
            fail(f"kein SASL ANONYMOUS auf {self.domain}: {mechs}")
        self.post("<auth xmlns='urn:ietf:params:xml:ns:xmpp-sasl' mechanism='ANONYMOUS'/>")
        res = self.wait_any()
        while not (res.tag.endswith("success") or res.tag.endswith("failure")):
            res = self.wait_any()
        if not res.tag.endswith("success"):
            return False, ET.tostring(res).decode()[:300]
        self.post(attrs={"to": self.domain, "xml:lang": "en", "xmpp:restart": "true", "xmlns:xmpp": "urn:xmpp:xbosh"})
        self.queue.clear()
        res = self.iq("set", None, "<bind xmlns='urn:ietf:params:xml:ns:xmpp-bind'/>")
        self.jid = res.find(".//{urn:ietf:params:xml:ns:xmpp-bind}jid").text
        self.iq("set", None, "<session xmlns='urn:ietf:params:xml:ns:xmpp-session'/>", check=False)
        return True, self.jid

    def send(self, stanza):
        self.post(stanza)

    def iq(self, typ, to, inner, check=True, timeout=30):
        ident = "e2e" + secrets.token_hex(4)
        self.post(f"<iq xmlns='jabber:client' type='{typ}' id='{ident}'" + (f" to='{to}'" if to else "") + f">{inner}</iq>")
        return self.wait_for(lambda s: s.tag.endswith("iq") and s.get("id") == ident, timeout, check)

    def wait_for(self, match, timeout=30, check=True):
        """Nächste passende Stanza; Anfragen dazwischen beantworten, Jingle-Angebote aufheben (kept)."""
        end = time.time() + timeout
        while True:
            for s in list(self.kept):
                if match(s):
                    self.kept.remove(s)
                    return s
            while self.queue:
                s = self.queue.pop(0)
                if match(s):
                    if check and s.tag.endswith("iq") and s.get("type") == "error":
                        fail(f"IQ-Fehler: {ET.tostring(s).decode()[:400]}")
                    return s
                self.handle(s)
                if s in self.kept and match(s):
                    self.kept.remove(s)
                    return s
            if time.time() >= end:
                return None
            if self.watch_room and not self.lobby and time.time() - self.lobby_checked > 3:
                self.lobby_checked = time.time()
                self.post(f"<iq xmlns='jabber:client' type='get' id='lobbycheck{secrets.token_hex(3)}' "
                          f"to='{self.watch_room}'><query xmlns='http://jabber.org/protocol/disco#info'/></iq>")
            self.post()

    def handle(self, s):
        """Anfragen beantworten (disco#info von Jicofo, Jingle-IQs, Pings); als Gastgeber Wartende hereinlassen."""
        if self.lobby and s.tag.endswith("presence") and s.get("type") != "unavailable" \
                and s.get("from", "").lower().startswith(self.lobby.lower() + "/"):
            item = s.find(".//{http://jabber.org/protocol/muc#user}item")
            real = item.get("jid") if item is not None else None
            if real and real.split("/")[0] != self.jid.split("/")[0] and real not in self.admitted:
                # wie Jitsi Meet (Lobby.approveAccess): Einladung über den Hauptraum
                self.admitted.append(real)
                print(f"OK aus der Lobby hereingelassen: {real.split('@')[0][:8]}…@{real.split('@')[1].split('/')[0]}", flush=True)
                self.post(f"<message xmlns='jabber:client' to='{self.main_room}'><x xmlns='http://jabber.org/protocol/muc#user'>"
                          f"<invite to='{html.escape(real, quote=True)}'/></x></message>")
            return
        if s.tag.endswith("iq") and s.get("id", "").startswith("lobbycheck") and s.get("type") == "result":
            for field in s.iter("{jabber:x:data}field"):
                v = field.find("{jabber:x:data}value")
                if field.get("var") == "muc#roominfo_lobbyroom" and v is not None and v.text:
                    self.join_lobby(v.text)
            return
        if not s.tag.endswith("iq") or s.get("type") not in ("get", "set"):
            return
        q = list(s)
        name = q[0].tag if q else ""
        if name == "{http://jabber.org/protocol/disco#info}query":
            feats = "".join(f"<feature var='{f}'/>" for f in (
                "urn:xmpp:jingle:1", "urn:xmpp:jingle:apps:rtp:1", "urn:xmpp:jingle:transports:ice-udp:1",
                "urn:xmpp:jingle:apps:dtls:0", "urn:xmpp:jingle:apps:rtp:audio", "urn:xmpp:jingle:apps:rtp:video",
                "http://jitsi.org/json-encoded-sources", "urn:ietf:rfc:5761", "urn:ietf:rfc:5888"))
            self.post(f"<iq xmlns='jabber:client' type='result' to='{s.get('from')}' id='{s.get('id')}'>"
                      f"<query xmlns='http://jabber.org/protocol/disco#info'>{feats}</query></iq>")
        else:
            self.post(f"<iq xmlns='jabber:client' type='result' to='{s.get('from')}' id='{s.get('id')}'/>")
            if name == "{urn:xmpp:jingle:1}jingle":
                self.kept.append(s)  # session-initiate für den Aufrufer behalten

    def join_lobby(self, lobby):
        """Gastgeber: der Lobby beitreten (wie Jitsi Meet für Moderatoren); Wartende lässt handle herein."""
        self.lobby, self.main_room = lobby, self.watch_room
        nick = re.sub(r"[^A-Za-z0-9]", "", self.jid.split("@")[0])[:8]
        self.post(f"<presence xmlns='jabber:client' to='{lobby}/{nick}'><x xmlns='http://jabber.org/protocol/muc'/></presence>")
        print(f"OK Lobby {lobby}: Gastgeber sieht Wartende und lässt sie herein", flush=True)

    def close(self):
        body = (f"<body rid='{self.rid}' sid='{self.sid}' type='terminate' xmlns='{NS['b']}'>"
                "<presence xmlns='jabber:client' type='unavailable'/></body>")
        try:
            c = self._conn()
            c.request("POST", self.path, body=body.encode(), headers={"Content-Type": "text/xml; charset=utf-8"})
            c.getresponse().read()
        except (OSError, http.client.HTTPException):
            pass


def conference_iq(bosh, room):
    jid = f"{room}@{MUC}"
    res = bosh.iq("set", FOCUS, f"<conference xmlns='http://jitsi.org/protocol/focus' room='{jid}' "
                  f"machine-uid='{secrets.token_hex(16)}'/>", check=False, timeout=30)
    if res is None:
        fail("keine Antwort von Jicofo")
    return res


def join_room(bosh, room, nick):
    # Ressource wie Jitsi Meet: erste 8 Zeichen des Nutzerteils (muc_resource_validate)
    jid = f"{room}@{MUC}/{re.sub(r'[^A-Za-z0-9]', '', bosh.jid.split('@')[0])[:8]}"
    bosh.send(f"<presence xmlns='jabber:client' to='{jid}'><x xmlns='http://jabber.org/protocol/muc'/>"
              f"<nick xmlns='http://jabber.org/protocol/nick'>{nick}</nick>"
              "<c xmlns='http://jabber.org/protocol/caps' hash='sha-1' node='https://jitsi.org/jitsi-meet' "
              "ver='cvjWXufsg4xT62Ec2mlATkFZ9lk='/></presence>")
    p = bosh.wait_for(lambda s: s.tag.endswith("presence") and s.get("from", "").lower() == jid.lower(), 30, False)
    if p is None:
        fail(f"keine Antwort auf den Beitritt zu {room}")
    if p.get("type") == "error":
        return None, ET.tostring(p).decode()
    return p, ""


def lobby_of(bosh, room):
    """JID der Lobby eines Raums aus disco#info (muc#roominfo_lobbyroom) oder None."""
    res = bosh.iq("get", f"{room}@{MUC}", "<query xmlns='http://jabber.org/protocol/disco#info'/>", check=False)
    if res is None:
        return None
    for field in res.iter("{jabber:x:data}field"):
        if field.get("var") == "muc#roominfo_lobbyroom":
            v = field.find("{jabber:x:data}value")
            return v.text if v is not None and v.text else None
    return None


def watch_lobby(bosh, room):
    """Gastgeber: Lobby des Raums beobachten (gleich bzw. sobald der erste Gast sie einschaltet)."""
    bosh.watch_room = f"{room}@{MUC}"
    lobby = lobby_of(bosh, room)
    if lobby:
        bosh.join_lobby(lobby)


def join_or_wait(bosh, room, nick, seconds):
    """Beitritt; bei Lobby dort warten und erneut versuchen, bis hereingelassen. Gibt (presence, gewartet) zurück."""
    p, err = join_room(bosh, room, nick)
    if p is not None:
        return p, False
    m = re.search(r"<(?:\w+:)?lobbyroom[^>]*>([^<]+)<", err) or re.search(r"lobbyroom[^>]*>([^<]+)<", err)
    if not m:
        fail(f"abgewiesen ohne Lobby: {err[:400]}")
    lobby = m.group(1)
    me = re.sub(r"[^A-Za-z0-9]", "", bosh.jid.split("@")[0])[:8]
    bosh.send(f"<presence xmlns='jabber:client' to='{lobby}/{me}'><x xmlns='http://jabber.org/protocol/muc'/>"
              f"<nick xmlns='http://jabber.org/protocol/nick'>{nick}</nick></presence>")
    lp = bosh.wait_for(lambda s: s.tag.endswith("presence") and s.get("from", "").lower() == f"{lobby}/{me}".lower(),
                       30, False)
    if lp is None or lp.get("type") == "error":
        fail(f"Lobby {lobby} nicht betreten: {ET.tostring(lp).decode()[:300] if lp is not None else 'keine Antwort'}")
    ok(f"{nick} wartet in der Lobby {lobby}")
    Path("/root/meet-e2e-lobby" if os.geteuid() == 0 else "meet-e2e-lobby").write_text(lobby)
    end = time.time() + seconds
    while time.time() < end:
        # Freigabe: Einladung bzw. Mitgliedschaft; dann den Hauptraum erneut betreten
        bosh.wait_for(lambda s: s.tag.endswith("message"), 5, False)
        p, err = join_room(bosh, room, nick)
        if p is not None:
            return p, True
    fail(f"{nick} nach {seconds} s nicht hereingelassen")


def session_initiate(bosh, timeout=40):
    s = bosh.wait_for(lambda x: x.tag.endswith("iq") and x.find("{urn:xmpp:jingle:1}jingle") is not None
                      and x.find("{urn:xmpp:jingle:1}jingle").get("action") == "session-initiate", timeout, False)
    if s is None:
        fail("kein Jingle-Angebot (session-initiate) von Jicofo")
    return s.find("{urn:xmpp:jingle:1}jingle")


def ice_of(jingle):
    t = jingle.find(".//{urn:xmpp:jingle:transports:ice-udp:1}transport")
    cands = [(c.get("ip"), int(c.get("port")), c.get("type"), c.get("protocol"))
             for c in t.findall("{urn:xmpp:jingle:transports:ice-udp:1}candidate")]
    return t.get("ufrag"), t.get("pwd"), cands


# --- STUN/TURN ---------------------------------------------------------------

def stun_attr(kind, value):
    return struct.pack("!HH", kind, len(value)) + value + b"\0" * (-len(value) % 4)


def stun_message(method, attrs, key=None, fingerprint=False):
    txid = os.urandom(12)
    body = b"".join(stun_attr(k, v) for k, v in attrs)
    if key is not None:
        length = len(body) + 24
        mac = hmac.new(key, struct.pack("!HHI", method, length, MAGIC) + txid + body, hashlib.sha1).digest()
        body += stun_attr(0x0008, mac)
    if fingerprint:
        length = len(body) + 8
        crc = zlib.crc32(struct.pack("!HHI", method, length, MAGIC) + txid + body) ^ 0x5354554E
        body += stun_attr(0x8028, struct.pack("!I", crc & 0xFFFFFFFF))
    return struct.pack("!HHI", method, len(body), MAGIC) + txid + body, txid


def stun_parse(data, txid):
    kind, length, cookie = struct.unpack("!HHI", data[:8])
    if cookie != MAGIC or data[8:20] != txid:
        raise ValueError("fremde STUN-Antwort")
    attrs, pos = {}, 20
    while pos + 4 <= 20 + length:
        t, ln = struct.unpack("!HH", data[pos:pos + 4])
        attrs[t] = data[pos + 4:pos + 4 + ln]
        pos += 4 + ln + (-ln % 4)
    return kind, attrs


def ice_check(addr, port, remote_ufrag, remote_pwd):
    """Connectivity Check wie ein Browser: Binding mit USERNAME und MESSAGE-INTEGRITY (Passwort der Videobridge)."""
    local = secrets.token_hex(4)
    attrs = [(0x0006, f"{remote_ufrag}:{local}".encode()), (0x0024, struct.pack("!I", 1853824767)),
             (0x802A, os.urandom(8))]
    msg, txid = stun_message(0x0001, attrs, remote_pwd.encode(), fingerprint=True)
    with socket.socket(socket.AF_INET6 if ":" in addr else socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(2)
        for _ in range(5):
            s.sendto(msg, (addr, port))
            try:
                data, _ = s.recvfrom(2048)
            except socket.timeout:
                continue
            kind, attrs = stun_parse(data, txid)
            if kind == 0x0111 and 0x0009 in attrs:
                e = attrs[0x0009]
                print(f"       STUN-Fehler {e[2] * 100 + e[3]} {e[4:].decode(errors='replace')}")
            return kind
    return None


def turn_allocate(addr, port, transport, username, password, server_name=None):
    """TURN Allocate mit Langzeit-Zugang (realm/nonce), UDP, TCP oder TLS; gibt den STUN-Typ der Antwort zurück."""
    def exchange(sock, msg, txid):
        if transport == "udp":
            sock.sendto(msg, (addr, port))
            data, _ = sock.recvfrom(4096)
        else:
            sock.sendall(msg)
            head = sock.recv(20)
            while len(head) < 20:
                head += sock.recv(20 - len(head))
            length = struct.unpack("!H", head[2:4])[0]
            data = head
            while len(data) < 20 + length:
                data += sock.recv(20 + length - len(data))
        return stun_parse(data, txid)

    if transport == "udp":
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(5)
    else:
        sock = socket.create_connection((addr, port), timeout=5)
        if transport == "tls":
            sock = context().wrap_socket(sock, server_hostname=server_name)
    try:
        req = [(0x0019, struct.pack("!I", 17 << 24))]
        msg, txid = stun_message(0x0003, req)
        kind, attrs = exchange(sock, msg, txid)
        if kind != 0x0113:
            return kind
        realm, nonce = attrs[0x0014], attrs[0x0015]
        key = hashlib.md5(username.encode() + b":" + realm + b":" + password.encode()).digest()
        msg, txid = stun_message(0x0003, req + [(0x0006, username.encode()), (0x0014, realm), (0x0015, nonce)], key)
        kind, _ = exchange(sock, msg, txid)
        return kind
    finally:
        sock.close()


# --- Schritte mit Konferenz -------------------------------------------------

def step_guest_before(room):
    """Gast ohne Konto vor dem Gastgeber: Jicofo legt die Konferenz nicht an."""
    b = Bosh("guest.meet.jitsi")
    good, jid = b.login()
    if not good:
        fail(f"Gast-Anmeldung (anonym) gescheitert: {jid}")
    res = conference_iq(b, room)
    conf = res.find("{http://jitsi.org/protocol/focus}conference")
    ready = conf.get("ready") if conf is not None else None
    if res.get("type") == "result" and ready == "true":
        fail("Jicofo legt die Konferenz für einen Gast an")
    b.close()
    reason = ET.tostring(res).decode()
    why = "not-authorized" if "not-authorized" in reason else f"ready={ready}" if ready else reason[:120]
    ok(f"Gast ({jid.split('/')[0]}) vor dem Gastgeber: Jicofo legt keine Konferenz an ({why})")


def step_no_token(room):
    """Ohne JWT auf der Hauptdomain: keine Anmeldung."""
    b = Bosh("meet.jitsi")
    good, info = b.login()
    if good:
        fail(f"Anmeldung an meet.jitsi ohne JWT möglich ({info})")
    ok("meet.jitsi ohne JWT: SASL abgewiesen")
    bad = jwt_forged()
    b = Bosh("meet.jitsi", token=bad, room=room)
    good, info = b.login()
    if good:
        fail("Anmeldung mit gefälschtem JWT möglich")
    ok("meet.jitsi mit falsch signiertem JWT: abgewiesen")


def jwt_forged():
    head = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"iss": "havora", "aud": "havora", "sub": "meet.jitsi", "room": "*",
                                                "exp": int(time.time()) + 600}).encode()).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(hmac.new(b"falsch", f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig.decode().rstrip('=')}"


def step_host(room, hold=0, expect_jigasi=False, ice_addr=None):
    """Mit JWT: Konferenz anlegen, beitreten, Jingle-Angebot, ICE zur Videobridge, TURN über XEP-0215."""
    token = state()["jwt"]
    b = Bosh("meet.jitsi", token=token, room=room)
    good, jid = b.login()
    if not good:
        fail(f"Anmeldung mit JWT abgewiesen: {jid}")
    ok(f"XMPP-Anmeldung mit JWT über BOSH (https://{host('meet')}/http-bind): {jid.split('/')[0]}")
    res = conference_iq(b, room)
    conf = res.find("{http://jitsi.org/protocol/focus}conference")
    if res.get("type") != "result" or conf is None or conf.get("ready") != "true":
        fail(f"Jicofo legt die Konferenz nicht an: {ET.tostring(res).decode()[:300]}")
    ok(f"Jicofo legt Konferenz {room}@{MUC} an (ready=true)")
    p, err = join_room(b, room, "E2E-Gastgeber")
    if p is None:
        fail(f"Beitritt abgewiesen: {err[:400]}")
    role = p.find(".//{http://jabber.org/protocol/muc#user}item")
    me = p.get("from")
    if role.get("affiliation") != "owner":
        # Jicofo macht angemeldete Teilnehmer nach dem Beitritt zu owner
        p = b.wait_for(lambda s: s.tag.endswith("presence") and s.get("from") == me and
                       s.find(".//{http://jabber.org/protocol/muc#user}item[@affiliation='owner']") is not None, 20, False)
        if p is None:
            fail("Gastgeber mit JWT wird nicht owner (Moderation)")
        role = p.find(".//{http://jabber.org/protocol/muc#user}item")
    ok(f"Raum beigetreten, Rolle {role.get('affiliation')}/{role.get('role')} (Moderation)")
    watch_lobby(b, room)
    # TURN-Zugangsdaten über XEP-0215 (Prosody mod_external_services)
    res = b.iq("get", "meet.jitsi", "<services xmlns='urn:xmpp:extdisco:2'/>", check=False)
    services = [s.attrib for s in res.iter("{urn:xmpp:extdisco:2}service")] if res is not None else []
    turn = [s for s in services if s.get("type") in ("turn", "turns")]
    if not turn:
        fail(f"keine TURN-Dienste über XEP-0215: {ET.tostring(res).decode()[:300] if res is not None else 'keine Antwort'}")
    ok("XEP-0215: " + ", ".join(f"{s['type']}:{s['host']}:{s['port']}/{s.get('transport', 'tcp')}" for s in turn)
       + f", Zugang {turn[0].get('username', '')[:24]}…, gültig bis {turn[0].get('expires', '?')}")
    save(turn=turn)
    if not hold:
        b.close()
        return
    # Jicofo bietet Medien erst ab zwei Teilnehmern an: Gast bzw. Jigasi
    # kommen von außen (run-e2e.sh), solange der Gastgeber wartet
    Path("/root/meet-e2e-ready" if os.geteuid() == 0 else "meet-e2e-ready").write_text(room)
    deadline = time.time() + hold
    # Sofort prüfen, sobald Jicofo Medien anbietet (Gast bzw. Jigasi kommt
    # dazu): Ohne Antwort (session-accept) räumt die Videobridge den Zugang
    # nach einer Weile wieder ab
    jingle = session_initiate(b, max(5, deadline - time.time()))
    ufrag, pwd, cands = ice_of(jingle)
    udp = [c for c in cands if c[3] == "udp"]
    ok("Jingle-Angebot der Videobridge an den Gastgeber: " + ", ".join(f"{c[0]}:{c[1]} ({c[2]})" for c in udp))
    if ice_addr:
        target = next((c for c in udp if c[0] == ice_addr), None)
        if target is None:
            fail(f"Videobridge nennt {ice_addr} nicht als Kandidat")
        kind = ice_check(target[0], target[1], ufrag, pwd)
        if kind not in (0x0101, 0x0111):
            fail(f"Videobridge {target[0]}:{target[1]} antwortet nicht auf STUN (ICE)")
        ok(f"Videobridge {target[0]}:{target[1]}/udp antwortet auf die ICE-Prüfung "
           f"({'Erfolg' if kind == 0x0101 else 'Fehlerantwort mit Prüfsumme'})")
    if expect_jigasi:
        seen = wait_for_jigasi(b, room, deadline)
        if not seen:
            fail(f"kein Telefonteilnehmer (Jigasi) in {hold} s im Raum")
        ok(f"Telefonteilnehmer im Raum: {seen}")
    b.close()


def wait_for_jigasi(b, room, end):
    prefix = f"{room}@{MUC}/".lower()
    while time.time() < end:
        p = b.wait_for(lambda s: s.tag.endswith("presence") and s.get("from", "").lower().startswith(prefix)
                       and s.get("type") != "unavailable", 10, False)
        if p is None:
            continue
        raw = ET.tostring(p).decode()
        if "jigasi" in raw.lower() or "sip" in raw.lower():
            nick = p.find("{http://jabber.org/protocol/nick}nick")
            return f"{p.get('from').split('/')[-1]} ({nick.text if nick is not None else 'ohne Namen'}, Jigasi)"
    return None


def step_guest(room, seconds=0):
    """Gast ohne Konto über die Gast-Domain; mit Lobby: wartet dort (auch vor dem Gastgeber), bis er hereingelassen wird."""
    b = Bosh("guest.meet.jitsi", room=room)
    good, jid = b.login()
    if not good:
        fail(f"Gast-Anmeldung gescheitert: {jid}")
    res = conference_iq(b, room)
    conf = res.find("{http://jitsi.org/protocol/focus}conference")
    if res.get("type") != "result" or conf is None or conf.get("ready") != "true":
        fail(f"Gast: Konferenz nicht bereit: {ET.tostring(res).decode()[:300]}")
    p, waited = join_or_wait(b, room, "E2E-Gast", int(seconds) or 120)
    if waited:
        ok("Gast von der Moderation hereingelassen")
    role = p.find(".//{http://jabber.org/protocol/muc#user}item")
    jingle = session_initiate(b)
    _, _, cands = ice_of(jingle)
    b.close()
    ok(f"Gast ohne Konto ({jid.split('/')[0]}) tritt {room} bei (Rolle {role.get('affiliation')}/"
       f"{role.get('role')}), Jingle-Angebot mit {len(cands)} Kandidaten")


def step_turn(addr):
    """TURN-Zugang aus XEP-0215 bei coturn: Allocate über UDP 3478 und TLS 443."""
    turn = state().get("turn") or fail("keine TURN-Daten (Schritt host zuerst)")
    done = []
    for s in turn:
        transport = "tls" if s["type"] == "turns" else s.get("transport", "udp")
        kind = turn_allocate(addr, int(s["port"]), transport, s["username"], s["password"], s["host"])
        if kind != 0x0103:
            fail(f"TURN {s['type']}:{s['port']}/{transport}: Antwort 0x{kind:04x}, erwartet Allocate-Erfolg")
        done.append(f"{s['type']} {s['port']}/{transport}")
    kind = turn_allocate(addr, 3478, "udp", turn[0]["username"], "falsch")
    if kind != 0x0113:
        fail(f"TURN mit falschem Passwort: 0x{kind:04x}, erwartet 401")
    ok(f"TURN-Zugang aus XEP-0215 bei coturn ({addr}): Allocate über {', '.join(done)}; falsches Passwort 401")


def step_pin(room):
    b = Browser()
    jid = f"{room}@{MUC}"
    a = b.json("GET", f"https://{host('meet')}/havora-dialin/conference?conference={urllib.parse.quote(jid)}")
    pin = str(a["id"])
    again = b.json("GET", f"https://{host('meet')}/havora-dialin/conference?conference={urllib.parse.quote(jid)}")
    if str(again["id"]) != pin or a["conference"] != jid:
        fail(f"PIN nicht stabil: {a} {again}")
    nums = b.json("GET", f"https://{host('meet')}/havora-dialin/numbers?conference={urllib.parse.quote(jid)}")
    if not nums.get("numbersEnabled") or not nums.get("numbers"):
        fail(f"keine Einwahlnummern: {nums}")
    # Rückrichtung PIN → Raum nur intern
    status, _, data = b.request("GET", f"https://{host('meet')}/havora-dialin/room?id={pin}")
    if room.encode() in data:
        fail("PIN → Raum über havora-proxy erreichbar")
    conn = http.client.HTTPConnection("127.0.0.1", 8099, timeout=5)
    conn.request("GET", f"/room?id={pin}")
    r = conn.getresponse()
    got = r.read().decode()
    if r.status != 200 or got != jid:
        fail(f"intern PIN → Raum: HTTP {r.status} {got!r}")
    save(pin=pin)
    ok(f"PIN {pin} für {jid} (stabil), Nummern {', '.join(n['formattedNumber'] for n in nums['numbers'])}; "
       f"PIN → Raum nur intern (127.0.0.1:8099), über havora-proxy nicht (HTTP {status})")


def main():
    args = sys.argv[1:]
    steps = {
        "sso": lambda: step_sso(args[1], args[2]),
        "sso-denied": lambda: step_sso_denied(args[1], args[2]),
        "sso-app": lambda: step_sso_app(args[1], args[2], args[3]),
        "app-endpoints": step_app_endpoints,
        "api": step_api_checks,
        "guest-before": lambda: step_guest_before(args[1]),
        "no-token": lambda: step_no_token(args[1]),
        # host <raum> [<adresse der Videobridge für ICE>|-] [<sekunden halten>] [jigasi]
        "host": lambda: step_host(args[1], ice_addr=None if len(args) < 3 or args[2] == "-" else args[2],
                                  hold=int(args[3]) if len(args) > 3 else 0,
                                  expect_jigasi=len(args) > 4 and args[4] == "jigasi"),
        "guest": lambda: step_guest(args[1], args[2] if len(args) > 2 else 0),
        "turn": lambda: step_turn(args[1]),
        "pin": lambda: step_pin(args[1]),
    }
    if not args or args[0] not in steps:
        fail(f"Schritt fehlt: {', '.join(steps)}")
    steps[args[0]]()


if __name__ == "__main__":
    main()
