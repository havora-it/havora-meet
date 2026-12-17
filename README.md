# havora-meet

Videokonferenz von Havora Workspace, **optionales Modul** `meet` für `havora` (`havora module enable meet`): Konferenzen mit Externen und Telefoneinwahl (CLAUDE.md, ADR 0026). Grundlage ist Jitsi Meet (Apache-2.0, Prosody MIT) aus den Upstream-Images von docker-jitsi-meet, gespiegelt von `freehold-images` (`havora-meet/{web,prosody,jicofo,jvb,jigasi}`, Build `stable-11248`). Interne Anrufe im Chat bleiben bei Element Call (Ende-zu-Ende-verschlüsselt, havora-chat).

## Aufbau

Alles rootless beim Dienstnutzer `hv-meet`, Adresse `meet.<domain>` (übersteuerbar mit `domain.hostnames.meet`).

| Container | Image | Netz | Aufgabe |
|---|---|---|---|
| `havora-meet-web` | `havora-meet/web` | pasta, `127.0.0.1:8095` | Jitsi Meet im Browser (nginx, `config.js`) |
| `havora-meet-prosody` | `havora-meet/prosody` | pasta, `127.0.0.1:5222`, `127.0.0.1:5280` | XMPP-Signalisierung, JWT-Anmeldung (`token`), Gast-Domain, TURN-Zugänge (XEP-0215) |
| `havora-meet-jicofo` | `havora-meet/jicofo` | pasta → Host über `169.254.1.3` | legt Konferenzen an (nur mit JWT), verteilt auf die Videobridge |
| `havora-meet-jvb` | `havora-meet/jvb` | **host** (Edge-Dienst) | Videobridge: Medien aller Teilnehmer über **UDP 10000** (`meet.jvb.udp_port`), Gesundheit auf `127.0.0.1:8097` |
| `havora-meet-api` | `havora-meet/python` | pasta, `127.0.0.1:8096`, `127.0.0.1:8099` | **meet-api** (eigener Dienst, `module/bin/meet-api`, nur Standardbibliothek): Anmeldung per OIDC → JWT; Konferenz-PINs |
| `havora-meet-sip` | `havora-meet/asterisk` | **host** | nur mit `meet.dialin`: Nebenstelle an der Telefonanlage, PIN-Abfrage |
| `havora-meet-jigasi` | `havora-meet/jigasi` | **host** | nur mit `meet.dialin`: SIP ↔ Konferenz |

havora-proxy leitet `meet.<domain>` weiter: `/http-bind` und `/xmpp-websocket` direkt an Prosody, `/havora-auth/*`, `/havora-dialin/conference` und `/havora-dialin/numbers` an meet-api, alles andere an die Weboberfläche. Die Jitsi-Images laufen als Nutzer `s6` (UID 1000, `UserNS=keep-id`) read-only mit `S6_READ_ONLY_ROOT=1`; s6-overlay braucht ein beschreibbares, ausführbares `/run` (`Tmpfs=/run:rw,exec,mode=1777`). Interne XMPP-Domains bleiben bei den Vorgaben der Images (`meet.jitsi`, `auth.meet.jitsi`, `guest.meet.jitsi`, `muc.meet.jitsi`). Keine Anfragen an Dritte: kein STUN von Jitsi (`JVB_DISABLE_STUN`), kein Gravatar, keine Statistik; STUN für P2P über coturn.

| Was | Wo |
|---|---|
| Home von `hv-meet`: Einstellungen, Prosody-Daten, PINs, Podman-Speicher | `<pool>/hv/meet` → `/srv/hv/meet` |
| Umgebung der Container (Passwörter 0600) | `/srv/hv/meet/{web,prosody,jicofo,jvb,jigasi}.env` |
| meet-api (Secrets 0600), PINs | `/srv/hv/meet/api/api.json`, `/srv/hv/meet/api/dialin.sqlite` |
| Asterisk (pjsip.conf 0600), Datenbank | `/srv/hv/meet/asterisk/`, `/srv/hv/meet/asterisk-db/` |
| Route, Firewall | `/etc/havora/proxy.d/meet.caddy`, `/etc/havora/firewall.d/50-meet.nft` |
| AD-Gruppen | `directory` in `module.yaml`; legt havora-identity an (ADR 0052, ab 0.4.0; vorher `havora-meet-groups.timer`) |

## Anmeldung: wer eröffnet, wer ist Gast

