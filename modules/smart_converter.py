"""Akıllı Hibrit Dönüştürücü ve Şüpheli Kelime Yakalayıcı (SmartConverter).

Desteklenen 0 Kotalı Yerel Formatlar:
- Şamile (el-Mektebetü'ş-Şâmile) `.htm` / `.html`: Otomatik `utf-8` ve
  `windows-1256` (cp1256) Arapça karakter kodlaması tespiti, `BeautifulSoup` +
  `html2text` ile sayfa, başlık ve dipnot korumalı temiz Markdown dönüşümü.
- `.zip`: İçindeki `.htm`, `.html`, `.txt`, `.docx`, `.doc` dosyalarını doğal sayı
  sırasına göre (`001.htm`, `002.htm`, `010.htm`...) çıkartıp birleştirerek çevirir.
- `.txt`: `utf-8` / `windows-1256` / `utf-16` kodlama tespitiyle doğrudan çevirir.
- `.doc` (Eski Word): Şamile HTML-tabanlı `.doc`, RTF-tabanlı `.doc` (`\\ansicpg1256`
  ve Unicode `\\uN` destekli) ve ikili OLE2 (Compound Binary FIB Piece Table) `.doc`
  dosyalarını harici programa ihtiyaç duymadan yerel olarak çevirir.
- `.docx` ve `.epub`: `markitdown` (+ `python-docx` / `ebooklib` yedek) ile çevirir.
- Dijital PDF: Metin katmanı sağlıklıysa `pymupdf4llm` ile 0 kotalı çevirir.

Kotaya Bağlı Bulut OCR:
- Taranmış / Bozuk Kodlamalı PDF: `PyMuPDF` (fitz) ile 200 DPI PNG oluşturup
  `google-genai` SDK (`gemini-2.5-flash-lite`) ile sayfa sayfa muhakkik OCR yapar.
"""

from __future__ import annotations

import base64
import collections
import concurrent.futures
import difflib
import hashlib
import html
import io
import json
import os
import random
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unicodedata
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import fitz  # PyMuPDF
import html2text
from bs4 import BeautifulSoup

try:
    import lxml  # noqa: F401

    _FAST_BS4_PARSER = "lxml"
except ImportError:
    _FAST_BS4_PARSER = "html.parser"

from modules.quota_guard import QuotaGuard, calculate_gemini_cost_usd

# _AUTO_CAPTURE_MD_FOR_DOWNLOAD_
def _stash_md_for_local_download(md_text, source_name="eser"):
    try:
        import os as _os, streamlit as _st
        if not md_text or not str(md_text).strip():
            return
        base = _os.path.splitext(_os.path.basename(str(source_name or "eser")))[0].strip() or "eser"
        fname = base if base.lower().endswith(".md") else f"{base}.md"
        bag = _st.session_state.setdefault("_local_md_downloads", {})
        bag[fname] = str(md_text)
    except Exception:
        pass


# Katı Muhakkik OCR Sistem Talimatı (Arapça + Urduca Nestalik + Osmanlıca — 250 DPI, temperature=0.0)
MUKABELE_SYSTEM_PROMPT = (
    "Sen klasik Arapça, Urduca ve Osmanlıca matbu eserler üzerinde uzman bir muhakkiksin. "
    "Sayfadaki ana metni ve çizgi altındaki tüm dipnotları tek bir kelime bile atlamadan, özetlemeden ve harfleri "
    "(özellikle noktalı harfler ve Urduca پ، چ، ڈ، ڑ، ژ، ٹ، ک، گ، ں، ے، ہ، ھ، ی karakterlerini) asla bozmadan "
    "birebir Markdown formatına aktar. Başlıkları #, ## ile işaretle; çizgi altındaki dipnotları sayfa sonunda koru. "
    "Kesinlikle kelime uydurma veya tahmin yürütme; emin olamadığın silik kelimelerin yanına `[?]` işareti koy ki mukabelede görünsün."
)

GEMINI_OCR_MODEL = "gemini-2.5-flash-lite"
GEMINI_FAST_OCR_MODEL = "gemini-2.5-flash-lite"
GEMINI_OCR_MODELS = (GEMINI_OCR_MODEL, GEMINI_FAST_OCR_MODEL)

# Google Cloud Kredili Turbo OCR (Gemini 2.5 Flash-Lite - 20 Paralel Kanal)
CLOUD_TURBO_OCR_MODEL = "gemini-2.5-flash-lite"
CLOUD_TURBO_DESCRIPTION = "⚡ Google Cloud Kredili Turbo OCR (Gemini 2.5 Flash-Lite - 20 Paralel Kanal)"
OCR_RENDER_DPI = 150
OCR_JPEG_QUALITY = 80
DEFAULT_OCR_MAX_WORKERS = 20
OCR_BATCH_GROUP_SIZE = 32
OCR_CHECKPOINT_INTERVAL = 16
OCR_CHUNK_SIZE = OCR_BATCH_GROUP_SIZE
OCR_SLIDING_WINDOW_SIZE = OCR_BATCH_GROUP_SIZE
OCR_HTTP_TIMEOUT_MS = 45000
OCR_HTTP_TIMEOUT_SEC = 45.0
OCR_PROBE_TIMEOUT_SEC = 240.0
OCR_MAX_CONSECUTIVE_PAGE_ERRORS = 8

# EVREN LLM API (OpenAI uyumlu, kartsız) ve çoklu anahtar havuzu ayarları
EVREN_API_BASE_URL = "https://evren-llmapi.ssyz.org.tr/v1"
EVREN_OCR_MODELS = ("dots-ocr", "deepseek-v4.1-flash")
EVREN_OCR_ENDPOINT_MODELS = ("dots-ocr",)
EVREN_DEFAULT_MODEL = "dots-ocr"
EVREN_DEFAULT_WORKERS = 10
EVREN_HTTP_TIMEOUT_SEC = 60.0
EVREN_CONCURRENCY_429_WAIT_SEC = 2.0
DUAL_GEMINI_FREE_WORKERS = 4
KEY_COOLDOWN_SEC = 60.0

# Baseer Ultra GPU OCR (Colab L4/A100, harici OpenAI uyumlu uç)
BASEER_DEFAULT_MODEL = "baseer-ultra"
BASEER_DEFAULT_WORKERS = 20
BASEER_MAX_WORKERS = 32
BASEER_HTTP_TIMEOUT_SEC = 120.0
BASEER_RETRY_429_WAIT_SEC = 2.0
BASEER_SEED_SPECS: List[Tuple[str, Optional[str]]] = [("baseer", None)]
BASEER_SAVE_SPECS: List[Tuple[str, Optional[str]]] = [("baseer", None)]

# Motor bazlı checkpoint önbellekleri: (etiket, motor filtresi). "" = ana (önceki Tier-1) kayıt.
EVREN_FAST_SEED_SPECS: List[Tuple[str, Optional[str]]] = [("evren", None), ("", None)]
EVREN_FAST_SAVE_SPECS: List[Tuple[str, Optional[str]]] = [("evren", "evren"), ("", None)]
DUAL_EVREN_SEED_SPECS: List[Tuple[str, Optional[str]]] = [("evren", None), ("", "evren")]
DUAL_GEMINI_SEED_SPECS: List[Tuple[str, Optional[str]]] = [("gemini", None), ("", "gemini")]

# Metni düzeltmeden / tamamlamadan birebir okuma talimatı (EVREN ve çift motor modu)
STRICT_OCR_TRANSCRIBE_PROMPT = (
    "Bu görüntü klasik bir Arapça / Urduca / Osmanlıca matbu eserin {page}. sayfasıdır. "
    "Sayfadaki ana metni ve çizgi altındaki dipnotları GÖRDÜĞÜN GİBİ, harfi harfine Markdown olarak aktar. "
    "Metni DÜZELTME, TAMAMLAMA, ÖZETLEME veya yorumlama; imla ve dizgi hatalarını olduğu gibi bırak. "
    "Okunamayan veya emin olmadığın her kelimenin yerine yalnızca `[?]` yaz. "
    "Yalnızca sayfa metnini döndür; açıklama, giriş cümlesi veya ```markdown çiti ekleme."
)

# `[?]`, `[⚠️ŞÜPHELİ: ...]` veya `[Sayfa X OCR zaman aşımı ...]` etiketlerini yakalar
SUSPICIOUS_TAG_RE = re.compile(
    r"(?:\[\s*⚠️?\s*ŞÜPHELİ\s*:[^\]]*\]|\[\s*Sayfa\s+\d+\s+OCR\s+(?:zaman\s+aşımı|hatası)[^\]]*\]"
    r"|\[\?\](?!\()|⟦EVREN:[^⟧]*⟧)",
    re.IGNORECASE | re.UNICODE,
)
_SUSPICIOUS_PREFILTER_TOKENS = ("ŞÜPHELİ", "şüpheli", "Şüphel", "[?]", "OCR zaman", "OCR hatası", "⟦")

# Arapça ve Urduca (Nestalik / UTF-8) karakter blokları
_ARABIC_BASIC_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F]")
_ARABIC_PRES_FORMS_RE = re.compile(r"[\uFB50-\uFDFF\uFE70-\uFEFF]")
_BROKEN_GLYPH_RE = re.compile(r"[\uFFFD\uE000-\uF8FF]")
_C1_CONTROLS_RE = re.compile(r"[\u0080-\u009F]")
_LATIN_EXT_GARBLE_RE = re.compile(r"[À-ÖØ-öø-ÿ]{3,}")
_TURKISH_CHARS = set("çğıöşüÇĞİÖŞÜâîûÂÎÛ")

LOCAL_ZERO_QUOTA_EXTENSIONS = {
    ".docx",
    ".doc",
    ".epub",
    ".htm",
    ".html",
    ".txt",
    ".zip",
}


def natural_sort_key(name: str) -> List[Any]:
    """`001.htm`, `2.htm`, `10.htm` sıralamasını doğal sayı düzeninde yapar."""
    parts = re.split(r"(\d+)", name.lower())
    return [int(p) if p.isdigit() else p for p in parts]


def decode_arabic_bytes(raw_bytes: bytes) -> Tuple[str, str]:
    """Şamile ve klasik Arapça/Türkçe metin baytlarını C hızında ve harf kaybı olmadan çözer."""
    if not raw_bytes:
        return "", "utf-8"

    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return raw_bytes.decode("utf-8-sig", errors="replace"), "utf-8-sig"
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16", errors="replace"), "utf-16"

    sample = raw_bytes[:2048]
    if (sample.count(0) / max(1, len(sample))) > 0.20:
        try:
            return raw_bytes.decode("utf-16-le"), "utf-16-le"
        except UnicodeDecodeError:
            pass

    head_ascii = raw_bytes[:4096].decode("ascii", errors="ignore").lower()
    declares_1256 = "windows-1256" in head_ascii or "cp1256" in head_ascii

    # Önce strict UTF-8 dene (yalnızca ilk 8 KB üzerinde hızlı kalite kontrolü yap)
    try:
        utf8_text = raw_bytes.decode("utf-8")
        probe = utf8_text[:8192]
        if "\ufffd" not in probe and not _C1_CONTROLS_RE.search(probe):
            if declares_1256 and not _ARABIC_BASIC_RE.search(probe):
                cp1256_probe = raw_bytes[:8192].decode("cp1256", errors="replace")
                if len(_ARABIC_BASIC_RE.findall(cp1256_probe)) > 5:
                    return raw_bytes.decode("cp1256", errors="replace"), "windows-1256"
            return utf8_text, "utf-8"
    except UnicodeDecodeError:
        pass

    # UTF-8 başarısızsa ilk 8 KB örneklemle windows-1256 (Arapça) vs windows-1254 (Türkçe) seç
    sample_8k = raw_bytes[:8192]
    probe_1256 = sample_8k.decode("cp1256", errors="replace")
    if declares_1256 or len(_ARABIC_BASIC_RE.findall(probe_1256)) >= 3:
        return raw_bytes.decode("cp1256", errors="replace"), "windows-1256"

    probe_1254 = sample_8k.decode("cp1254", errors="replace")
    tr_count = sum(1 for ch in probe_1254 if ch in _TURKISH_CHARS)
    if tr_count >= 3:
        return raw_bytes.decode("cp1254", errors="replace"), "windows-1254"

    return raw_bytes.decode("cp1256", errors="replace"), "windows-1256"


def find_suspicious_items(pages: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Tüm sayfalardaki `[⚠️ŞÜPHELİ: ...]` etiketlerini hızlı ön-filtre ile toplar."""
    per_page: List[Dict[str, Any]] = []
    total_count = 0

    for idx, page in enumerate(pages):
        text = page.get("markdown", "") or ""
        if not any(tok in text for tok in _SUSPICIOUS_PREFILTER_TOKENS):
            continue
        page_num = int(page.get("page_number", idx + 1))
        matches = list(SUSPICIOUS_TAG_RE.finditer(text))
        if not matches:
            continue

        items: List[Dict[str, str]] = []
        for m in matches:
            start = max(0, m.start() - 45)
            end = min(len(text), m.end() + 45)
            snippet = text[start:end].replace("\n", " ").strip()
            items.append({"tag": m.group(0), "context": snippet})

        total_count += len(items)
        per_page.append(
            {
                "page_index": idx,
                "page_number": page_num,
                "count": len(items),
                "items": items,
            }
        )

    return {
        "total_count": total_count,
        "suspicious_page_count": len(per_page),
        "pages": per_page,
    }


# ─────────────────────────────────────────────────────────────────────────────
# ÇOKLU API ANAHTARI HAVUZU, EVREN ŞART ONAYI VE HATA SINIFLANDIRICI
# ─────────────────────────────────────────────────────────────────────────────


class OcrKeysExhaustedError(RuntimeError):
    """Bir motorun (ve varsa yedeğinin) tüm API anahtarları tükendiğinde fırlatılır."""


def parse_api_key_list(raw: Any) -> List[str]:
    """Alt alta, virgül veya noktalı virgülle ayrılmış metinden ya da TOML dizisinden
    sırası korunmuş benzersiz API anahtarı listesi üretir.
    """
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        candidates = [str(item) for item in raw]
    else:
        candidates = re.split(r"[\s,;]+", str(raw))
    keys: List[str] = []
    seen: set[str] = set()
    for cand in candidates:
        key = cand.strip().strip("\"'").strip()
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def mask_api_key(key: str) -> str:
    """Anahtarı arayüzde güvenle göstermek için `AIza…6QHw` biçiminde maskeler."""
    k = (key or "").strip()
    if len(k) <= 10:
        return "****"
    return f"{k[:4]}…{k[-4:]}"


_CREDIT_EXHAUSTED_TOKENS = (
    "insufficient",
    "credit",
    "kredi",
    "balance",
    "bakiye",
    "payment required",
    "billing",
    "perday",
    "per day",
    "per_day",
    "daily limit",
    "günlük",
    "budget",
    "bütçe",
    "out of credits",
)


def classify_api_error(exc: BaseException) -> str:
    """API hatasını sınıflandırır: `exhausted` (kredi/günlük kota bitti), `auth` (geçersiz/yetkisiz anahtar),
    `terms` (kullanım şartı onayı gerekli), `cooldown` (dakikalık hız limiti), `transient` (geçici ağ/sunucu),
    `param` (desteklenmeyen parametre/model) veya `fatal`.
    """
    status: Optional[int] = None
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if val is None:
            continue
        try:
            status = int(val)
            break
        except (TypeError, ValueError):
            continue
    if status is None:
        resp = getattr(exc, "response", None)
        try:
            status = int(getattr(resp, "status_code", None))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            status = None

    low = f"{type(exc).__name__}: {exc}".lower()
    if "perminute" in low or "per minute" in low or "per_minute" in low:
        return "cooldown"
    if status == 402 or any(tok in low for tok in _CREDIT_EXHAUSTED_TOKENS):
        return "exhausted"
    if ("terms" in low or "şart" in low) and (
        status in (400, 403, 451) or "accept" in low or "onay" in low
    ):
        return "terms"
    if status == 401 or any(
        tok in low
        for tok in (
            "api_key_invalid",
            "invalid api key",
            "invalid_api_key",
            "incorrect api key",
            "unauthorized",
            "authentication",
        )
    ):
        return "auth"
    if status == 403 or "permission_denied" in low or "forbidden" in low:
        return "auth"
    if status == 429 or any(
        tok in low for tok in ("rate limit", "rate_limit", "too many requests", "resource_exhausted")
    ):
        return "cooldown"
    if status in (500, 502, 503, 504) or any(
        tok in low
        for tok in (
            "timeout",
            "timed out",
            "temporarily",
            "unavailable",
            "connection",
            "overloaded",
            "remoteprotocol",
        )
    ):
        return "transient"
    if status in (400, 404, 422) or any(
        tok in low
        for tok in (
            "invalid_argument",
            "unknown name",
            "unsupported",
            "not supported",
            "reasoning",
            "badrequest",
        )
    ):
        return "param"
    return "fatal"


def is_evren_concurrency_limit_error(error: Any) -> bool:
    """EVREN'in hesap geneli eşzamanlı istek sınırı (HTTP 429) hatasını tanır.

    Bu hata anahtarın dakikalık kotasını değil, aynı anda uçuştaki istek sayısını
    gösterir; anahtarı uzun süre soğutmaya almak yerine kısa bekleyip tekrar denemek gerekir.
    """
    low = str(error or "").lower()
    if "eşzamanlı istek" in low or "eszamanli istek" in low:
        return True
    return "concurrency_limit" in low or (
        "concurrent" in low and ("request" in low or "limit" in low)
    )


class ApiKeyPool:
    """Kredi/limit hatasında sıradaki anahtara geçen, iş parçacığı güvenli basit anahtar havuzu.

    Tek bir kısa `Lock` kullanır; kilit tutulurken hiçbir ağ çağrısı veya bekleme yapılmaz.
    """

    def __init__(self, keys: Any, label: str) -> None:
        self.label = label
        self.keys: List[str] = parse_api_key_list(keys)
        self._lock = threading.Lock()
        self._cursor = 0
        self._dead: Dict[str, str] = {}
        self._cooldown_until: Dict[str, float] = {}
        self._events: List[str] = []
        self._notes: set[str] = set()
        self.cooldown_count = 0

    def __len__(self) -> int:
        return len(self.keys)

    def acquire(self) -> Tuple[Optional[str], float]:
        """`(anahtar, 0)` döndürür. Tüm canlı anahtarlar beklemedeyse `(None, bekleme_sn)`,
        hepsi tükendiyse `(None, -1)` döndürür.
        """
        now = time.monotonic()
        with self._lock:
            total = len(self.keys)
            if total == 0:
                return None, -1.0
            soonest: Optional[float] = None
            for offset in range(total):
                key = self.keys[(self._cursor + offset) % total]
                if key in self._dead:
                    continue
                until = self._cooldown_until.get(key, 0.0)
                if until <= now:
                    return key, 0.0
                soonest = until if soonest is None else min(soonest, until)
            if soonest is None:
                return None, -1.0
            return None, max(0.5, soonest - now)

    def _advance_past(self, key: str) -> None:
        total = len(self.keys)
        if total and self.keys[self._cursor % total] == key:
            self._cursor = (self._cursor + 1) % total

    def mark_exhausted(self, key: str, reason: str) -> None:
        with self._lock:
            if key in self._dead:
                return
            self._dead[key] = reason
            self._advance_past(key)
            alive = sum(1 for k in self.keys if k not in self._dead)
            self._events.append(
                f"{self.label} {mask_api_key(key)} devre dışı (kalan {alive}/{len(self.keys)}): {reason[:180]}"
            )

    def mark_cooldown(self, key: str, seconds: float, reason: str) -> None:
        with self._lock:
            self._cooldown_until[key] = time.monotonic() + max(1.0, float(seconds))
            self.cooldown_count += 1
            self._advance_past(key)
            if self.cooldown_count <= 3 or self.cooldown_count % 10 == 0:
                self._events.append(
                    f"{self.label} {mask_api_key(key)} hız limitinde, {int(seconds)} sn beklemeye alındı: {reason[:120]}"
                )

    def note_once(self, note_id: str, message: str) -> None:
        with self._lock:
            if note_id in self._notes:
                return
            self._notes.add(note_id)
            self._events.append(message)

    def alive_count(self) -> int:
        with self._lock:
            return sum(1 for k in self.keys if k not in self._dead)

    def events_snapshot(self) -> List[str]:
        with self._lock:
            return list(self._events)

    def status_summary(self) -> str:
        with self._lock:
            alive = sum(1 for k in self.keys if k not in self._dead)
            last_reason = next(reversed(self._dead.values()), "") if self._dead else ""
        tail = f" · son sebep: {last_reason[:160]}" if last_reason else ""
        return f"{self.label}: {alive}/{len(self.keys)} anahtar aktif{tail}"


_EVREN_TERMS_ACCEPTED: Dict[str, str] = {}
_EVREN_TERMS_LOCK = threading.Lock()


def accept_evren_terms(
    api_key: str, base_url: str = EVREN_API_BASE_URL, timeout_sec: float = 20.0
) -> Tuple[bool, str]:
    """Bir EVREN anahtarı ilk kullanıldığında `POST {base_url}/terms/accept` ile kullanım şartlarını
    otomatik onaylar (anahtar başına süreç içinde bir kez).
    """
    key = (api_key or "").strip()
    if not key:
        return False, "Boş EVREN anahtarı"
    with _EVREN_TERMS_LOCK:
        if key in _EVREN_TERMS_ACCEPTED:
            return True, _EVREN_TERMS_ACCEPTED[key]
    try:
        import httpx

        resp = httpx.post(
            f"{base_url.rstrip('/')}/terms/accept",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json={"accept": True, "accepted": True},
            timeout=timeout_sec,
        )
        ok = resp.status_code < 400 or resp.status_code == 409
        message = f"HTTP {resp.status_code}: {(resp.text or '')[:200]}"
    except Exception as exc:
        ok = False
        message = f"{type(exc).__name__}: {exc}"
    if ok:
        with _EVREN_TERMS_LOCK:
            _EVREN_TERMS_ACCEPTED[key] = message
    return ok, message


def forget_evren_terms(api_key: str) -> None:
    """Sunucu şart onayını reddederse bir sonraki denemede onayın tekrar gönderilmesini sağlar."""
    with _EVREN_TERMS_LOCK:
        _EVREN_TERMS_ACCEPTED.pop((api_key or "").strip(), None)


def _strip_code_fences(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```$", "", cleaned).strip()
    return cleaned


def normalize_baseer_url(raw_url: str) -> str:
    """Baseer Colab URL'sini OpenAI uyumlu `.../v1` taban adresine dönüştürür."""
    url = (raw_url or "").strip().rstrip("/")
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    if url.endswith("/chat/completions"):
        url = url[: -len("/chat/completions")]
    if url.endswith("/v1"):
        return url
    if "/v1/" in url:
        return url.split("/v1/", 1)[0] + "/v1"
    return url + "/v1"


def test_baseer_connection(raw_url: str, timeout_sec: float = 15.0) -> Tuple[bool, str]:
    """Baseer GPU URL'sine `/models` ve kısa bir sohbet isteğiyle bağlantı testi yapar."""
    base_url = normalize_baseer_url(raw_url)
    if not base_url:
        return False, "Baseer GPU URL boş. Colab L4/A100 OpenAI uyumlu adresini girin."
    try:
        import httpx

        headers = {
            "Authorization": f"Bearer {os.getenv('BASEER_API_KEY', 'baseer')}",
            "Accept": "application/json",
        }
        model_name = os.getenv("BASEER_MODEL", BASEER_DEFAULT_MODEL)
        with httpx.Client(timeout=timeout_sec, headers=headers) as client:
            models_resp = client.get(f"{base_url}/models")
            if models_resp.status_code < 400:
                models: List[str] = []
                try:
                    data = models_resp.json()
                    for item in data.get("data", []) if isinstance(data, dict) else []:
                        if isinstance(item, dict) and item.get("id"):
                            models.append(str(item["id"]))
                except Exception:
                    pass
                detail = f"HTTP {models_resp.status_code}"
                if models:
                    detail += f" · modeller: {', '.join(models[:5])}"
                return True, f"✅ Baseer GPU bağlantısı hazır ({detail})."

            chat_resp = client.post(
                f"{base_url}/chat/completions",
                json={
                    "model": model_name,
                    "messages": [{"role": "user", "content": "ping"}],
                    "temperature": 0.0,
                    "max_tokens": 4,
                },
            )
            if chat_resp.status_code < 400:
                return True, f"✅ Baseer GPU sohbet ucu yanıt verdi (HTTP {chat_resp.status_code})."
            return (
                False,
                f"❌ Baseer yanıtı: /models HTTP {models_resp.status_code}, "
                f"/chat/completions HTTP {chat_resp.status_code}: {(chat_resp.text or '')[:220]}",
            )
    except Exception as exc:
        return False, f"❌ Baseer bağlantı hatası: {type(exc).__name__}: {exc}"


def verify_book_metadata_with_ai(
    book_title: str,
    sample_text: str = "",
    evren_api_keys: Any = None,
    gemini_api_key: Any = None,
    timeout_sec: float = 60.0,
) -> Dict[str, Any]:
    """Künye doğrulayıcıyı uygun yardımcı modülden (`modules.metadata_verifier`) çalıştırır."""
    from modules.metadata_verifier import verify_book_metadata_with_ai as _verify

    return _verify(
        book_title=book_title,
        sample_text=sample_text,
        evren_api_keys=evren_api_keys,
        gemini_api_key=gemini_api_key,
        timeout_sec=timeout_sec,
    )


# ─────────────────────────────────────────────────────────────────────────────
# AKILLI ARAPÇA FARK (DIFF) MOTORU — HAREKE / KEŞÎDE / BOŞLUK NORMALİZASYONU
# ─────────────────────────────────────────────────────────────────────────────

_AR_TASHKEEL_RE = re.compile(
    r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06DC\u06DF-\u06E4\u06E7\u06E8\u06EA-\u06ED\u08D3-\u08E1\u08E3-\u08FF]"
)
_AR_TATWEEL = "\u0640"
_COMPARE_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)
_DIFF_TOKEN_RE = re.compile(r"\n|[^\s]+")
DUAL_DIFF_MARKER_RE = re.compile(r"⟦EVREN: (.*?) \| GEMINI: (.*?)⟧", re.DOTALL)
DUAL_EMPTY_SIDE = "∅"


