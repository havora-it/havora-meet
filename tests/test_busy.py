"""module/bin/busy-conferences und who-conferences: Belegt-Prüfung conferences (ADR 0058, kind call)."""
import importlib.machinery
import importlib.util
import json
import subprocess
import urllib.error
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def load(name="busy-conferences"):
    loader = importlib.machinery.SourceFileLoader("meet_" + name.replace("-", "_"), str(ROOT / "module/bin" / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


busy = load()
ROOMS = [{"room": "teamrunde", "area": "main", "participants": [
             {"name": "Anna Muster", "account": "anna.muster"}, {"name": "Gast Bob", "guest": True}]},
         {"room": "teamrunde", "area": "lobby", "participants": [{"name": "Wartende", "guest": True}]},
         {"room": "5f0c", "area": "breakout", "participants": [{}]}]


def run(capsys, rooms, endpoints, argv=()):
    def rooms_fn(user):
        assert user == "hv-meet"
        if isinstance(rooms, Exception):
            raise rooms
        return rooms

    def jvb_fn():
        if isinstance(endpoints, Exception):
            raise endpoints
        return endpoints

    code = busy.main(list(argv), {"HAVORA_USER": "hv-meet"}, rooms_fn, jvb_fn)
    return code, capsys.readouterr()


def test_parse_census():
    out = 'Result: HAVORA-CENSUS {"rooms":[{"room":"a","area":"main","participants":[{"name":"X \\"Y\\""}]}]}\n'
    assert busy.parse_census(out) == [{"room": "a", "area": "main", "participants": [{"name": 'X "Y"'}]}]
    # util.json kodiert eine leere Liste als {}
    assert busy.parse_census("Result: HAVORA-CENSUS {\"rooms\":{}}") == []


@pytest.mark.parametrize("text", ["", "! Error: attempt to index nil", "Result: HAVORA-CENSUS {kaputt"])
def test_parse_census_error(text):
    with pytest.raises(busy.CheckError):
        busy.parse_census(text)


def test_parse_metrics():
    text = "# HELP x\njitsi_jvb_current_endpoints_x 9.0\njitsi_jvb_current_endpoints 3.0\n"
    assert busy.parse_metrics(text) == 3
    with pytest.raises(busy.CheckError):
        busy.parse_metrics("jitsi_jvb_conferences 1.0\n")


def test_busy_rooms(capsys):
    code, out = run(capsys, ROOMS, 2)
    assert code == 1
    assert json.loads(out.out) == {"busy": True, "reason": "3 Räume mit 4 Teilnehmern", "count": 3}
    assert "Anna" not in out.out and "anna" not in out.out and out.out.count("\n") == 1


def test_single_waiting_person_is_busy(capsys):
    # Allein im Raum: Die Videobridge hat noch keine Verbindung
    code, out = run(capsys, [{"room": "r", "area": "main", "participants": [{"name": "A"}]}], 0)
    assert code == 1 and json.loads(out.out)["reason"] == "1 Raum mit 1 Teilnehmer"


def test_free(capsys):
    code, out = run(capsys, [], 0)
    assert code == 0
    assert json.loads(out.out) == {"busy": False, "reason": "keine laufende Konferenz", "count": 0}


def test_nothing_running_is_free(capsys):
    code, out = run(capsys, busy.NotRunning("x"), busy.NotRunning("y"))
    assert code == 0 and json.loads(out.out) == {"busy": False, "reason": "läuft nicht", "count": 0}


def test_jvb_without_prosody_is_busy(capsys):
    code, out = run(capsys, busy.NotRunning("x"), 2)
    assert code == 1 and json.loads(out.out)["reason"] == "Videobridge: 2 Verbindungen"
    code, out = run(capsys, busy.CheckError("Prosody: kaputt"), 1)
    assert code == 1


@pytest.mark.parametrize("rooms, endpoints", [
    (busy.CheckError("Prosody: kaputt"), 0),
    (busy.CheckError("Prosody: kaputt"), busy.NotRunning("y")),
    ([], busy.CheckError("Videobridge: HTTP 500")),
])
def test_unknown(capsys, rooms, endpoints):
    code, out = run(capsys, rooms, endpoints)
    assert code == 2
    data = json.loads(out.out)
    assert data["busy"] is True and data["reason"].startswith("nicht feststellbar")


def test_who(capsys):
    code, out = run(capsys, ROOMS, 0, ["--who"])
    assert code == 0
    assert json.loads(out.out) == {"rooms": [
        {"room": "teamrunde", "participants": [{"name": "Anna Muster", "account": "anna.muster"},
                                               {"name": "Gast Bob", "guest": True}]},
        {"room": "teamrunde (Lobby)", "participants": [{"name": "Wartende", "guest": True}]},
        {"room": "5f0c (Gruppenraum)", "participants": [{"name": "ohne Namen"}]}]}


def test_who_guest_never_has_account(capsys):
    rooms = [{"room": "r", "participants": [{"name": "G", "account": "fremd", "guest": True}]}]
    code, out = run(capsys, rooms, 0, ["--who"])
    assert json.loads(out.out)["rooms"][0]["participants"] == [{"name": "G", "guest": True}]


def test_who_not_running_and_error(capsys):
    code, out = run(capsys, busy.NotRunning("x"), 0, ["--who"])
    assert code == 0 and json.loads(out.out) == {"rooms": []}
    code, out = run(capsys, busy.CheckError("Prosody: kaputt"), 0, ["--who"])
    assert code == 2 and out.out == "" and "kaputt" in out.err


class Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def test_prosody_rooms_commands():
    calls = []

    def fake(user, *args, timeout=None):
        calls.append((user, args))
        if args[0] == "container":
            return Result(stdout="true\n")
        return Result(stdout='Result: HAVORA-CENSUS {"rooms":{}}\n')

    assert busy.prosody_rooms("hv-meet", fake) == []
    assert calls[0] == ("hv-meet", ("container", "inspect", "-f", "{{.State.Running}}", "havora-meet-prosody"))
    user, args = calls[1]
    assert args[:6] == ("exec", "havora-meet-prosody", "prosodyctl", "--config",
                        "/run/prosody/config/prosody.cfg.lua", "shell")
    assert args[6].startswith(">") and "muc.meet.jitsi" in args[6] and "focus" in args[6]


def test_prosody_not_running():
    with pytest.raises(busy.NotRunning):
        busy.prosody_rooms("hv-meet", lambda user, *a, timeout=None: Result(1, "", "no such container"))
    with pytest.raises(busy.NotRunning):
        busy.prosody_rooms("hv-meet", lambda user, *a, timeout=None: Result(0, "false\n"))


def test_prosody_timeout():
    def fake(user, *args, timeout=None):
        if args[0] == "container":
            return Result(stdout="true\n")
        raise subprocess.TimeoutExpired("podman", 8)

    with pytest.raises(busy.CheckError):
        busy.prosody_rooms("hv-meet", fake)


class Response:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_jvb_endpoints():
    seen = []

    def opener(req, timeout):
        seen.append(req)
        return Response(b"jitsi_jvb_current_endpoints 4.0\n")

    assert busy.jvb_endpoints(opener) == 4
    assert seen[0].full_url == "http://127.0.0.1:8097/metrics"
    # Ohne Accept antwortet die Videobridge mit 500
    assert seen[0].get_header("Accept") == "text/plain"


def test_jvb_refused_and_timeout():
    def refused(req, timeout):
        raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))

    def slow(req, timeout):
        raise urllib.error.URLError(TimeoutError("timed out"))

    with pytest.raises(busy.NotRunning):
        busy.jvb_endpoints(refused)
    with pytest.raises(busy.CheckError):
        busy.jvb_endpoints(slow)


def test_who_wrapper_loads_busy():
    assert hasattr(load("who-conferences").load(), "who")


def test_contract():
    meta = yaml.safe_load((ROOT / "module/module.yaml").read_text())
    assert meta["busy"] == [{"id": "conferences", "kind": "call", "command": ["bin/busy-conferences"],
                             "timeout": "10s", "who": ["bin/who-conferences"]}]
    units = meta["restart"]["units"]
    quadlets = {q["file"].rsplit(".", 1)[0] for q in meta["quadlets"]}
    for unit in quadlets - {"havora-meet-api"}:
        assert units[unit] == {"class": "window", "busy": ["conferences"]}
    assert set(units) <= quadlets
    for path in ("bin/busy-conferences", "bin/who-conferences"):
        assert (ROOT / "module" / path).stat().st_mode & 0o111