- **Konferenz eröffnen** nur nach Anmeldung per SSO: Mitglieder der AD-Gruppen in `meet.access.user_groups` (Standard `havora-meet-users`, auch verschachtelt; fehlende Gruppen legt havora-identity in `OU=Groups,OU=Havora` an, `directory` in `module.yaml`, ADR 0052; die Nutzer aus `users:` der Antwortdatei kommen einmalig in die erste Gruppe, sobald es ihr AD-Konto gibt – nie entfernen; nimmt ein Admin jemanden heraus, bleibt er draußen; vermerkt je Gruppe und Konto mit Name und `whenCreated`, ein gelöschtes und neu angelegtes Konto gilt als neu. Bis 0.3.x tat das `havora-meet-groups.timer`; bestehende Gruppen übernimmt havora-identity mit ihrem Stand). Jitsi Meet schickt beim Klick auf „Ich bin der Gastgeber“ an `config.tokenAuthUrl` = `https://meet.<domain>/havora-auth/login?state={state}`. meet-api leitet zu Authelia (OIDC-Client `meet`, Code-Flow mit PKCE S256, `allowed_groups` wie bei havora-chat, 2FA Pflicht), tauscht den Code mit dem Client-Secret gegen Tokens, liest Name, Mail und Gruppen aus `userinfo`, prüft die Gruppen noch einmal und stellt ein **JWT** (HS256, Secret `meet_jwt`, `room: *`, 1 Stunde für den Beitritt) aus. Zurück geht es in den Raum (`/<raum>?jwt=…`, Einstellungen aus dem state im Fragment). state, PKCE-Verifier und nonce liegen in einem signierten Cookie (10 Minuten, `HttpOnly`, `Secure`, Pfad `/havora-auth/`).
- **Gäste** (`meet.guests.enabled`, Standard an) treten ohne Konto über die Gast-Domain bei, im Browser wie in den Apps.
- **Dauerhafte Lobby (`meet.lobby: always`, Standard, Entscheidung Thorsten 2026-11-01):** Jeder Raum hat eine Lobby, auch solange er noch leer ist. Wer als Gast vor dem Gastgeber kommt, wartet dort („Bitte warten, Sie werden gleich hereingelassen“); der Gastgeber eröffnet per SSO, betritt den Raum direkt als Moderator und lässt die Wartenden einzeln oder alle herein. Telefonteilnehmer (Jigasi) klopfen genauso an. Die Moderation kann die Lobby je Raum ausschalten; sie bleibt dann für diesen Raum aus. Umsetzung: Jitsi-Module `muc_lobby_rooms` und `persistent_lobby` (im Image) plus ein kleines eigenes Prosody-Modul `mod_havora_lobby` (`module/prosody/`, ~30 Zeilen): Nutzer mit JWT werden owner und kommen an der Lobby vorbei, der erste Gast schaltet die Lobby ein. Jicofo legt die Konferenz dabei auch für Gäste an (`JICOFO_ENABLE_AUTH=0`); hereingelassen werden sie nur von der Moderation. Verworfen: `mod_muc_wait_for_host` (im Image; lässt beim Eintreffen des Gastgebers alle Wartenden automatisch herein, der Gastgeber entscheidet nicht) und `lobby_autostart` aus jitsi-contrib (schaltet die Lobby erst beim Anlegen des Raums ein; mit Jicofo-Anmeldung kommen Gäste vorher gar nicht bis zum Raum).
- **`meet.lobby: off`:** keine automatische Lobby. Gäste vor dem Gastgeber sehen „Warten auf den Gastgeber“ (Jicofo legt die Konferenz nur mit JWT an) und treten automatisch bei, sobald jemand mit Konto eröffnet hat; die Moderation kann die Lobby von Hand einschalten. Wer mit JWT kommt, wird Moderator.
- **Warum dieser Weg (schlankster wartbarer):** Prosody prüft JWT von Haus aus (`token_verification`), Jitsi Meet kennt `tokenAuthUrl` mit `{state}`. Fehlt nur der Schritt OIDC → JWT. meet-api ist ein kleines Python-Programm ohne Abhängigkeiten außer der Standardbibliothek (wie die übrigen Havora-Werkzeuge), läuft im offiziellen Python-Image und nutzt den Mechanismus `oidc_clients`/`allowed_groups` von havora-core, ohne Änderung an havora-identity. Verworfen: Forward-Auth über Authelia (bräuchte Regeln je Gruppe in havora-identity, und Jitsi braucht trotzdem ein JWT), fertige Adapter (jitsi-openid, jitsi-keycloak-adapter: weitere Laufzeiten bzw. Keycloak-spezifisch), ein Prosody-Modul in Lua (schwer zu testen, an die Prosody-Version gebunden), LDAP in Prosody (Passwort im Browser statt SSO mit 2FA).

## Apps (Android, iOS, Desktop)

Die offiziellen Apps von Jitsi (Jitsi Meet für Android/iOS, jitsi-meet-electron für den Desktop) laufen gegen `meet.<domain>` ohne Änderung an den Apps: In den Einstellungen der App „Server-URL“ `https://meet.<domain>` eintragen bzw. einen Link `https://meet.<domain>/<raum>` öffnen.

- **Anmeldung zum Eröffnen, derselbe Weg wie im Browser:** Die Apps öffnen `tokenAuthUrl` im **Browser des Systems** und legen dabei `android`/`ios` bzw. `electron` in den state. meet-api meldet über Authelia an (OIDC mit 2FA, wie im Web) und schickt das JWT über das Schema der App zurück: `org.jitsi.meet://meet.<domain>/<raum>?jwt=…` (Android, iOS) bzw. `jitsi-meet://meet.<domain>/<raum>?jwt=…` (Desktop). Statt einer Weiterleitung kommt eine kleine Seite, die sofort weiterleitet und einen Knopf „In der App öffnen“ zeigt (Browser folgen einem fremden Schema nach einer Weiterleitungskette nicht immer ohne Zutun), dazu „Stattdessen im Browser teilnehmen“. Im Browser ist die Anmeldung angenehmer (Passwort-Manager, gemerkte Sitzung bei Authelia); eine Anmeldung in der App selbst (Prosody-Passwort) gibt es bewusst nicht, sie hätte weder SSO noch 2FA.
- **Gäste** treten in den Apps wie im Browser ohne Konto bei.
- **Server:** gültiges Wildcard-Zertifikat (havora-proxy), XMPP über WebSocket `wss://meet.<domain>/xmpp-websocket` (die Apps nutzen `config.websocket`) und BOSH, `config.js` und `external_api.js` (lädt die Desktop-App) über havora-proxy; TURN über TLS auf 443 für Mobilnetze (havora-turn, XEP-0215). `/colibri-ws` gibt es seit Jitsi stable-11248 nicht mehr (upstream entfernt, der Kanal zur Videobridge läuft über SCTP in der Medienverbindung).
- **Geprüft (E2E):** Endpunkte der Apps (config.js mit WebSocket/BOSH/Gast-Domain/tokenAuthUrl, external_api.js, WebSocket-Upgrade und XMPP-Stream), Anmeldung mit state wie aus Android bzw. Electron bis zum Deep Link, das JWT aus dem Deep Link gilt bei Prosody. *Nicht geprüft:* die Apps selbst auf einem Gerät bzw. Emulator.