def normalize_arabic_for_compare(text: str) -> str:
    """Karşılaştırma anahtarı: NFKC + harekeler (tashkeel) ve keşîde (`ـ`) silinir,
    noktalama/Markdown işaretleri ve fazla boşluklar tek boşluğa indirilir.
    """
    norm = unicodedata.normalize("NFKC", text or "")
    norm = _AR_TASHKEEL_RE.sub("", norm).replace(_AR_TATWEEL, "")
    norm = _COMPARE_NON_WORD_RE.sub(" ", norm)
    return re.sub(r"\s+", " ", norm).strip()


def _token_compare_key(token: str) -> str:
    return normalize_arabic_for_compare(token).replace(" ", "")


def _tokenize_for_diff(text: str) -> List[str]:
    return _DIFF_TOKEN_RE.findall((text or "").replace("\r\n", "\n").replace("\r", "\n"))


def _join_diff_tokens(tokens: List[str]) -> str:
    pieces: List[str] = []
    for tok in tokens:
        if tok == "\n":
            if pieces and pieces[-1] == " ":
                pieces.pop()
            pieces.append("\n")
        else:
            if pieces and pieces[-1] != "\n":
                pieces.append(" ")
            pieces.append(tok)
    return "".join(pieces).strip(" ")


def _safe_marker_side(words: List[str]) -> str:
    joined = " ".join(words).strip()
    if not joined:
        return DUAL_EMPTY_SIDE
    return joined.replace("|", "¦").replace("⟦", "[").replace("⟧", "]")


def build_dual_diff_marker(evren_side: str, gemini_side: str) -> str:
    return f"⟦EVREN: {evren_side} | GEMINI: {gemini_side}⟧"


def compare_arabic_ocr_texts(evren_text: str, gemini_text: str) -> Dict[str, Any]:
    """İki motorun Arapça çıktısını kelime düzeyinde karşılaştırır.

    - Harekeler, keşîde, noktalama ve boşluk farkları ihtilaf SAYILMAZ; ayrı sayaçlarda raporlanır.
    - Yalnızca gerçek harf/kelime ayrılıkları `⟦EVREN: kelime1 | GEMINI: kelime2⟧` ile EVREN metni
      üzerine işaretlenerek `merged_text` döndürülür.
    """
    a_tokens = _tokenize_for_diff(evren_text)
    b_tokens = _tokenize_for_diff(gemini_text)
    a_pos = [i for i, t in enumerate(a_tokens) if t != "\n" and _token_compare_key(t)]
    b_pos = [i for i, t in enumerate(b_tokens) if t != "\n" and _token_compare_key(t)]
    a_keys = [_token_compare_key(a_tokens[i]) for i in a_pos]
    b_keys = [_token_compare_key(b_tokens[i]) for i in b_pos]

    matcher = difflib.SequenceMatcher(None, a_keys, b_keys, autojunk=False)
    conflicts: List[Dict[str, Any]] = []
    replace_at: Dict[int, Optional[str]] = {}
    insert_before: Dict[int, List[str]] = {}
    tashkeel_only = 0
    tatweel_only = 0
    punctuation_only = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for off in range(i2 - i1):
                raw_a = a_tokens[a_pos[i1 + off]]
                raw_b = b_tokens[b_pos[j1 + off]]
                if raw_a == raw_b:
                    continue
                na = unicodedata.normalize("NFKC", raw_a)
                nb = unicodedata.normalize("NFKC", raw_b)
                strip_a = _AR_TASHKEEL_RE.sub("", na)
                strip_b = _AR_TASHKEEL_RE.sub("", nb)
                if strip_a == strip_b:
                    tashkeel_only += 1
                elif strip_a.replace(_AR_TATWEEL, "") == strip_b.replace(_AR_TATWEEL, ""):
                    tatweel_only += 1
                else:
                    punctuation_only += 1
            continue

        a_words = [a_tokens[a_pos[k]] for k in range(i1, i2)]
        b_words = [b_tokens[b_pos[k]] for k in range(j1, j2)]
        marker = build_dual_diff_marker(_safe_marker_side(a_words), _safe_marker_side(b_words))
        conflicts.append(
            {
                "index": len(conflicts),
                "kind": tag,
                "evren": " ".join(a_words),
                "gemini": " ".join(b_words),
            }
        )
        if i2 > i1:
            replace_at[a_pos[i1]] = marker
            for k in range(i1 + 1, i2):
                replace_at[a_pos[k]] = None
        else:
            anchor = a_pos[i1] if i1 < len(a_pos) else len(a_tokens)
            insert_before.setdefault(anchor, []).append(marker)

    if conflicts:
        merged: List[str] = []
        for pos, tok in enumerate(a_tokens):
            if pos in insert_before:
                merged.extend(insert_before[pos])
            if pos in replace_at:
                repl = replace_at[pos]
                if repl is not None:
                    merged.append(repl)
                continue
            merged.append(tok)
        if len(a_tokens) in insert_before:
            merged.extend(insert_before[len(a_tokens)])
        merged_text = _join_diff_tokens(merged)
    else:
        merged_text = evren_text or ""

    a_raw = evren_text or ""
    b_raw = gemini_text or ""
    return {
        "conflicts": conflicts,
        "conflict_count": len(conflicts),
        "merged_text": merged_text,
        "similarity": round(matcher.ratio(), 4) if (a_keys or b_keys) else 1.0,
        "tashkeel_only_diffs": tashkeel_only,
        "tatweel_only_diffs": tatweel_only,
        "punctuation_only_diffs": punctuation_only,
        "whitespace_only": a_raw != b_raw and a_raw.split() == b_raw.split(),
        "evren_word_count": len(a_keys),
        "gemini_word_count": len(b_keys),
    }


def list_dual_diff_markers(text: str) -> List[Dict[str, Any]]:
    """Metindeki `⟦EVREN: … | GEMINI: …⟧` işaretlerini sırasıyla listeler."""
    return [
        {"index": i, "evren": m.group(1), "gemini": m.group(2), "raw": m.group(0)}
        for i, m in enumerate(DUAL_DIFF_MARKER_RE.finditer(text or ""))
    ]


def resolve_dual_diff_marker(text: str, marker_index: Optional[int], choice: str) -> str:
    """`marker_index`. işareti (None ise tümünü) seçilen motorun okumasıyla değiştirir."""
    counter = [-1]
    pick_evren = str(choice).strip().lower().startswith("e")

    def _repl(match: "re.Match[str]") -> str:
        counter[0] += 1
        if marker_index is not None and counter[0] != int(marker_index):
            return match.group(0)
        chosen = (match.group(1) if pick_evren else match.group(2)).strip()
        return "" if chosen == DUAL_EMPTY_SIDE else chosen

    updated = DUAL_DIFF_MARKER_RE.sub(_repl, text or "")
    updated = re.sub(r"[ \t]{2,}", " ", updated)
    updated = re.sub(r"[ \t]+\n", "\n", updated)
    return updated


