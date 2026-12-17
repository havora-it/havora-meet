#!/usr/bin/python3
"""Messung von Bildqualität und Anlauf in Jitsi Meet mit echten Browsern.

Startet bis zu drei Chromium-Instanzen (Playwright) mit einer Kamera aus
einer Y4M-Datei (--use-file-for-fake-video-capture, z. B. 1080p mit 30 fps)
und lässt sie nacheinander demselben Raum beitreten. Jede Seite sammelt
getStats() aller RTCPeerConnections; ausgewertet wird je Empfänger und
empfangenem Videostrom:

- Sekunden ab Beitritt des neuen Teilnehmers bis zum ersten Bild, bis
  mindestens 720p und bis 1080p empfangen werden,
- Höhe, Bildrate und Bitrate im Mittel der letzten 10 Sekunden der Phase,
- Codec und (beim Sender) qualityLimitationReason.

Phasen: „2 Teilnehmer“ (A eröffnet, B tritt bei) und, mit --teilnehmer 3,
„3 Teilnehmer“ (C tritt bei). Ausgabe: MESSUNG-Zeilen (für run-e2e.sh),
eine Markdown-Tabelle und mit --json die Rohwerte.

Läuft im Container mcr.microsoft.com/playwright/python (Chromium dort unter
/ms-playwright), siehe tests/video/messen.sh. Aufruf:

  messung.py --url https://meet.example.org --raum messung --video 1080p.y4m
             [--teilnehmer 3] [--dauer 45] [--jwt TOKEN] [--resolve IP]
             [--json aus.json] [--name vorher]

--jwt: Token für alle Teilnehmer (umgeht Lobby und Gastwarten; ohne Token
treten alle als Gast bei, der Raum muss dann offen sein). --resolve: alle
Namen auf diese Adresse (Chromium --host-resolver-rules), dazu
--ignore-certificate-errors für Test-CAs.
"""
import argparse
import json
import statistics
import sys
import time
import urllib.parse

from playwright.sync_api import sync_playwright

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
# Alle RTCPeerConnections der Seite merken (Jitsi: JVB- und P2P-Verbindung)
HOOK = """
(() => {
  const Orig = window.RTCPeerConnection;
  window.__pcs = [];
  function Hooked(...args) { const pc = new Orig(...args); window.__pcs.push(pc); return pc; }
  Hooked.prototype = Orig.prototype;
  Object.setPrototypeOf(Hooked, Orig);
  window.RTCPeerConnection = Hooked;
})();
"""
STATS = """
async () => {
  const out = [];
  for (const [i, pc] of (window.__pcs || []).entries()) {
    if (pc.connectionState === 'closed') continue;
    const r = await pc.getStats();
    const codecs = {};
    r.forEach(s => { if (s.type === 'codec') codecs[s.id] = s.mimeType; });
    r.forEach(s => {
      if (s.kind !== 'video') return;
      if (s.type === 'inbound-rtp') out.push({dir: 'in', pc: i, id: s.ssrc, track: s.trackIdentifier, h: s.frameHeight || 0,
        fps: s.framesPerSecond || 0, bytes: s.bytesReceived || 0, frames: s.framesDecoded || 0,
        codec: codecs[s.codecId] || '', ts: s.timestamp});
      if (s.type === 'outbound-rtp') out.push({dir: 'out', pc: i, id: s.ssrc, rid: s.rid || '',
        h: s.frameHeight || 0, fps: s.framesPerSecond || 0, bytes: s.bytesSent || 0, active: s.active,
        codec: codecs[s.codecId] || '', ql: s.qualityLimitationReason || '', ts: s.timestamp});
    });
  }
  return out;
}
"""
# Wem gehört welcher empfangene Strom (MediaStreamTrack-ID → Anzeigename „Messung X“)
OWNERS = """
() => {
  const m = {};
  try {
    for (const p of APP.conference._room.getParticipants())
      for (const tr of p.getTracks())
        if (tr.getType() === 'video' && tr.getTrack()) m[tr.getTrack().id] = (p.getDisplayName() || '').slice(-1);
  } catch (e) {}
  return m;
}
"""
NAMES = "ABC"


def args():
    p = argparse.ArgumentParser()
    p.add_argument("--url", required=True)
    p.add_argument("--raum", default="messung")
    p.add_argument("--video", required=True)
    p.add_argument("--teilnehmer", type=int, default=3, choices=(2, 3))
    p.add_argument("--dauer", type=int, default=45, help="Sekunden je Phase")
    p.add_argument("--jwt")
    p.add_argument("--resolve")
    p.add_argument("--json")
    p.add_argument("--name", default="Messung")
    p.add_argument("--breite", type=int, default=1920)
    p.add_argument("--hoehe", type=int, default=970, help="Fensterinhalt (Full-HD-Monitor mit Browserleiste)")
    return p.parse_args()