### Prüfanleitung Apps (von Hand)

1. **Android** (Jitsi Meet aus Google Play bzw. F-Droid): Einstellungen → Server-URL `https://meet.<domain>`. Raum `test` betreten → „Warten auf den Gastgeber“ → „Ich bin der Gastgeber“ → Browser öffnet sich mit Authelia → Anmeldung mit 2FA → Seite „Angemeldet“ → App öffnet sich wieder (sonst „In der App öffnen“ tippen) → man ist Moderator. Dann mit einem zweiten Gerät bzw. im Browser als Gast beitreten: Bild und Ton in beide Richtungen, einmal im WLAN und einmal nur im Mobilnetz (TURN über 443).
2. **Desktop** (jitsi-meet-electron): Einstellungen → Server-URL `https://meet.<domain>`, Raum betreten, „Ich bin der Gastgeber“ → Browser → Anmeldung → Browser fragt „jitsi-meet öffnen?“ → zulassen → die App betritt den Raum als Moderator.
3. **Gast in der App:** Link `https://meet.<domain>/test` an jemanden ohne Konto schicken; er tritt bei, sobald der Gastgeber da ist.
4. Mit Telefoneinwahl: im Einladungsdialog Nummer und PIN prüfen und anrufen.

## Bildqualität (`meet.video`)

Ab 0.6.0 setzt havora-meet die Videoeinstellungen selbst statt der Vorgaben von docker-jitsi-meet (AV1 mit SVC zuerst, P2P zu zweit, Kamera höchstens 720p, Bühnenbild bevorzugt nur 360p). Optionsnamen geprüft gegen die Quellen der Linien 11248 und 11509 (lib-jitsi-meet `StandardVideoQualitySettings.ts`, `TPCUtils.ts`; jitsi-meet `react/features/video-quality`; jitsi-videobridge `reference.conf`, `SingleSourceAllocation.kt`).

| Einstellung | Wert | Grund |
|---|---|---|
| `config.constraints.video`, `config.resolution` | bis `max_height` (1080 bzw. 720), Breite 1920 bzw. 1280 | Full HD für Full-HD-Monitore |
| `videoQuality.codecPreferenceOrder` (auch mobil, P2P) | VP8, VP9, H.264, AV1 | VP8-Simulcast: getrennte Ebenen, wenig CPU, schneller Hochlauf; AV1/VP9-SVC kodiert libwebrtc in Software, bei CPU-Last sinkt die Auflösung |
| `p2p.enabled` | `meet.video.p2p` (Standard false) | kein Wechsel JVB → P2P beim zweiten Teilnehmer, dessen Bandbreitenschätzung neu beginnt |
| `videoQuality.<codec>.maxBitratesVideo` | VP8 bei 1080: 0,25/0,9/1,5/2,5 Mbit/s (low = 270p, standard = 540p, high, fullHd = 1080p), bei 720: 0,2/0,5/1,5/3; VP9 0,1/0,3/1,2/2,5, H.264 0,4/0,8/2/4, AV1 0,1/0,3/1/2; `ssHigh` 4 Mbit/s | Werte von lib-jitsi-meet fest geschrieben, Bildschirmfreigabe (5 fps, `detail`) höher für scharfen Text |
| Zwischenstufe (nur 1080, `RTCRtpSender.setParameters` in `custom-config.js`) | Simulcast-Faktoren 4/2/1 statt 6/3/1: Ebenen 270p/540p/1080p | lib-jitsi-meet (`TPCUtils._getVideoStreamEncodings`) setzt bei 1080p-Kamera fest 6/3/1 (180p/360p/1080p, bei 4K 12/6/1), nicht konfigurierbar. Ohne Mitte springt die Bridge bei knapper Bandbreite von 1080p auf 360p und kommt erst bei viel Luft zurück. Der Wrapper ändert nur Kamera-Encodings mit genau diesem Muster (Bildschirmfreigabe und 720p bleiben 4/2/1) |
| `videoQuality.minHeightForQualityLvl` | 1080: `{180: standard, 360: ultra}`, 720: `{180: standard, 360: high}` | Kacheln ab 360 px fordern die volle Ebene an; kleinere bekommen 270p (1080) bzw. 360p (720). Die Werte legen nur fest, was Empfänger anfordern, nicht welche Ebenen gesendet werden |
| `maxFullResolutionParticipants` | 4 (Vorgabe 2) | Kachelansicht mit bis zu 4 Personen in voller Auflösung |
| JVB `videobridge.cc.onstage-preferred-height-px` | `max_height` (Vorgabe 360) | Bühnenbild sofort auf die volle Ebene statt schrittweise über 360p |
| JVB `videobridge.cc.onstage-preferred-framerate` | 30 | Vorgabe, ausdrücklich gesetzt |

Das Großbild fordert bei weniger als etwa 720 Pixel Höhe 720 an (fest in jitsi-meet `getVideoQualityForHeight`); mit der Zwischenstufe kommt dann die 540p-Ebene (vorher 360p).

