"""meet-api: JWT, Cookie, state von Jitsi Meet, PINs und der Ablauf
Anmeldung → Authelia → JWT gegen einen nachgebauten OIDC-Anbieter."""
import base64
import hashlib
import hmac
import http.client
import importlib.machinery
import importlib.util
import json
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def load():
    loader = importlib.machinery.SourceFileLoader("meet_api", str(ROOT / "module" / "bin" / "meet-api"))
    spec = importlib.util.spec_from_loader("meet_api", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


api = load()


def b64d(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def cfg(tmp_path, issuer="https://sso.muster.de", dialin=True):
    return {
        "public_url": "https://meet.muster.de", "issuer": issuer, "client_id": "meet", "client_secret": "s3cret+/=",
        "allowed_groups": ["havora-meet-users"],
        "jwt": {"app_id": "havora", "secret": "jwt-geheim", "subject": "meet.jitsi", "lifetime": 3600},
        "cookie_secret": "cookie-geheim", "muc_domain": "muc.meet.jitsi", "language": "de",
        "listen": {"public": 0, "internal": 0}, "database": str(tmp_path / "pins.sqlite"),
        "dialin": {"enabled": dialin, "pin_digits": 8,
                   "numbers": [{"number": "+49 30 1234567-77", "country": "DE", "toll_free": False}]},
    }


def test_jwt(tmp_path):
    c = cfg(tmp_path)
    token = api.make_jwt(c, {"id": "anna", "name": "Anna Muster", "email": "anna@muster.de"}, now=1000)
    head, body, sig = token.split(".")
    assert json.loads(b64d(head)) == {"alg": "HS256", "typ": "JWT"}
    want = hmac.new(b"jwt-geheim", f"{head}.{body}".encode(), hashlib.sha256).digest()
    assert b64d(sig) == want
    claims = json.loads(b64d(body))
    assert claims["iss"] == claims["aud"] == "havora" and claims["sub"] == "meet.jitsi" and claims["room"] == "*"
    assert claims["exp"] == 4600 and claims["nbf"] == 990
    assert claims["context"]["user"] == {"id": "anna", "name": "Anna Muster", "email": "anna@muster.de",
                                         "moderator": True}


def test_cookie(tmp_path):
    c = cfg(tmp_path)
    sealed = api.seal(c, {"s": "abc"}, now=1000)
    assert api.unseal(c, sealed, now=1100)["s"] == "abc"
    assert api.unseal(c, sealed, now=1000 + api.COOKIE_LIFETIME + 1) is None
    assert api.unseal(c, sealed, now=900) is None
    body, mac = sealed.split(".")
    forged = base64.urlsafe_b64encode(json.dumps({"s": "evil", "t": 1000}).encode()).decode().rstrip("=")
    assert api.unseal(c, f"{forged}.{mac}", now=1100) is None
    assert api.unseal(c, "kaputt", now=1100) is None
    assert api.unseal(dict(c, cookie_secret="anders"), sealed, now=1100) is None


def test_state():
    room, h = api.parse_state(json.dumps({"room": "Teamrunde", "roomSafe": "teamrunde", "tenant": None,
                                          "config.prejoinConfig.enabled": False, "config.startWithAudioMuted": True,
                                          "evil": "x", "config.x": {"a": 1}}))
    assert room == "Teamrunde"
    assert h == {"config.prejoinConfig.enabled": False, "config.startWithAudioMuted": True}
    for bad in ("", "{", "[]", json.dumps({"room": "a/b"}), json.dumps({"room": "x" * 129}),
                json.dumps({"room": "a b"}), json.dumps({"room": 5})):
        assert api.parse_state(bad)[0] is None, bad
    url = api.conference_url({"public_url": "https://meet.muster.de"}, "Team-Runde", h, "TOKEN")
    assert url == ("https://meet.muster.de/Team-Runde?jwt=TOKEN#config.prejoinConfig.enabled=false&"
                   "config.startWithAudioMuted=true")
    assert api.conference_url({"public_url": "https://meet.muster.de"}, "Ä", {}) == "https://meet.muster.de/%C3%84"


def test_groups():
    c = {"allowed_groups": ["havora-meet-users", "Vorstand"]}
    assert api.user_from(c, {"preferred_username": "anna", "name": "Anna", "groups": ["Domain Users", "vorstand"]}) \
        == {"id": "anna", "name": "Anna", "email": ""}
    with pytest.raises(PermissionError):
        api.user_from(c, {"preferred_username": "bert", "groups": ["Domain Users"]})
    with pytest.raises(PermissionError):
        api.user_from(c, {"preferred_username": "bert"})


def id_token(claims):
    return "x." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".sig"


def test_id_token():
    c = {"client_id": "meet", "issuer": "https://sso.muster.de"}
    good = {"aud": ["meet"], "iss": "https://sso.muster.de", "nonce": "n1", "exp": time.time() + 60}
    assert api.check_id_token(c, id_token(good), "n1")
    for change in ({"aud": "andere"}, {"iss": "https://evil"}, {"nonce": "n2"}, {"exp": time.time() - 3600}):
        with pytest.raises(ValueError):
            api.check_id_token(c, id_token(dict(good, **change)), "n1")


def test_pins(tmp_path):
    pins = api.Pins(str(tmp_path / "p.sqlite"), 8)
    p1 = pins.for_room("teamrunde@muc.meet.jitsi", now=1000)
    assert len(p1) == 8 and p1[0] != "0" and p1.isdigit()
    assert pins.for_room("teamrunde@muc.meet.jitsi", now=2000) == p1
    p2 = pins.for_room("andere@muc.meet.jitsi", now=2000)
    assert p2 != p1
    assert pins.room(p1, now=3000) == "teamrunde@muc.meet.jitsi"
    assert pins.room("123", now=3000) is None and pins.room("12345678'; --", now=3000) is None
    assert pins.room("00000000", now=3000) is None
    # nach 90 Tagen ohne Nutzung verfallen
    later = 3000 + api.PIN_LIFETIME + 1
    assert pins.room(p2, now=later) is None
    assert pins.for_room("neu@muc.meet.jitsi", now=later) not in (None, "")


# --- Ablauf über HTTP gegen einen nachgebauten Anbieter ---------------------

class Provider(BaseHTTPRequestHandler):
    """Authelia im Kleinen: Discovery, Token (Basic-Auth, PKCE), userinfo."""
    codes = {}
    groups = ["havora-meet-users"]

    def log_message(self, *a):
        pass

    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        base = f"http://127.0.0.1:{self.server.server_port}"
        if self.path == "/.well-known/openid-configuration":
            return self.reply(200, {"issuer": base, "authorization_endpoint": base + "/authorize",
                                    "token_endpoint": base + "/token", "userinfo_endpoint": base + "/userinfo"})
        if self.path == "/userinfo" and self.headers.get("Authorization") == "Bearer at-1":
            return self.reply(200, {"sub": "x", "preferred_username": "anna", "name": "Anna Muster",
                                    "email": "anna@muster.de", "groups": Provider.groups})
        return self.reply(404, {})

    def do_POST(self):
        base = f"http://127.0.0.1:{self.server.server_port}"
        form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        basic = base64.b64decode(self.headers["Authorization"].split()[1]).decode()
        user, _, pw = basic.partition(":")
        if (urllib.parse.unquote(user), urllib.parse.unquote(pw)) != ("meet", "s3cret+/="):
            return self.reply(401, {"error": "invalid_client"})
        code = Provider.codes.pop(form["code"][0], None)
        verifier = form["code_verifier"][0]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        if not code or code["challenge"] != challenge or form["redirect_uri"][0] != "https://meet.muster.de/havora-auth/callback":
            return self.reply(400, {"error": "invalid_grant"})
        return self.reply(200, {"access_token": "at-1", "id_token": id_token(
            {"aud": "meet", "iss": base, "nonce": code["nonce"], "exp": time.time() + 300})})


@pytest.fixture
def servers(tmp_path):
    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=provider.serve_forever, daemon=True).start()
    c = cfg(tmp_path, issuer=f"http://127.0.0.1:{provider.server_port}")
    pins = api.Pins(c["database"], 8)
    oidc = api.OIDC(c)
    started = []
    for internal in (False, True):
        handler = type("H", (api.Handler,), {"cfg": c, "oidc": oidc, "pins": pins, "internal": internal})
        s = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        started.append(s)
    Provider.groups = ["havora-meet-users"]
    yield c, started[0].server_port, started[1].server_port
    for s in started + [provider]:
        s.shutdown()


def get(port, path, cookie=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path, headers={"Cookie": cookie} if cookie else {})
    r = conn.getresponse()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()


def start_login(port, room="Teamrunde"):
    state = json.dumps({"room": room, "config.prejoinConfig.enabled": False})
    status, h, _ = get(port, "/havora-auth/login?state=" + urllib.parse.quote(state))
    assert status == 302
    cookie = h["set-cookie"].split(";")[0]
    assert "HttpOnly" in h["set-cookie"] and "Secure" in h["set-cookie"] and "Path=/havora-auth/" in h["set-cookie"]
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(h["location"]).query)
    assert q["client_id"] == ["meet"] and q["code_challenge_method"] == ["S256"] and q["response_type"] == ["code"]
    assert q["redirect_uri"] == ["https://meet.muster.de/havora-auth/callback"]
    assert "groups" in q["scope"][0].split()
    return cookie, q


