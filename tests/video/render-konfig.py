#!/usr/bin/python3
"""Rendert custom-config.js und custom-jvb.conf für tests/video/messen.sh.

Nutzt die Render-Hilfe der Unit-Tests (tests/test_module.py, Beispiel-
Antwortdatei) eines Stands von havora-meet; so lässt sich auch ein älterer
Stand (vorher) messen. Braucht python3-jinja2, -jsonschema, -yaml, -pytest.

Aufruf: render-konfig.py <repo> <ausgabe> [meet.video als JSON]
  z. B. render-konfig.py . /var/tmp/nachher '{"max_height": 720}'
"""
import copy
import json
import sys
from pathlib import Path

repo, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
sys.path.insert(0, str(repo / "tests"))
import test_module as t  # noqa: E402

config = copy.deepcopy(t.CONFIG)
if len(sys.argv) > 3:
    config["meet"].setdefault("video", {}).update(json.loads(sys.argv[3]))
out.mkdir(parents=True, exist_ok=True)
(out / "custom-config.js").write_text(t.render("web/custom-config.js.j2", config))
(out / "custom-jvb.conf").write_text(t.render("jvb/custom-jvb.conf.j2", config))
print(f"gerendert nach {out}")
