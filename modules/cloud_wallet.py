import json, os, threading
from pathlib import Path

_LOCK = threading.Lock()

def _wallet_paths():
    paths = [Path("data/cloud_wallet.json"), Path(".streamlit/cloud_wallet.json")]
    env_dir = os.environ.get("ARCHIVE_ROOT_DIR", "").strip()
    if env_dir:
        paths.insert(0, Path(env_dir) / "_cloud_wallet.json")
    return paths

def get_safety_floor():
    try:
        import streamlit as st
        return float(st.secrets.get("GCP_SAFETY_FLOOR_USD", os.environ.get("GCP_SAFETY_FLOOR_USD", "2.00")))
    except Exception:
        return float(os.environ.get("GCP_SAFETY_FLOOR_USD", "2.00"))

def _get_initial_budget():
    try:
        import streamlit as st
        return float(st.secrets.get("GCP_INITIAL_BALANCE", os.environ.get("GCP_INITIAL_BALANCE", "40.00")))
    except Exception:
        return float(os.environ.get("GCP_INITIAL_BALANCE", "40.00"))

def load_wallet():
    init_b = _get_initial_budget()
    best = None
    for p in _wallet_paths():
        if p.exists():
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                d.setdefault("base_balance", init_b)
                d.setdefault("spent_usd", 0.0)
                if best is None or float(d.get("spent_usd", 0.0)) > float(best.get("spent_usd", 0.0)):
                    best = d
            except Exception:
                pass
    return best if best is not None else {"base_balance": init_b, "spent_usd": 0.0, "pages_done": 0}

def save_wallet(data):
    for p in _wallet_paths():
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

def record_spend(cost_delta_usd, pages=1):
    with _LOCK:
        w = load_wallet()
        w["spent_usd"] = round(float(w.get("spent_usd", 0.0)) + float(cost_delta_usd), 6)
        w["pages_done"] = int(w.get("pages_done", 0)) + int(pages)
        save_wallet(w)
        rem = max(0.0, float(w.get("base_balance", 40.0)) - w["spent_usd"])
        return rem, w["spent_usd"]

def set_exact_remaining(new_remaining_usd):
    with _LOCK:
        w = load_wallet()
        w["base_balance"] = round(float(new_remaining_usd), 4)
        w["spent_usd"] = 0.0
        save_wallet(w)
        return w["base_balance"]

def get_remaining():
    w = load_wallet()
    rem = max(0.0, float(w.get("base_balance", 40.0)) - float(w.get("spent_usd", 0.0)))
    return rem, float(w.get("spent_usd", 0.0)), int(w.get("pages_done", 0))

def check_can_spend():
    rem, _, _ = get_remaining()
    floor = get_safety_floor()
    return (rem > floor), rem, floor