def render_pdf_page_png(
    pdf_bytes: bytes, page_index: int, dpi: int = OCR_RENDER_DPI
) -> bytes:
    """PDF'in 0-tabanlı `page_index` sayfasını belirtilen DPI değerinde PNG baytına çevirir."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        if page_index < 0 or page_index >= len(doc):
            raise IndexError(
                f"Geçersiz sayfa indeksi: {page_index} (toplam sayfa: {len(doc)})"
            )
        page = doc[page_index]
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        return pix.tobytes("png")
    finally:
        total_doc_pages = len(doc) if 'doc' in locals() else len(locals().get('_all_target_pages', pages_to_run))
        doc.close()


def _is_arabic_text_corrupted(text: str) -> tuple[bool, str]:
    """Arapça PDF metin katmanının kopuk, ters veya bozuk kodlamalı olup olmadığını analiz eder."""
    stripped = text.strip()
    if not stripped:
        return False, ""

    total_non_ws = len(re.sub(r"\s+", "", stripped))
    if total_non_ws == 0:
        return False, ""

    broken_count = len(_BROKEN_GLYPH_RE.findall(stripped))
    if broken_count >= 5 and (broken_count / total_non_ws) > 0.03:
        return (
            True,
            f"Bozuk/tanımsız karakter ( / PUA) oranı yüksek (%{broken_count / total_non_ws * 100:.1f}).",
        )

    arabic_basic = len(_ARABIC_BASIC_RE.findall(stripped))
    arabic_pres = len(_ARABIC_PRES_FORMS_RE.findall(stripped))
    arabic_total = arabic_basic + arabic_pres

    if arabic_total > 15:
        tokens = [t for t in re.split(r"\s+", stripped) if t]
        if tokens:
            single_arabic_tokens = sum(
                1
                for t in tokens
                if len(t) == 1
                and (_ARABIC_BASIC_RE.match(t) or _ARABIC_PRES_FORMS_RE.match(t))
            )
            single_ratio = single_arabic_tokens / len(tokens)
            if single_ratio > 0.30:
                return (
                    True,
                    f"Arapça harfler birbirinden kopuk çıkıyor (tek harfli parça oranı: %{single_ratio * 100:.1f}).",
                )

        pres_ratio = arabic_pres / max(1, arabic_total)
        if pres_ratio > 0.45:
            return (
                True,
                f"Arapça metin katmanı bozuk/eski Presentation Form kodlaması içeriyor (%{pres_ratio * 100:.1f}).",
            )

    garble_matches = _LATIN_EXT_GARBLE_RE.findall(stripped)
    if garble_matches:
        non_tr_garble = [
            g for g in garble_matches if any(ch not in _TURKISH_CHARS for ch in g)
        ]
        garble_chars = sum(len(g) for g in non_tr_garble)
        if garble_chars > 25 and (garble_chars / total_non_ws) > 0.12:
            return (
                True,
                "PDF metin katmanı bozuk Latin-1/CID font haritasıyla okunuyor (metin seçilemiyor).",
            )

    return False, ""


def analyze_pdf(pdf_bytes: bytes, sample_limit: int = 10) -> Dict[str, Any]:
    """PDF'i inceleyerek dijital mi yoksa taranmış/bozuk kodlamalı mı olduğuna karar verir."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        total_pages = len(doc)
        if total_pages == 0:
            return {
                "is_scanned": True,
                "total_pages": 0,
                "reason": "PDF içinde sayfa bulunamadı.",
                "avg_chars_per_page": 0.0,
                "arabic_detected": False,
                "sample_text": "",
            }

        if total_pages <= sample_limit:
            sample_indices = list(range(total_pages))
        else:
            head = list(range(min(6, total_pages)))
            mid_start = max(6, total_pages // 2 - 2)
            mid = [i for i in range(mid_start, min(total_pages, mid_start + 4))]
            sample_indices = sorted(set(head + mid))[:sample_limit]

        extracted_texts: List[str] = []
        low_text_pages = 0
        image_heavy_pages = 0
        corrupt_reasons: List[str] = []
        arabic_detected = False

        for idx in sample_indices:
            page = doc[idx]
            text = (page.get_text("text") or "").strip()
            extracted_texts.append(text)
            char_count = len(re.sub(r"\s+", "", text))

            if _ARABIC_BASIC_RE.search(text) or _ARABIC_PRES_FORMS_RE.search(text):
                arabic_detected = True

            if char_count < 40:
                low_text_pages += 1

            images = page.get_images(full=True)
            if images and char_count < 120:
                image_heavy_pages += 1

            corrupt, reason = _is_arabic_text_corrupted(text)
            if corrupt and reason not in corrupt_reasons:
                corrupt_reasons.append(reason)

        avg_chars = sum(len(re.sub(r"\s+", "", t)) for t in extracted_texts) / max(
            1, len(sample_indices)
        )
        sample_combined = "\n\n".join(t for t in extracted_texts if t)[:1000]

        is_scanned = False
        reason_text = "Metin katmanı temiz ve seçilebilir (Ücretsiz yerel dijital dönüşüm uygun)."

        if corrupt_reasons:
            is_scanned = True
            reason_text = " ".join(corrupt_reasons)
        elif avg_chars < 45 or (low_text_pages / len(sample_indices)) >= 0.60:
            is_scanned = True
            reason_text = (
                f"Metin katmanı yok veya çok yetersiz (sayfa başı ortalama {avg_chars:.0f} karakter). "
                "Taranmış (Resim) PDF olarak tespit edildi."
            )
        elif (image_heavy_pages / len(sample_indices)) >= 0.65:
            is_scanned = True
            reason_text = "Sayfalar ağırlıklı olarak taranmış resim içeriyor (Cloud OCR önerilir)."

        return {
            "is_scanned": is_scanned,
            "total_pages": total_pages,
            "reason": reason_text,
            "avg_chars_per_page": round(avg_chars, 1),
            "arabic_detected": arabic_detected,
            "sample_text": sample_combined,
        }
    finally:
        doc.close()


def _split_long_markdown_into_pages(
    markdown_text: str, approx_chars_per_page: int = 0
) -> List[Dict[str, Any]]:
    """Metni yapay parçalara bölmeden düz ve tek akışlı Markdown olarak korur
    (yalnızca belgede gerçek `\f` sayfa sonu karakteri varsa sayfa numaralarını ayırır).
    """
    text = (markdown_text or "").strip()
    if not text:
        return [{"page_number": 1, "markdown": ""}]

    if "\f" in text:
        raw_parts = [p.strip() for p in text.split("\f") if p.strip()]
        if raw_parts:
            return [
                {"page_number": i + 1, "markdown": part}
                for i, part in enumerate(raw_parts)
            ]

    return [{"page_number": 1, "markdown": text}]


# ─────────────────────────────────────────────────────────────────────────────
# ŞİMŞEK HIZINDA ŞAMİLE (.HTM / .HTML) DÖNÜŞTÜRÜCÜSÜ (UTF-8 & WINDOWS-1256)
# ─────────────────────────────────────────────────────────────────────────────

_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_HTML_STRIP_BLOCKS_RE = re.compile(
    r"<(script|style|noscript|iframe|head)[^>]*>.*?</\1>", re.I | re.S
)
_HTML_H1_OPEN_RE = re.compile(r"<h1[^>]*>", re.I)
_HTML_H2_OPEN_RE = re.compile(
    r"<h2[^>]*>|<(?:span|p|div)[^>]*class=[\"'][^\"']*(?:title|heading|bab|fasl|addr)[^\"']*[\"'][^>]*>",
    re.I,
)
_HTML_H3_OPEN_RE = re.compile(r"<h[3-6][^>]*>", re.I)
_HTML_HEADING_CLOSE_RE = re.compile(r"</h[1-6]>", re.I)
_HTML_HR_RE = re.compile(r"<hr[^>]*>", re.I)
_HTML_BR_RE = re.compile(r"<br\s*/?>", re.I)
_HTML_LI_OPEN_RE = re.compile(r"<li[^>]*>", re.I)
_HTML_BLOCK_CLOSE_RE = re.compile(
    r"</(?:p|div|tr|li|blockquote|section|article|table|ul|ol)>", re.I
)
_HTML_PAGETEXT_SPLIT_RE = re.compile(
    r"<div[^>]*class=[\"'][^\"']*(?:PageText|page-text|book-page)[^\"']*[\"'][^>]*>",
    re.I,
)
_SHAMELA_PAGE_NUM_RE = re.compile(
    r"(?:الصفحة|ص|صفحة|Page)[\s:：]*([0-9٠-٩]+)|\(\s*[0-9٠-٩]+\s*/\s*([0-9٠-٩]+)\s*\)",
    re.IGNORECASE,
)
_EASTERN_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _extract_shamela_page_number(block_text: str, default_num: int) -> int:
    match = _SHAMELA_PAGE_NUM_RE.search(block_text[:300] + "\n" + block_text[-250:])
    if match:
        raw_num = (match.group(1) or match.group(2) or "").translate(
            _EASTERN_ARABIC_DIGITS
        )
        if raw_num.isdigit() and int(raw_num) > 0:
            return int(raw_num)
    return default_num


def _html_fragment_to_fast_markdown(fragment: str) -> str:
    """HTML parçasını ağır DOM ağacı yürüyüşüne girmeden C hızında temiz Markdown'a çevirir."""
    marked = _HTML_H1_OPEN_RE.sub("\n\n# ", fragment)
    marked = _HTML_H2_OPEN_RE.sub("\n\n## ", marked)
    marked = _HTML_H3_OPEN_RE.sub("\n\n### ", marked)
    marked = _HTML_HEADING_CLOSE_RE.sub("\n\n", marked)
    marked = _HTML_HR_RE.sub("\n\n---\n\n", marked)
    marked = _HTML_BR_RE.sub("\n", marked)
    marked = _HTML_LI_OPEN_RE.sub("\n- ", marked)
    marked = _HTML_BLOCK_CLOSE_RE.sub("\n\n", marked)

    soup = BeautifulSoup(marked, _FAST_BS4_PARSER)
    raw_txt = soup.get_text()
    raw_txt = raw_txt.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.strip() for ln in raw_txt.split("\n")]
    cleaned = "\n".join(lines)
    # `## \nBaşlık` gibi bölünmüş başlık işaretlerini tek satırda birleştir
    cleaned = re.sub(r"(#{1,3})\s*\n+\s*([^\n#]+)", r"\1 \2", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def fast_html_bytes_to_markdown(
    file_bytes: bytes, include_title: bool = True
) -> Tuple[str, str]:
    """Tek bir Şamile `.htm` dosyasını milisaniyeler içinde düz/temiz Markdown metnine çevirir."""
    decoded_html, detected_enc = decode_arabic_bytes(file_bytes)
    doc_title = ""
    if include_title:
        m_title = _HTML_TITLE_RE.search(decoded_html[:4096])
        if m_title:
            doc_title = html.unescape(re.sub(r"<[^>]+>", "", m_title.group(1))).strip()

    body_html = _HTML_STRIP_BLOCKS_RE.sub("", decoded_html)
    md = _html_fragment_to_fast_markdown(body_html)
    if doc_title and doc_title not in md[:400]:
        md = f"# {doc_title}\n\n{md}".strip()
    return md, detected_enc


def convert_html_bytes_to_pages(
    file_bytes: bytes, single_page_mode: bool = False
) -> Tuple[List[Dict[str, Any]], str]:
    """Şamile veya genel `.htm`/`.html` baytlarını 0 kotalı temiz Markdown sayfalarına çevirir."""
    if single_page_mode:
        md, enc = fast_html_bytes_to_markdown(file_bytes, include_title=True)
        return [{"page_number": 1, "markdown": md}], enc

    decoded_html, detected_enc = decode_arabic_bytes(file_bytes)
    doc_title = ""
    m_title = _HTML_TITLE_RE.search(decoded_html[:4096])
    if m_title:
        doc_title = html.unescape(re.sub(r"<[^>]+>", "", m_title.group(1))).strip()

    body_html = _HTML_STRIP_BLOCKS_RE.sub("", decoded_html)

    # Şamile tek-dosya çok-sayfa yapısı (`<div class="PageText">`) varsa hızlıca böl
    raw_chunks = _HTML_PAGETEXT_SPLIT_RE.split(body_html)
    if len(raw_chunks) >= 3:
        pages: List[Dict[str, Any]] = []
        seen_nums: set[int] = set()
        # raw_chunks[0] ilk PageHead olabilir, sonraki her eleman bir PageText bloğudur
        prev_prefix = _html_fragment_to_fast_markdown(raw_chunks[0])
        for idx, chunk in enumerate(raw_chunks[1:], start=1):
            block_md = _html_fragment_to_fast_markdown(chunk)
            if idx == 1 and prev_prefix:
                block_md = f"{prev_prefix}\n\n{block_md}".strip()
            if idx == 1 and doc_title and doc_title not in block_md[:300]:
                block_md = f"# {doc_title}\n\n{block_md}".strip()
            if not block_md:
                continue
            p_num = _extract_shamela_page_number(block_md, default_num=len(pages) + 1)
            if p_num in seen_nums:
                p_num = len(pages) + 1
            seen_nums.add(p_num)
            pages.append({"page_number": p_num, "markdown": block_md})
        if pages:
            return pages, detected_enc

    full_md = _html_fragment_to_fast_markdown(body_html)
    if doc_title and doc_title not in full_md[:400]:
        full_md = f"# {doc_title}\n\n{full_md}".strip()
    return _split_long_markdown_into_pages(full_md), detected_enc


# ─────────────────────────────────────────────────────────────────────────────
# ESKİ WORD (.DOC) DÖNÜŞTÜRÜCÜSÜ (HTML-in-DOC, RTF ve İKİLİ OLE2 FIB PIECE TABLE)
# ─────────────────────────────────────────────────────────────────────────────

def _convert_rtf_bytes_to_text(rtf_bytes: bytes) -> str:
    """Arapça (`\\ansicpg1256`) ve Unicode (`\\uN`) destekli saf Python RTF çözücü."""
    raw = rtf_bytes.decode("latin1")

    # Varsayılan kod sayfasını tespit et (örn. \ansicpg1256 -> cp1256)
    cpg_match = re.search(r"\\ansicpg(\d+)", raw[:1500])
    codepage = f"cp{cpg_match.group(1)}" if cpg_match else "cp1256"
    try:
        b"a".decode(codepage)
    except LookupError:
        codepage = "cp1256"

    out: List[str] = []
    i = 0
    n = len(raw)
    skip_depth = 0
    brace_depth = 0
    uc_skip = 1  # \uN sonrası atlanacak yedek ANSI karakter sayısı
    skip_destinations = {
        "fonttbl",
        "colortbl",
        "stylesheet",
        "info",
        "pict",
        "object",
        "header",
        "footer",
        "xmlnstbl",
    }

    while i < n:
        ch = raw[i]
        if ch == "{":
            brace_depth += 1
            # Hedef grup kontrolü ({\*\...} veya {\fonttbl...)
            lookahead = raw[i + 1 : i + 30]
            m_dest = re.match(r"(?:\\\*)?\\([a-zA-Z]+)", lookahead)
            if skip_depth == 0 and m_dest and m_dest.group(1) in skip_destinations:
                skip_depth = brace_depth
            i += 1
            continue
        if ch == "}":
            if skip_depth and brace_depth == skip_depth:
                skip_depth = 0
            brace_depth = max(0, brace_depth - 1)
            i += 1
            continue

        if skip_depth:
            i += 1
            continue

        if ch == "\\":
            if i + 1 >= n:
                break
            nxt = raw[i + 1]
            if nxt in ("\\", "{", "}"):
                out.append(nxt)
                i += 2
                continue
            if nxt == "~":
                out.append(" ")
                i += 2
                continue
            if nxt in ("\r", "\n"):
                out.append("\n")
                i += 2
                continue
            # Ardışık \'xx hex baytlarını tek seferde decode et
            if nxt == "'":
                hex_bytes = bytearray()
                while i + 3 < n and raw[i : i + 2] == "\\'":
                    hx = raw[i + 2 : i + 4]
                    if re.fullmatch(r"[0-9a-fA-F]{2}", hx):
                        hex_bytes.append(int(hx, 16))
                        i += 4
                    else:
                        break
                if hex_bytes:
                    out.append(hex_bytes.decode(codepage, errors="replace"))
                    continue

            # Kontrol kelimesi: \word123
            m_ctrl = re.match(r"\\([a-zA-Z]+)(-?\d+)? ?", raw[i:])
            if m_ctrl:
                word = m_ctrl.group(1)
                num_str = m_ctrl.group(2)
                i += len(m_ctrl.group(0))

                if word in ("par", "pard", "sect", "page"):
                    out.append("\n\n")
                elif word in ("line", "row"):
                    out.append("\n")
                elif word in ("tab", "cell"):
                    out.append("\t")
                elif word == "uc" and num_str is not None:
                    uc_skip = max(0, int(num_str))
                elif word == "u" and num_str is not None:
                    code_pt = int(num_str)
                    if code_pt < 0:
                        code_pt += 65536
                    if 0 <= code_pt <= 0x10FFFF:
                        out.append(chr(code_pt))
                    # Yedek karakteri (\'xx veya tek karakter) atla
                    skipped = 0
                    while skipped < uc_skip and i < n:
                        if raw[i : i + 2] == "\\'":
                            i += 4
                        else:
                            i += 1
                        skipped += 1
                continue

            i += 2
            continue

        if ch not in ("\r", "\n"):
            out.append(ch)
        i += 1

    text = "".join(out)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_ole2_word_doc_text(doc_bytes: bytes) -> str:
    """İkili MS-CFB (OLE2) `.doc` dosyasından FIB Piece Table (veya UTF-16/CP1256 akışı) ile metin çıkarır."""
    if len(doc_bytes) < 512 or not doc_bytes.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise ValueError("Geçerli bir OLE2 Compound Binary dosyası değil.")

    sector_shift = struct.unpack_from("<H", doc_bytes, 0x1E)[0]
    mini_sector_shift = struct.unpack_from("<H", doc_bytes, 0x20)[0]
    sector_size = 1 << sector_shift
    mini_sector_size = 1 << mini_sector_shift

    num_fat_sectors = struct.unpack_from("<I", doc_bytes, 0x2C)[0]
    first_dir_sector = struct.unpack_from("<I", doc_bytes, 0x30)[0]
    mini_cutoff = struct.unpack_from("<I", doc_bytes, 0x38)[0]
    first_minifat_sector = struct.unpack_from("<I", doc_bytes, 0x3C)[0]
    num_minifat_sectors = struct.unpack_from("<I", doc_bytes, 0x40)[0]
    first_difat_sector = struct.unpack_from("<I", doc_bytes, 0x44)[0]
    num_difat_sectors = struct.unpack_from("<I", doc_bytes, 0x48)[0]

    def _sector_offset(sec_id: int) -> int:
        return (sec_id + 1) * sector_size

    # DIFAT listesini oku
    difat: List[int] = list(struct.unpack_from("<109I", doc_bytes, 0x4C))
    curr_difat = first_difat_sector
    for _ in range(num_difat_sectors):
        if curr_difat >= 0xFFFFFFFE:
            break
        off = _sector_offset(curr_difat)
        entries = struct.unpack_from(f"<{sector_size // 4}I", doc_bytes, off)
        difat.extend(entries[:-1])
        curr_difat = entries[-1]

    difat = [s for s in difat if s < 0xFFFFFFFE][:num_fat_sectors]

    # FAT tablosunu oku
    fat: List[int] = []
    entries_per_sector = sector_size // 4
    for fat_sec in difat:
        off = _sector_offset(fat_sec)
        if off + sector_size <= len(doc_bytes):
            fat.extend(struct.unpack_from(f"<{entries_per_sector}I", doc_bytes, off))

    def _read_chain(start_sec: int, max_size: Optional[int] = None) -> bytes:
        chunks: List[bytes] = []
        sec = start_sec
        visited = set()
        while sec < 0xFFFFFFFE and sec not in visited and sec < len(fat):
            visited.add(sec)
            off = _sector_offset(sec)
            if off + sector_size > len(doc_bytes):
                break
            chunks.append(doc_bytes[off : off + sector_size])
            sec = fat[sec]
        raw = b"".join(chunks)
        return raw[:max_size] if max_size is not None else raw

    # Dizin girişlerini oku
    dir_bytes = _read_chain(first_dir_sector)
    streams: Dict[str, Tuple[int, int]] = {}
    root_start_sec = 0xFFFFFFFF
    root_size = 0

    for offset in range(0, len(dir_bytes), 128):
        entry = dir_bytes[offset : offset + 128]
        if len(entry) < 128:
            break
        name_len = struct.unpack_from("<H", entry, 0x40)[0]
        obj_type = entry[0x42]
        if obj_type == 0 or name_len < 2:
            continue
        name = entry[: max(0, name_len - 2)].decode("utf-16-le", errors="ignore")
        start_sec = struct.unpack_from("<I", entry, 0x74)[0]
        size = struct.unpack_from("<I", entry, 0x78)[0]
        if obj_type == 5:  # Root Entry
            root_start_sec = start_sec
            root_size = size
        elif obj_type == 2:  # Stream
            streams[name] = (start_sec, size)

    # MiniFAT ve MiniStream
    minifat: List[int] = []
    if first_minifat_sector < 0xFFFFFFFE and num_minifat_sectors > 0:
        mf_bytes = _read_chain(first_minifat_sector)
        minifat = list(struct.unpack_from(f"<{len(mf_bytes) // 4}I", mf_bytes, 0))
    mini_stream = _read_chain(root_start_sec, root_size) if root_start_sec < 0xFFFFFFFE else b""

    def _get_stream(name: str) -> bytes:
        if name not in streams:
            return b""
        start_sec, size = streams[name]
        if size < mini_cutoff and mini_stream and minifat:
            chunks: List[bytes] = []
            sec = start_sec
            visited = set()
            while sec < 0xFFFFFFFE and sec not in visited and sec < len(minifat):
                visited.add(sec)
                off = sec * mini_sector_size
                chunks.append(mini_stream[off : off + mini_sector_size])
                sec = minifat[sec]
            return b"".join(chunks)[:size]
        return _read_chain(start_sec, size)

    word_doc = _get_stream("WordDocument")
    if len(word_doc) < 0x200:
        raise ValueError("OLE2 içinde geçerli WordDocument akışı bulunamadı.")

    # Word 97-2003 FIB Piece Table (Clx) üzerinden tam metin okuma
    flags = struct.unpack_from("<H", word_doc, 0x000A)[0]
    table_name = "1Table" if (flags & 0x0200) else "0Table"
    table_stream = _get_stream(table_name)

    fc_clx = struct.unpack_from("<I", word_doc, 0x01A2)[0]
    lcb_clx = struct.unpack_from("<I", word_doc, 0x01A6)[0]

    extracted_pieces: List[str] = []
    if table_stream and lcb_clx > 0 and fc_clx + lcb_clx <= len(table_stream):
        clx = table_stream[fc_clx : fc_clx + lcb_clx]
        pos = 0
        # Prc bloklarını (0x01) atla, Pcdt bloğunu (0x02) bul
        while pos < len(clx) and clx[pos] == 0x01:
            if pos + 3 > len(clx):
                break
            cb_grpprl = struct.unpack_from("<H", clx, pos + 1)[0]
            pos += 3 + cb_grpprl

        if pos < len(clx) and clx[pos] == 0x02 and pos + 5 <= len(clx):
            lcb_plcpcd = struct.unpack_from("<I", clx, pos + 1)[0]
            plc = clx[pos + 5 : pos + 5 + lcb_plcpcd]
            # PlcPcd: (n + 1) adet 4-bayt CP + n adet 8-bayt PCD -> 4*(n+1) + 8*n = 12n + 4
            if len(plc) >= 16 and (len(plc) - 4) % 12 == 0:
                n_pieces = (len(plc) - 4) // 12
                cps = struct.unpack_from(f"<{n_pieces + 1}I", plc, 0)
                pcd_base = 4 * (n_pieces + 1)
                for idx in range(n_pieces):
                    char_count = cps[idx + 1] - cps[idx]
                    if char_count <= 0:
                        continue
                    fc_compressed = struct.unpack_from("<I", plc, pcd_base + idx * 8 + 2)[0]
                    is_ansi = bool(fc_compressed & 0x40000000)
                    fc_raw = fc_compressed & 0x3FFFFFFF
                    if is_ansi:
                        byte_off = fc_raw // 2
                        raw_slice = word_doc[byte_off : byte_off + char_count]
                        piece_txt, _ = decode_arabic_bytes(raw_slice)
                        extracted_pieces.append(piece_txt)
                    else:
                        byte_off = fc_raw
                        raw_slice = word_doc[byte_off : byte_off + char_count * 2]
                        extracted_pieces.append(raw_slice.decode("utf-16-le", errors="replace"))

    if extracted_pieces:
        full_text = "".join(extracted_pieces)
    else:
        # Dinamik FIB RgFcLcb ofset kontrolü (farklı Word sürümleri için)
        try:
            csw = struct.unpack_from("<H", word_doc, 0x0020)[0]
            off_cslw = 0x0022 + csw * 2
            cslw = struct.unpack_from("<H", word_doc, off_cslw)[0]
            off_cb_rgfclcb = off_cslw + 2 + cslw * 4
            off_rgfclcb = off_cb_rgfclcb + 2
            dyn_fc_offset = off_rgfclcb + 33 * 8
            if dyn_fc_offset != 0x01A2 and dyn_fc_offset + 8 <= len(word_doc):
                fc2 = struct.unpack_from("<I", word_doc, dyn_fc_offset)[0]
                lcb2 = struct.unpack_from("<I", word_doc, dyn_fc_offset + 4)[0]
                if table_stream and lcb2 > 0 and fc2 + lcb2 <= len(table_stream):
                    clx2 = table_stream[fc2 : fc2 + lcb2]
                    p2 = 0
                    while p2 < len(clx2) and clx2[p2] == 0x01 and p2 + 3 <= len(clx2):
                        p2 += 3 + struct.unpack_from("<H", clx2, p2 + 1)[0]
                    if p2 < len(clx2) and clx2[p2] == 0x02 and p2 + 5 <= len(clx2):
                        lcb_plc2 = struct.unpack_from("<I", clx2, p2 + 1)[0]
                        plc2 = clx2[p2 + 5 : p2 + 5 + lcb_plc2]
                        if len(plc2) >= 16 and (len(plc2) - 4) % 12 == 0:
                            np2 = (len(plc2) - 4) // 12
                            cps2 = struct.unpack_from(f"<{np2 + 1}I", plc2, 0)
                            pb2 = 4 * (np2 + 1)
                            for i2 in range(np2):
                                cc2 = cps2[i2 + 1] - cps2[i2]
                                if cc2 <= 0:
                                    continue
                                fcc2 = struct.unpack_from("<I", plc2, pb2 + i2 * 8 + 2)[0]
                                if fcc2 & 0x40000000:
                                    bo2 = (fcc2 & 0x3FFFFFFF) // 2
                                    pt2, _ = decode_arabic_bytes(word_doc[bo2 : bo2 + cc2])
                                    extracted_pieces.append(pt2)
                                else:
                                    bo2 = fcc2 & 0x3FFFFFFF
                                    extracted_pieces.append(
                                        word_doc[bo2 : bo2 + cc2 * 2].decode("utf-16-le", errors="replace")
                                    )
        except Exception:
            pass

        if extracted_pieces:
            full_text = "".join(extracted_pieces)
        else:
            # Yedek: WordDocument içindeki okunabilir UTF-16LE (Arapça + Urduca dahil) veya CP1256 metin bloklarını kurtar
            utf16_text = word_doc[0x200:].decode("utf-16-le", errors="ignore")
            runs = re.findall(
                r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF\w\s.,;:!?'\"()\-–—/،؛؟۔]{15,}",
                utf16_text,
            )
            full_text = "\n\n".join(runs)
            if len(full_text.strip()) < 20:
                cp_text = word_doc[0x200:].decode("cp1256", errors="ignore")
                cp_runs = re.findall(
                    r"[\u0600-\u06FF\u0750-\u077F\w\s.,;:!?'\"()\-–—/،؛؟۔]{20,}",
                    cp_text,
                )
                if cp_runs:
                    full_text = "\n\n".join(cp_runs)

    # Linux / Streamlit Cloud üzerinde `antiword` kuruluysa ve saf Python çıkarımı boş kaldıysa yedek olarak çalıştır
    if len(full_text.strip()) < 20 and shutil.which("antiword"):
        tmp_doc_path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".doc", delete=False) as tmp_doc:
                tmp_doc.write(doc_bytes)
                tmp_doc_path = tmp_doc.name
            proc = subprocess.run(
                ["antiword", "-m", "UTF-8.txt", tmp_doc_path],
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                aw_txt = proc.stdout.decode("utf-8", errors="replace").strip()
                if len(aw_txt) >= len(full_text.strip()):
                    full_text = aw_txt
        except Exception:
            pass
        finally:
            if tmp_doc_path:
                try:
                    os.unlink(tmp_doc_path)
                except OSError:
                    pass

    # Word kontrol karakterlerini temizle (\r -> paragraf, \x07 tablo hücresi, \x0c sayfa sonu)
    full_text = full_text.replace("\r\n", "\n").replace("\r", "\n\n")
    full_text = full_text.replace("\x0b", "\n").replace("\x07", " | ")
    full_text = re.sub(r"[\x00-\x08\x0e-\x1f]", "", full_text)
    full_text = re.sub(r"\n{3,}", "\n\n", full_text)
    return full_text.strip()


def detect_word_format(file_bytes: bytes, filename: str = "") -> str:
    """Word (`.doc` / `.docx`) dosyasının gerçek ikili/metin formatını sihirli baytlardan tespit eder.

    Uzantısı `.doc` olup içeriği ZIP/OpenXML (`.docx`), HTML, RTF veya Word 2003 XML olan
    dosyaları ve uzantısı `.docx` olup içeriği eski OLE2/RTF olan dosyaları hatasız ayırır.
    """
    if not file_bytes:
        return "empty"
    if file_bytes.startswith(b"PK\x03\x04"):
        return "docx_zip"
    if file_bytes.startswith(b"\xd0\xcf\x11\xe0"):
        return "ole2_doc"

    head = file_bytes[:4096].lstrip()
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:].lstrip()

    if head.startswith(b"{\\rtf"):
        return "rtf_doc"

    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        head_str = head[:2048].decode("utf-16", errors="ignore").lower()
    else:
        head_str = head[:2048].decode("latin1", errors="ignore").lower()

    if (
        "<w:worddocument" in head_str
        or "<pkg:package" in head_str
        or ("<?xml" in head_str and ("word.document" in head_str or "<w:" in head_str))
    ):
        return "word2003_xml"

    if any(
        tok in head_str
        for tok in ("<html", "<!doctype html", "<body", "<meta", "<p ", "<div", "<span")
    ):
        return "html_doc"

    return "plain_text"