Geprüft und verworfen (Messung 2026-12-17, siehe Tests): VP9-SVC zuerst (L3T3, 1080/540/270) senkt die Bildrate auf 24 fps und bei drei Teilnehmern die Auflösung auf 720p wegen CPU-Last, die Bridge blieb beim Empfänger mit 1,5 bzw. 0,8 Mbit/s auf 1080p stehen (Bild eingefroren, 23 s Freezes); Safari kodiert kein VP9. AV1-SVC kodiert schon zu zweit nur 720p (CPU), Kodierzeit 12–17 ms je Bild statt 7–9 ms bei VP8. Bandbreiten und Empfehlung im Handbuch (freehold-docs `handbuch/admin/videokonferenz.md`).

## Telefoneinwahl (`meet.dialin`, ADR 0026)

**SIP-Client mit Ansage, keine Telefonanlage.** Asterisk ist hier nur eine Nebenstelle mit PIN-Abfrage vor Jigasi (Entscheidung Thorsten, Nachtrag 2026-11-01 zu ADR 0026): eine ausgehende Registrierung, ein Wählplan (PIN → Jigasi), keine Telefone, keine Trunks, keine Wahl nach außen.

```
Anrufer ──► Telefonanlage des Kunden ──(SIP, Nebenstelle 4977)──► Asterisk (havora-meet-sip)
                                                                   │ „Bitte PIN eingeben“, Read(PIN)
                                                                   │ meet-api 127.0.0.1:8099/room?id=PIN
                                                                   ▼
                              Konferenz ◄── Jigasi (X-Room-Name) ◄──┘ 127.0.0.1:5065
```

- **Asterisk meldet sich als Nebenstelle** ausgehend an der Telefonanlage an (`meet.dialin.sip`: Registrar, Benutzer, Anmeldename, Passwort als `secret:…`, SIP-Domain, ausgehender Proxy, Transport). Eingehende Anrufe kommen über dieselbe Verbindung bzw. denselben UDP-Weg zurück (Firewall: `ct state established`); OPTIONS alle 25 s halten den Weg offen. **Kein öffentlicher SIP-Port.**
- **Asterisk minimal:** `modules.conf` mit `autoload = no` und einer festen Liste (Unit-Test): einziger Kanaltreiber `chan_pjsip`; kein IAX, kein `chan_sip`, kein AMI (`manager.conf` aus, Modul nicht geladen), kein ARI/HTTP, keine Voicemail, keine Konferenzräume, keine Zuordnung nach IP-Adresse und keine anonymen Anrufe. Anrufe der Telefonanlage erkennt Asterisk am Parameter `line` der eigenen Registrierung, Jigasi an Name und Passwort, nur von `127.0.0.1`. Registrieren kann sich nur Jigasi (lokal); die Telefonanlage hat `max_contacts=0`, Telefone können sich nicht anmelden. Listener: `127.0.0.1:5065` für Jigasi, 5062 (udp/tcp) bzw. 5063 (tls) für die Verbindung zur Telefonanlage – von außen durch die Firewall gesperrt (nmap im E2E).
- **TLS (Standard `transport: tls`):** Asterisk prüft das Zertifikat der Telefonanlage gegen die System-CAs des Hosts (`/etc/ssl/certs`, Name aus dem Registrar; `verify_server=yes`). Ein unbekanntes oder falsches Zertifikat: keine Anmeldung, `havora status` CRIT. `tcp`/`udp` nur, wenn die Anlage kein TLS kann. Jigasi spricht nur mit `127.0.0.1` (SIP ohne TLS zu Asterisk, XMPP zu Prosody mit selbst signiertem Zertifikat) und nie nach außen; deshalb bleibt `ALWAYS_TRUST_MODE_ENABLED` aus dem Image an.
- **SRTP (`meet.dialin.srtp`, nur mit TLS):** `optional` (Standard) bietet SDES-SRTP an und nimmt es, wenn die Anlage es kann, sonst unverschlüsselte Sprache; `required` lehnt Gespräche ohne SRTP ab (Schema verlangt dafür `transport: tls`). Ohne TLS kein SRTP, die Schlüssel stünden sonst im Klartext in der Signalisierung. `havora status` zeigt den Transport und wie viele laufende Gespräche verschlüsselte Sprache haben (Einzelheiten in `--json`) (Kanalvariable `HAVORA_SRTP` aus `CHANNEL(rtp,secure)`, steht auch im Journal).
- **Warum Asterisk vor Jigasi:** Jigasi selbst fragt keine PIN ab, es nimmt den Raum nur aus einer SIP-Kopfzeile (`X-Room-Name`) oder einem festen Standardraum (geprüft im Quelltext, `SipGatewaySession.WaitForJvbRoomNameThread`). Die Telefonanlagen der Kunden (peoplefone, pascom) setzen solche Kopfzeilen nicht. Asterisk übernimmt deshalb Anmeldung, Ansage, PIN und Weiterreichen; Jigasi meldet sich nur lokal bei Asterisk an (`127.0.0.1:5065`). Festgehalten im Nachtrag 2026-11-01 zu ADR 0026.
- **PINs** (Jitsi „conference mapper“): meet-api vergibt beim ersten Abruf einer Konferenz eine zufällige 8-stellige PIN (`/havora-dialin/conference?conference=<raum>@muc.meet.jitsi`), Jitsi Meet zeigt sie mit den Nummern aus `meet.dialin.numbers` (`/havora-dialin/numbers`) im Einladungsdialog. Die Rückrichtung PIN → Raum gibt es nur intern auf `127.0.0.1:8099` für Asterisk, sonst ließen sich Räume per PIN erraten. Drei Versuche je Anruf; eine PIN verfällt nach 90 Tagen ohne Nutzung. Auf dem Server: `havora-meet pin <raum>`.
- **Sprache:** RTP von der Telefonanlage an Asterisk über **UDP 22000–22099** (`meet.dialin.rtp_ports`; mit `meet.dialin.sources` nur von diesen Adressen, sonst öffentlich, siehe „Erreichbarkeit“), zwischen Asterisk und Jigasi lokal (Jigasi UDP 22100–22199, nicht öffentlich). Keine Überschneidung mit TURN (20000–21999), LiveKit (7881/7882), coturn (3478/5349) und der Videobridge (10000).
- **Ansagen** de/en, vorerst mit espeak-ng im Image erzeugt (`freehold-images/asterisk/prompts.txt`). Austauschbar ohne neues Image: eigene Dateien unter `/srv/hv/meet/ansagen/<sprache>/<name>.wav` (Home von `hv-meet`, WAV 8 kHz, 16 Bit, mono; z. B. `sox eingabe.mp3 -r 8000 -c 1 -b 16 enter-pin.wav`) gehen den eingebauten vor, Namen `enter-pin`, `invalid-pin`, `connecting`, `unavailable`, `goodbye`. Wirksam ab dem nächsten Anruf.
- **Keine Wahl nach außen:** Jigasi kann aus der Konferenz heraus nicht telefonieren (Kontext `from-jigasi` legt auf, kein `dialOutAuthUrl`) – keine Gebührenfallen über die Telefonanlage.
- **E2EE:** Jitsi verschlüsselt Konferenzen nur Ende-zu-Ende, wenn alle Teilnehmer es können. Jigasi kann es nicht: Sobald jemand per Telefon teilnimmt, ist die Konferenz **nicht** Ende-zu-Ende-verschlüsselt (Transport bleibt verschlüsselt: DTLS-SRTP zur Videobridge; zur Telefonanlage Signalisierung per TLS, Sprache nur, wenn SRTP zustande kommt). `havora validate` weist darauf hin. Für reine Telefonkonferenzen ist der Konferenzraum der Telefonanlage einfacher (ADR 0026).
- An der Telefonanlage: Nebenstelle (SIP-Konto für ein Fremdgerät) anlegen, Durchwahl bzw. Rufgruppe auf sie legen, Registrar und Zugangsdaten aus der Verwaltung der Anlage in die Antwortdatei bzw. `secrets.yaml`. *Anleitungen für peoplefone und pascom fehlen noch; geprüft ist nur gegen eine Asterisk-Testanlage (E2E).*