def test_flow(servers):
    c, port, _ = servers
    cookie, q = start_login(port)
    Provider.codes["code-1"] = {"challenge": q["code_challenge"][0], "nonce": q["nonce"][0]}
    status, h, _ = get(port, f"/havora-auth/callback?code=code-1&state={q['state'][0]}", cookie)
    assert status == 302, h
    loc = urllib.parse.urlsplit(h["location"])
    assert loc.netloc == "meet.muster.de" and loc.path == "/Teamrunde"
    assert loc.fragment == "config.prejoinConfig.enabled=false"
    token = urllib.parse.parse_qs(loc.query)["jwt"][0]
    claims = json.loads(b64d(token.split(".")[1]))
    assert claims["context"]["user"]["id"] == "anna" and claims["context"]["user"]["name"] == "Anna Muster"
    assert "Max-Age=0" in h["set-cookie"]
    # Code nur einmal: zweiter Versuch scheitert beim Anbieter
    status, _, _ = get(port, f"/havora-auth/callback?code=code-1&state={q['state'][0]}", cookie)
    assert status == 502


def test_flow_errors(servers):
    c, port, _ = servers
    cookie, q = start_login(port)
    # falscher state
    status, _, body = get(port, "/havora-auth/callback?code=x&state=falsch", cookie)
    assert status == 400 and b"zu lange" in body
    # ohne Cookie
    status, _, _ = get(port, f"/havora-auth/callback?code=x&state={q['state'][0]}")
    assert status == 400
    # Authelia verweigert (nicht in der Gruppe)
    status, _, body = get(port, f"/havora-auth/callback?error=access_denied&state={q['state'][0]}", cookie)
    assert status == 403 and "Kein Zugang".encode() in body and b"https://meet.muster.de/Teamrunde" in body
    # Gruppe fehlt in userinfo: meet-api prüft selbst
    Provider.groups = ["Domain Users"]
    cookie, q = start_login(port)
    Provider.codes["code-2"] = {"challenge": q["code_challenge"][0], "nonce": q["nonce"][0]}
    status, h, body = get(port, f"/havora-auth/callback?code=code-2&state={q['state'][0]}", cookie)
    assert status == 403 and "jwt" not in h.get("location", "")
    # ungültiger Raum: zurück zur Startseite, ohne Anmeldung
    status, h, _ = get(port, "/havora-auth/login?state=" + urllib.parse.quote(json.dumps({"room": "../x"})))
    assert status == 302 and h["location"] == "https://meet.muster.de"