def room_url(a, name):
    q = {"jwt": a.jwt} if a.jwt else {}
    # Nicht config.prejoinConfig.enabled=false in der URL: Jitsi startet dann
    # ohne Kamera (disableInitialGUM); die Vorschaltseite klickt join() weg
    frag = {"config.startWithAudioMuted": "true",
            "userInfo.displayName": json.dumps(f"Messung {name}")}
    url = f"{a.url.rstrip('/')}/{a.raum}"
    if q:
        url += "?" + urllib.parse.urlencode(q)
    return url + "#" + "&".join(f"{k}={urllib.parse.quote(v)}" for k, v in frag.items())


def launch(pw, a):
    flags = ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
             f"--use-file-for-fake-video-capture={a.video}", "--autoplay-policy=no-user-gesture-required",
             "--disable-features=WebRtcHideLocalIpsWithMdns"]
    if a.resolve:
        flags += [f"--host-resolver-rules=MAP * {a.resolve}", "--ignore-certificate-errors"]
    browser = pw.chromium.launch(args=flags)
    ctx = browser.new_context(user_agent=UA, viewport={"width": a.breite, "height": a.hoehe},
                              ignore_https_errors=True)
    ctx.add_init_script(HOOK)
    page = ctx.new_page()
    page.console_lines = []
    page.on("console", lambda m: page.console_lines.append(f"{m.type}: {m.text}"[:300]))
    return browser, page


def joined(page):
    try:
        return page.evaluate("() => !!(window.APP && APP.conference && APP.conference.isJoined())")
    except Exception:
        return False


def join(pw, a, name, timeout=60):
    browser, page = launch(pw, a)
    page.goto(room_url(a, name), wait_until="domcontentloaded", timeout=timeout * 1000)
    end = time.time() + timeout
    while time.time() < end:
        if joined(page):
            return browser, page
        # Vorschaltseite, falls die URL-Option nicht greift
        btn = page.locator('[data-testid="prejoin.joinMeeting"]')
        if btn.count():
            try:
                btn.first.click(timeout=1000)
            except Exception:
                pass
        page.wait_for_timeout(500)
    if a.json:
        page.screenshot(path=a.json.replace(".json", f"-{name}.png"))
    for line in page.console_lines[-15:]:
        print("       " + line)
    sys.exit(f"FEHLER {name}: nach {timeout} s nicht in der Konferenz ({page.url})")


def sample(pages):
    t = time.time()
    return {name: (t, page.evaluate(STATS), page.evaluate(OWNERS)) for name, page in pages.items()}


def phase(pages, t0, dauer):
    """Sammelt dauer Sekunden lang alle 0,5 s; Rückgabe: Liste von Abtastungen."""
    samples = []
    while time.time() - t0 < dauer:
        samples.append(sample(pages))
        time.sleep(0.5)
    return samples


def evaluate(samples, t0, dauer, before=frozenset()):
    """Je Empfänger und eingehendem Strom: Zeiten bis zur Schwelle, Mittelwerte am Ende.

    before: Schlüssel der Ströme aus der vorigen Phase (Zeiten dort ohne Aussage).
    """
    streams, owners = {}, {}
    for s in samples:
        for recv, (t, stats, own) in s.items():
            for x in stats:
                key = (recv, x["dir"], x["pc"], x["id"])
                streams.setdefault(key, []).append((t - t0, x))
                if x.get("track") in own:
                    owners[key] = own[x["track"]]
    rows, keys = [], set()
    for key, series in sorted(streams.items()):
        recv, direction = key[0], key[1]
        if direction != "in":
            continue
        # nur Ströme, die in der Phase tatsächlich Daten bekommen
        if series[-1][1]["bytes"] == series[0][1]["bytes"]:
            continue
        keys.add(key)
        first = next((t for t, x in series if x["frames"] > 0), None)
        t720 = next((t for t, x in series if x["h"] >= 720), None)
        t1080 = next((t for t, x in series if x["h"] >= 1080), None)
        tail = [(t, x) for t, x in series if t >= dauer - 10]
        if len(tail) < 2:
            tail = series[-4:]
        (ta, xa), (tb, xb) = tail[0], tail[-1]
        kbps = (xb["bytes"] - xa["bytes"]) * 8 / max(tb - ta, 0.1) / 1000
        rows.append({"empfaenger": recv, "von": owners.get(key, "?"), "neu": key not in before,
                     "verlauf": [[round(t, 1), x["h"], round(x["fps"]), x["bytes"]] for t, x in series],
                     "codec": xb["codec"].replace("video/", ""),
                     "erstes_bild_s": first, "ab_720p_s": t720, "ab_1080p_s": t1080,
                     "hoehe_ende": statistics.median(x["h"] for _, x in tail),
                     "fps_ende": round(statistics.median(x["fps"] for _, x in tail), 1),
                     "kbit_s_ende": round(kbps)})
    senders = {}
    for (recv, direction, _pc, _id), series in streams.items():
        if direction == "out" and series[-1][1]["bytes"] > series[0][1]["bytes"]:
            x = series[-1][1]
            senders.setdefault(recv, []).append(f"{x['rid'] or '-'}:{x['h']}p/{x['ql'] or '-'}")
    return rows, {k: " ".join(sorted(v)) for k, v in senders.items()}, keys