## TURN

Mit havora-turn gibt Prosody über XEP-0215 (`mod_external_services`) zeitlich begrenzte Zugangsdaten aus dem gemeinsamen Secret `turn_secret` aus (wie Synapse und LiveKit): `turn:turn.<domain>:3478` über UDP und TCP, `turns:turn.<domain>:443` (bzw. 5349 ohne `turn.tls_443`), Laufzeit `turn.credential_lifetime`. Ohne havora-turn ein Hinweis in `havora validate`. Die Videobridge braucht selbst kein TURN; ein TURN-Relay zur Videobridge auf demselben Server geht durch, weil UDP 10000 öffentlich ist (Regel von havora-turn für Relays über `lo`).

## Sicherheit

- **Erreichbarkeit (ADR 0042, ab 0.3.0, havora-core ≥ 0.120.0, havora-proxy ≥ 0.24.0):** `module.yaml: exposure`, Überblick mit `havora exposure list`.
  - `meet.web` (`meet.<domain>`, UDP 10000): **muss öffentlich** (externe Gäste, F7). Braucht `identity.sso` (Eröffner melden sich an) und `turn.turn`; beide werden mit meet öffentlich (F6).
  - `meet.dialin` (RTP-Bereich): muss öffentlich, solange `meet.dialin.sources` leer ist; `havora check` weist darauf hin.
  - `meet.dialin-pbx`: Mit `meet.dialin.sources` (Adressen bzw. Netze der Telefonanlage oder ihrer Medienserver, F11) ist der RTP-Bereich nur von dort offen (Regel „havora-meet: Telefonanlage“ in `50-meet.nft`), aus dem Internet sonst zu; Klasse „nur intern“, weil der Bereich in keiner Menge `public_*` steht.
  - Die Ports trägt havora-core aus `exposure` in `30-exposure.nft` ein; `50-meet.nft` enthält nur noch die Quellregel.
- Öffentlich nur UDP 10000 (Videobridge) und mit Telefoneinwahl UDP 22000–22099 (bzw. nur von `meet.dialin.sources`); alles andere über havora-proxy (443) bzw. nur `127.0.0.1`. Die Edge-Dienste (Videobridge, Asterisk, Jigasi) laufen mit `Network=host`, damit die Kette `input` gilt; ihre übrigen Ports (Asterisk 5062/5063, Jigasi 5070/8788, Videobridge 8097) sind von außen gesperrt bzw. nur an `127.0.0.1` gebunden.
- Alle Container read-only, `NoNewPrivileges`, keine Capabilities, Healthcheck mit `Notify=healthy`, `HealthOnFailure=kill`, Speichergrenzen (Java-Heap fest unter `MemoryMax`).
- Konferenzen nur mit JWT; Anmeldung an der Hauptdomain ohne bzw. mit falsch signiertem JWT abgewiesen (E2E). Jigasi meldet sich mit eigenem Passwort lokal an, Asterisk lässt es nur von `127.0.0.1` zu.

