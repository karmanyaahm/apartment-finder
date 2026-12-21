"""settings loads .env (secrets for intake, geocode, trips) but never keeps a MODEMIX* variable."""

from __future__ import annotations

import json
import os
import subprocess
import sys


def test_settings_loads_dotenv_and_drops_modemix(tmp_path):
    (tmp_path / ".env").write_text("APIFY_TOKEN=x\nMODEMIX_API=y\nMODEMIX_API_OLD=z\n")
    env = {k: v for k, v in os.environ.items()
           if k not in ("APIFY_TOKEN", "PYTHONPATH") and not k.upper().startswith("MODEMIX")}
    env["APTF_ROOT"] = str(tmp_path)
    code = ("import json, os; from aptfinder import settings; "
            "print(json.dumps({'token': settings.secret('APIFY_TOKEN'), "
            "'modemix': sorted(k for k in os.environ if k.upper().startswith('MODEMIX'))}))")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60, check=True)
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {"token": "x", "modemix": []}