def fmt(v):
    return "–" if v is None else (f"{v:.1f}" if isinstance(v, float) else str(v))


def main():
    a = args()
    result = {"name": a.name, "url": a.url, "phasen": []}
    with sync_playwright() as pw:
        browsers, pages = [], {}
        b, p = join(pw, a, "A")
        browsers.append(b)
        pages["A"] = p
        print(f"OK A in der Konferenz ({a.url}/{a.raum})")
        keys = frozenset()
        for name in NAMES[1:a.teilnehmer]:
            t0 = time.time()
            b, p = join(pw, a, name)
            browsers.append(b)
            pages[name] = p
            print(f"OK {name} nach {time.time() - t0:.1f} s in der Konferenz")
            samples = phase(pages, t0, a.dauer)
            rows, senders, keys = evaluate(samples, t0, a.dauer, keys)
            for recv, (_t, stats, _own) in sorted(samples[-1].items()):
                state = pages[recv].evaluate("() => (window.__pcs || []).map(p => p.connectionState).join(',')")
                print(f"       {recv}: Verbindungen {state}; " + "; ".join(
                    f"{x['dir']} pc{x['pc']} {x['codec']} {x['h']}p {x['bytes']} B" for x in stats))
                if not rows:
                    print("       Spuren " + str(pages[recv].evaluate(
                        "() => APP.store.getState()['features/base/tracks'].map("
                        "t => [t.mediaType, t.local, t.muted, t.jitsiTrack && t.jitsiTrack.getTrack()"
                        " && JSON.stringify(t.jitsiTrack.getTrack().getSettings())])")))
                    print("       Medien " + str(pages[recv].evaluate(
                        "() => navigator.mediaDevices.enumerateDevices().then(d => d.map(x => x.kind + ':' + x.label))")))
                    for line in [x for x in pages[recv].console_lines if "error" in x.lower() or "gum" in x.lower() or "usermedia" in x.lower() or "localtrack" in x.lower().replace(" ", "") or "constrain" in x.lower()][:12]:
                        print("       " + line)
            label = f"{len(pages)} Teilnehmer"
            result["phasen"].append({"phase": label, "streams": rows, "sender": senders})
            for r in rows:
                print(f"MESSUNG Video {a.name} {label} {r['von']}→{r['empfaenger']}"
                      f"{'' if r['neu'] else ' (bestehend)'}: {r['codec']}, "
                      f"erstes Bild {fmt(r['erstes_bild_s'])} s, 720p ab {fmt(r['ab_720p_s'])} s, "
                      f"1080p ab {fmt(r['ab_1080p_s'])} s, am Ende {fmt(r['hoehe_ende'])}p "
                      f"{fmt(r['fps_ende'])} fps {r['kbit_s_ende']} kbit/s")
            for name_s, s in sorted(senders.items()):
                print(f"MESSUNG Video {a.name} {label} Sender {name_s}: {s}")
        for b in browsers:
            b.close()
    print()
    print("| Messung | Phase | Strom | Codec | 1. Bild s | ≥720p ab s | 1080p ab s | Höhe Ende | fps | kbit/s |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for ph in result["phasen"]:
        for r in ph["streams"]:
            strom = f"{r['von']}→{r['empfaenger']}" + ("" if r["neu"] else " (bestehend)")
            print(f"| {a.name} | {ph['phase']} | {strom} | {r['codec']} | {fmt(r['erstes_bild_s'])} | "
                  f"{fmt(r['ab_720p_s'])} | {fmt(r['ab_1080p_s'])} | {fmt(r['hoehe_ende'])} | "
                  f"{fmt(r['fps_ende'])} | {r['kbit_s_ende']} |")
    if a.json:
        with open(a.json, "w") as f:
            json.dump(result, f, indent=1, ensure_ascii=False)
    ok = all(ph["streams"] for ph in result["phasen"])
    print("OK Messung abgeschlossen" if ok else "FEHLER keine empfangenen Videoströme")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