## CrowdSec

Im Hub gibt es nichts für Jitsi (Prosody, Jicofo, Videobridge; Stand 2026-10-31). Die Webzugriffe auf `meet.<domain>` erfasst havora-proxy (Caddy, HTTP-Szenarien). Mit Telefoneinwahl: Collection **`crowdsecurity/asterisk`** (`module/crowdsec/hub.txt`, Parser `asterisk-logs`, Szenarien `asterisk_bf`, `asterisk_user_enum`), Erfassung aus dem Journal (`CONTAINER_NAME=havora-meet-sip`, `acquis.d/havora-meet.yaml`). Da Asterisk keinen offenen Port hat, greift sie nur bei Angriffen über die Telefonanlage.

## Status

`havora status` (bzw. Checkmk):
- **Videokonferenz:** Weboberfläche, Prosody (BOSH `/http-bind`), meet-api und `https://meet.<domain>/config.js` über havora-proxy mit Zertifikatsprüfung.
- **Videobridge:** Gesundheit (`127.0.0.1:8097/about/health`) und UDP-Port offen.
- **Telefoneinwahl** (nur mit `dialin`): Nebenstelle bei der Telefonanlage angemeldet (CRIT sonst), Jigasi bei Asterisk angemeldet und erreichbar. Kurz im Text, z. B. `angemeldet (TLS), 1 Gespräch(e), davon 1 verschlüsselt` (verschlüsselt = Sprache per SRTP); Einzelheiten als Metriken in `havora status --json` bzw. Checkmk: `calls`, `calls_encrypted`, `tls`, `srtp_required` (Vorschlag, von Thorsten noch nicht bestätigt).

## Antwortdatei

```yaml
modules: {optional: [meet]}
meet:
  access:
    user_groups: [havora-meet-users]   # dürfen Konferenzen eröffnen
  guests: {enabled: true}              # Gäste ohne Konto mit dem Link
  lobby: always                        # always: Lobby für jeden Raum, off: Warten auf den Gastgeber
  video:
    max_height: 1080                   # 1080 (Full HD) | 720
    p2p: false                         # zu zweit direkt statt über die Videobridge
  jvb:
    udp_port: 10000
    advertise_ips: []                  # hinter NAT: öffentliche Adresse(n)
  brand: Videokonferenz
  language: de
  dialin:
    enabled: true
    numbers:
      - {number: "+49 30 1234567-77", country: DE}
    language: de                       # Ansagen
    sip:
      registrar: sip.example.net       # Host[:Port]
      username: "4977"
      password: secret:sip_password    # in secrets.yaml
      transport: tls                   # tls (Zertifikat wird geprüft) | tcp | udp
    srtp: optional                     # optional | required (nur mit tls)
    rtp_ports: {min: 22000, max: 22099}
    sources: [185.88.84.0/24]          # Adressen der Telefonanlage (RTP nur von dort); leer: aus dem Internet
```

## Tests