def _extract_word2003_xml_text(xml_bytes: bytes) -> str:
    """Word 2003 WordprocessingML XML (`.doc` / `.xml`) dosyasından paragraf ve dipnotları çıkarır."""
    decoded, _ = decode_arabic_bytes(xml_bytes)
    paragraphs: List[str] = []
    for p_match in re.finditer(r"<w:p[\s>].*?</w:p>", decoded, flags=re.S):
        p_xml = p_match.group(0)
        is_heading = bool(
            re.search(r'<w:pStyle[^>]*w:val=["\'](?:Heading|Title|Başlık|عنوان)[^"\']*["\']', p_xml, re.I)
        )
        p_xml_breaks = re.sub(r"<w:(?:br|cr)\b[^>]*/?>", "\n", p_xml)
        runs = [
            html.unescape(m.group(1))
            for m in re.finditer(r"<w:t(?:\s[^>]*)?>(.*?)</w:t>", p_xml_breaks, flags=re.S)
        ]
        line = "".join(runs).strip()
        if line:
            paragraphs.append(f"## {line}" if is_heading else line)

    if paragraphs:
        return "\n\n".join(paragraphs)

    # Yedek genel etiket temizliği
    plain = html.unescape(re.sub(r"<[^>]+>", " ", decoded))
    return re.sub(r"\s+", " ", plain).strip()


def _extract_openxml_docx_fast(file_bytes: bytes) -> str:
    """OpenXML `.docx` ZIP arşivinden gövde metnini, başlıkları, tabloları ve
    `word/footnotes.xml` / `word/endnotes.xml` dipnotlarını doğrudan bellekte (0 geçici dosya) çıkarır.
    """
    from xml.etree import ElementTree as ET

    W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

    with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
        names = set(zf.namelist())
        if "word/document.xml" not in names:
            return ""
        doc_xml = zf.read("word/document.xml")
        footnotes_xml = zf.read("word/footnotes.xml") if "word/footnotes.xml" in names else b""
        endnotes_xml = zf.read("word/endnotes.xml") if "word/endnotes.xml" in names else b""

    def _paragraph_to_md(p_elem: ET.Element) -> str:
        heading_prefix = ""
        p_pr = p_elem.find(f"{W_NS}pPr")
        if p_pr is not None:
            p_style = p_pr.find(f"{W_NS}pStyle")
            if p_style is not None:
                val = (p_style.attrib.get(f"{W_NS}val") or "").lower()
                if val in ("title", "heading1", "1", "balk1") or "heading 1" in val:
                    heading_prefix = "# "
                elif val in ("subtitle", "heading2", "2", "balk2") or "heading 2" in val:
                    heading_prefix = "## "
                elif val in ("heading3", "3", "balk3") or "heading 3" in val:
                    heading_prefix = "### "

        parts: List[str] = []
        for node in p_elem.iter():
            tag = node.tag
            if tag == f"{W_NS}t" and node.text:
                parts.append(node.text)
            elif tag in (f"{W_NS}br", f"{W_NS}cr"):
                parts.append("\n")
            elif tag == f"{W_NS}tab":
                parts.append("\t")
            elif tag == f"{W_NS}footnoteReference":
                fn_id = node.attrib.get(f"{W_NS}id", "")
                if fn_id and fn_id not in ("0", "-1"):
                    parts.append(f"[^{fn_id}]")
            elif tag == f"{W_NS}endnoteReference":
                en_id = node.attrib.get(f"{W_NS}id", "")
                if en_id and en_id not in ("0", "-1"):
                    parts.append(f"[^e{en_id}]")

        txt = "".join(parts).strip()
        if not txt:
            return ""
        return f"{heading_prefix}{txt}" if heading_prefix else txt

    root = ET.fromstring(doc_xml)
    body = root.find(f"{W_NS}body")
    target_parent = body if body is not None else root

    blocks: List[str] = []
    for child in list(target_parent):
        if child.tag == f"{W_NS}p":
            md_p = _paragraph_to_md(child)
            if md_p:
                blocks.append(md_p)
        elif child.tag == f"{W_NS}tbl":
            rows_md: List[str] = []
            for r_idx, tr in enumerate(child.findall(f"{W_NS}tr")):
                cells: List[str] = []
                for tc in tr.findall(f"{W_NS}tc"):
                    cell_paras = [
                        _paragraph_to_md(cp).replace("\n", " ")
                        for cp in tc.findall(f"{W_NS}p")
                    ]
                    cells.append(" ".join(cp for cp in cell_paras if cp).strip())
                if cells:
                    rows_md.append("| " + " | ".join(cells) + " |")
                    if r_idx == 0:
                        rows_md.append("| " + " | ".join(["---"] * len(cells)) + " |")
            if rows_md:
                blocks.append("\n".join(rows_md))

    # Dipnotları (word/footnotes.xml & word/endnotes.xml) ekle
    footnote_lines: List[str] = []
    for raw_notes_xml, id_prefix in ((footnotes_xml, ""), (endnotes_xml, "e")):
        if not raw_notes_xml:
            continue
        try:
            fn_root = ET.fromstring(raw_notes_xml)
            for fn_elem in fn_root.findall(f"{W_NS}footnote") + fn_root.findall(f"{W_NS}endnote"):
                fn_id = fn_elem.attrib.get(f"{W_NS}id", "")
                fn_type = fn_elem.attrib.get(f"{W_NS}type", "")
                if fn_id in ("0", "-1") or fn_type in ("separator", "continuationSeparator"):
                    continue
                fn_paras = [_paragraph_to_md(p) for p in fn_elem.findall(f"{W_NS}p")]
                fn_text = " ".join(fp for fp in fn_paras if fp).strip()
                if fn_text:
                    footnote_lines.append(f"[^{id_prefix}{fn_id}]: {fn_text}")
        except Exception:
            continue

    if footnote_lines:
        blocks.append("---\n" + "\n".join(footnote_lines))

    return "\n\n".join(blocks).strip()


def convert_word_bytes_to_pages(
    file_bytes: bytes, filename: str = ""
) -> Tuple[List[Dict[str, Any]], str]:
    """Hem `.doc` hem `.docx` dosyalarını uzantı karmaşasından etkilenmeden gerçek içerik
    formatına (OpenXML ZIP, OLE2 Binary, RTF, Word 2003 XML veya Şamile HTML-DOC) göre çevirir.
    """
    fmt = detect_word_format(file_bytes, filename)

    if fmt == "docx_zip":
        try:
            fast_md = _extract_openxml_docx_fast(file_bytes)
            if fast_md:
                return (
                    _split_long_markdown_into_pages(fast_md),
                    "OpenXML Word (.docx + Dipnotlar — 0 Kota - Yerel)",
                )
        except Exception:
            pass
        fallback_md = _convert_docx_fallback(file_bytes)
        return (
            _split_long_markdown_into_pages(fallback_md),
            "python-docx (0 Kota - Yerel)",
        )

    if fmt == "ole2_doc":
        txt = _extract_ole2_word_doc_text(file_bytes)
        return (
            _split_long_markdown_into_pages(txt),
            "OLE2 Word .doc Çözücü (0 Kota - Yerel)",
        )

    if fmt == "rtf_doc":
        txt = _convert_rtf_bytes_to_text(file_bytes)
        return (
            _split_long_markdown_into_pages(txt),
            "RTF-DOC Çözücü (0 Kota - Yerel)",
        )

    if fmt == "word2003_xml":
        txt = _extract_word2003_xml_text(file_bytes)
        return (
            _split_long_markdown_into_pages(txt),
            "Word 2003 XML Çözücü (0 Kota - Yerel)",
        )

    if fmt == "html_doc":
        pages, enc = convert_html_bytes_to_pages(file_bytes)
        return pages, f"Şamile HTML-DOC ({enc}, 0 Kota - Yerel)"

    txt, enc = decode_arabic_bytes(file_bytes)
    return _split_long_markdown_into_pages(txt), f"Metin-DOC ({enc}, 0 Kota - Yerel)"


def convert_doc_bytes_to_pages(file_bytes: bytes) -> Tuple[List[Dict[str, Any]], str]:
    """Eski `.doc` dosyalarını gerçek sihirli bayt yapısına göre çevirir."""
    return convert_word_bytes_to_pages(file_bytes, filename="document.doc")


def _convert_docx_fallback(file_bytes: bytes) -> str:
    """`markitdown` başarısız olursa `python-docx` ile temiz Markdown üretir."""
    import docx

    document = docx.Document(io.BytesIO(file_bytes))
    lines: List[str] = []
    for para in document.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue
        style_name = (para.style.name or "").lower() if para.style else ""
        if "heading 1" in style_name or "title" in style_name:
            lines.append(f"# {txt}")
        elif "heading 2" in style_name:
            lines.append(f"## {txt}")
        elif "heading 3" in style_name:
            lines.append(f"### {txt}")
        else:
            lines.append(txt)

    for table in document.tables:
        rows_md: List[str] = []
        for r_idx, row in enumerate(table.rows):
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            rows_md.append("| " + " | ".join(cells) + " |")
            if r_idx == 0:
                rows_md.append("| " + " | ".join(["---"] * len(cells)) + " |")
        if rows_md:
            lines.append("\n".join(rows_md))

    return "\n\n".join(lines)


def _html_to_simple_markdown(raw_html: str) -> str:
    """EPUB içindeki XHTML içeriğini temiz Markdown'a dönüştürür."""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", raw_html, flags=re.S | re.I)
    text = re.sub(r"<h1[^>]*>(.*?)</h1>", r"\n\n# \1\n\n", text, flags=re.S | re.I)
    text = re.sub(r"<h2[^>]*>(.*?)</h2>", r"\n\n## \1\n\n", text, flags=re.S | re.I)
    text = re.sub(r"<h3[^>]*>(.*?)</h3>", r"\n\n### \1\n\n", text, flags=re.S | re.I)
    text = re.sub(r"<(strong|b)[^>]*>(.*?)</\1>", r"**\2**", text, flags=re.S | re.I)
    text = re.sub(r"<(em|i)[^>]*>(.*?)</\1>", r"*\2*", text, flags=re.S | re.I)
    text = re.sub(r"<li[^>]*>(.*?)</li>", r"\n- \1", text, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|section|article|blockquote)>", "\n\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _convert_epub_fallback(file_bytes: bytes) -> List[Dict[str, Any]]:
    """`markitdown` başarısız olursa `ebooklib` ile bölüm bölüm Markdown üretir."""
    import ebooklib
    from ebooklib import epub

    with tempfile.NamedTemporaryFile(suffix=".epub", delete=False) as tmp:
        tmp.write(file_bytes)
        tmp_path = tmp.name

    try:
        book = epub.read_epub(tmp_path)
        pages: List[Dict[str, Any]] = []
        for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
            raw = item.get_content().decode("utf-8", errors="replace")
            md = _html_to_simple_markdown(raw)
            if md:
                pages.append({"page_number": len(pages) + 1, "markdown": md})
        return pages or [{"page_number": 1, "markdown": ""}]
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