def test_dialin_endpoints(servers):
    c, port, internal = servers
    status, _, body = get(port, "/havora-dialin/conference?conference=Teamrunde@muc.meet.jitsi")
    data = json.loads(body)
    assert status == 200 and data["conference"] == "teamrunde@muc.meet.jitsi" and len(str(data["id"])) == 8
    status, _, body = get(port, "/havora-dialin/conference?conference=teamrunde@evil.example")
    assert status == 400
    status, _, body = get(port, "/havora-dialin/numbers?conference=teamrunde@muc.meet.jitsi")
    assert json.loads(body) == {"message": "Phone numbers available.", "numbersEnabled": True,
                                "numbers": [{"countryCode": "de", "tollFree": False,
                                             "formattedNumber": "+49 30 1234567-77"}]}
    # PIN → Raum nur intern
    assert get(port, f"/room?id={data['id']}")[0] == 404
    status, _, body = get(internal, f"/room?id={data['id']}")
    assert status == 200 and body == b"teamrunde@muc.meet.jitsi"
    status, _, body = get(internal, "/room?id=11111111")
    assert status == 404 and body == b""
    assert get(internal, "/health")[0] == 200 and get(port, "/havora-auth/health")[0] == 200
    # interner Port kennt die öffentlichen Pfade nicht
    assert get(internal, "/havora-auth/login?room=x")[0] == 404