- **`tests/ci.sh`** (auch in der Forgejo-CI): Lint, pytest (Vertrag, Schema, alle Templates und Quadlets mit und ohne Telefoneinwahl/TURN/Gäste, Quadlet-Regeln, Ports, pjsip-Varianten, Wählplan; meet-api mit nachgebautem OIDC-Anbieter: PKCE, Basic-Auth, state, Cookie, Gruppen, abgelehnte Anmeldung, PINs, interne Rückrichtung; Status), Paketbau, lintian, Installationstest. Quadlet-Lint aus freehold-ci.
- **`tests/render.py`**: rendert gegen das echte havora-core (lokal).
- **E2E** (`tests/vm/run-e2e.sh`, Eingabe aus `tests/vm/eingabe.sh`) auf dem Proxmox der Sandbox: bashclub OS aus der ISO (16 GB), Minimalausstattung plus havora-turn und havora-meet mit Telefoneinwahl an einer Test-Telefonanlage (Asterisk im Namespace „extern“, 192.0.2.7). Lauf 2026-11-01 (VM 9294, havora-core 0.19.0 mit havora-ready, Stand 1d555c3): **78 OK, 0 Fehler**, auch nach dem Neustart. Geprüft u. a.: SSO mit TOTP → JWT (Web, Rückweg für Android und Electron), abgewiesen ohne Gruppe/ohne bzw. mit falschem JWT, Gast vor dem Gastgeber wartet in der Lobby und wird hereingelassen, zweiter Gast, Videobridge per ICE von außen, TURN-Zugang aus XEP-0215 bei coturn (UDP/TCP 3478, TLS 443), Nebenstelle per TLS mit Zertifikatsprüfung (fremde CA abgewiesen), Anruf mit PIN und SRTP landet über Asterisk und Jigasi (aus der Lobby hereingelassen) in der Konferenz, Status zeigt das verschlüsselte Gespräch, eigene Ansage, nur Kanaltreiber chan_pjsip, Nutzer aus der Antwortdatei einmalig in der Gruppe, falsche PIN dreimal abgewiesen, kein SIP von außen, nmap (TCP nur 80/443/3478/5349), CrowdSec-Erfassung, Status, Idempotenz, Neustart mit Tang. Speicher aller sieben Container nach den Prüfungen etwa 1,2 GB (JVB 350 MiB, Jigasi 350 MiB, Jicofo 290 MiB).
- **Bildqualität** (`tests/video/`, nicht in der CI): `messung.py` startet drei Chromium-Browser (Playwright 1.49.1) mit 1080p-Testbild (`--use-file-for-fake-video-capture`, Y4M 1920×1080, 30 fps, mit Rauschen) und misst über `getStats()` je empfangenem Strom die Sekunden bis zum ersten Bild, bis 720p und bis 1080p sowie Höhe, Bildrate und Bitrate am Ende jeder Phase (2, dann 3 Teilnehmer). `messen.sh pod <konfig> <name>` misst lokal gegen einen Jitsi-Pod (Upstream-Images, Konfiguration aus `render-konfig.py`, 20 ms RTT per netem), `messen.sh ziel …` im E2E gegen die Test-VM (Prüfung: zu zweit 1080p nach höchstens 30 s; Anpassung siehe unten). Messung 2026-12-17 auf pvebuild (Jitsi 11509-2, je 3 Läufe, Median):

  | Konfiguration | Phase | Codec | 1. Bild | ≥ 720p ab | 1080p ab | am Ende |
  |---|---|---|---|---|---|---|
  | vorher (0.4.1: AV1 zuerst, P2P, 720p) | 2 Teilnehmer | AV1 (P2P) | 3,1 s | 9,0 s | nie | 720p, 30 fps, 1,0 Mbit/s |
  | nachher (0.6.0, Standard 1080) | 2 Teilnehmer | VP8 (JVB) | 4,1 s | 4,7 s | 4,7 s | 1080p, 30 fps, 3,0 Mbit/s |
  | vorher | 3 Teilnehmer (neue Ströme) | AV1 (JVB) | 3,0 s | 3,0 s¹ | nie | 720p¹, 30 fps, 0,54 Mbit/s |
  | nachher | 3 Teilnehmer (neue Ströme) | VP8 | 3,3 s | 3,9 s | 3,9 s | 1080p, 23 fps², 2,3 Mbit/s |
  | nachher, `max_height: 720` | 2 Teilnehmer | VP8 | 4,1 s | 4,4 s | – | 720p, 30 fps, 1,5 Mbit/s |

  ¹ AV1 mit SVC: gemeldet 720p bei nur 0,54 Mbit/s (Kachelansicht fordert 360p an); ob wirklich 720p ankommen, ist ungeklärt. ² Drei Browser mit je drei Kodierungen auf einem Rechner (CPU), nicht die Bridge. Mit knapper Bandbreite (lo auf 12 Mbit/s für alle, etwa 3 Mbit/s je Richtung und Person) fällt 1080 nach kurzem 1080p auf 360p zurück, 720 hält 720p; mit 20 Mbit/s hält 1080 die 1080p (ab 6,2 s).

  **Anpassung an wechselnde Bandbreite** (ab 0.6.0 mit Zwischenstufe): `messung.py --profil 20,5,3,1.5,0.8,3,20 --richtung down|up` drosselt per tc (HTB, Filter auf den UDP-Port des Browsers) nur den Empfang (down: Bridge → B) oder nur das Senden (up: B → Bridge) eines Teilnehmers, je Stufe 25 s, zu zweit; je Stufe Höhe am Ende, Zeit bis zur Anpassung, Bildrate, Freezes (`freezeCount`). Messung 2026-12-17 (pvebuild, Browser mit CPU-Vorrang, Höhe am Ende der Stufe, in Klammern Sekunden bis dahin):

  | Mbit/s | 20 | 5 | 3 | 1,5 | 0,8 | 3 | 20 |
  |---|---|---|---|---|---|---|---|
  | Zwischenstufe, Empfang | 1080p | 1080p | 1080p | **540p** (2,1) | 540p, 15 fps | **1080p** (20,7) | 1080p |
  | ohne (180/360/1080), Empfang | 1080p | 1080p | 360p (2,6) | 360p | 360p | 360p | 1080p (20,7) |
  | Zwischenstufe, Senden | 1080p | 1080p | 1080p, 20 fps | **540p** (1,5) | 540p, 25 fps | 1080p (14,8) | 1080p |
  | ohne, Senden | 1080p | 1080p | 1080p, 20 fps | 360p (3,1) | 360p | 1080p (10,8) | 1080p |
  | `max_height: 720`, Empfang | 720p | 720p | 720p | 360p (1,0) | 360p | 720p (17,8) | 720p |
  | VP9-SVC zuerst, Empfang | 1080p, 24 fps | 1080p | 1080p | 1080p, 15 fps, 21 Freezes | eingefroren | 1080p (23 s Freeze) | 1080p |
  | AV1-SVC zuerst, Empfang | 1080p | 1080p | 1080p | 1080p | 540p, 15 fps | 720p (CPU) | 720p |

  Die Bridge steigt nach einer Drosselung schrittweise wieder auf (Bandbreitenschätzung GoogleCC, etwa 15–20 s von 540p auf 1080p). Bei 3 Mbit/s Upload bleibt die 1080p-Ebene aktiv, aber mit 20 fps und kurzen Freezes (Chrome teilt die Bitrate auf die drei Ebenen auf; mit und ohne Zwischenstufe gleich). Kodierzeit je Bild (alle Ebenen): VP8 7–9 ms, VP9-SVC 9–14 ms, AV1-SVC 12–17 ms (ruhiger Rechner). E2E: `video_adapt` drosselt den Empfang auf der Test-VM (`--tc ssh:root@<vm>`) 20 → 1,5 → 20 Mbit/s und erwartet eine Zwischenstufe (≥ 360p, unter der vollen Höhe) und die Rückkehr auf ≥ 720p.

## Bekannte Probleme