class SmartConverter:
    """Yerel (0 Kota) ve Google Cloud Gemini 2.5 Flash Hibrit Dönüştürücü."""

    def __init__(
        self,
        quota_guard: QuotaGuard,
        gemini_api_key: Optional[str] = None,
        evren_api_keys: Optional[Any] = None,
        baseer_gpu_url: Optional[str] = None,
        evren_credit_tracker: Optional[Any] = None,
    ) -> None:
        self.quota_guard = quota_guard
        # Gemini ve EVREN alanları alt alta / virgülle ayrılmış çoklu anahtar kabul eder
        self.gemini_api_keys: List[str] = parse_api_key_list(
            gemini_api_key if gemini_api_key else os.getenv("GEMINI_API_KEY", "")
        )
        self.gemini_api_key = self.gemini_api_keys[0] if self.gemini_api_keys else ""
        self.evren_api_keys: List[str] = parse_api_key_list(
            evren_api_keys if evren_api_keys else os.getenv("EVREN_API_KEY", "")
        )
        self.baseer_gpu_url = normalize_baseer_url(
            baseer_gpu_url if baseer_gpu_url else os.getenv("BASEER_GPU_URL", "")
        )
        self.evren_credit_tracker = evren_credit_tracker
        self._tls = threading.local()
        self._evren_reasoning_unsupported = False
        self._gemini_plain_cfg = False

    def _record_evren_credit(self, res: Dict[str, Any]) -> None:
        """EVREN okuması başarılıysa kredi/sayfa/token sayacına işler (Gemini yedeği hariç)."""
        tracker = self.evren_credit_tracker
        if tracker is None:
            return
        try:
            tracker.record_usage(
                pages=1,
                prompt_tokens=int(res.get("prompt_tokens", 0) or 0),
                completion_tokens=int(res.get("candidates_tokens", 0) or 0),
            )
        except Exception:
            pass

    def _get_genai_client(self) -> Any:
        if not self.gemini_api_key:
            raise ValueError(
                "Gemini API Anahtarı girilmemiş. Lütfen sol menüdeki 'Ayarlar & Bağlantılar' "
                "bölümünden GEMINI_API_KEY değerini girin."
            )
        from google import genai

        return genai.Client(api_key=self.gemini_api_key)

    def convert_html_local(
        self, file_bytes: bytes, filename: str = "", single_page_mode: bool = False
    ) -> Dict[str, Any]:
        """Şamile veya genel `.htm` / `.html` dosyasını 0 kota ile Markdown'a çevirir."""
        pages, enc = convert_html_bytes_to_pages(
            file_bytes, single_page_mode=single_page_mode
        )
        return {
            "pages": pages,
            "method": f"Şamile HTML -> Markdown ({enc}, BeautifulSoup+html2text — 0 Kota)",
            "is_cloud_ocr": False,
            "total_cost_usd": 0.0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "stopped_due_to_quota": False,
            "suspicious_summary": find_suspicious_items(pages),
        }

    def convert_txt_local(self, file_bytes: bytes, filename: str = "") -> Dict[str, Any]:
        """`.txt` dosyasını (`utf-8` / `windows-1256`) 0 kota ile Markdown'a çevirir."""
        text, enc = decode_arabic_bytes(file_bytes)
        pages = _split_long_markdown_into_pages(text)
        return {
            "pages": pages,
            "method": f"Düz Metin -> Markdown ({enc} — 0 Kota)",
            "is_cloud_ocr": False,
            "total_cost_usd": 0.0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "stopped_due_to_quota": False,
            "suspicious_summary": find_suspicious_items(pages),
        }

    def convert_doc_local(self, file_bytes: bytes, filename: str = "") -> Dict[str, Any]:
        """Word (`.doc` / `.docx`) dosyasını gerçek ikili formatına göre 0 kota ile Markdown'a çevirir."""
        pages, engine_label = convert_word_bytes_to_pages(file_bytes, filename=filename)
        return {
            "pages": pages,
            "method": engine_label,
            "is_cloud_ocr": False,
            "total_cost_usd": 0.0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "stopped_due_to_quota": False,
            "suspicious_summary": find_suspicious_items(pages),
        }

    def convert_zip_local(self, file_bytes: bytes, filename: str = "") -> Dict[str, Any]:
        """İçinde birden fazla `.htm`/`.html`/`.txt`/`.doc`/`.docx` bulunan `.zip` arşivini
        doğal isim sırasına göre (`001.htm`, `002.htm`...) çıkartıp birleştirerek çevirir.
        """
        supported_inner = {".htm", ".html", ".txt", ".md", ".docx", ".doc", ".epub"}
        combined_pages: List[Dict[str, Any]] = []
        encodings_used: set[str] = set()
        processed_files = 0

        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            entries = []
            for info in zf.infolist():
                if info.is_dir():
                    continue
                norm_name = info.filename.replace("\\", "/")
                base = Path(norm_name).name
                if base.startswith(".") or "__MACOSX" in norm_name:
                    continue
                if Path(base).suffix.lower() in supported_inner:
                    entries.append(info)

            if not entries:
                raise ValueError(
                    "ZIP arşivi içinde dönüştürülebilir (.htm, .html, .txt, .doc, .docx, .epub) dosya bulunamadı."
                )

            entries.sort(key=lambda inf: natural_sort_key(inf.filename))
            many_html_files = (
                sum(
                    1
                    for e in entries
                    if Path(e.filename).suffix.lower() in (".htm", ".html")
                )
                >= 3
            )

            for info in entries:
                inner_bytes = zf.read(info.filename)
                if not inner_bytes.strip():
                    continue
                ext = Path(info.filename).suffix.lower()
                processed_files += 1

                if ext in (".htm", ".html"):
                    # Çok sayıda küçük 001.htm, 002.htm varsa her htm'yi kendi sayfası/bölümü olarak koru
                    sub_pages, enc = convert_html_bytes_to_pages(
                        inner_bytes,
                        single_page_mode=(many_html_files and len(inner_bytes) < 25_000),
                    )
                    encodings_used.add(enc)
                elif ext in (".txt", ".md"):
                    txt, enc = decode_arabic_bytes(inner_bytes)
                    encodings_used.add(enc)
                    sub_pages = (
                        [{"page_number": 1, "markdown": txt.strip()}]
                        if len(txt) < 8000
                        else _split_long_markdown_into_pages(txt)
                    )
                else:
                    sub_res = self.convert_any_local(inner_bytes, Path(info.filename).name)
                    sub_pages = sub_res["pages"]

                for sp in sub_pages:
                    md = (sp.get("markdown") or "").strip()
                    if md:
                        combined_pages.append(
                            {"page_number": len(combined_pages) + 1, "markdown": md}
                        )

        if not combined_pages:
            combined_pages = [{"page_number": 1, "markdown": ""}]

        enc_str = ", ".join(sorted(encodings_used)) if encodings_used else "yerel"
        return {
            "pages": combined_pages,
            "method": f"Şamile ZIP Birleştirici ({processed_files} dosya, {enc_str} — 0 Kota)",
            "is_cloud_ocr": False,
            "total_cost_usd": 0.0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "stopped_due_to_quota": False,
            "suspicious_summary": find_suspicious_items(combined_pages),
        }

    def convert_docx_or_epub_local(
        self, file_bytes: bytes, filename: str
    ) -> Dict[str, Any]:
        """Word (.docx / .doc) ve E-Book (.epub) dosyalarını 0 kotalı yerel motorla çevirir."""
        ext = Path(filename).suffix.lower()

        # `.docx` veya yanlış uzantılı Word belgelerinde önce sihirli bayt tabanlı hızlı bellekte dönüştürücüyü çalıştır
        if ext in (".docx", ".doc") or detect_word_format(file_bytes, filename) in (
            "ole2_doc",
            "rtf_doc",
            "word2003_xml",
        ):
            if ext != ".epub":
                pages, engine_label = convert_word_bytes_to_pages(
                    file_bytes, filename=filename
                )
                return {
                    "pages": pages,
                    "method": engine_label,
                    "is_cloud_ocr": False,
                    "total_cost_usd": 0.0,
                    "total_input_tokens": 0,
                    "total_output_tokens": 0,
                    "stopped_due_to_quota": False,
                    "suspicious_summary": find_suspicious_items(pages),
                }

        used_engine = "markitdown (0 Kota - Yerel)"
        pages: List[Dict[str, Any]] = []

        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
            tmp.write(file_bytes)
            tmp_path = tmp.name

        try:
            markdown_text = ""
            try:
                from markitdown import MarkItDown

                md_converter = MarkItDown()
                res = md_converter.convert(tmp_path)
                markdown_text = (getattr(res, "text_content", "") or "").strip()
            except Exception:
                markdown_text = ""

            if markdown_text:
                pages = _split_long_markdown_into_pages(markdown_text)
            elif ext == ".docx":
                used_engine = "python-docx (0 Kota - Yerel)"
                pages = _split_long_markdown_into_pages(_convert_docx_fallback(file_bytes))
            elif ext == ".epub":
                used_engine = "ebooklib (0 Kota - Yerel)"
                pages = _convert_epub_fallback(file_bytes)
            else:
                raise ValueError(f"Desteklenmeyen belge uzantısı: {ext}")
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

        return {
            "pages": pages,
            "method": used_engine,
            "is_cloud_ocr": False,
            "total_cost_usd": 0.0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "stopped_due_to_quota": False,
            "suspicious_summary": find_suspicious_items(pages),
        }

    def convert_any_local(
        self,
        file_bytes: bytes,
        filename: str,
        start_page: Optional[int] = None,
        end_page: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Uzantıya göre tüm 0-kotalı yerel dönüştürücüler için tek giriş noktası."""
        ext = Path(filename).suffix.lower()
        if ext in (".htm", ".html"):
            return self.convert_html_local(file_bytes, filename)
        if ext == ".txt":
            return self.convert_txt_local(file_bytes, filename)
        if ext == ".doc":
            return self.convert_doc_local(file_bytes, filename)
        if ext == ".zip":
            return self.convert_zip_local(file_bytes, filename)
        if ext in (".docx", ".epub"):
            return self.convert_docx_or_epub_local(file_bytes, filename)
        if ext == ".pdf":
            return self.convert_digital_pdf_local(
                file_bytes, start_page=start_page, end_page=end_page
            )
        raise ValueError(f"Desteklenmeyen dosya türü: {ext}")

    def convert_and_merge_multiple_local(
        self, files: List[Tuple[str, bytes]]
    ) -> Dict[str, Any]:
        """Birden fazla dosyayı (`001.htm`, `002.htm`...) doğal isim sırasıyla birleştirip çevirir."""
        ordered = sorted(files, key=lambda item: natural_sort_key(item[0]))
        merged_pages: List[Dict[str, Any]] = []
        methods: List[str] = []

        many_small_html = (
            len(ordered) >= 3
            and all(Path(fn).suffix.lower() in (".htm", ".html") for fn, _ in ordered)
        )

        for fname, fbytes in ordered:
            ext = Path(fname).suffix.lower()
            if ext in (".htm", ".html") and many_small_html and len(fbytes) < 25_000:
                res = self.convert_html_local(fbytes, fname, single_page_mode=True)
            else:
                res = self.convert_any_local(fbytes, fname)

            if res["method"] not in methods:
                methods.append(res["method"])

            for p in res["pages"]:
                md = (p.get("markdown") or "").strip()
                if md:
                    merged_pages.append(
                        {"page_number": len(merged_pages) + 1, "markdown": md}
                    )

        if not merged_pages:
            merged_pages = [{"page_number": 1, "markdown": ""}]

        return {
            "pages": merged_pages,
            "method": f"Çoklu Dosya Birleştirme ({len(ordered)} dosya — 0 Kota)",
            "is_cloud_ocr": False,
            "total_cost_usd": 0.0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "stopped_due_to_quota": False,
            "suspicious_summary": find_suspicious_items(merged_pages),
        }

    def convert_digital_pdf_local(
        self,
        pdf_bytes: bytes,
        start_page: Optional[int] = None,
        end_page: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Metni düzgün seçilebilen dijital PDF'i `pymupdf4llm` ile 0 kotalı çevirir."""
        import pymupdf4llm

        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            total_pages = len(doc)
            s_page = max(1, int(start_page or 1))
            e_page = min(total_pages, int(end_page or total_pages))
            selected_indices = list(range(s_page - 1, e_page))

            chunks = pymupdf4llm.to_markdown(
                doc, pages=selected_indices, page_chunks=True
            )
            pages: List[Dict[str, Any]] = []
            for idx, chunk in enumerate(chunks):
                if isinstance(chunk, dict):
                    meta = chunk.get("metadata", {}) or {}
                    p_num = int(meta.get("page", selected_indices[idx] + 1))
                    md_text = (chunk.get("text", "") or "").strip()
                else:
                    p_num = selected_indices[idx] + 1
                    md_text = str(chunk).strip()
                pages.append({"page_number": p_num, "markdown": md_text})

            return {
                "pages": pages,
                "method": "pymupdf4llm (0 Kota - Yerel Dijital PDF)",
                "is_cloud_ocr": False,
                "total_cost_usd": 0.0,
                "total_input_tokens": 0,
                "total_output_tokens": 0,
                "stopped_due_to_quota": False,
                "suspicious_summary": find_suspicious_items(pages),
            }
        finally:
            doc.close()

    def _render_page_grayscale_jpeg(
        self, page: Any, dpi: int = OCR_RENDER_DPI, jpg_quality: int = OCR_JPEG_QUALITY
    ) -> bytes:
        """Sayfayı ANA THREAD üzerinde 180 DPI Gri Tonlamalı (`fitz.csGRAY`) ve `%85` kalitede
        JPEG baytlarına çevirir (~150-220 KB/sayfa). Siyah-beyaz matbu metin netliğini korurken
        hem RAM şişmesini hem de ağ yükleme darboğazını ortadan kaldırır.
        """
        pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
        try:
            return pix.tobytes("jpeg", jpg_quality=jpg_quality)
        except TypeError:
            from PIL import Image

            img = Image.frombytes("L", (pix.width, pix.height), pix.samples)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=jpg_quality, optimize=True)
            return buf.getvalue()

    def _resolve_ocr_model_and_config(
        self, types_mod: Any, model: str = GEMINI_OCR_MODEL
    ) -> Tuple[str, Any]:
        """Gemini 2.5 Flash / Flash-Lite için birincil (`thinking_budget=0` destekli) ve
        yedek (yalın `temperature=0.0`) yapılandırmayı hazırlar.
        """
        model_name = (model or GEMINI_OCR_MODEL).strip() or GEMINI_OCR_MODEL
        if hasattr(types_mod, "ThinkingConfig"):
            try:
                cfg = types_mod.GenerateContentConfig(
                    system_instruction=MUKABELE_SYSTEM_PROMPT,
                    temperature=0.0,
                    thinking_config=types_mod.ThinkingConfig(thinking_budget=0),
                )
                return model_name, cfg
            except Exception:
                pass
        try:
            cfg = types_mod.GenerateContentConfig(
                system_instruction=MUKABELE_SYSTEM_PROMPT,
                temperature=0.0,
                thinking_config={"thinking_budget": 0},
            )
            return model_name, cfg
        except Exception:
            cfg_plain = types_mod.GenerateContentConfig(
                system_instruction=MUKABELE_SYSTEM_PROMPT,
                temperature=0.0,
            )
            return model_name, cfg_plain

    def _get_checkpoint_dir(self) -> Path:
        """Geçici OCR paket (checkpoint) dosyalarının kaydedileceği klasörü döndürür."""
        storage = getattr(self.quota_guard, "storage", None)
        if storage is not None and getattr(storage, "local_root", None) is not None:
            ckpt_dir = Path(storage.local_root) / "sistem_verisi" / "ocr_checkpoints"
        else:
            ckpt_dir = Path(tempfile.gettempdir()) / "ilmi_kutuphane_ocr_checkpoints"
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        return ckpt_dir

    def _get_checkpoint_paths(
        self, pdf_bytes: bytes, engine_tag: str = ""
    ) -> Tuple[str, Path, Path]:
        """Ana (`""`) veya motor bazlı (`"evren"`, `"gemini"`, `"baseer"`) checkpoint dosya yollarını döndürür."""
        sha_short = hashlib.sha256(pdf_bytes).hexdigest()[:24]
        ckpt_dir = self._get_checkpoint_dir()
        suffix = f"_{engine_tag}" if engine_tag else ""
        return (
            sha_short,
            ckpt_dir / f"ocr_ckpt_{sha_short}{suffix}.json",
            ckpt_dir / f"ocr_partial_{sha_short}{suffix}.md",
        )

    def _load_checkpoint_pages(
        self, pdf_bytes: bytes, engine_tag: str = "", engine_filter: Optional[str] = None
    ) -> Dict[int, Dict[str, Any]]:
        """Checkpoint dosyasındaki geçerli (zaman aşımı olmayan) sayfaları okur.
        `engine_filter`: `"evren"` yalnız EVREN, `"gemini"` Gemini/eski, `"baseer"` Baseer
        okumaları; `None` hepsi.
        """
        _, ckpt_json_path, _ = self._get_checkpoint_paths(pdf_bytes, engine_tag)
        loaded: Dict[int, Dict[str, Any]] = {}
        if not ckpt_json_path.exists():
            return loaded
        try:
            data = json.loads(ckpt_json_path.read_text(encoding="utf-8"))
        except Exception:
            return loaded
        pages_map = data.get("pages", {}) if isinstance(data, dict) else {}
        if not isinstance(pages_map, dict):
            return loaded
        for k_str, val in pages_map.items():
            if not str(k_str).isdigit() or not isinstance(val, dict):
                continue
            md_saved = (val.get("markdown") or "").strip()
            if not md_saved or val.get("timed_out"):
                continue
            engine_name = str(val.get("engine") or "")
            low_engine = engine_name.lower()
            if engine_filter == "evren" and "evren" not in low_engine:
                continue
            if engine_filter == "gemini" and low_engine and "gemini" not in low_engine:
                continue
            if engine_filter == "baseer" and "baseer" not in low_engine:
                continue
            loaded[int(k_str)] = {
                "markdown": md_saved,
                "timed_out": False,
                "engine": engine_name,
            }
        return loaded

    def get_engine_checkpoint_summary(
        self,
        pdf_bytes: bytes,
        start_page: int = 1,
        end_page: Optional[int] = None,
        engine_key: str = "gemini",
    ) -> Dict[str, Any]:
        """Seçilen motor (`gemini`, `gemini_lite`, `evren`, `dual`, `baseer`) için diskte
        hazır sayfa sayısını özetler.
        """
        s_p = max(1, int(start_page or 1))
        e_p = int(end_page) if end_page else 10**7

        def _count(specs: List[Tuple[str, Optional[str]]]) -> int:
            merged: Dict[int, Dict[str, Any]] = {}
            for tag, flt in reversed(specs):
                merged.update(self._load_checkpoint_pages(pdf_bytes, tag, flt))
            return sum(1 for p in merged if s_p <= p <= e_p)

        if engine_key == "evren":
            n_ev = _count(EVREN_FAST_SEED_SPECS)
            return {
                "has_checkpoint": n_ev > 0,
                "saved_pages_in_range": n_ev,
                "detail": f"{n_ev} sayfa (EVREN + önceki kayıt)",
            }
        if engine_key == "dual":
            n_ev = _count(DUAL_EVREN_SEED_SPECS)
            n_gm = _count(DUAL_GEMINI_SEED_SPECS)
            return {
                "has_checkpoint": (n_ev + n_gm) > 0,
                "saved_pages_in_range": min(n_ev, n_gm),
                "detail": f"EVREN {n_ev} · GEMINI {n_gm} sayfa",
            }
        if engine_key == "baseer":
            n_bs = _count(BASEER_SEED_SPECS)
            return {
                "has_checkpoint": n_bs > 0,
                "saved_pages_in_range": n_bs,
                "detail": f"{n_bs} sayfa (Baseer GPU)",
            }
        n_main = _count([("", None)])
        return {
            "has_checkpoint": n_main > 0,
            "saved_pages_in_range": n_main,
            "detail": f"{n_main} sayfa",
        }

    def get_ocr_checkpoint_status(
        self, pdf_bytes: bytes, start_page: int = 1, end_page: Optional[int] = None
    ) -> Dict[str, Any]:
        """Belirtilen PDF ve sayfa aralığı için diskte kayıtlı yarım kalmış OCR ilerlemesini kontrol eder."""
        _, ckpt_json_path, partial_md_path = self._get_checkpoint_paths(pdf_bytes)
        if not ckpt_json_path.exists():
            return {"has_checkpoint": False, "saved_pages_in_range": 0, "checkpoint_path": str(ckpt_json_path)}
        try:
            data = json.loads(ckpt_json_path.read_text(encoding="utf-8"))
            pages_map = data.get("pages", {})
            if not isinstance(pages_map, dict):
                return {"has_checkpoint": False, "saved_pages_in_range": 0, "checkpoint_path": str(ckpt_json_path)}
            s_p = max(1, int(start_page))
            e_p = int(end_page) if end_page is not None else 999999
            valid_saved = sum(
                1
                for k, v in pages_map.items()
                if str(k).isdigit()
                and s_p <= int(k) <= e_p
                and isinstance(v, dict)
                and not v.get("timed_out", False)
                and bool((v.get("markdown") or "").strip())
            )
            return {
                "has_checkpoint": valid_saved > 0,
                "saved_pages_in_range": valid_saved,
                "updated_at": data.get("updated_at", ""),
                "checkpoint_path": str(ckpt_json_path),
                "partial_md_path": str(partial_md_path),
            }
        except Exception:
            return {"has_checkpoint": False, "saved_pages_in_range": 0, "checkpoint_path": str(ckpt_json_path)}

    def clear_ocr_checkpoint(
        self, pdf_bytes: bytes, engine_tags: Optional[Tuple[str, ...]] = None
    ) -> None:
        """Belirtilen PDF için ana ve motor bazlı (EVREN / Gemini / Baseer) checkpoint dosyalarını temizler."""
        tags = engine_tags if engine_tags is not None else ("", "evren", "gemini", "baseer")
        for tag in tags:
            _, ckpt_json_path, partial_md_path = self._get_checkpoint_paths(pdf_bytes, tag)
            for p in (ckpt_json_path, partial_md_path):
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass

    def _save_ocr_checkpoint_atomic(
        self,
        ckpt_json_path: Path,
        partial_md_path: Path,
        filename: str,
        sha_short: str,
        dpi: int,
        pages_dict: Dict[int, Dict[str, Any]],
    ) -> None:
        """Her 10 sayfalık paket tamamlandığında hem JSON checkpoint'i hem sıralı kısmi `.md` dosyasını atomik yazar."""
        serializable_pages = {
            str(p_no): {
                "markdown": info["markdown"],
                "timed_out": bool(info.get("timed_out", False)),
                **({"engine": str(info["engine"])} if info.get("engine") else {}),
            }
            for p_no, info in sorted(pages_dict.items())
        }
        payload = {
            "filename": filename,
            "sha256_prefix": sha_short,
            "dpi": dpi,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "saved_page_count": len(serializable_pages),
            "pages": serializable_pages,
        }
        tmp_json = ckpt_json_path.with_suffix(".json.tmp")
        tmp_json.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp_json, ckpt_json_path)

        # Kısmi Markdown yedeğini de sayfa sırasıyla yaz
        md_blocks = [
            f"<!-- [Sayfa: {p_no}] -->\n\n{info['markdown']}"
            for p_no, info in sorted(pages_dict.items())
        ]
        tmp_md = partial_md_path.with_suffix(".md.tmp")
        tmp_md.write_text("\n\n".join(md_blocks) + "\n", encoding="utf-8")
        os.replace(tmp_md, partial_md_path)

    def convert_scanned_pdf_with_gemini(
        self,
        pdf_bytes: bytes,
        start_page: int = 1,
        end_page: Optional[int] = None,
        filename: str = "",
        dpi: int = OCR_RENDER_DPI,
        max_workers: int = DEFAULT_OCR_MAX_WORKERS,
        chunk_size: int = OCR_BATCH_GROUP_SIZE,
        max_in_flight: int = OCR_BATCH_GROUP_SIZE,
        use_checkpoint: bool = True,
        model: str = GEMINI_OCR_MODEL,
        progress_callback: Optional[Callable[[int, int, int, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """KİLİTLENMEZ (ZERO-DEADLOCK) TIER-1 PARALEL OCR MOTORU:

        1. SIFIR LOCK / SIFIR DEADLOCK:
           - Hiçbir `Condition`, `Semaphore`, iç içe `Lock` veya özel kuyruk içermez.
           - Kalan sayfalar (`pending_pages`) ANA THREAD üzerinde 32'şer sayfalık gruplar halinde
             `fitz` ile 150 DPI Gri-JPEG (`quality=80`) baytlarına çevrilir ve `fitz` hemen kapatılır.
           - Ardından `ThreadPoolExecutor(max_workers=20)` içine `executor.submit` ile gönderilip
             `concurrent.futures.as_completed(futures)` ile tamamlanan her sayfa anında toplanır;
             her 16 sayfada bir (ve her 32'lik grup sonunda) diske checkpoint kaydedilir.
        2. THREAD-SAFE CLIENT & KESİN 45 SN ZAMAN AŞIMI:
           - `threading.local()` ile her worker thread kendi bağımsız
             `genai.Client(api_key=..., http_options={'timeout': 45000})` nesnesini kullanır
             (HTTP/2 `SyncHttpx2Client` paylaşımlı soket kilitlenmesini %100 ortadan kaldırır).
        3. CANLI HATA TEŞHİSİ (HATA YUTMA YOK):
           - Model adı daima `gemini-2.5-flash-lite` olarak kullanılır; `thinking_config` parametresi
             API tarafından reddedilirse yine `gemini-2.5-flash-lite` üzerinde yalın `GenerateContentConfig`
             ile otomatik devam eder.
           - İlk sayfada API anahtarı, yetki, kota veya parametre hatası çıkarsa asla yutulmaz;
             tam hata metni anında fırlatılarak kullanıcıya uyarı kutusunda gösterilir.
        """
        initial_status = self.quota_guard.get_status()
        if initial_status["kilitli"]:
            raise RuntimeError(
                "Cloud OCR kotası kilitli (kalan bakiye $0.50 altında). "
                "Yalnızca 0 kotalı ücretsiz yerel çeviriler yapılabilir."
            )
        if not self.gemini_api_key:
            raise ValueError(
                "Gemini API Anahtarı girilmemiş. Lütfen sol menüdeki 'Sistem ve Bulut Bağlantıları' "
                "bölümünden GEMINI_API_KEY değerini girin."
            )

        model_name = (model or GEMINI_OCR_MODEL).strip() or GEMINI_OCR_MODEL

        from google import genai
        from google.genai import types

        probe_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            total_doc_pages = len(probe_doc)
        finally:
            probe_doc.close()

        s_page = max(1, int(start_page))
        e_page = min(total_doc_pages, int(end_page or total_doc_pages))
        if s_page > e_page:
            raise ValueError("Başlangıç sayfası bitiş sayfasından büyük olamaz.")

        target_page_numbers = list(range(s_page, e_page + 1))
        total_selected = len(target_page_numbers)

        _, primary_cfg = self._resolve_ocr_model_and_config(types, model_name)
        plain_cfg = types.GenerateContentConfig(
            system_instruction=MUKABELE_SYSTEM_PROMPT,
            temperature=0.0,
        )
        # Basit boolean bayrak: thinking_config reddedilirse tüm sonraki çağrılar doğrudan plain_cfg kullanır
        use_plain_cfg_flag = [False]

        # ── CHECKPOINT YÜKLEME ──
        sha_short, ckpt_json_path, partial_md_path = self._get_checkpoint_paths(pdf_bytes)
        completed_pages_map: Dict[int, Dict[str, Any]] = {}
        resumed_count = 0

        if use_checkpoint and ckpt_json_path.exists():
            try:
                ckpt_raw = json.loads(ckpt_json_path.read_text(encoding="utf-8"))
                saved_pages = ckpt_raw.get("pages", {})
                if isinstance(saved_pages, dict):
                    for k_str, val in saved_pages.items():
                        if not str(k_str).isdigit() or not isinstance(val, dict):
                            continue
                        p_int = int(k_str)
                        md_saved = (val.get("markdown") or "").strip()
                        was_timeout = bool(val.get("timed_out", False))
                        if md_saved and not was_timeout:
                            completed_pages_map[p_int] = {
                                "markdown": md_saved,
                                "timed_out": False,
                                **({"engine": str(val["engine"])} if val.get("engine") else {}),
                            }
            except Exception:
                completed_pages_map = {}

        pending_pages: List[int] = []
        for p_no in target_page_numbers:
            if p_no in completed_pages_map:
                resumed_count += 1
            else:
                pending_pages.append(p_no)

        workers = max(
            1,
            min(int(max_workers or DEFAULT_OCR_MAX_WORKERS), 20, max(1, len(pending_pages))),
        )
        group_size = OCR_BATCH_GROUP_SIZE
        save_every = OCR_CHECKPOINT_INTERVAL

        recent_api_latencies: collections.deque[float] = collections.deque(maxlen=20)
        rate_limit_429_count = 0
        timeout_pages_count = 0
        total_in_tokens = 0
        total_candidates_tokens = 0
        total_thoughts_tokens = 0
        unflushed_in_tok = 0
        unflushed_cand_tok = 0
        unflushed_thought_tok = 0
        unflushed_pages_cnt = 0
        total_jpeg_bytes = 0
        rendered_jpeg_samples = 0
        fresh_done_count = 0
        running_cost = 0.0
        stopped_due_to_quota = False
        last_error_text = ""
        initial_remaining = float(initial_status["kalan_usd"])
        lock_threshold = float(initial_status.get("kilit_esigi_usd", 0.50))
        t_ocr_start = time.perf_counter()

        # Her worker thread için bağımsız ve kalıcı 45 saniye timeout'lu `genai.Client`
        thread_local = threading.local()

        def _get_thread_client() -> Any:
            cli = getattr(thread_local, "genai_client", None)
            if cli is None:
                try:
                    cli = genai.Client(
                        api_key=self.gemini_api_key,
                        http_options={
                            "timeout": OCR_HTTP_TIMEOUT_MS,
                            "client_args": {"timeout": OCR_HTTP_TIMEOUT_SEC},
                        },
                    )
                except Exception:
                    cli = genai.Client(
                        api_key=self.gemini_api_key,
                        http_options={"timeout": OCR_HTTP_TIMEOUT_MS},
                    )
                thread_local.genai_client = cli
            return cli

        def _extract_tokens(usage_meta: Any) -> Tuple[int, int, int]:
            if usage_meta is None:
                return 0, 0, 0
            if isinstance(usage_meta, dict):
                return (
                    int(usage_meta.get("prompt_token_count", 0) or 0),
                    int(usage_meta.get("candidates_token_count", 0) or 0),
                    int(usage_meta.get("thoughts_token_count", 0) or 0),
                )
            return (
                int(getattr(usage_meta, "prompt_token_count", 0) or 0),
                int(getattr(usage_meta, "candidates_token_count", 0) or 0),
                int(getattr(usage_meta, "thoughts_token_count", 0) or 0),
            )

        def _ocr_single_page(page_num: int, jpeg_bytes: bytes) -> Dict[str, Any]:
            """Saf `(page_num, jpeg_bytes)` alır, `gemini-2.5-flash-lite` ile çevirir; hatayı asla gizlemez."""
            client = _get_thread_client()
            user_prompt = (
                f"Bu görüntü eserin {page_num}. sayfasıdır (tek bağımsız sayfa). "
                "Sayfadaki ana metni ve çizgi altındaki tüm dipnotları tek bir kelime veya satır bile atlamadan, "
                "özetlemeden, Arapça/Urduca/Osmanlıca noktalı harfleri (پ، چ، ڈ، ڑ، ژ، ٹ، ک، گ، ں، ے، ہ، ھ، ی) "
                "asla bozmadan birebir Markdown formatına aktar. Emin olamadığın silik kelimelerin yanına `[?]` koy. "
                "Ek açıklama, giriş cümlesi veya kod bloğu çiti (```markdown) ekleme."
            )
            parts = [
                types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"),
                user_prompt,
            ]

            last_exc: Optional[Exception] = None
            hit_429 = 0
            for attempt in range(2):
                if attempt > 0:
                    time.sleep(1.5 + random.uniform(0.1, 0.4))
                t0 = time.perf_counter()
                cfg_to_use = plain_cfg if use_plain_cfg_flag[0] else primary_cfg
                try:
                    response = client.models.generate_content(
                        model=model_name,
                        contents=parts,
                        config=cfg_to_use,
                    )
                except Exception as exc:
                    err_str = str(exc)
                    err_low = err_str.lower()
                    # thinking_config parametresi hata verirse yine gemini-2.5-flash-lite ile yalın config'e düş
                    if not use_plain_cfg_flag[0] and (
                        "thinking" in err_low
                        or "invalid_argument" in err_low
                        or "unknown name" in err_low
                        or "400" in err_low
                    ):
                        use_plain_cfg_flag[0] = True
                        try:
                            response = client.models.generate_content(
                                model=model_name,
                                contents=parts,
                                config=plain_cfg,
                            )
                        except Exception as fallback_exc:
                            raise fallback_exc
                    elif any(
                        tok in err_low
                        for tok in ("429", "resource_exhausted", "503", "unavailable", "timed out", "timeout")
                    ):
                        if "429" in err_low or "resource_exhausted" in err_low:
                            hit_429 += 1
                        last_exc = exc
                        if attempt == 0:
                            continue
                        raise
                    else:
                        # Yetki, API anahtarı, 400/401/403/404 veya parametre hatasını anında fırlat!
                        raise

                api_lat = time.perf_counter() - t0
                p_tok, c_tok, t_tok = _extract_tokens(getattr(response, "usage_metadata", None))
                cleaned = (getattr(response, "text", "") or "").strip()
                if cleaned.startswith("```"):
                    cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
                    cleaned = re.sub(r"\n?```$", "", cleaned).strip()

                return {
                    "page_number": page_num,
                    "markdown": cleaned,
                    "prompt_tokens": p_tok,
                    "candidates_tokens": c_tok,
                    "thoughts_tokens": t_tok,
                    "api_latency_sec": api_lat,
                    "jpeg_bytes_len": len(jpeg_bytes),
                    "hit_429": hit_429,
                }

            if last_exc is not None:
                raise last_exc
            raise RuntimeError(f"Sayfa {page_num} için OCR yanıtı alınamadı.")

        def _emit_progress(last_page_no: int, page_cost_val: float) -> None:
            if not progress_callback:
                return
            done_total = resumed_count + fresh_done_count
            elapsed_s = max(0.001, time.perf_counter() - t_ocr_start)
            avg_lat = (
                sum(recent_api_latencies) / len(recent_api_latencies)
                if recent_api_latencies
                else 0.0
            )
            avg_kb = (
                (total_jpeg_bytes / max(1, rendered_jpeg_samples)) / 1024.0
                if rendered_jpeg_samples > 0
                else 0.0
            )
            live_rem = max(0.0, round(initial_remaining - running_cost, 6))
            progress_callback(
                done_total,
                total_selected,
                last_page_no,
                {
                    "cost_usd": page_cost_val,
                    "running_cost_usd": running_cost,
                    "pages_per_sec": round(fresh_done_count / elapsed_s, 2),
                    "avg_api_latency_16_sec": round(avg_lat, 2),
                    "rate_limit_429_count": rate_limit_429_count,
                    "avg_jpeg_kb": round(avg_kb, 1),
                    "resumed_from_checkpoint": resumed_count,
                    "timeout_count": timeout_pages_count,
                    "last_error": last_error_text,
                    "status": {
                        **initial_status,
                        "kalan_usd": live_rem,
                    },
                },
            )

        def _flush_checkpoint_and_quota() -> None:
            nonlocal unflushed_in_tok, unflushed_cand_tok, unflushed_thought_tok, unflushed_pages_cnt
            if use_checkpoint and completed_pages_map:
                self._save_ocr_checkpoint_atomic(
                    ckpt_json_path=ckpt_json_path,
                    partial_md_path=partial_md_path,
                    filename=filename,
                    sha_short=sha_short,
                    dpi=dpi,
                    pages_dict=completed_pages_map,
                )
            if (unflushed_in_tok + unflushed_cand_tok + unflushed_thought_tok) > 0:
                self.quota_guard.record_usage(
                    usage_metadata={
                        "prompt_token_count": unflushed_in_tok,
                        "candidates_token_count": unflushed_cand_tok,
                        "thoughts_token_count": unflushed_thought_tok,
                    },
                    pages_processed=unflushed_pages_cnt,
                    operation="cloud_ocr",
                    note=(
                        f"{filename} (+{unflushed_pages_cnt} sayfa, {dpi} DPI Gri-JPEG q={OCR_JPEG_QUALITY}, "
                        f"{GEMINI_OCR_MODEL}, {workers} kanal)"
                    ),
                )
                unflushed_in_tok = 0
                unflushed_cand_tok = 0
                unflushed_thought_tok = 0
                unflushed_pages_cnt = 0

        def _record_success_result(res_p: Dict[str, Any]) -> None:
            nonlocal total_in_tokens, total_candidates_tokens, total_thoughts_tokens
            nonlocal unflushed_in_tok, unflushed_cand_tok, unflushed_thought_tok, unflushed_pages_cnt
            nonlocal running_cost, fresh_done_count, rate_limit_429_count

            p_no = int(res_p["page_number"])
            md_txt = res_p["markdown"] or f"[Sayfa {p_no} boş metin]"
            p_t = int(res_p["prompt_tokens"])
            c_t = int(res_p["candidates_tokens"])
            th_t = int(res_p["thoughts_tokens"])
            rate_limit_429_count += int(res_p.get("hit_429", 0))

            total_in_tokens += p_t
            total_candidates_tokens += c_t
            total_thoughts_tokens += th_t
            unflushed_in_tok += p_t
            unflushed_cand_tok += c_t
            unflushed_thought_tok += th_t

            p_cost = calculate_gemini_cost_usd(p_t, c_t, th_t)
            running_cost = round(running_cost + p_cost, 6)
            completed_pages_map[p_no] = {
                "markdown": md_txt,
                "timed_out": False,
            }
            recent_api_latencies.append(float(res_p["api_latency_sec"]))
            fresh_done_count += 1
            unflushed_pages_cnt += 1
            _emit_progress(p_no, p_cost)

            if unflushed_pages_cnt >= save_every:
                _flush_checkpoint_and_quota()

        # ── ANA THREAD 32 SAYFALIK GRUP HAZIRLAMA + 20 KANALLI BASİT HAVUZ (`as_completed`) ──
        if pending_pages:
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
            try:
                for group_offset in range(0, len(pending_pages), group_size):
                    if (initial_remaining - running_cost) < lock_threshold:
                        stopped_due_to_quota = True
                        break

                    group_page_nums = pending_pages[group_offset : group_offset + group_size]

                    # 1) ANA THREAD'DE 32 SAYFAYI 150 DPI GRİ-JPEG (quality=80) BAYTLARINA ÇEVİR (`fitz` thread içine girmez!)
                    group_jpegs: List[Tuple[int, bytes]] = []
                    doc_grp = fitz.open(stream=pdf_bytes, filetype="pdf")
                    try:
                        for p_no in group_page_nums:
                            jpg_bytes = self._render_page_grayscale_jpeg(
                                doc_grp[p_no - 1], dpi=dpi, jpg_quality=OCR_JPEG_QUALITY
                            )
                            group_jpegs.append((p_no, jpg_bytes))
                            total_jpeg_bytes += len(jpg_bytes)
                            rendered_jpeg_samples += 1
                    finally:
                        doc_grp.close()

                    # JPEG boyutlarını (`Görsel: ~XX KB`) ilk API yanıtını bile beklemeden hemen arayüze yansıt!
                    _emit_progress(group_page_nums[0], 0.0)

                    # 2) İLK SAYFA CANLI TEŞHİS KONTROLÜ: Henüz hiç yeni sayfa çevrilmediyse ilk sayfayı
                    #    doğrudan test et ki API anahtarı / model / parametre hatası varsa 20 thread boşa
                    #    beklemeden hatanın tam metni 1 saniyede kullanıcıya gösterilsin!
                    remaining_in_group = group_jpegs
                    if fresh_done_count == 0 and group_jpegs:
                        first_pno, first_jpg = group_jpegs[0]
                        probe_fut = executor.submit(_ocr_single_page, first_pno, first_jpg)
                        try:
                            first_res = probe_fut.result(timeout=OCR_HTTP_TIMEOUT_SEC + 10.0)
                        except Exception as first_exc:
                            err_detail = f"{type(first_exc).__name__}: {first_exc}"
                            last_error_text = err_detail
                            _emit_progress(first_pno, 0.0)
                            raise RuntimeError(
                                f"Gemini OCR Başlangıç / API Hatası (Sayfa {first_pno}, Model: {model_name}): {err_detail}"
                            ) from first_exc
                        _record_success_result(first_res)
                        remaining_in_group = group_jpegs[1:]

                    if not remaining_in_group:
                        _flush_checkpoint_and_quota()
                        continue

                    # 3) GRUPTAKİ TÜM SAYFALARI `executor.submit` İLE HAVUZA GÖNDER VE `as_completed` İLE TOPLA
                    future_to_page = {
                        executor.submit(_ocr_single_page, p_no, jpg_b): p_no
                        for p_no, jpg_b in remaining_in_group
                    }

                    for fut in concurrent.futures.as_completed(future_to_page):
                        p_no = future_to_page[fut]
                        try:
                            res_p = fut.result()
                            _record_success_result(res_p)
                        except Exception as exc:
                            err_detail = f"{type(exc).__name__}: {exc}"
                            last_error_text = f"Sayfa {p_no}: {err_detail}"
                            err_low = err_detail.lower()
                            # Yetki / geçersiz anahtar hatasıysa tüm grubu iptal edip kullanıcıya tam hatayı fırlat
                            if any(
                                tok in err_low
                                for tok in (
                                    "api_key_invalid",
                                    "invalid api key",
                                    "permission_denied",
                                    "401",
                                    "403",
                                )
                            ):
                                for other_f in future_to_page:
                                    other_f.cancel()
                                _flush_checkpoint_and_quota()
                                raise RuntimeError(
                                    f"Gemini API Yetki Hatası (Sayfa {p_no}): {err_detail}"
                                ) from exc

                            timeout_pages_count += 1
                            fresh_done_count += 1
                            completed_pages_map[p_no] = {
                                "markdown": f"[Sayfa {p_no} OCR zaman aşımı - tekrar denenecek]",
                                "timed_out": True,
                            }
                            _emit_progress(p_no, 0.0)

                    # Her 32 sayfalık grup sonunda RAM'i temizle ve checkpoint'i kesin kaydet
                    group_jpegs.clear()
                    _flush_checkpoint_and_quota()
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
                _flush_checkpoint_and_quota()

        # Tüm sayfaları orijinal sayfa numarasına göre kesin sırala
        pages = [
            {
                "page_number": p_no,
                "markdown": completed_pages_map[p_no]["markdown"],
            }
            for p_no in sorted(target_page_numbers)
            if p_no in completed_pages_map
        ]

        if (
            use_checkpoint
            and not stopped_due_to_quota
            and timeout_pages_count == 0
            and len(pages) == total_selected
        ):
            self.clear_ocr_checkpoint(pdf_bytes, engine_tags=("",))

        total_out_tokens = total_candidates_tokens + total_thoughts_tokens
        total_cost = calculate_gemini_cost_usd(
            total_in_tokens, total_candidates_tokens, total_thoughts_tokens
        )
        total_elapsed = max(0.001, time.perf_counter() - t_ocr_start)

        return {
            "pages": pages,
            "method": (
                f"{model_name} Tier-1 Paralel OCR "
                f"({dpi} DPI Gri-JPEG q={OCR_JPEG_QUALITY}, {workers} Kanal, Grup={group_size})"
            ),
            "is_cloud_ocr": True,
            "total_cost_usd": total_cost,
            "total_input_tokens": total_in_tokens,
            "total_output_tokens": total_out_tokens,
            "total_thoughts_tokens": total_thoughts_tokens,
            "resumed_from_checkpoint": resumed_count,
            "timeout_pages_count": timeout_pages_count,
            "last_error": last_error_text,
            "elapsed_sec": round(total_elapsed, 2),
            "pages_per_sec": round(fresh_done_count / total_elapsed, 2) if fresh_done_count else 0.0,
            "rate_limit_429_count": rate_limit_429_count,
            "stopped_due_to_quota": stopped_due_to_quota,
            "suspicious_summary": find_suspicious_items(pages),
        }

    # ─────────────────────────────────────────────────────────────────────────
    # EVREN LLM API (KARTSIZ) + ÜCRETSİZ GEMİNİ ANAHTAR HAVUZU OKUYUCULARI
    # ─────────────────────────────────────────────────────────────────────────

    def _thread_cache(self, name: str) -> Dict[str, Any]:
        cache = getattr(self._tls, name, None)
        if cache is None:
            cache = {}
            setattr(self._tls, name, cache)
        return cache

    def _get_evren_client(self, api_key: str) -> Any:
        """Her worker thread'e ve anahtara özel kalıcı OpenAI uyumlu EVREN istemcisi (60 sn timeout)."""
        cache = self._thread_cache("evren_clients")
        client = cache.get(api_key)
        if client is None:
            from openai import OpenAI

            client = OpenAI(
                api_key=api_key,
                base_url=EVREN_API_BASE_URL,
                timeout=EVREN_HTTP_TIMEOUT_SEC,
                max_retries=0,
            )
            cache[api_key] = client
        return client

    def _get_evren_ocr_client(self, api_key: str) -> Any:
        """Her worker thread'e ve anahtara özel kalıcı EVREN OCR HTTP istemcisi."""
        cache = self._thread_cache("evren_ocr_clients")
        client = cache.get(api_key)
        if client is None:
            import httpx

            client = httpx.Client(
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Accept": "application/json",
                },
                timeout=EVREN_HTTP_TIMEOUT_SEC,
            )
            cache[api_key] = client
        return client

    def _get_gemini_pool_client(self, api_key: str) -> Any:
        """Her worker thread'e ve anahtara özel kalıcı 45 sn timeout'lu `genai.Client`."""
        cache = self._thread_cache("gemini_clients")
        client = cache.get(api_key)
        if client is None:
            from google import genai

            client = genai.Client(
                api_key=api_key, http_options={"timeout": OCR_HTTP_TIMEOUT_MS}
            )
            cache[api_key] = client
        return client

    def _get_baseer_client(self, base_url: str) -> Any:
        """Baseer GPU (Colab L4/A100) OpenAI uyumlu ucu için thread-local istemci."""
        cache = self._thread_cache("baseer_clients")
        client = cache.get(base_url)
        if client is None:
            from openai import OpenAI

            client = OpenAI(
                api_key=os.getenv("BASEER_API_KEY", "baseer"),
                base_url=base_url,
                timeout=BASEER_HTTP_TIMEOUT_SEC,
                max_retries=0,
            )
            cache[base_url] = client
        return client

    def _evren_ocr_endpoint_once(
        self, api_key: str, model: str, page_num: int, jpeg_bytes: bytes
    ) -> Dict[str, Any]:
        """`dots-ocr` sayfasını EVREN'in `POST /v1/ocr` ucuyla (base64 JSON) okur."""
        client = self._get_evren_ocr_client(api_key)
        b64_img = base64.b64encode(jpeg_bytes).decode("ascii")
        payload = {
            "model": model,
            "image": f"data:image/jpeg;base64,{b64_img}",
        }

        t0 = time.perf_counter()
        response = client.post(f"{EVREN_API_BASE_URL.rstrip('/')}/ocr", json=payload)
        latency = time.perf_counter() - t0

        if response.status_code >= 400:
            detail = (response.text or "").strip().replace("\n", " ")[:600]
            error = RuntimeError(f"EVREN OCR HTTP {response.status_code}: {detail}")
            error.status_code = response.status_code  # type: ignore[attr-defined]
            raise error

        data: Dict[str, Any] = {}
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                data = parsed
            text: Any = data.get("text")
        except ValueError:
            text = response.text or ""
        if not text and isinstance(data.get("pages"), list):
            text = "\n\n".join(
                str(page.get("text") or "")
                for page in data["pages"]
                if isinstance(page, dict)
            )
        usage = data.get("usage")
        usage_dict = usage if isinstance(usage, dict) else {}
        try:
            _stash_md_for_local_download(_strip_code_fences, locals().get("pdf_path") or locals().get("filename") or "donusen_eser")
        except Exception:
            pass
        return {
            "markdown": _strip_code_fences(str(text or "")),
            "api_latency_sec": latency,
            "prompt_tokens": int(usage_dict.get("prompt_tokens", 0) or 0),
            "candidates_tokens": int(usage_dict.get("completion_tokens", 0) or 0),
        }

    def _evren_ocr_once(
        self, api_key: str, model: str, page_num: int, jpeg_bytes: bytes
    ) -> Dict[str, Any]:
        """Tek bir sayfayı EVREN üzerinde okur.

        `dots-ocr` seçildiğinde OpenAI uyumlu sohbet ucu yerine EVREN dokümanındaki
        `POST /v1/ocr` endpoint'i kullanılır. Diğer modeller `reasoning_effort="none"` ve
        `extra_body={"evren_tools": False}` ile `/v1/chat/completions` üzerinden okunur;
        `reasoning_effort` desteklenmezse otomatik çıkarılır.
        """
        model_name = (model or "").strip()
        if model_name.lower() in EVREN_OCR_ENDPOINT_MODELS:
            return self._evren_ocr_endpoint_once(api_key, model_name, page_num, jpeg_bytes)

        client = self._get_evren_client(api_key)
        b64_img = base64.b64encode(jpeg_bytes).decode("ascii")
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": STRICT_OCR_TRANSCRIBE_PROMPT.format(page=page_num)},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"},
                    },
                ],
            }
        ]
        request: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0.0,
            "extra_body": {"evren_tools": False},
        }
        if not self._evren_reasoning_unsupported:
            request["reasoning_effort"] = "none"

        t0 = time.perf_counter()
        try:
            response = client.chat.completions.create(**request)
        except TypeError:
            # Eski SDK `reasoning_effort` parametresini tanımıyorsa parametresiz devam et
            self._evren_reasoning_unsupported = True
            request.pop("reasoning_effort", None)
            response = client.chat.completions.create(**request)
        except Exception as exc:
            if "reasoning_effort" in request and (
                "reasoning" in str(exc).lower() or classify_api_error(exc) == "param"
            ):
                self._evren_reasoning_unsupported = True
                request.pop("reasoning_effort", None)
                response = client.chat.completions.create(**request)
            else:
                raise
        latency = time.perf_counter() - t0

        text = ""
        try:
            content = response.choices[0].message.content
            if isinstance(content, list):
                text = "".join(
                    str(part.get("text", "") if isinstance(part, dict) else getattr(part, "text", "") or "")
                    for part in content
                )
            else:
                text = str(content or "")
        except Exception:
            text = ""
        usage = getattr(response, "usage", None)
        try:
            _stash_md_for_local_download(_strip_code_fences, locals().get("pdf_path") or locals().get("filename") or "donusen_eser")
        except Exception:
            pass
        return {
            "markdown": _strip_code_fences(text),
            "api_latency_sec": latency,
            "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0,
            "candidates_tokens": int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0,
        }

    def _read_page_with_gemini_pool(
        self,
        page_num: int,
        jpeg_bytes: bytes,
        gemini_pool: ApiKeyPool,
        model: str = GEMINI_OCR_MODEL,
    ) -> Dict[str, Any]:
        """Sayfayı ücretsiz Gemini anahtar havuzuyla (`gemini-2.5-flash-lite` veya Flash-Lite) okur;
        dakikalık limitte anahtarı beklemeye alır, kredi/günlük kota bitince sıradaki anahtara geçer.
        """
        from google.genai import types

        model_name = (model or GEMINI_OCR_MODEL).strip() or GEMINI_OCR_MODEL
        thinking_cfg: Any = None
        try:
            _, thinking_cfg = self._resolve_ocr_model_and_config(types, model_name)
        except Exception:
            thinking_cfg = None
        plain_cfg = types.GenerateContentConfig(
            system_instruction=MUKABELE_SYSTEM_PROMPT,
            temperature=0.0,
        )
        parts = [
            types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"),
            STRICT_OCR_TRANSCRIBE_PROMPT.format(page=page_num),
        ]

        last_detail = ""
        waits = 0
        transient_tries = 0
        for _ in range(40):
            key, wait_s = gemini_pool.acquire()
            if key is None:
                if wait_s < 0 or waits >= 6:
                    break
                waits += 1
                time.sleep(min(wait_s, KEY_COOLDOWN_SEC + 2.0))
                continue

            client = self._get_gemini_pool_client(key)
            cfg = plain_cfg if (self._gemini_plain_cfg or thinking_cfg is None) else thinking_cfg
            t0 = time.perf_counter()
            try:
                response = client.models.generate_content(
                    model=model_name, contents=parts, config=cfg
                )
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                last_detail = detail
                kind = classify_api_error(exc)
                if kind == "param" and cfg is not plain_cfg:
                    self._gemini_plain_cfg = True
                    continue
                if kind in ("exhausted", "auth", "terms"):
                    gemini_pool.mark_exhausted(key, detail)
                    continue
                if kind == "cooldown":
                    gemini_pool.mark_cooldown(key, KEY_COOLDOWN_SEC, detail)
                    continue
                if kind == "transient" and transient_tries < 3:
                    transient_tries += 1
                    time.sleep(1.5 * transient_tries)
                    continue
                raise

            usage = getattr(response, "usage_metadata", None)
            return {
                "page_number": page_num,
                "markdown": _strip_code_fences(getattr(response, "text", "") or ""),
                "api_latency_sec": time.perf_counter() - t0,
                "prompt_tokens": int(getattr(usage, "prompt_token_count", 0) or 0) if usage else 0,
                "candidates_tokens": int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0,
                "jpeg_bytes_len": len(jpeg_bytes),
                "engine": f"Gemini/{model_name}",
                "key_label": f"Gemini {mask_api_key(key)}",
            }

        raise OcrKeysExhaustedError(
            f"Sayfa {page_num}: Gemini anahtar havuzu tükendi veya yanıt vermedi. "
            f"Son hata: {last_detail or '-'} | {gemini_pool.status_summary()}"
        )

    def _read_page_with_evren_failover(
        self,
        page_num: int,
        jpeg_bytes: bytes,
        model: str,
        evren_pool: ApiKeyPool,
        gemini_pool: Optional[ApiKeyPool],
    ) -> Dict[str, Any]:
        """Sayfayı EVREN ile okur. Anahtarın kredisi/limiti biterse sıradaki EVREN anahtarına,
        tüm EVREN anahtarları tükenirse otomatik olarak ücretsiz Gemini havuzuna geçer.
        """
        last_detail = ""
        waits = 0
        transient_tries = 0
        terms_retry: Dict[str, int] = {}
        for _ in range(40):
            key, wait_s = evren_pool.acquire()
            if key is None:
                if wait_s < 0 or waits >= 4:
                    break
                waits += 1
                time.sleep(min(wait_s, KEY_COOLDOWN_SEC + 2.0))
                continue

            accept_evren_terms(key)
            try:
                res = self._evren_ocr_once(key, model, page_num, jpeg_bytes)
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                last_detail = detail
                if is_evren_concurrency_limit_error(detail):
                    # HTTP 429 "Eşzamanlı istek sınırınız doldu": 60 sn soğutma YOK;
                    # anahtarı devre dışı bırakmadan 2 saniye sonra aynı anahtarla tekrar dene.
                    time.sleep(EVREN_CONCURRENCY_429_WAIT_SEC)
                    continue
                kind = classify_api_error(exc)
                if kind == "terms" and terms_retry.get(key, 0) < 1:
                    terms_retry[key] = terms_retry.get(key, 0) + 1
                    forget_evren_terms(key)
                    continue
                if kind in ("exhausted", "auth", "terms"):
                    evren_pool.mark_exhausted(key, detail)
                    continue
                if kind == "cooldown":
                    evren_pool.mark_cooldown(key, KEY_COOLDOWN_SEC, detail)
                    continue
                if kind == "transient" and transient_tries < 3:
                    transient_tries += 1
                    time.sleep(1.5 * transient_tries)
                    continue
                raise

            res.update(
                {
                    "page_number": page_num,
                    "jpeg_bytes_len": len(jpeg_bytes),
                    "engine": f"EVREN/{model}",
                    "key_label": f"EVREN {mask_api_key(key)}",
                }
            )
            self._record_evren_credit(res)
            return res

        if gemini_pool is not None and len(gemini_pool) > 0:
            evren_pool.note_once(
                "evren_to_gemini",
                (
                    "EVREN anahtarları tükendi/limitte → ücretsiz Gemini havuzuna geçildi"
                    + (f" (son EVREN hatası: {last_detail[:160]})" if last_detail else "")
                    if len(evren_pool) > 0
                    else "EVREN anahtarı tanımlı değil → ücretsiz Gemini havuzu kullanılıyor"
                ),
            )
            res = self._read_page_with_gemini_pool(page_num, jpeg_bytes, gemini_pool)
            res["engine"] = "Gemini (EVREN yedeği)"
            res["evren_fallback"] = True
            return res

        raise OcrKeysExhaustedError(
            f"Sayfa {page_num}: Tüm EVREN anahtarları tükendi/kullanılamıyor ve yedek Gemini anahtarı yok. "
            f"Son hata: {last_detail or '-'} | {evren_pool.status_summary()}"
        )

    def _read_page_with_baseer(
        self,
        page_num: int,
        jpeg_bytes: bytes,
        base_url: str,
        model: str = BASEER_DEFAULT_MODEL,
    ) -> Dict[str, Any]:
        """Sayfayı harici OpenAI uyumlu Baseer Ultra GPU (Colab L4/A100) ucuyla okur."""
        if not base_url:
            raise ValueError(
                "Baseer GPU URL tanımlı değil. Sol menüdeki 'Baseer GPU URL' kutusuna "
                "Colab OpenAI uyumlu adresini girin."
            )
        client = self._get_baseer_client(base_url)
        b64_img = base64.b64encode(jpeg_bytes).decode("ascii")
        model_name = (model or BASEER_DEFAULT_MODEL).strip() or BASEER_DEFAULT_MODEL
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": STRICT_OCR_TRANSCRIBE_PROMPT.format(page=page_num)},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"},
                    },
                ],
            }
        ]

        last_exc: Optional[Exception] = None
        transient_tries = 0
        for _ in range(5):
            t0 = time.perf_counter()
            try:
                response = client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    temperature=0.0,
                    max_tokens=8192,
                )
            except Exception as exc:
                last_exc = exc
                detail = f"{type(exc).__name__}: {exc}"
                status = int(getattr(exc, "status_code", 0) or 0)
                if status == 429 or "429" in detail or "eşzamanlı istek" in detail.lower():
                    time.sleep(BASEER_RETRY_429_WAIT_SEC)
                    continue
                if transient_tries < 3 and classify_api_error(exc) == "transient":
                    transient_tries += 1
                    time.sleep(1.5 * transient_tries)
                    continue
                raise
            latency = time.perf_counter() - t0
            text = ""
            try:
                content = response.choices[0].message.content
                if isinstance(content, list):
                    text = "".join(
                        str(part.get("text", "") if isinstance(part, dict) else getattr(part, "text", "") or "")
                        for part in content
                    )
                else:
                    text = str(content or "")
            except Exception:
                text = ""
            usage = getattr(response, "usage", None)
            return {
                "page_number": page_num,
                "markdown": _strip_code_fences(text),
                "api_latency_sec": latency,
                "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0,
                "candidates_tokens": int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0,
                "jpeg_bytes_len": len(jpeg_bytes),
                "engine": f"Baseer/{model_name}",
            }

        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"Sayfa {page_num}: Baseer GPU yanıtı alınamadı.")

    # ─────────────────────────────────────────────────────────────────────────
    # ORTAK ÇOK MOTORLU SAYFA OKUMA HAVUZU (32'li ANA-THREAD JPEG GRUBU + as_completed)
    # ─────────────────────────────────────────────────────────────────────────

    def _run_multi_track_page_ocr(
        self,
        pdf_bytes: bytes,
        start_page: int,
        end_page: Optional[int],
        filename: str,
        tracks: List[Dict[str, Any]],
        dpi: int,
        use_checkpoint: bool,
        progress_callback: Optional[Callable[[int, int, int, Dict[str, Any]], None]],
    ) -> Dict[str, Any]:
        """Bir veya iki motoru (EVREN / Gemini) aynı sayfalar üzerinde paralel çalıştırır.

        - `fitz` yalnızca ana thread'de; sayfalar 32'li gruplarda 150 DPI Gri-JPEG (q=80) üretilir.
        - Her motorun kendi `ThreadPoolExecutor`'ı vardır; tamamlanan sayfalar `as_completed` ile toplanır.
        - Her motorun çıktısı kendi checkpoint önbelleğinde tutulur; var olan sayfalar atlanır.
        - Her 16 yeni sayfada ve her grup sonunda checkpoint diske yazılır.
        """
        probe_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            total_doc_pages = len(probe_doc)
        finally:
            probe_doc.close()

        s_page = max(1, int(start_page or 1))
        e_page = min(total_doc_pages, int(end_page or total_doc_pages))
        if s_page > e_page:
            raise ValueError("Başlangıç sayfası bitiş sayfasından büyük olamaz.")
        target = list(range(s_page, e_page + 1))
        target_set = set(target)
        total_selected = len(target)
        sha_short, _, _ = self._get_checkpoint_paths(pdf_bytes)
        try:
            initial_status = self.quota_guard.get_status()
        except Exception:
            initial_status = {}

        for tr in tracks:
            done: Dict[int, Dict[str, Any]] = {}
            if use_checkpoint:
                # Listede önce gelen önbellek önceliklidir (sonrakiler önce yüklenip üzerine yazılır)
                for tag, flt in reversed(tr["seed_specs"]):
                    for p_no, info in self._load_checkpoint_pages(pdf_bytes, tag, flt).items():
                        if p_no in target_set:
                            done[p_no] = info
            tr.update(
                {
                    "done": done,
                    "resumed": len(done),
                    "pending": [p for p in target if p not in done],
                    "fresh": 0,
                    "unflushed": 0,
                    "timeouts": 0,
                    "consec_err": 0,
                    "fallback_pages": 0,
                    "in_tok": 0,
                    "out_tok": 0,
                    "latencies": collections.deque(maxlen=20),
                }
            )

        union_pending = sorted({p for tr in tracks for p in tr["pending"]})
        stats: Dict[str, Any] = {"jpeg_bytes": 0, "jpeg_count": 0, "last_error": ""}
        t_start = time.perf_counter()

        def _matches_filter(info: Dict[str, Any], flt: Optional[str]) -> bool:
            eng = str(info.get("engine") or "").lower()
            if flt == "evren":
                return "evren" in eng
            if flt == "gemini":
                return (not eng) or ("gemini" in eng)
            if flt == "baseer":
                return "baseer" in eng
            return True

        def _flush(tr: Dict[str, Any]) -> None:
            if use_checkpoint:
                for tag, flt in tr["save_specs"]:
                    subset = {p: i for p, i in tr["done"].items() if _matches_filter(i, flt)}
                    if not subset:
                        continue
                    _, ck_json, ck_md = self._get_checkpoint_paths(pdf_bytes, tag)
                    try:
                        self._save_ocr_checkpoint_atomic(
                            ckpt_json_path=ck_json,
                            partial_md_path=ck_md,
                            filename=filename,
                            sha_short=sha_short,
                            dpi=dpi,
                            pages_dict=subset,
                        )
                    except Exception as exc:
                        stats["last_error"] = (
                            f"Checkpoint yazılamadı ({tag or 'ana'}): {type(exc).__name__}: {exc}"
                        )
            tr["unflushed"] = 0

        def _unique_pools() -> List[ApiKeyPool]:
            pools: List[ApiKeyPool] = []
            for tr in tracks:
                for pool in tr.get("pools", ()):
                    if all(pool is not existing for existing in pools):
                        pools.append(pool)
            return pools

        def _collect_events() -> List[str]:
            events: List[str] = []
            for pool in _unique_pools():
                events.extend(pool.events_snapshot())
            return events

        def _emit(last_page_no: int) -> None:
            if not progress_callback:
                return
            elapsed = max(0.001, time.perf_counter() - t_start)
            fresh_total = sum(tr["fresh"] for tr in tracks)
            lat_all = [x for tr in tracks for x in tr["latencies"]]
            done_all = sum(1 for p in target if all(p in tr["done"] for tr in tracks))
            progress_callback(
                done_all,
                total_selected,
                last_page_no,
                {
                    "cost_usd": 0.0,
                    "running_cost_usd": 0.0,
                    "is_free_engine": True,
                    "pages_per_sec": round(fresh_total / max(1, len(tracks)) / elapsed, 2),
                    "avg_api_latency_16_sec": round(sum(lat_all) / len(lat_all), 2) if lat_all else 0.0,
                    "rate_limit_429_count": sum(p.cooldown_count for p in _unique_pools()),
                    "avg_jpeg_kb": round(
                        (stats["jpeg_bytes"] / max(1, stats["jpeg_count"])) / 1024.0, 1
                    )
                    if stats["jpeg_count"]
                    else 0.0,
                    "resumed_from_checkpoint": min(tr["resumed"] for tr in tracks),
                    "timeout_count": sum(tr["timeouts"] for tr in tracks),
                    "last_error": stats["last_error"],
                    "engine_events": _collect_events()[-6:],
                    "track_status": {
                        tr["tag"]: {
                            "label": tr["label"],
                            "done": len(tr["done"]),
                            "total": total_selected,
                            "fallback": tr["fallback_pages"],
                        }
                        for tr in tracks
                    },
                    "status": initial_status,
                },
            )

        def _record(tr: Dict[str, Any], res: Dict[str, Any]) -> None:
            p_no = int(res["page_number"])
            md_txt = (res.get("markdown") or "").strip() or f"[Sayfa {p_no} boş metin]"
            tr["done"][p_no] = {
                "markdown": md_txt,
                "timed_out": False,
                "engine": str(res.get("engine") or tr["label"]),
            }
            tr["fresh"] += 1
            tr["unflushed"] += 1
            tr["consec_err"] = 0
            tr["latencies"].append(float(res.get("api_latency_sec", 0.0) or 0.0))
            tr["in_tok"] += int(res.get("prompt_tokens", 0) or 0)
            tr["out_tok"] += int(res.get("candidates_tokens", 0) or 0)
            if res.get("evren_fallback"):
                tr["fallback_pages"] += 1
            _emit(p_no)
            if tr["unflushed"] >= OCR_CHECKPOINT_INTERVAL:
                _flush(tr)

        if progress_callback and any(tr["resumed"] for tr in tracks):
            _emit(target[0])

        executors: Dict[str, concurrent.futures.ThreadPoolExecutor] = {
            tr["tag"]: concurrent.futures.ThreadPoolExecutor(
                max_workers=max(1, min(int(tr.get("workers") or 1), 32))
            )
            for tr in tracks
            if tr["pending"]
        }
        try:
            probe_pending = True
            for group_offset in range(0, len(union_pending), OCR_BATCH_GROUP_SIZE):
                group = union_pending[group_offset : group_offset + OCR_BATCH_GROUP_SIZE]

                # 1) ANA THREAD: 32 sayfayı 150 DPI Gri-JPEG (q=80) baytlarına çevir (`fitz` thread'e girmez)
                jpegs: Dict[int, bytes] = {}
                doc_grp = fitz.open(stream=pdf_bytes, filetype="pdf")
                try:
                    for p_no in group:
                        jpg_bytes = self._render_page_grayscale_jpeg(
                            doc_grp[p_no - 1], dpi=dpi, jpg_quality=OCR_JPEG_QUALITY
                        )
                        jpegs[p_no] = jpg_bytes
                        stats["jpeg_bytes"] += len(jpg_bytes)
                        stats["jpeg_count"] += 1
                finally:
                    doc_grp.close()
                _emit(group[0])

                # 2) CANLI TEŞHİS: Her motorun ilk yeni sayfası önce tek başına denenir; API/parametre
                #    hatası varsa tam metniyle anında kullanıcıya gösterilir.
                if probe_pending:
                    probe_pending = False
                    probes: List[Tuple[Dict[str, Any], int, concurrent.futures.Future[Dict[str, Any]]]] = []
                    for tr in tracks:
                        cand = next((p for p in group if p not in tr["done"]), None)
                        if cand is not None and tr["tag"] in executors:
                            probes.append(
                                (tr, cand, executors[tr["tag"]].submit(tr["reader"], cand, jpegs[cand]))
                            )
                    for tr, cand, probe_fut in probes:
                        try:
                            probe_res = probe_fut.result(timeout=OCR_PROBE_TIMEOUT_SEC)
                        except concurrent.futures.TimeoutError as exc:
                            stats["last_error"] = (
                                f"{tr['label']} ilk sayfa (s.{cand}) {OCR_PROBE_TIMEOUT_SEC:.0f} sn içinde yanıt vermedi."
                            )
                            _emit(cand)
                            raise RuntimeError(
                                f"{tr['label']} OCR ilk sayfa (s.{cand}) {OCR_PROBE_TIMEOUT_SEC:.0f} sn içinde yanıt vermedi. "
                                "Ağ bağlantısını ve API anahtarlarını kontrol edin."
                            ) from exc
                        except Exception as exc:
                            detail = f"{type(exc).__name__}: {exc}"
                            stats["last_error"] = detail
                            _emit(cand)
                            raise RuntimeError(
                                f"{tr['label']} OCR Başlangıç / API Hatası (Sayfa {cand}, Model: {tr['model_label']}): {detail}"
                            ) from exc
                        _record(tr, probe_res)

                # 3) Gruptaki kalan sayfaları her motorun kendi havuzuna gönder ve `as_completed` ile topla
                fut_map: Dict[concurrent.futures.Future[Dict[str, Any]], Tuple[Dict[str, Any], int]] = {}
                for tr in tracks:
                    if tr["tag"] not in executors:
                        continue
                    for p_no in group:
                        if p_no not in tr["done"]:
                            fut = executors[tr["tag"]].submit(tr["reader"], p_no, jpegs[p_no])
                            fut_map[fut] = (tr, p_no)

                for fut in concurrent.futures.as_completed(fut_map):
                    tr, p_no = fut_map[fut]
                    try:
                        res = fut.result()
                    except OcrKeysExhaustedError as exc:
                        stats["last_error"] = str(exc)
                        for other in fut_map:
                            other.cancel()
                        _emit(p_no)
                        raise
                    except Exception as exc:
                        detail = f"{type(exc).__name__}: {exc}"
                        stats["last_error"] = f"{tr['label']} s.{p_no}: {detail}"
                        tr["timeouts"] += 1
                        tr["consec_err"] += 1
                        tr["done"][p_no] = {
                            "markdown": f"[Sayfa {p_no} OCR hatası - tekrar denenecek]",
                            "timed_out": True,
                            "engine": tr["label"],
                        }
                        _emit(p_no)
                        if tr["consec_err"] >= OCR_MAX_CONSECUTIVE_PAGE_ERRORS:
                            for other in fut_map:
                                other.cancel()
                            raise RuntimeError(
                                f"{tr['label']} motorunda art arda {tr['consec_err']} sayfa hata verdi; işlem durduruldu. "
                                f"Son hata (s.{p_no}): {detail}"
                            ) from exc
                        continue
                    _record(tr, res)

                jpegs.clear()
                for tr in tracks:
                    if tr["unflushed"]:
                        _flush(tr)
        finally:
            for ex in executors.values():
                ex.shutdown(wait=False, cancel_futures=True)
            for tr in tracks:
                if tr["unflushed"]:
                    _flush(tr)

        return {
            "tracks": tracks,
            "target": target,
            "stats": stats,
            "events": _collect_events(),
            "elapsed_sec": round(max(0.001, time.perf_counter() - t_start), 2),
            "cooldown_count": sum(p.cooldown_count for p in _unique_pools()),
        }

    def convert_scanned_pdf_with_evren(
        self,
        pdf_bytes: bytes,
        start_page: int = 1,
        end_page: Optional[int] = None,
        filename: str = "",
        model: str = EVREN_DEFAULT_MODEL,
        max_workers: int = EVREN_DEFAULT_WORKERS,
        dpi: int = OCR_RENDER_DPI,
        use_checkpoint: bool = True,
        progress_callback: Optional[Callable[[int, int, int, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """🚀 EVREN Hızlı Paralel OCR (`dots-ocr` / `deepseek-v4.1-flash` — kartsız).

        8-10 paralel kanal, 150 DPI Gri-JPEG. Mevcut ana checkpoint'teki (ör. 104 sayfa) okumalar
        korunur ve kaldığı sayfadan devam edilir; yeni sayfalar hem ana hem EVREN önbelleğine yazılır.
        EVREN anahtarları tükenirse sayfalar otomatik olarak ücretsiz Gemini havuzuyla okunur.
        """
        if not self.evren_api_keys and not self.gemini_api_keys:
            raise ValueError(
                "EVREN OCR için sol menüdeki 'API & Bütçe' sekmesine en az bir EVREN (veya yedek Gemini) anahtarı girin."
            )
        model_name = (model or EVREN_DEFAULT_MODEL).strip() or EVREN_DEFAULT_MODEL
        workers = max(1, min(int(max_workers or EVREN_DEFAULT_WORKERS), 32))
        evren_pool = ApiKeyPool(self.evren_api_keys, "EVREN")
        gemini_pool = ApiKeyPool(self.gemini_api_keys, "Gemini")

        def _reader(p_no: int, jpg: bytes) -> Dict[str, Any]:
            return self._read_page_with_evren_failover(p_no, jpg, model_name, evren_pool, gemini_pool)

        run = self._run_multi_track_page_ocr(
            pdf_bytes=pdf_bytes,
            start_page=start_page,
            end_page=end_page,
            filename=filename,
            tracks=[
                {
                    "tag": "evren",
                    "label": "EVREN",
                    "model_label": f"{model_name} (yedek: {GEMINI_OCR_MODEL})",
                    "reader": _reader,
                    "workers": workers,
                    "seed_specs": EVREN_FAST_SEED_SPECS,
                    "save_specs": EVREN_FAST_SAVE_SPECS,
                    "pools": (evren_pool, gemini_pool),
                }
            ],
            dpi=dpi,
            use_checkpoint=use_checkpoint,
            progress_callback=progress_callback,
        )
        tr = run["tracks"][0]
        pages = [
            {"page_number": p_no, "markdown": tr["done"][p_no]["markdown"]}
            for p_no in run["target"]
            if p_no in tr["done"]
        ]
        fallback_note = f", Gemini yedeği: {tr['fallback_pages']} sayfa" if tr["fallback_pages"] else ""
        return {
            "pages": pages,
            "method": (
                f"EVREN {model_name} Paralel OCR ({dpi} DPI Gri-JPEG q={OCR_JPEG_QUALITY}, "
                f"{workers} Kanal{fallback_note})"
            ),
            "is_cloud_ocr": True,
            "total_cost_usd": 0.0,
            "total_input_tokens": tr["in_tok"],
            "total_output_tokens": tr["out_tok"],
            "resumed_from_checkpoint": tr["resumed"],
            "timeout_pages_count": tr["timeouts"],
            "evren_fallback_pages": tr["fallback_pages"],
            "key_events": run["events"],
            "last_error": run["stats"]["last_error"],
            "elapsed_sec": run["elapsed_sec"],
            "pages_per_sec": round(tr["fresh"] / run["elapsed_sec"], 2) if tr["fresh"] else 0.0,
            "rate_limit_429_count": run["cooldown_count"],
            "stopped_due_to_quota": False,
            "suspicious_summary": find_suspicious_items(pages),
        }

    def convert_scanned_pdf_with_baseer(
        self,
        pdf_bytes: bytes,
        start_page: int = 1,
        end_page: Optional[int] = None,
        filename: str = "",
        base_url: Optional[str] = None,
        model: str = BASEER_DEFAULT_MODEL,
        max_workers: int = BASEER_DEFAULT_WORKERS,
        dpi: int = OCR_RENDER_DPI,
        use_checkpoint: bool = True,
        progress_callback: Optional[Callable[[int, int, int, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """🚀 Baseer Ultra GPU OCR (Colab L4/A100 - 32 Kanal).

        Harici OpenAI uyumlu URL üzerinden çalışır. Paralel kanal sayısı 1-32 arasıdır;
        varsayılan 20 kanaldır. Sayfalar 150 DPI Gri-JPEG olarak Baseer uç noktasına
        gönderilir ve checkpoint `_baseer` etiketiyle ayrı tutulur.
        """
        base_url = normalize_baseer_url(base_url if base_url else self.baseer_gpu_url)
        if not base_url:
            raise ValueError(
                "Baseer Ultra GPU OCR için sol menüdeki 'Baseer GPU URL' kutusuna "
                "Colab L4/A100 OpenAI uyumlu adresini girin."
            )
        model_name = (model or BASEER_DEFAULT_MODEL).strip() or BASEER_DEFAULT_MODEL
        workers = max(1, min(int(max_workers or BASEER_DEFAULT_WORKERS), BASEER_MAX_WORKERS))

        def _reader(p_no: int, jpg: bytes) -> Dict[str, Any]:
            return self._read_page_with_baseer(p_no, jpg, base_url, model_name)

        run = self._run_multi_track_page_ocr(
            pdf_bytes=pdf_bytes,
            start_page=start_page,
            end_page=end_page,
            filename=filename,
            tracks=[
                {
                    "tag": "baseer",
                    "label": "BASEER",
                    "model_label": model_name,
                    "reader": _reader,
                    "workers": workers,
                    "seed_specs": BASEER_SEED_SPECS,
                    "save_specs": BASEER_SAVE_SPECS,
                    "pools": (),
                }
            ],
            dpi=dpi,
            use_checkpoint=use_checkpoint,
            progress_callback=progress_callback,
        )
        tr = run["tracks"][0]
        pages = [
            {"page_number": p_no, "markdown": tr["done"][p_no]["markdown"]}
            for p_no in run["target"]
            if p_no in tr["done"]
        ]
        return {
            "pages": pages,
            "method": (
                f"Baseer Ultra GPU OCR ({model_name}, Colab L4/A100, "
                f"{workers} Kanal, {dpi} DPI Gri-JPEG q={OCR_JPEG_QUALITY})"
            ),
            "is_cloud_ocr": True,
            "total_cost_usd": 0.0,
            "total_input_tokens": tr["in_tok"],
            "total_output_tokens": tr["out_tok"],
            "resumed_from_checkpoint": tr["resumed"],
            "timeout_pages_count": tr["timeouts"],
            "key_events": run["events"],
            "last_error": run["stats"]["last_error"],
            "elapsed_sec": run["elapsed_sec"],
            "pages_per_sec": round(tr["fresh"] / run["elapsed_sec"], 2) if tr["fresh"] else 0.0,
            "rate_limit_429_count": run["cooldown_count"],
            "stopped_due_to_quota": False,
            "suspicious_summary": find_suspicious_items(pages),
        }

    def convert_scanned_pdf_dual(
        self,
        pdf_bytes: bytes,
        start_page: int = 1,
        end_page: Optional[int] = None,
        filename: str = "",
        evren_model: str = EVREN_DEFAULT_MODEL,
        evren_workers: int = EVREN_DEFAULT_WORKERS,
        gemini_workers: int = DUAL_GEMINI_FREE_WORKERS,
        gemini_model: str = GEMINI_OCR_MODEL,
        dpi: int = OCR_RENDER_DPI,
        use_checkpoint: bool = True,
        progress_callback: Optional[Callable[[int, int, int, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """⚖️ Çift Motorlu Mukabele: EVREN ve ücretsiz Gemini (`gemini-2.5-flash-lite`) aynı sayfaları paralel okur.

        Her motorun çıktısı ayrı önbellekte (`_evren` / `_gemini`) tutulur ve var olan sayfalar atlanır.
        Sonuçta her sayfa için Arapça fark raporu çıkarılır; gerçek kelime ayrılıkları
        `⟦EVREN: … | GEMINI: …⟧` ile işaretlenmiş birleşik metin döndürülür.
        """
        if not self.evren_api_keys:
            raise ValueError("Çift motorlu mukabele için en az bir EVREN API anahtarı gerekir.")
        if not self.gemini_api_keys:
            raise ValueError("Çift motorlu mukabele için en az bir (ücretsiz) Gemini API anahtarı gerekir.")

        model_name = (evren_model or EVREN_DEFAULT_MODEL).strip() or EVREN_DEFAULT_MODEL
        gemini_model_name = (gemini_model or GEMINI_OCR_MODEL).strip() or GEMINI_OCR_MODEL
        ev_workers = max(1, min(int(evren_workers or EVREN_DEFAULT_WORKERS), 32))
        gm_workers = max(1, min(int(gemini_workers or DUAL_GEMINI_FREE_WORKERS), 32))
        evren_pool = ApiKeyPool(self.evren_api_keys, "EVREN")
        gemini_pool = ApiKeyPool(self.gemini_api_keys, "Gemini")

        def _evren_reader(p_no: int, jpg: bytes) -> Dict[str, Any]:
            return self._read_page_with_evren_failover(p_no, jpg, model_name, evren_pool, gemini_pool)

        def _gemini_reader(p_no: int, jpg: bytes) -> Dict[str, Any]:
            return self._read_page_with_gemini_pool(p_no, jpg, gemini_pool, gemini_model_name)

        run = self._run_multi_track_page_ocr(
            pdf_bytes=pdf_bytes,
            start_page=start_page,
            end_page=end_page,
            filename=filename,
            tracks=[
                {
                    "tag": "evren",
                    "label": "EVREN",
                    "model_label": model_name,
                    "reader": _evren_reader,
                    "workers": ev_workers,
                    "seed_specs": DUAL_EVREN_SEED_SPECS,
                    "save_specs": [("evren", None)],
                    "pools": (evren_pool, gemini_pool),
                },
                {
                    "tag": "gemini",
                    "label": "GEMINI",
                    "model_label": gemini_model_name,
                    "reader": _gemini_reader,
                    "workers": gm_workers,
                    "seed_specs": DUAL_GEMINI_SEED_SPECS,
                    "save_specs": [("gemini", None)],
                    "pools": (gemini_pool,),
                },
            ],
            dpi=dpi,
            use_checkpoint=use_checkpoint,
            progress_callback=progress_callback,
        )

        ev_track, gm_track = run["tracks"][0], run["tracks"][1]
        pages: List[Dict[str, Any]] = []
        dual_ocr: Dict[str, Dict[str, Any]] = {}
        conflict_pages: List[int] = []
        total_conflicts = 0
        tashkeel_total = 0
        tatweel_total = 0
        punctuation_total = 0
        compared_pages = 0

        for p_no in run["target"]:
            e_info = ev_track["done"].get(p_no)
            g_info = gm_track["done"].get(p_no)
            e_txt = e_info["markdown"] if (e_info and not e_info.get("timed_out")) else ""
            g_txt = g_info["markdown"] if (g_info and not g_info.get("timed_out")) else ""
            cmp_res: Optional[Dict[str, Any]] = None
            single_source = ""
            if e_txt and g_txt:
                cmp_res = compare_arabic_ocr_texts(e_txt, g_txt)
                compared_pages += 1
                merged_txt = cmp_res["merged_text"] if cmp_res["conflict_count"] else e_txt
            elif e_txt:
                merged_txt, single_source = e_txt, "evren"
            elif g_txt:
                merged_txt, single_source = g_txt, "gemini"
            else:
                merged_txt = (
                    (e_info or {}).get("markdown")
                    or (g_info or {}).get("markdown")
                    or f"[Sayfa {p_no} OCR hatası - tekrar denenecek]"
                )
            if (e_info or g_info) is None:
                continue

            pages.append({"page_number": p_no, "markdown": merged_txt})
            conflict_cnt = int(cmp_res["conflict_count"]) if cmp_res else 0
            if conflict_cnt:
                conflict_pages.append(p_no)
                total_conflicts += conflict_cnt
            if cmp_res:
                tashkeel_total += int(cmp_res["tashkeel_only_diffs"])
                tatweel_total += int(cmp_res["tatweel_only_diffs"])
                punctuation_total += int(cmp_res["punctuation_only_diffs"])
            dual_ocr[str(p_no)] = {
                "evren": (e_info or {}).get("markdown", ""),
                "gemini": (g_info or {}).get("markdown", ""),
                "evren_engine": (e_info or {}).get("engine", ""),
                "gemini_engine": (g_info or {}).get("engine", ""),
                "conflict_count": conflict_cnt,
                "similarity": cmp_res["similarity"] if cmp_res else None,
                "tashkeel_only_diffs": int(cmp_res["tashkeel_only_diffs"]) if cmp_res else 0,
                "tatweel_only_diffs": int(cmp_res["tatweel_only_diffs"]) if cmp_res else 0,
                "punctuation_only_diffs": int(cmp_res["punctuation_only_diffs"]) if cmp_res else 0,
                "single_source": single_source,
            }

    def convert_scanned_pdf_with_cloud_turbo(
        self,
        pdf_bytes: bytes,
        start_page: int = 1,
        end_page=None,
        filename: str = "",
        dpi: int = 150,
        max_workers: int = 20,
        chunk_size: int = 32,
        use_checkpoint: bool = True,
        model: str = "gemini-2.5-flash-lite",
        progress_callback=None,
        **kwargs,
    ):
        import os, time, threading, concurrent.futures
        from collections.abc import Mapping
        import fitz
        from google import genai
        from google.genai import types

        import json
        from google.oauth2 import service_account

        sa_raw = os.environ.get("GCP_SERVICE_ACCOUNT_JSON", "").strip()
        gcp_location = os.environ.get("GCP_LOCATION", "global").strip()
        sa_dict = None
        if not sa_raw:
            try:
                import streamlit as st
                if "GCP_SERVICE_ACCOUNT_JSON" in st.secrets:
                    val = st.secrets["GCP_SERVICE_ACCOUNT_JSON"]
                    sa_dict = dict(val) if isinstance(val, Mapping) else json.loads(str(val))
                elif "gcp_service_account" in st.secrets:
                    sa_dict = dict(st.secrets["gcp_service_account"])
                else:
                    for v in st.secrets.values():
                        if isinstance(v, Mapping) and "GCP_SERVICE_ACCOUNT_JSON" in v:
                            sa_dict = json.loads(str(v["GCP_SERVICE_ACCOUNT_JSON"]))
                            break
            except Exception as e:
                raise RuntimeError(f"GCP_SERVICE_ACCOUNT_JSON okunamadi: {e}")
        else:
            sa_dict = json.loads(sa_raw)

        if not sa_dict:
            raise RuntimeError("Streamlit Secrets icinde GCP_SERVICE_ACCOUNT_JSON bulunamadi! Lutfen Service Account JSON ekleyin.")

        project_id = sa_dict.get("project_id")
        if "private_key" in sa_dict and isinstance(sa_dict["private_key"], str):
            sa_dict["private_key"] = sa_dict["private_key"].replace("\n", chr(10))
        creds = service_account.Credentials.from_service_account_info(
            sa_dict,
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )

        tls = threading.local()
        def _get_vertex_client():
            c = getattr(tls, "client", None)
            if c is None:
                c = genai.Client(
                    vertexai=True,
                    project=project_id,
                    location=gcp_location,
                    credentials=creds,
                    http_options={"timeout": 90000},
                )
                tls.client = c
            return c

        def _ocr_single(pno: int, img_bytes: bytes):
            t0 = time.time()
            last_err = None
            for attempt in range(4):
                try:
                    client = _get_vertex_client()
                    import os as _os
                    _tier = _os.environ.get('CLOUD_OCR_TIER', 'fast').strip().lower()
                    _candidates = ['gemini-2.5-pro', 'gemini-3.1-pro-preview', 'gemini-4-carbon'] if _tier == 'pro' else ['gemini-2.5-flash-lite', 'gemini-2.0-flash-lite', 'gemini-2.5-flash']
                    resp = None
                    for _m_idx, _cand_model in enumerate(_candidates):
                        try:
                            resp = client.models.generate_content(
                                model=_cand_model,
                                contents=[
                                    types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"),
                                    prompt_text,
                                ],
                                config=types.GenerateContentConfig(temperature=0.1, thinking_config=({'thinking_budget': 0} if ('2.5' in _cand_model or 'lite' in _cand_model) else {'thinking_level': 'LOW'})),
                            )
                            break
                        except Exception as _me:
                            if _m_idx < len(_candidates) - 1 and any(k in str(_me) for k in ('404', 'NOT_FOUND', 'THINKING', 'BUDGET', 'INVALID_ARGUMENT', '400')):
                                continue
                            raise

                    txt = (resp.text or "").strip()
                    um = getattr(resp, "usage_metadata", None)
                    in_tok = int(getattr(um, "prompt_token_count", 0) or 1200)
                    out_tok = int((getattr(um, "candidates_token_count", 0) or max(1, len(txt) // 3)) + (getattr(um, "thoughts_token_count", 0) or 0))
                    return pno, txt, in_tok, out_tok, time.time() - t0, 0
                except Exception as exc:
                    last_err = exc
                    if "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                        if "ai.studio" in str(exc).lower():
                            raise
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    if attempt < 2:
                        time.sleep(1.0)
                        continue
                    raise
            raise last_err

        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        total_pages = len(doc)
        start_page = max(1, int(start_page or 1))
        end_page = min(total_pages, int(end_page)) if end_page else total_pages
        if start_page > end_page:
            doc.close()
            return ""

        prompt_text = (
            "Bu taranmis Arapca/Osmanlica kitap sayfasini eksiksiz, harekeleri ve dipnotlari "
            "koruyarak temiz Markdown metnine cevir. Yorum ekleme, sadece sayfa metnini ver."
        )
        results = {}
        done_count = 0
        total_in, total_out, rate_waits = 0, 0, 0
        total_doc_pages = len(doc)
        t_start = time.time()

        # _WALLET_HARD_STOP_CHECK_
        try:
            from modules import cloud_wallet as _cw_guard
            _ok_s, _rem_n, _fl_n = _cw_guard.check_can_spend()
            if not _ok_s:
                raise RuntimeError(f"GÜVENLİK ŞALTERİ: Tahmini bakiye (${_rem_n:.2f}) sınırın (${_fl_n:.2f}) altına indiği için Cloud OCR durduruldu!")
        except RuntimeError:
            raise
        except Exception:
            pass
        pages_to_run = list(range(start_page, end_page + 1))
        _fast_workers = max(int(max_workers), 32)
        with concurrent.futures.ThreadPoolExecutor(max_workers=_fast_workers) as ex:
            futs = {}
            _p_iter = iter(pages_to_run)
            def _feed_next():
                while len(futs) < (_fast_workers * 2):
                    _np = next(_p_iter, None)
                    if _np is None:
                        break
                    _pg = doc[_np - 1]
                    _px = _pg.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
                    _jb = _px.tobytes("jpeg", jpg_quality=78)
                    _px = None
                    futs[ex.submit(_ocr_single, _np, _jb)] = (_np, len(_jb))
            _feed_next()
            while futs:
                _done_s, _ = concurrent.futures.wait(list(futs.keys()), return_when=concurrent.futures.FIRST_COMPLETED)
                for fut in _done_s:
                    pno, img_len = futs.pop(fut)
                    _feed_next()
                    pno, txt, in_tok, out_tok, dt, rw = fut.result()
                    results[pno] = txt
                    done_count += 1
                    total_in += in_tok
                    total_out += out_tok
                    rate_waits += rw
                    try:
                        from modules import quota_guard
                        if hasattr(quota_guard, "record_usage"):
                            quota_guard.record_usage(in_tok, out_tok, pages=1)
                    except Exception:
                        pass
                    if progress_callback:
                        cost_usd = (total_in * 0.10 + total_out * 0.40) / 1_000_000
                        elapsed = max(0.01, time.time() - t_start)
                        info = {
                            "page": pno,
                            "last_page": pno,
                            "image_kb": round(img_len / 1024, 1),
                            "img_kb": round(img_len / 1024, 1),
                            "cost_usd": cost_usd,
                            "session_cost_usd": cost_usd,
                            "pages_per_sec": round(done_count / elapsed, 2),
                            "avg_latency": round(dt, 2),
                            "rate_limit_count": rate_waits,
                        }
                        try:
                            progress_callback(done_count, len(pages_to_run), pno, info)
                        except TypeError:
                            try:
                                progress_callback(done_count, len(pages_to_run), info)
                            except Exception:
                                pass

        doc.close()
        nl = chr(10)
        ordered_pages = [f"<!-- Sayfa {p} -->" + nl + nl + str(results.get(p, "")) for p in pages_to_run]
        full_md = (nl + nl + "---" + nl + nl).join(ordered_pages)
        cost_usd = (total_in * 0.10 + total_out * 0.40) / 1_000_000
        try:
            _stash_md_for_local_download(full_md, locals().get("pdf_path") or locals().get("filename") or "donusen_eser")
        except Exception:
            pass
        return {
            "markdown": full_md,
            "text": full_md,
            "content": full_md,
            "pages_processed": done_count,
            "page_count": done_count,
            "total_pages": total_doc_pages,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "cost_usd": cost_usd,
            "engine": "cloud_turbo",
            "model": model,
            "success": True,
        }