def test_dialin_off(tmp_path):
    c = cfg(tmp_path, dialin=False)
    handler = type("H", (api.Handler,), {"cfg": c, "oidc": None, "pins": api.Pins(c["database"]), "internal": False})
    s = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        assert get(s.server_port, "/havora-dialin/conference?conference=a@muc.meet.jitsi")[0] == 404
        assert json.loads(get(s.server_port, "/havora-dialin/numbers")[2])["numbersEnabled"] is False
    finally:
        s.shutdown()


def test_clients():
    assert api.client_of(json.dumps({"room": "a", "android": True})) == "android"
    assert api.client_of(json.dumps({"room": "a", "ios": True})) == "ios"
    assert api.client_of(json.dumps({"room": "a", "electron": True})) == "electron"
    assert api.client_of(json.dumps({"room": "a", "android": "true"})) is None
    assert api.client_of("kaputt") is None and api.client_of(json.dumps({"room": "a"})) is None
    c = {"public_url": "https://meet.muster.de"}
    assert api.conference_url(c, "Teamrunde", {}, "T", "android") == "org.jitsi.meet://meet.muster.de/Teamrunde?jwt=T"
    assert api.conference_url(c, "Teamrunde", {}, "T", "electron") == "jitsi-meet://meet.muster.de/Teamrunde?jwt=T"


@pytest.mark.parametrize("client,scheme", [("android", "org.jitsi.meet"), ("electron", "jitsi-meet")])
def test_flow_app(servers, client, scheme):
    c, port, _ = servers
    state = json.dumps({"room": "Teamrunde", client: True, "config.prejoinConfig.enabled": False})
    status, h, _ = get(port, "/havora-auth/login?state=" + urllib.parse.quote(state))
    cookie = h["set-cookie"].split(";")[0]
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(h["location"]).query)
    Provider.codes["code-app"] = {"challenge": q["code_challenge"][0], "nonce": q["nonce"][0]}
    status, h, body = get(port, f"/havora-auth/callback?code=code-app&state={q['state'][0]}", cookie)
    assert status == 200 and "location" not in h
    page = body.decode()
    app = re.search(r'id="app" href="([^"]+)"', page).group(1)
    web = re.search(r'id="web" href="([^"]+)"', page).group(1)
    assert app.startswith(f"{scheme}://meet.muster.de/Teamrunde?jwt=")
    assert web.startswith("https://meet.muster.de/Teamrunde?jwt=")
    assert f'content="0; url={app}"' in page
    assert h["referrer-policy"] == "no-referrer"
