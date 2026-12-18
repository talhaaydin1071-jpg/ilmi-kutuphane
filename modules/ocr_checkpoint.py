import hashlib, json, threading
from pathlib import Path

_CKPT_LOCK = threading.Lock()
_CKPT_DIR = Path("data/ocr_checkpoints")

def make_doc_key(pdf_bytes_or_name, total_pages=0):
    h = hashlib.sha1()
    if isinstance(pdf_bytes_or_name, (bytes, bytearray)):
        h.update(pdf_bytes_or_name[:65536])
        h.update(str(len(pdf_bytes_or_name)).encode())
    else:
        p = Path(str(pdf_bytes_or_name))
        if p.exists():
            st = p.stat()
            h.update(f"{p.name}:{st.st_size}".encode("utf-8", "ignore"))
        else:
            h.update(str(pdf_bytes_or_name).encode("utf-8", "ignore"))
    h.update(f":{total_pages}".encode())
    return h.hexdigest()[:16]

def _ckpt_path(doc_key):
    _CKPT_DIR.mkdir(parents=True, exist_ok=True)
    return _CKPT_DIR / f"{doc_key}.json"

def load_pages(doc_key):
    p = _ckpt_path(doc_key)
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return {int(k): str(v) for k, v in raw.items() if str(v).strip()}
    except Exception:
        return {}

def save_page(doc_key, pno, text, every_n=4):
    if not text or not str(text).strip():
        return
    with _CKPT_LOCK:
        p = _ckpt_path(doc_key)
        data = {}
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data[str(int(pno))] = str(text)
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

def build_partial_markdown(doc_key):
    pages = load_pages(doc_key)
    if not pages:
        return ""
    ordered = [f"<!-- Sayfa {k} -->\n\n{pages[k]}" for k in sorted(pages.keys())]
    return "\n\n---\n\n".join(ordered)