- **Verlorenes READY nach einem Neustart:** In zwei von drei Läufen blieb genau ein Container (Prosody bzw. Jicofo) trotz gesundem Container in „activating“, weil Podman 5.4 das `READY=1` von `Notify=healthy` gelegentlich verliert (podman#29998). Behoben im Kern ab havora-core 0.19.0: der Wächter `havora-ready.service` (havora-host) reicht READY nach, sobald der Container dieses Starts 20 s healthy ist (README von havora-core, „Verlorenes READY bei Notify=healthy“; `journalctl -u havora-ready`). havora-meet hängt deshalb von havora-core ≥ 0.19.0 ab. Die Container hängen weiterhin nicht voneinander ab (kein After=/Wants= auf Prosody).
- **Erster Start je Image-Version dauert Minuten** (E2E 2026-11-01, VM auf ZFS: Prosody 4, Jicofo 8, Videobridge 15, Web 5, Jigasi 14 min von „Starting“ bis READY; danach Sekunden). Ursache gemessen: Die Jitsi-Images laufen als UID 1000 bzw. Asterisk als UID 100 mit `UserNS=keep-id`, damit die Dateien in den Volumes hv-meet gehören. Rootless kann Podman 5.4 dafür keine idmapped Mounts nutzen (`idmapped mounts for overlay are not supported`) und legt beim ersten Container einer Image-Version eine Kopie mit geänderten Eigentümern an; dabei schreibt es Datei für Datei mit fsync. Auf ZFS kostet das je Datei rund 0,1 s (Asterisk-Image, 1200 Dateien: 123 s; derselbe Versuch auf einem Dataset mit `sync=disabled`: unter 1 s; `overlay.mountopt=volatile` hilft nicht). Solange die Kopie läuft, hält Podman die Speichersperre des Nutzers: Healthchecks der anderen Container warten so lange. Das wiederholt sich nach jedem Image-Update (`podman auto-update`). Abhilfe hier: `TimeoutStartSec=1800` für die Jitsi-Container (900 reichte für die Videobridge mit 14:48 min nur knapp). Die eigentliche Lösung liegt im Kern (offener Punkt): Container-Speicher der Dienstnutzer auf einem eigenen Dataset mit `sync=disabled` (Images lassen sich jederzeit neu ziehen, Container sind read-only) oder ohne `keep-id` auskommen.
- Das Image von Prosody meldete bis stable-11509 beim Start `Unable to load module 'filter_direct_messages'` (Moduldatei fehlte upstream, jitsi/docker-jitsi-meet#2351); laut Upstream ab stable-11509-1 behoben. Tritt die Meldung noch auf: ohne Folgen.
- Asterisk meldet `There are no local system nameservers configured` (PJSIP-Resolver, nutzt dann den des Systems); ohne Folgen.

## Dashboard

Ab 0.2.0 meldet das Modul Kacheln für das Dashboard unter `start.<domain>/portal/` an (`portal` in `module.yaml`, Modulvertrag aus havora-core 0.67.0, Darstellung havora-proxy 0.17.0): Videokonferenz (Dienste). Gäste sehen keine Kacheln.

## Zielgruppe und bestimmungsgemäße Verwendung

Havora Workspace ist eine Software für Unternehmen, Selbstständige und Organisationen (Unternehmer im Sinne von § 14 BGB). Sie ist dafür bestimmt, von fachkundigem Personal oder einem IT-Dienstleister auf einem eigenen Server installiert und betrieben zu werden, und ausschließlich für berufliche Zwecke gedacht. Ein Angebot an Verbraucher besteht nicht.

Der Quellcode in diesem Repository wird unentgeltlich unter der AGPL-3.0-or-later veröffentlicht, ohne Gewährleistung im Rahmen dieser Lizenz. Wer die Software aus diesem Repository selbst installiert und betreibt, tut das in eigener Verantwortung; Support, Updates und Betrieb sind nur Gegenstand eines gesonderten Vertrags mit Spille IT Solutions oder einem anderen Dienstleister.

Eine Haftung ist ausgeschlossen, soweit dies gesetzlich zulässig ist; die zwingende gesetzliche Haftung, insbesondere nach dem Produkthaftungsgesetz, bleibt unberührt.

### Sicherheitsregeln

Der Betrieb setzt voraus, dass der Betreiber diese Regeln einhält:

- Betrieb nur mit eingerichteter und regelmäßig geprüfter Datensicherung.
- Automatische Updates und Snapshots nicht abschalten.
- Dienste nur bewusst nach außen freigeben.

Einzelheiten stehen im Handbuch für Administratoren unter „Sicherheitskonzept“ (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

### Sicherheitslücken melden

Vermutete Sicherheitslücken bitte vertraulich an security@havora-it.de melden, nicht als öffentliches Ticket. Ablauf und unterstützte Versionen stehen in [SECURITY.md](SECURITY.md).

### Intended use

Havora Workspace is intended for businesses, self-employed professionals and organisations, for professional use only, installed and operated by qualified staff or an IT service provider. It is not offered to consumers. The source code is published free of charge under AGPL-3.0-or-later without warranty as set out in that licence; self-installation from this repository is at your own responsibility. Liability is excluded to the extent permitted by law; mandatory statutory liability, in particular under product liability law, remains unaffected.

Security rules for operators: run the server only with a configured and regularly tested backup; do not disable automatic updates and snapshots; expose services to the internet only deliberately. Details: administrator handbook, “Security concept” (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

Please report suspected vulnerabilities privately to security@havora-it.de, not as a public issue; see [SECURITY.md](SECURITY.md).
