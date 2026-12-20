"""EVREN (``dots-ocr``) tabanlı PDF / görsel / belge → Markdown dönüştürücü.

Bu modül bilinçli olarak **yalnızca** EVREN API hattını kullanır:

* OCR motoru: ``dots-ocr`` (EVREN, OpenAI uyumlu ücretsiz uç)
* PDF render: PyMuPDF + 220 DPI + Gri tonlama + JPEG ``quality=88``
* Kalite koruma katmanları:
  1. 220 DPI gri-JPEG render
  2. Nokta döngüsü tespiti ve sayfayı ortadan ikiye bölerek yeniden okuma
  3. Mükerrer blok / dipnot rumuzu döngüsü temizliği
  4. ``رحمه الله`` / ``رضي الله عنه`` salavat hatası düzeltici

Vertex AI, Gemini OCR, Baseer GPU, Google Drive, bulut cüzdanı veya başka bir
OCR motoru bu modülde **yoktur**. Gemini yalnızca ``gemini_namer.py`` içinde,
dönüşüm bittikten sonra kitap künyesi ve dosya adı üretmek için kullanılır.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import io
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import pymupdf as fitz  # PyMuPDF (yeni paket adı)
except ImportError:  # pragma: no cover - eski PyMuPDF sürümleri
    import fitz  # type: ignore[no-redef]
import httpx
from PIL import Image, ImageOps

# ─────────────────────────────────────────────────────────────────────────────
# SABİTLER
# ─────────────────────────────────────────────────────────────────────────────

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OCR_CACHE_DB_PATH = Path(
    os.getenv("OCR_CACHE_DB_PATH", str(PROJECT_ROOT / "ocr_cache.db"))
)
OCR_CACHE_PATH = OCR_CACHE_DB_PATH

EVREN_API_BASE_URL = os.getenv(
    "EVREN_API_BASE_URL", "https://evren-llmapi.ssyz.org.tr/v1"
).rstrip("/")
EVREN_OCR_MODEL = "dots-ocr"

DEFAULT_RENDER_DPI = 220
DEFAULT_DPI = DEFAULT_RENDER_DPI
DEFAULT_JPEG_QUALITY = 88
DEFAULT_WORKERS = 3
MIN_WORKERS = 2
MAX_WORKERS = 3

OCR_HTTP_TIMEOUT_SEC = 120.0
OCR_MAX_ATTEMPTS = 8
OCR_CONCURRENCY_WAIT_SEC = 2.0

SUPPORTED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
SUPPORTED_DOCUMENT_EXTENSIONS = {".docx", ".epub", ".txt", ".htm", ".html", ".md"}
SUPPORTED_EXTENSIONS = {".pdf"} | SUPPORTED_IMAGE_EXTENSIONS | SUPPORTED_DOCUMENT_EXTENSIONS

# Sayfa bölme eşikleri (kullanıcı şartnamesi)
SPLIT_DOT_LOOP_RE = re.compile(r"(?:\.\s*){12,}")
SPLIT_SHORT_DOT_RE = re.compile(r"(?:\.\s*){4,}")
SPLIT_MIN_MEANINGFUL_CHARS = 350
SPLIT_DENSE_INK_RATIO = 0.015

# ─────────────────────────────────────────────────────────────────────────────
# HATA SINIFLARI
# ─────────────────────────────────────────────────────────────────────────────


class EvrenError(RuntimeError):
    """EVREN API hattında oluşan genel hata."""


class EvrenAuthError(EvrenError):
    """API anahtarı geçersiz / yetkisiz (HTTP 401, 403)."""


class EvrenCreditError(EvrenError):
    """Anahtarın kredisi veya günlük kotası tükenmiş (HTTP 402 / kota mesajı)."""


class EvrenTermsError(EvrenError):
    """Kullanım şartları onayı gerekiyor."""


# ─────────────────────────────────────────────────────────────────────────────
# ANAHTAR YARDIMCILARI
# ─────────────────────────────────────────────────────────────────────────────


def parse_api_keys(raw: Any) -> List[str]:
    """Virgül, noktalı virgül, boşluk veya satır sonuyla ayrılmış anahtarları listeye çevirir."""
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
    """Arayüzde anahtarı güvenle göstermek için ``AIza…6QHw`` biçiminde maskeler."""
    k = (key or "").strip()
    if len(k) <= 10:
        return "••••••••"
    return f"{k[:4]}…{k[-4:]}"


# ─────────────────────────────────────────────────────────────────────────────
# METİN / ARAPÇA YARDIMCILARI
# ─────────────────────────────────────────────────────────────────────────────

_ARABIC_LETTER_CLASS = (
    r"\u0621-\u064A\u066E-\u06D3\u06FA-\u06FF"
    r"\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF"
)
_ARABIC_LETTER_RE = re.compile(f"[{_ARABIC_LETTER_CLASS}]")
_DIACRITICS_RE = re.compile(
    r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]"
)
_BIDI_CONTROL_RE = re.compile(r"[\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_ZERO_WIDTH_KEEP_RE = re.compile(r"[\u200c\u200d]")
_CODE_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*[ \t]*\n?|\n?```[ \t]*$")


def _strip_code_fences(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    return cleaned


def _strip_diacritics(text: str) -> str:
    return _DIACRITICS_RE.sub("", text or "")


def meaningful_arabic_length(text: str) -> int:
    """Noktalama, hareke ve boşlukları saymadan anlamlı Arapça harf sayısını döndürür."""
    clean = _strip_diacritics(text or "")
    return len(_ARABIC_LETTER_RE.findall(clean))


def normalize_digits_to_ascii(text: str) -> str:
    """Arapça-Hint ve Farsça rakamları ASCII rakamlarına çevirir."""
    if not text:
        return ""
    table = {
        ord("٠"): "0", ord("١"): "1", ord("٢"): "2", ord("٣"): "3", ord("٤"): "4",
        ord("٥"): "5", ord("٦"): "6", ord("٧"): "7", ord("٨"): "8", ord("٩"): "9",
        ord("۰"): "0", ord("۱"): "1", ord("۲"): "2", ord("۳"): "3", ord("۴"): "4",
        ord("۵"): "5", ord("۶"): "6", ord("۷"): "7", ord("۸"): "8", ord("۹"): "9",
    }
    return str(text).translate(table)


# ─────────────────────────────────────────────────────────────────────────────
# KALİTE KATMANI 1: 220 DPI GRİ-JPEG RENDER
# ─────────────────────────────────────────────────────────────────────────────


def _to_grayscale_on_white(image: Image.Image) -> Image.Image:
    """RGBA / paletli görselleri beyaz zemin üzerinde gri tonlamaya çevirir."""
    img = image
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        img = background
    if img.mode != "L":
        img = img.convert("L")
    return img


def image_to_jpeg_bytes(image: Image.Image, quality: int = DEFAULT_JPEG_QUALITY) -> bytes:
    """PIL görselini gri-JPEG baytlarına çevirir."""
    gray = _to_grayscale_on_white(image)
    buffer = io.BytesIO()
    gray.save(buffer, format="JPEG", quality=int(quality), optimize=False)
    return buffer.getvalue()


def render_pdf_page_jpeg(
    page: fitz.Page,
    dpi: int = DEFAULT_RENDER_DPI,
    quality: int = DEFAULT_JPEG_QUALITY,
) -> Tuple[bytes, Image.Image]:
    """PyMuPDF sayfasını gri tonlamalı, JPEG ``quality`` kalitesinde render eder.

    Dönüş: ``(jpeg_baytlari, PIL_gri_gorsel)``. Görsel, sayfa ortadan bölünmesi
    gerektiğinde yeniden render etmeden kırpılabilmesi için geri döndürülür.
    """
    pix = page.get_pixmap(dpi=int(dpi), colorspace=fitz.csGRAY, alpha=False)
    image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    return image_to_jpeg_bytes(image, quality), image


def load_image_grayscale(image_bytes: bytes) -> Image.Image:
    """Yüklenen görseli EXIF yönü düzeltilmiş gri tonlamalı PIL görseline çevirir."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        frame = ImageOps.exif_transpose(img)
        return _to_grayscale_on_white(frame.copy())


def estimate_ink_ratio(image: Image.Image) -> float:
    """Sayfanın ne kadarının mürekkep olduğunu (0..1) tahmin eder."""
    if image.mode != "L":
        image = image.convert("L")
    histogram = image.histogram()
    total = sum(histogram) or 1
    dark = sum(histogram[:190])
    return dark / total


# ─────────────────────────────────────────────────────────────────────────────
# KALİTE KATMANI 1.5: OPENCV ÖN-İYİLEŞTİRME (EVREN'E GÖNDERMEDEN ÖNCE)
# ─────────────────────────────────────────────────────────────────────────────


def _crop_scanner_borders(gray: Any) -> Any:
    """Tarayıcı kenarlarındaki siyah gölge bantlarını otomatik kırpar."""
    import cv2  # noqa: F401
    import numpy as np

    height, width = gray.shape[:2]
    if height < 40 or width < 40:
        return gray

    # Koyu kenar gölgeleri genellikle 90 altındadır; metin satırlarında ise
    # satırın tamamı koyu olmadığından bu oran eşiği güvenlidir.
    dark = gray < 90
    max_y = max(1, int(height * 0.12))
    max_x = max(1, int(width * 0.12))

    top = 0
    while top < max_y and float(dark[top].mean()) > 0.40:
        top += 1
    bottom = height
    while bottom > height - max_y and float(dark[bottom - 1].mean()) > 0.40:
        bottom -= 1
    left = 0
    while left < max_x and float(dark[:, left].mean()) > 0.40:
        left += 1
    right = width
    while right > width - max_x and float(dark[:, right - 1].mean()) > 0.40:
        right -= 1

    # Aşırı kırpmayı engelle (sayfanın en az %50'si kalmalı).
    if right - left < width * 0.5:
        left, right = 0, width
    if bottom - top < height * 0.5:
        top, bottom = 0, height

    if top > 0:
        top = min(top + max(1, int(height * 0.003)), height // 4)
    if bottom < height:
        bottom = max(bottom - max(1, int(height * 0.003)), height - height // 4)
    if left > 0:
        left = min(left + max(1, int(width * 0.003)), width // 4)
    if right < width:
        right = max(right - max(1, int(width * 0.003)), width - width // 4)

    cropped = gray[top:bottom, left:right]
    if cropped.size == 0:
        return gray

    # Kalan çok koyu dış çerçeve varsa (ince gölge) beyaza doğru yumuşat.
    h2, w2 = cropped.shape[:2]
    margin = max(1, int(min(h2, w2) * 0.008))
    if h2 > margin * 4 and w2 > margin * 4:
        arr = cropped.copy()
        for band in (arr[:margin, :], arr[-margin:, :], arr[:, :margin], arr[:, -margin:]):
            band[band < 60] = 255
        cropped = arr
    return cropped


def _flatten_illumination(gray: Any) -> Any:
    """Geniş ölçekli tarayıcı gölgelerini arka plan tahminiyle dengeler."""
    import cv2
    import numpy as np

    height, width = gray.shape[:2]
    sigma = max(8.0, min(height, width) / 55.0)
    background = cv2.GaussianBlur(gray, (0, 0), sigmaX=sigma, sigmaY=sigma)
    background = np.maximum(background, 1).astype(np.float32)
    normalized = np.clip(
        gray.astype(np.float32) * 255.0 / background, 0.0, 255.0
    ).astype(np.uint8)
    return normalized


def _detect_skew_angle(gray: Any, max_angle: float = 5.0) -> float:
    """Yatay izdüşüm varyansını enbüyükleyen ±5° deskew açısını bulur."""
    import cv2
    import numpy as np

    height, width = gray.shape[:2]
    if height < 30 or width < 30:
        return 0.0

    scale = min(1.0, 900.0 / max(height, width))
    if scale < 1.0:
        small = cv2.resize(
            gray,
            (max(1, int(width * scale)), max(1, int(height * scale))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        small = gray
    sh, sw = small.shape[:2]
    binary = (small < 190).astype(np.uint8)
    if int(binary.sum()) < 80:
        return 0.0

    center = (sw / 2.0, sh / 2.0)

    def _score(angle: float) -> float:
        matrix = cv2.getRotationMatrix2D(center, angle, 1.0)
        rotated = cv2.warpAffine(
            binary,
            matrix,
            (sw, sh),
            flags=cv2.INTER_NEAREST,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        )
        row_sums = rotated.sum(axis=1, dtype=np.float32)
        return float(np.var(row_sums))

    zero_score = _score(0.0)
    best_angle = 0.0
    best_score = zero_score
    coarse_step = 1.0
    angle = -max_angle
    while angle <= max_angle + 1e-6:
        score = _score(angle)
        if score > best_score:
            best_score = score
            best_angle = angle
        angle += coarse_step

    if abs(best_angle) > 0:
        for offset in (-0.5, -0.25, 0.25, 0.5):
            candidate = max(-max_angle, min(max_angle, best_angle + offset))
            score = _score(candidate)
            if score > best_score:
                best_score = score
                best_angle = candidate

    # Kazanç ihmal edilebilirse sayfayı gereksiz döndürme.
    if best_score <= zero_score * 1.01:
        return 0.0
    return float(max(-max_angle, min(max_angle, best_angle)))


def _rotate_gray(gray: Any, angle: float) -> Any:
    import cv2

    height, width = gray.shape[:2]
    matrix = cv2.getRotationMatrix2D((width / 2.0, height / 2.0), angle, 1.0)
    return cv2.warpAffine(
        gray,
        matrix,
        (width, height),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=255,
    )


def preprocess_arabic_page(img_bytes: bytes) -> bytes:
    """Arapça taranmış sayfa görselini EVREN ``dots-ocr`` öncesi iyileştirir.

    Sırasıyla:
    1. Siyah tarayıcı kenar gölgelerini kırpar / temizler,
    2. Geniş ölçekli gölgeleri dengeler,
    3. ±5°'ye kadar hafif eğriliği (deskew) düzeltir,
    4. CLAHE ile hafif kontrast iyileştirir,
    5. Yumuşak unsharp mask ile Arapça noktaları (ب/ت/ث، ج/ح/خ) keskinleştirir.

    Sert siyah-beyaz thresholding **yapılmaz**; harekeler korunur. Çıktı, EVREN'e
    gönderilmeye hazır gri-JPEG baytlarıdır. OpenCV yoksa/başarısızsa girdi
    baytları olduğu gibi döndürülür.
    """
    if not img_bytes:
        return img_bytes
    try:
        import cv2
        import numpy as np
    except Exception:
        return img_bytes

    try:
        array = np.frombuffer(img_bytes, dtype=np.uint8)
        gray = cv2.imdecode(array, cv2.IMREAD_GRAYSCALE)
        if gray is None or gray.size == 0:
            return img_bytes

        gray = _crop_scanner_borders(gray)
        gray = _flatten_illumination(gray)

        angle = _detect_skew_angle(gray, max_angle=5.0)
        if abs(angle) >= 0.2:
            gray = _rotate_gray(gray, angle)

        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        enhanced = clahe.apply(gray)
        blurred = cv2.GaussianBlur(enhanced, (0, 0), 1.1)
        sharpened = cv2.addWeighted(enhanced, 1.35, blurred, -0.35, 0)

        ok, buffer = cv2.imencode(
            ".jpg", sharpened, [int(cv2.IMWRITE_JPEG_QUALITY), 92]
        )
        if not ok:
            return img_bytes
        return buffer.tobytes()
    except Exception:
        return img_bytes


# ─────────────────────────────────────────────────────────────────────────────
# KALİTE KATMANI 2: NOKTA DÖNGÜSÜ VE SAYFA ORTADAN BÖLME
# ─────────────────────────────────────────────────────────────────────────────


def has_dot_loop(text: str) -> bool:
    """Metinde 12'den fazla ardışık nokta döngüsü var mı?

    İçindekiler tablolarındaki ``الباب ..... 12`` biçimindeki meşru nokta
    kılavuzları, ardından rakam geldiği için döngü sayılmaz.
    """
    for match in SPLIT_DOT_LOOP_RE.finditer(text or ""):
        tail = (text or "")[match.end() : match.end() + 16]
        if re.match(r"[ \t]*[\d٠-٩]", tail):
            continue
        return True
    return False


def should_split_page(text: str, image: Optional[Image.Image] = None) -> Tuple[bool, str]:
    r"""Sayfanın ortadan ikiye bölünerek yeniden okunması gerekip gerekmediğine karar verir.

    Tetikleyiciler:
    * ``(?:\.\s*){12,}`` döngüsü (içindekiler nokta kılavuzu hariç), veya
    * Sayfa görseli dolu olduğu halde anlamlı Arapça metin < 350 karakter ve
      metinde nokta tekrarı var.
    """
    raw = text or ""
    if has_dot_loop(raw):
        return True, "12+ ardışık nokta döngüsü tespit edildi"

    meaningful = meaningful_arabic_length(raw)
    if meaningful < SPLIT_MIN_MEANINGFUL_CHARS and SPLIT_SHORT_DOT_RE.search(raw):
        dense = True if image is None else estimate_ink_ratio(image) >= SPLIT_DENSE_INK_RATIO
        if dense:
            return True, (
                f"Sayfa dolu fakat anlamlı metin kısa ({meaningful} karakter) ve "
                "nokta tekrarı var"
            )
    return False, ""


def split_image_halves(image: Image.Image) -> Tuple[Image.Image, Image.Image]:
    """Sayfa görselini %0-%48 üst yarı ve %46-%100 alt yarı olacak şekilde böler.

    ``%46-%48`` aralığındaki %2'lik örtüşme, satırların tam kesim çizgisinde
    kaybolmasını engeller.
    """
    width, height = image.size
    if width < 8 or height < 16:
        return image, image
    top_end = max(1, min(height - 1, int(round(height * 0.48))))
    bottom_start = max(0, min(top_end - 1, int(round(height * 0.46))))
    top = image.crop((0, 0, width, top_end))
    bottom = image.crop((0, bottom_start, width, height))
    return top, bottom


def _normalize_boundary_line(line: str) -> str:
    return re.sub(r"\s+", " ", (line or "").strip())


def merge_split_texts(top_text: str, bottom_text: str, max_overlap_lines: int = 10) -> str:
    """Üst ve alt yarı OCR metinlerini, örtüşen sınır satırlarını ayıklayarak birleştirir."""
    top = _strip_code_fences(top_text).strip()
    bottom = _strip_code_fences(bottom_text).strip()
    if not top:
        return bottom
    if not bottom:
        return top

    top_lines = top.splitlines()
    bottom_lines = bottom.splitlines()
    max_k = min(max_overlap_lines, len(top_lines), len(bottom_lines))
    overlap = 0
    for k in range(max_k, 0, -1):
        suffix = [_normalize_boundary_line(line) for line in top_lines[-k:]]
        prefix = [_normalize_boundary_line(line) for line in bottom_lines[:k]]
        if suffix == prefix and any(suffix):
            overlap = k
            break

    if overlap:
        bottom_lines = bottom_lines[overlap:]

    merged = "\n".join(top_lines + bottom_lines).strip()
    # İki yarı birbirinin aynısını döndürdüyse tek nüsha bırak.
    if _normalize_boundary_line(top) == _normalize_boundary_line(bottom):
        return top
    return merged


# ─────────────────────────────────────────────────────────────────────────────
# KALİTE KATMANI 3: NOKTA / DİPNOT RUMUZU / MÜKERRER BLOK TEMİZLİĞİ
# ─────────────────────────────────────────────────────────────────────────────

_DOT_RUN_RE = re.compile(r"(?:\.[ \t]*){3,}\.")
_SYMBOL_TOKEN_PATTERN = r"و?[ \t]*[«\"“][^»\"”\n]{1,12}[»\"”]"
_SYMBOL_RUN_RE = re.compile(
    rf"(?P<run>(?:{_SYMBOL_TOKEN_PATTERN})(?:[ \t]*[،,][ \t]*(?:{_SYMBOL_TOKEN_PATTERN})){{2,}})"
)


def collapse_dot_runs(text: str) -> Tuple[str, int]:
    """Ardışık nokta dizilerini ``...`` olarak daraltır."""
    count = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return "..."

    return _DOT_RUN_RE.sub(_repl, text or ""), count


def _smallest_repeating_period(tokens: Sequence[str], max_period: int = 3) -> Optional[int]:
    n = len(tokens)
    for period in range(1, min(max_period, max(1, n // 2)) + 1):
        if all(tokens[i] == tokens[i % period] for i in range(n)):
            return period
    return None


def collapse_footnote_symbol_runs(text: str) -> Tuple[str, int]:
    """``و«ف»، و«ر»، و«ف»، و«ر»...`` biçimindeki sonsuz dipnot rumuzu tekrarlarını
    tek döngüye indirir.

    Yalnızca gerçekten periyodik olan (1, 2 veya 3 sembollük döngü) diziler
    kısaltılır; ``و«ف»، و«ر»، و«س»`` gibi farklı sembol listelerine dokunulmaz.
    """
    count = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal count
        run = match.group("run")
        tokens = re.findall(_SYMBOL_TOKEN_PATTERN, run)
        if len(tokens) < 3:
            return run
        normalized = [re.sub(r"\s+", "", token) for token in tokens]
        period = _smallest_repeating_period(normalized)
        if period is None:
            return run
        count += 1
        return "، ".join(token.strip() for token in tokens[:period])

    return _SYMBOL_RUN_RE.sub(_repl, text or ""), count


def dedupe_repeated_blocks(text: str) -> Tuple[str, int]:
    """Ardışık olarak 3+ kez birebir tekrar eden 3-15 satırlık blokları tek nüshaya indirir.

    Özellikle künye/mühür sayfalarında aynı bloğun 18 kez tekrarlanması gibi
    OCR hatalarını temizler.
    """
    lines = (text or "").split("\n")
    n = len(lines)
    if n < 9:
        return text or "", 0

    out: List[str] = []
    removed = 0
    i = 0
    while i < n:
        matched = False
        for block_len in range(3, 16):
            if i + 2 * block_len > n:
                break
            block = lines[i : i + block_len]
            if not any(line.strip() for line in block):
                continue

            reps = 1
            j = i + block_len
            while True:
                k = j
                while k < n and not lines[k].strip():
                    k += 1
                if k + block_len <= n and lines[k : k + block_len] == block:
                    reps += 1
                    j = k + block_len
                else:
                    break

            if reps >= 3:
                out.extend(block)
                removed += reps - 1
                i = j
                matched = True
                break
        if not matched:
            out.append(lines[i])
            i += 1

    return "\n".join(out), removed


# ─────────────────────────────────────────────────────────────────────────────
# KALİTE KATMANI 4: SALAVAT HATASI DÜZELTİCİ
# ─────────────────────────────────────────────────────────────────────────────

_DIACRITIC_GAP = r"[\u064B-\u065F\u0670\u0640]*"


def _flex_word(word: str) -> str:
    """Arapça kelimeyi hareke/tatweel toleranslı regex parçasına çevirir."""
    return _DIACRITIC_GAP.join(re.escape(ch) for ch in word) + _DIACRITIC_GAP


def _flex_phrase(phrase: str) -> str:
    return r"[ \t]+".join(_flex_word(part) for part in phrase.split())


# Fakih / âlim isimleri (tekiller). Tam adlar, kısa adlardan önce eşleşsin diye
# uzunluk sırasına göre sıralanır.
SCHOLAR_NAMES: Tuple[str, ...] = (
    "أبي حنيفة النعمان", "أبو حنيفة النعمان", "أبا حنيفة النعمان",
    "محمد بن الحسن", "محمد بن إدريس الشافعي", "أحمد بن حنبل", "مالك بن أنس",
    "أبو يوسف يعقوب", "أبي يوسف يعقوب",
    "أبي حنيفة", "أبو حنيفة", "أبا حنيفة",
    "أبي يوسف", "أبو يوسف", "أبا يوسف",
    "زفر", "الشافعي", "مالك", "أحمد",
    "القدوري", "الكرخي", "الطحاوي", "السرخسي", "البزدوي",
    "فخر الإسلام", "شمس الأئمة", "الحلواني", "الصدر الشهيد", "الحاكم الشهيد",
    "أبو الليث", "أبي الليث", "الفقيه", "قاضي خان", "الأسبيجابي",
    "خواهر زاده", "الناطفي", "الأقطع", "ابن أبي ليلى", "شريح",
    "صاحب الهداية", "الزيلعي", "ابن الهمام", "النسفي", "السمرقندي",
    "البلخي", "الجصاص", "الرازي", "الغزالي", "النووي", "ابن حجر",
    "العيني", "القسطلاني", "ابن مالك", "ابن هشام", "السيوطي",
    "ابن تيمية", "ابن القيم", "الذهبي", "الطبري", "البخاري",
    "مسلم", "أبو داود", "أبي داود", "الترمذي", "النسائي", "ابن ماجه",
    "الحسن البصري", "سعيد بن المسيب", "إبراهيم النخعي", "عطاء", "مجاهد",
    "شيخ الإسلام", "الإمام", "محمد",
)

# Çoğul grup isimleri: kendilerinden sonra gelen yanlış salavat "رحمهم الله" olur.
PLURAL_SCHOLAR_NAMES: Tuple[str, ...] = (
    "أصحابنا", "مشايخنا", "الفقهاء", "علماؤنا", "أئمتنا", "سلفنا",
    "أسلافنا", "أصحاب أبي حنيفة", "أصحاب الإمام",
)

# Sahabe isimleri: yanlış salavat "رضي الله عنه / عنهما / عنهم" olur.
SAHABI_NAMES: Tuple[str, ...] = (
    "أبو بكر الصديق", "أبي بكر الصديق", "عبد الله بن مسعود",
    "عبد الله بن عباس", "عبد الله بن عمر", "أمير المؤمنين",
    "أبو بكر", "أبي بكر", "أبا بكر", "أبو هريرة", "أبي هريرة",
    "أبو سعيد", "أبي سعيد", "أبو ذر", "أبي ذر", "أبو الدرداء", "أبي الدرداء",
    "ابن مسعود", "ابن عباس", "ابن عمر", "أم سلمة", "أم المؤمنين",
    "عمر", "علي", "عثمان", "عائشة", "حفصة", "أنس", "جابر", "معاذ",
    "زيد", "أسامة", "بلال", "سلمان", "حذيفة",
)

# Peygamberimize ait gerçek salavatların korunması için isim benzerlikleri.
_PROPHET_NAME_ALIASES = {"محمد", "أحمد"}

# Yanlış okunmuş salavat kalıpları (uzun olanlar önce).
_SALAWAT_PHRASES: Tuple[str, ...] = (
    "صلى الله عليه وآله وسلم",
    "صلى الله عليه واله وسلم",
    "صلى الله عليه وسلم",
    "صلي الله عليه وسلم",
    "عليه الصلاة والسلام",
    "عليه السلام",
    "رسول الله",
)

_NAME_ALT = "(?:" + "|".join(
    _flex_phrase(name)
    for name in sorted(
        set(SCHOLAR_NAMES) | set(PLURAL_SCHOLAR_NAMES) | set(SAHABI_NAMES),
        key=len,
        reverse=True,
    )
) + ")"
_NAME_FIND_RE = re.compile(_NAME_ALT)
_SEP_PATTERN = r"[ \t]*(?:و|ثم|أو|,|،)[ \t]*"
_NAME_SEQ_PATTERN = rf"(?P<seq>{_NAME_ALT}(?:{_SEP_PATTERN}{_NAME_ALT})*)"
_FOOTNOTE_MARKER_PATTERN = r"(?:\([٠-٩0-9]{1,3}\)|\[[٠-٩0-9]{1,3}\]|[٠-٩0-9]{1,3})"
_SALAWAT_ALT = "(?:" + "|".join(
    _flex_phrase(phrase) for phrase in sorted(_SALAWAT_PHRASES, key=len, reverse=True)
) + ")"
_SALAWAT_FIX_RE = re.compile(
    rf"{_NAME_SEQ_PATTERN}"
    rf"(?P<marker>[ \t]*{_FOOTNOTE_MARKER_PATTERN})?"
    rf"(?P<sep>[ \t]*[،,]?[ \t]*)"
    rf"(?P<sal>{_SALAWAT_ALT})"
)

_SAHABI_SET = {_strip_diacritics(name) for name in SAHABI_NAMES}
_PLURAL_SET = {_strip_diacritics(name) for name in PLURAL_SCHOLAR_NAMES}
_CONJUNCTION_PREFIXES = set("وفبكل")


def _valid_name_start(text: str, start: int) -> bool:
    """Eşleşmenin bir kelimenin ortasından başlamadığını doğrular.

    ``والشافعي`` / ``فالشافعي`` / ``بالشافعي`` gibi bağlaçlı yazımlarda isimden
    önceki bağlaç harfine izin verir; ``غيرالشافعي`` gibi kelime içi eşleşmeleri
    reddeder.
    """
    if start <= 0:
        return True
    prev = text[start - 1]
    if not _ARABIC_LETTER_RE.match(prev):
        return True
    if prev in _CONJUNCTION_PREFIXES:
        before_prev = text[start - 2] if start >= 2 else ""
        return not before_prev or not _ARABIC_LETTER_RE.match(before_prev)
    return False


def _salawat_replacement(match: re.Match[str], source_text: str) -> Tuple[str, bool]:
    seq = match.group("seq")
    sal_raw = match.group("sal")
    full = match.group(0)

    if not _valid_name_start(source_text, match.start("seq")):
        return full, False

    raw_names = _NAME_FIND_RE.findall(seq)
    names = [_strip_diacritics(name) for name in raw_names]
    if not names:
        return full, False

    sal_norm = _strip_diacritics(sal_raw)
    is_singular = len(names) == 1

    # Peygamberimize ait gerçek "محمد / أحمد رسول الله" ifadelerine dokunma.
    if is_singular and names[0] in _PROPHET_NAME_ALIASES and "رسول" in sal_norm and "صلى" not in sal_norm:
        return full, False

    # "محمد" tek başına yalnızca قال/وعن/روى/عن/حدثنا/أخبرنا bağlamında fakih
    # (İmam Muhammed) kabul edilir; aksi halde Peygamberimize ait olabilir.
    if is_singular and names[0] == "محمد":
        prefix = source_text[max(0, match.start("seq") - 48) : match.start("seq")]
        if not re.search(r"(?:قال|وعن|روى|عن|حدثنا|أخبرنا|ذكر)[ \t]+$", prefix):
            return full, False

    all_sahabi = all(name in _SAHABI_SET for name in names)
    any_plural = any(name in _PLURAL_SET for name in names)

    if all_sahabi:
        if is_singular:
            replacement = "رضي الله عنه"
        elif len(names) == 2:
            replacement = "رضي الله عنهما"
        else:
            replacement = "رضي الله عنهم"
    else:
        if is_singular and not any_plural:
            replacement = "رحمه الله"
        elif len(names) == 2 and not any_plural:
            replacement = "رحمهما الله"
        else:
            replacement = "رحمهم الله"

    marker = match.group("marker") or ""
    sep = match.group("sep") or ""
    if not sep:
        sep = " "
    return f"{seq}{marker}{sep}{replacement}", True


def fix_salawat_errors(text: str) -> Tuple[str, int]:
    """Fakih/sahabe isimlerinden sonra yanlış okunan salavatları düzeltir.

    * Tekil fakih → ``رحمه الله``
    * İkil fakih (``أبو يوسف ومحمد``) → ``رحمهما الله``
    * Üçlü/çoğul fakih (``أصحابنا``, ``مشايخنا``) → ``رحمهم الله``
    * Sahabe (``عمر``, ``علي``, ``أبي هريرة``) → ``رضي الله عنه / عنهما / عنهم``

    Peygamberimize ait gerçek salavatlar (``النبي صلى الله عليه وسلم``,
    ``لقوله صلى الله عليه وسلم``, ``رسول الله``) korunur.
    """
    if not text:
        return text or "", 0

    count = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal count
        new_text, changed = _salawat_replacement(match, text)
        if changed:
            count += 1
        return new_text

    fixed = _SALAWAT_FIX_RE.sub(_repl, text)
    return fixed, count


# ─────────────────────────────────────────────────────────────────────────────
# BİRLEŞİK TEMİZLEME BORU HATTI
# ─────────────────────────────────────────────────────────────────────────────


def clean_ocr_text(text: str) -> Tuple[str, Dict[str, int]]:
    """Ham EVREN sayfa çıktısına tüm metin temizleme katmanlarını uygular."""
    raw = _strip_code_fences(text or "")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    raw = _BIDI_CONTROL_RE.sub("", raw)
    raw = unicodedata.normalize("NFC", raw)

    # Satır sonu boşluklarını temizle, yatay boşlukları sadeleştir.
    lines = [re.sub(r"[ \t]+", " ", line).rstrip() for line in raw.split("\n")]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

    cleaned, dot_count = collapse_dot_runs(cleaned)
    cleaned, symbol_count = collapse_footnote_symbol_runs(cleaned)
    cleaned, block_count = dedupe_repeated_blocks(cleaned)
    cleaned, salawat_count = fix_salawat_errors(cleaned)

    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    stats = {
        "dot_loops_collapsed": int(dot_count),
        "footnote_runs_collapsed": int(symbol_count),
        "duplicate_blocks_removed": int(block_count),
        "salawat_fixes": int(salawat_count),
    }
    return cleaned, stats


def _empty_stats() -> Dict[str, int]:
    return {
        "dot_loops_collapsed": 0,
        "footnote_runs_collapsed": 0,
        "duplicate_blocks_removed": 0,
        "salawat_fixes": 0,
        "split_pages": 0,
        "cache_hits": 0,
        "preprocessed_pages": 0,
        "serlevha_removed": 0,
        "fihrist_headings": 0,
    }


def _add_stats(target: Dict[str, int], source: Dict[str, int]) -> None:
    for key, value in source.items():
        target[key] = int(target.get(key, 0)) + int(value or 0)


# ─────────────────────────────────────────────────────────────────────────────
# KALİTE KATMANI 5: BOZUK SERLEVHA (ÜST BAŞLIK) TEMİZLEYİCİ
# ─────────────────────────────────────────────────────────────────────────────

_SERLEVHA_SENTENCE_STARTERS: Tuple[str, ...] = (
    "قال ", "فقال ", "قلت ", "أقول ", "وقال ", "لأن ", "فإن ", "إذا ",
    "ولا ", "فلا ", "ثم ", "وقد ", "كما ", "وفي ", "ومن ", "على ", "عن ",
    "هذا ", "هذه ", "ذلك ", "تلك ", "هو ", "هي ", "قد ", "إن ", "أن ",
    "كان ", "يكون ", "يجب ", "يجوز ", "لا ", "ما ", "من ", "باب ", "فصل ",
    "كتاب ", "مسألة ",
)


def normalize_arabic_for_match(text: str) -> str:
    """Serlevha/başlık karşılaştırması için Arapça metni sadeleştirir."""
    clean = unicodedata.normalize("NFC", text or "")
    clean = _strip_diacritics(clean).replace("ـ", "")
    clean = re.sub(r"[أإآٱ]", "ا", clean)
    clean = re.sub(r"ى", "ي", clean)
    clean = re.sub(r"ة", "ه", clean)
    clean = re.sub(r"[^\w\s]", " ", clean, flags=re.UNICODE)
    return re.sub(r"\s+", " ", clean).strip()


def _serlevha_title_variants(titles: Any) -> List[str]:
    if isinstance(titles, str):
        raw_titles = [titles]
    elif isinstance(titles, Iterable):
        raw_titles = [str(item) for item in titles if item]
    else:
        raw_titles = []
    variants: List[str] = []
    seen: set[str] = set()
    for raw in raw_titles:
        norm = normalize_arabic_for_match(raw)
        if len(norm) < 3:
            continue
        candidates = [norm]
        words = norm.split()
        if len(words) > 2:
            candidates.append(" ".join(words[:2]))
        if len(words) > 3:
            candidates.append(" ".join(words[:3]))
        for candidate in candidates:
            if candidate and candidate not in seen:
                seen.add(candidate)
                variants.append(candidate)
    return variants


def _serlevha_similarity(line: str, variants: Sequence[str], max_line_len: int) -> float:
    stripped = (line or "").strip()
    if not stripped or len(stripped) >= max_line_len:
        return 0.0
    if stripped.startswith(("#", "<!--", ">", "```", "|", "-", "*", "+")):
        return 0.0
    if re.search(r"[\.،؛؟!:«»]", stripped):
        return 0.0
    plain = re.sub(r"^[\s*_~]+|[\s*_~]+$", "", stripped).strip()
    if not plain or len(plain) >= max_line_len:
        return 0.0
    norm = normalize_arabic_for_match(plain)
    if len(norm) < 3:
        return 0.0
    words = norm.split()
    if len(words) < 2 or len(words) > 8:
        return 0.0
    arabic_chars = len(_ARABIC_LETTER_RE.findall(norm))
    compact = norm.replace(" ", "")
    if arabic_chars < 4 or arabic_chars / max(1, len(compact)) < 0.55:
        return 0.0
    if any(norm.startswith(starter) for starter in _SERLEVHA_SENTENCE_STARTERS):
        return 0.0
    try:
        from rapidfuzz import fuzz
    except Exception:  # pragma: no cover - rapidfuzz kurulu değilse yedek
        from difflib import SequenceMatcher

        def _ratio(a: str, b: str) -> float:
            return SequenceMatcher(None, a, b).ratio() * 100.0
    else:
        _ratio = fuzz.ratio
    best = 0.0
    for variant in variants:
        try:
            score = float(_ratio(norm, variant))
        except Exception:
            continue
        if score > best:
            best = score
    return best


def clean_corrupted_serlevha(
    text: str,
    titles: Any,
    min_ratio: float = 75.0,
    max_line_len: int = 45,
) -> Tuple[str, int]:
    """Kitap ortasında tekrar eden bozuk OCR serlevha satırlarını temizler.

    Yalnızca ``< 45`` karakterlik, tek başına duran (noktalama içermeyen,
    2-8 kelimelik) ve Gemini'nin tespit ettiği Arapça kitap adına
    ``rapidfuzz.fuzz.ratio`` ile yüksek oranda benzeyen satırlar silinir.
    Örnek: ``غاية البيان`` yerine bozuk OCR çıktısı ``عابدة البيان``.
    Gerçek fıkıh cümleleri (noktalama, uzunluk, cümle başlangıçları ve düşük
    benzerlik nedeniyle) korunur.
    """
    source = text or ""
    variants = _serlevha_title_variants(titles)
    if not source or not variants:
        return source, 0

    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    nonempty_indices = [i for i, line in enumerate(lines) if line.strip()]
    top_indices = set(nonempty_indices[:4])

    def _neighbor_long(index: int, step: int) -> bool:
        cursor = index + step
        while 0 <= cursor < len(lines):
            if lines[cursor].strip():
                return len(lines[cursor].strip()) >= 45
            cursor += step
        return False

    out: List[str] = []
    removed = 0
    for index, line in enumerate(lines):
        score = _serlevha_similarity(line, variants, max_line_len)
        if score >= float(min_ratio):
            stripped = line.strip()
            norm = normalize_arabic_for_match(stripped)
            word_count = len(norm.split())
            is_top = index in top_indices
            prev_blank = index > 0 and not lines[index - 1].strip()
            next_blank = index + 1 < len(lines) and not lines[index + 1].strip()
            transition = (
                is_top
                or prev_blank
                or next_blank
                or _neighbor_long(index, -1)
                or _neighbor_long(index, 1)
            )
            if transition:
                removed += 1
                continue
        out.append(line)

    cleaned = "\n".join(out)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned, removed


def remove_corrupted_serlevha(
    text: str, titles: Any, min_ratio: float = 75.0, max_line_len: int = 45
) -> Tuple[str, int]:
    """``clean_corrupted_serlevha`` için kısa takma ad."""
    return clean_corrupted_serlevha(
        text, titles, min_ratio=min_ratio, max_line_len=max_line_len
    )


def apply_serlevha_cleanup(
    markdown_body: str,
    pages: Any,
    metadata: Optional[Dict[str, Any]],
) -> Tuple[str, int]:
    """Gemini künyesindeki Arapça adlarla tüm sayfalara serlevha temizliği uygular."""
    meta = metadata or {}
    titles = [
        str(meta.get("kisa_kitap_adi_arapca") or "").strip(),
        str(meta.get("kitap_adi_arapca") or "").strip(),
    ]
    titles = [title for title in titles if title]
    if not titles:
        return markdown_body or "", 0

    cleaned_markdown, removed = clean_corrupted_serlevha(markdown_body, titles)
    if isinstance(pages, list):
        for page in pages:
            if not isinstance(page, dict):
                continue
            page_md = str(page.get("markdown") or "")
            page_cleaned, _ = clean_corrupted_serlevha(page_md, titles)
            page["markdown"] = page_cleaned
    return cleaned_markdown, removed


# ─────────────────────────────────────────────────────────────────────────────
# KALİTE KATMANI 6: OTOMATİK FİHRİST (BÂB / FASIL AĞACI)
# ─────────────────────────────────────────────────────────────────────────────

_ARABIC_HEADING_LEVELS = {
    "كتاب": 2,
    "باب": 2,
    "فصل": 3,
    "مسألة": 3,
    "مسئلة": 3,
}
_PAGE_MARKER_RE = re.compile(
    r"^<!--\s*(?:\[\s*Cilt:?\s*(?P<cilt>\d+)\s*,\s*)?Sayfa:?\s*(?P<page>\d+)\s*\]?\s*-->$",
    re.IGNORECASE | re.MULTILINE,
)


def _heading_info(line: str) -> Optional[Tuple[int, str]]:
    raw = (line or "").strip()
    if not raw or raw.startswith(("<!--", ">", "```", "|")):
        return None
    if raw.startswith("#"):
        match_hash = re.match(r"^(#{1,6})\s*(.*)$", raw)
        if not match_hash:
            return None
        raw_text = match_hash.group(2).strip()
    else:
        if raw.startswith(("- ", "* ", "+ ")):
            return None
        raw_text = raw
    if not raw_text or len(raw_text) > 140:
        return None
    if re.search(r"[\.،؛؟!]", raw_text):
        return None
    if len(raw_text.split()) > 16:
        return None
    plain = re.sub(r"\s+", " ", _strip_diacritics(raw_text)).strip()
    match = re.match(r"^(كتاب|باب|فصل|مسألة|مسئلة)(?=\s|:|$)", plain)
    if not match:
        return None
    keyword = match.group(1)
    rest = plain[match.end() :].strip(" :")
    if not rest or len(rest.split()) > 14:
        return None
    return _ARABIC_HEADING_LEVELS[keyword], keyword


def _clean_heading_text(line: str) -> str:
    text = re.sub(r"^\s*#{1,6}\s*", "", line.strip())
    return re.sub(r"\s+", " ", text).strip()


def convert_arabic_headings(
    text: str, add_anchors: bool = False, start_index: int = 1
) -> Tuple[str, List[Dict[str, Any]]]:
    """Satır başı ``كِتَابُ / بَابُ / فَصْلٌ / مَسْأَلَةٌ`` başlıklarını
    ``##`` / ``###`` Markdown başlıklarına dönüştürür."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    out: List[str] = []
    entries: List[Dict[str, Any]] = []
    index = int(start_index) - 1
    in_fence = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        info = _heading_info(line)
        if info is None:
            out.append(line)
            continue
        level, keyword = info
        heading_text = _clean_heading_text(line)
        index += 1
        anchor = f"fihrist-{index}"
        if add_anchors:
            out.append(f'<a id="{anchor}"></a>')
        out.append(f"{'#' * level} {heading_text}")
        entries.append(
            {
                "level": level,
                "text": heading_text,
                "anchor": anchor,
                "page": 1,
                "cilt": "",
                "keyword": keyword,
            }
        )
    return "\n".join(out), entries


def convert_arabic_headings_to_markdown(text: str) -> Tuple[str, List[Dict[str, Any]]]:
    """``convert_arabic_headings`` için açıklayıcı takma ad."""
    return convert_arabic_headings(text, add_anchors=False)


def build_fihrist_toc(entries: Sequence[Dict[str, Any]]) -> str:
    """Fihrist girdilerinden tıklanabilir Markdown İçindekiler listesi üretir."""
    if not entries:
        return ""
    lines: List[str] = ["## İçindekiler (Fihrist)", ""]
    for entry in entries:
        text = str(entry.get("text") or "").strip()
        text = text.replace("[", "\\[").replace("]", "\\]")
        anchor = str(entry.get("anchor") or "")
        cilt = str(entry.get("cilt") or "1")
        page = entry.get("page", 1)
        level = int(entry.get("level", 2) or 2)
        indent = "  " if level >= 3 else ""
        lines.append(
            f"{indent}- [{text}](#{anchor}) — Cilt {cilt}, Sayfa {page}"
        )
    return "\n".join(lines)


def apply_fihrist_to_markdown(
    markdown: str,
    metadata: Optional[Dict[str, Any]] = None,
    pages: Any = None,
) -> Tuple[str, str, List[Dict[str, Any]]]:
    """Başlıkları dönüştürür, çapa ekler ve tıklanabilir Fihrist üretir.

    Dönüş: ``(yeni_markdown, toc_markdown, entries)``.
    """
    meta = metadata or {}
    default_cilt = str(meta.get("cilt_no") or "1") or "1"
    normalized = (markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    out: List[str] = []
    entries: List[Dict[str, Any]] = []
    index = 0
    current_page = 1
    current_cilt = default_cilt
    in_fence = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        marker = _PAGE_MARKER_RE.match(stripped)
        if marker:
            current_page = int(marker.group("page"))
            if marker.group("cilt"):
                current_cilt = str(marker.group("cilt"))
            out.append(line)
            continue
        info = _heading_info(line)
        if info is None:
            out.append(line)
            continue
        level, keyword = info
        heading_text = _clean_heading_text(line)
        index += 1
        anchor = f"fihrist-{index}"
        out.append(f'<a id="{anchor}"></a>')
        out.append(f"{'#' * level} {heading_text}")
        entries.append(
            {
                "level": level,
                "text": heading_text,
                "anchor": anchor,
                "page": current_page,
                "cilt": current_cilt,
                "keyword": keyword,
            }
        )

    new_markdown = "\n".join(out)
    toc_markdown = build_fihrist_toc(entries)

    if isinstance(pages, list):
        for page in pages:
            if not isinstance(page, dict):
                continue
            page_md = str(page.get("markdown") or "")
            converted, _ = convert_arabic_headings(page_md, add_anchors=False)
            page["markdown"] = converted

    return new_markdown, toc_markdown, entries


def apply_fihrist(
    markdown: str,
    metadata: Optional[Dict[str, Any]] = None,
    pages: Any = None,
) -> Tuple[str, str, List[Dict[str, Any]]]:
    """``apply_fihrist_to_markdown`` için kısa takma ad."""
    return apply_fihrist_to_markdown(markdown, metadata=metadata, pages=pages)


def apply_fihrist_to_document(
    markdown: str,
    pages: Any,
    metadata: Optional[Dict[str, Any]],
) -> Tuple[str, str, int]:
    """Gemini akışında kullanılan sarmalayıcı: ``(markdown, toc, başlık_sayısı)``."""
    new_markdown, toc_markdown, entries = apply_fihrist_to_markdown(
        markdown, metadata=metadata, pages=pages
    )
    return new_markdown, toc_markdown, len(entries)


# ─────────────────────────────────────────────────────────────────────────────
# KALİTE KATMANI 7: SQLITE SAYFA ÖNBELLEĞİ (KALDIĞI YERDEN DEVAM)
# ─────────────────────────────────────────────────────────────────────────────


def compute_file_hash(file_bytes: bytes) -> str:
    """Dosya baytlarının SHA-256 özetini (küçük harf hex) döndürür."""
    return hashlib.sha256(file_bytes or b"").hexdigest()


class OCRPageCache:
    """``ocr_cache.db`` SQLite sayfa önbelleği.

    Anahtar: ``(file_hash, page_num)`` — ``file_hash`` yüklenen PDF'in
    SHA-256 özetidir. Her sayfa EVREN yanıtı alınır alınmaz kaydedilir.
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path else Path(OCR_CACHE_DB_PATH)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self.init_schema()

    def init_schema(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path), timeout=30.0, check_same_thread=False
            )
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            except Exception:
                pass
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ocr_cache (
                    file_hash TEXT NOT NULL,
                    page_num INTEGER NOT NULL,
                    markdown TEXT NOT NULL,
                    stats_json TEXT NOT NULL DEFAULT '{}',
                    split INTEGER NOT NULL DEFAULT 0,
                    split_reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (file_hash, page_num)
                )
                """
            )
            conn.commit()
            self._conn = conn

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            self.init_schema()
        assert self._conn is not None
        return self._conn

    def get_page(self, file_hash: str, page_num: int) -> Optional[Dict[str, Any]]:
        if not file_hash:
            return None
        with self._lock:
            try:
                row = self._connection().execute(
                    "SELECT markdown, stats_json, split, split_reason "
                    "FROM ocr_cache WHERE file_hash = ? AND page_num = ?",
                    (str(file_hash), int(page_num)),
                ).fetchone()
            except Exception:
                return None
        if not row:
            return None
        try:
            stats = json.loads(row[1] or "{}")
        except Exception:
            stats = {}
        if not isinstance(stats, dict):
            stats = {}
        return {
            "markdown": str(row[0] or ""),
            "stats": stats,
            "split": bool(row[2]),
            "split_reason": str(row[3] or ""),
        }

    def set_page(
        self,
        file_hash: str,
        page_num: int,
        markdown: str,
        stats: Optional[Dict[str, Any]] = None,
        split: bool = False,
        split_reason: str = "",
    ) -> None:
        if not file_hash:
            return
        payload = dict(stats or {})
        payload.pop("cache_hits", None)
        stats_json = json.dumps(payload, ensure_ascii=False)
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            conn = self._connection()
            conn.execute(
                """
                INSERT INTO ocr_cache
                    (file_hash, page_num, markdown, stats_json, split, split_reason, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_hash, page_num) DO UPDATE SET
                    markdown = excluded.markdown,
                    stats_json = excluded.stats_json,
                    split = excluded.split,
                    split_reason = excluded.split_reason,
                    updated_at = excluded.updated_at
                """,
                (
                    str(file_hash),
                    int(page_num),
                    str(markdown or ""),
                    stats_json,
                    1 if split else 0,
                    str(split_reason or ""),
                    now,
                ),
            )
            conn.commit()

    def count_pages(self, file_hash: str) -> int:
        if not file_hash:
            return 0
        with self._lock:
            try:
                row = self._connection().execute(
                    "SELECT COUNT(*) FROM ocr_cache WHERE file_hash = ?",
                    (str(file_hash),),
                ).fetchone()
                return int(row[0] or 0) if row else 0
            except Exception:
                return 0

    def clear_file(self, file_hash: str) -> int:
        if not file_hash:
            return 0
        with self._lock:
            conn = self._connection()
            cursor = conn.execute(
                "DELETE FROM ocr_cache WHERE file_hash = ?", (str(file_hash),)
            )
            conn.commit()
            return int(cursor.rowcount or 0)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None


def init_ocr_cache(db_path: Optional[Path] = None) -> Path:
    """Önbellek veritabanını ve şemasını oluşturur; yolunu döndürür."""
    cache = OCRPageCache(db_path)
    path = cache.db_path
    cache.close()
    return path


def get_cached_page_count(file_hash: str, db_path: Optional[Path] = None) -> int:
    """Bir PDF özeti için önbellekte kayıtlı sayfa sayısını döndürür."""
    if not file_hash:
        return 0
    path = Path(db_path) if db_path else Path(OCR_CACHE_DB_PATH)
    if not path.exists():
        return 0
    cache: Optional[OCRPageCache] = None
    try:
        cache = OCRPageCache(path)
        return cache.count_pages(file_hash)
    except Exception:
        return 0
    finally:
        if cache is not None:
            cache.close()


def clear_file_cache(file_hash: str, db_path: Optional[Path] = None) -> int:
    """Bir PDF'in önbellek kayıtlarını siler; silinen sayfa sayısını döndürür."""
    if not file_hash:
        return 0
    path = Path(db_path) if db_path else Path(OCR_CACHE_DB_PATH)
    if not path.exists():
        return 0
    cache: Optional[OCRPageCache] = None
    try:
        cache = OCRPageCache(path)
        return cache.clear_file(file_hash)
    except Exception:
        return 0
    finally:
        if cache is not None:
            cache.close()


# ─────────────────────────────────────────────────────────────────────────────
# KALİTE KATMANI 8: NOTEBOOKLM İÇİN BÖLÜNMÜŞ PAKET (.ZIP)
# ─────────────────────────────────────────────────────────────────────────────


def _safe_zip_component(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(name or ""))
    cleaned = cleaned.replace("'", "").replace("’", "")
    cleaned = re.sub(r"\s+", "_", cleaned.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    return cleaned or "Kitap"


def _page_has_bab_boundary(page_md: str) -> bool:
    for line in (page_md or "").splitlines():
        info = _heading_info(line)
        if info and info[1] in ("كتاب", "باب"):
            return True
        stripped = re.sub(r"^\s*#{1,6}\s*", "", line.strip())
        if not stripped:
            continue
        plain = re.sub(r"\s+", " ", _strip_diacritics(stripped)).strip()
        if re.match(r"^(?:كتاب|باب)(?=\s|:|$)", plain):
            return True
    return False


def _normalize_pages_for_package(
    pages: Any, markdown: str = ""
) -> List[Dict[str, Any]]:
    normalized_pages: List[Dict[str, Any]] = []
    if isinstance(pages, list):
        for index, page in enumerate(pages, start=1):
            if isinstance(page, dict):
                try:
                    page_number = int(page.get("page_number", index) or index)
                except (TypeError, ValueError):
                    page_number = index
                page_md = str(page.get("markdown") or page.get("text") or "")
            else:
                page_number = index
                page_md = str(page or "")
            normalized_pages.append(
                {"page_number": page_number, "markdown": page_md.strip()}
            )
    if normalized_pages:
        return normalized_pages

    text = str(markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    matches = list(_PAGE_MARKER_RE.finditer(text))
    if matches:
        for index, marker in enumerate(matches):
            start = marker.end()
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            chunk = text[start:end].strip()
            chunk = re.sub(r"\n*---\s*$", "", chunk).strip()
            normalized_pages.append(
                {
                    "page_number": int(marker.group("page")),
                    "markdown": chunk,
                }
            )
        return normalized_pages

    if text.strip():
        return [{"page_number": 1, "markdown": text.strip()}]
    return []


def _chunk_pages_by_bab(
    pages: List[Dict[str, Any]], min_pages: int = 40, max_pages: int = 50
) -> List[List[Dict[str, Any]]]:
    """Sayfaları bâb sınırlarını tercih ederek dengeli ~40-50 sayfalık parçalara böler.

    * Toplam sayfa ``max_pages`` içindeyse tek parça döner.
    * Bâb/kitâb sınırı görüldüğünde mevcut parça en az ``min_pages`` ise orada kesilir.
    * Bâb sınırı yoksa hedef parça boyu (toplam / parça sayısı) civarında dengeli
      bölme yapılır; son parçanın tek başına sığmadığı durumlarda parçalar
      birbirine yakın tutulur.
    """
    min_pages = max(1, int(min_pages))
    max_pages = max(min_pages, int(max_pages))
    total = len(pages)
    if total == 0:
        return []
    if total <= max_pages:
        return [list(pages)]

    chunk_count = max(1, (total + max_pages - 1) // max_pages)
    target = max(1, (total + chunk_count - 1) // chunk_count)
    bab_flags = [
        _page_has_bab_boundary(str(page.get("markdown") or "")) for page in pages
    ]

    chunks: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    for index, page in enumerate(pages):
        if current:
            current_len = len(current)
            next_is_bab = bab_flags[index]
            if next_is_bab and current_len >= min_pages:
                chunks.append(current)
                current = []
            elif current_len >= max_pages:
                chunks.append(current)
                current = []
            elif current_len >= target:
                # Yakın gelecekte (kapasite dahilinde) bâb sınırı yoksa hedef
                # boyutta dengeli kes; varsa bâb sınırına kadar bekle.
                lookahead_end = min(
                    total, index + max(0, max_pages - current_len)
                )
                bab_soon = any(
                    bab_flags[j] for j in range(index, lookahead_end)
                )
                if not bab_soon:
                    chunks.append(current)
                    current = []
        current.append(page)
    if current:
        chunks.append(current)
    return chunks


def build_notebooklm_chunks(
    pages: Any = None,
    metadata: Optional[Dict[str, Any]] = None,
    source_filename: str = "",
    markdown: str = "",
    min_pages: int = 40,
    max_pages: int = 50,
) -> List[Dict[str, Any]]:
    """Büyük ciltleri bâb sınırlarından ~40-50 sayfalık parçalara böler.

    Her parça kitabın tam künyesini (YAML frontmatter + H1 kart) ve her sayfa
    için ``<!-- [Cilt: X, Sayfa: Y] -->`` etiketini korur.
    """
    meta = dict(metadata or {})
    source = source_filename or str(meta.get("kaynak_dosya") or "")
    page_list = _normalize_pages_for_package(pages, markdown)
    if not page_list:
        return []

    try:
        from .gemini_namer import (
            build_frontmatter,
            build_title_card,
            sanitize_filename,
        )
    except ImportError:  # pragma: no cover
        from gemini_namer import (  # type: ignore[no-redef]
            build_frontmatter,
            build_title_card,
            sanitize_filename,
        )

    cilt = str(meta.get("cilt_no") or "1") or "1"
    base_name = str(meta.get("onerilen_dosya_adi") or Path(source).stem or "Kitap")
    if base_name.lower().endswith(".md"):
        base_name = base_name[:-3]
    base_name = _safe_zip_component(base_name)

    chunks = _chunk_pages_by_bab(page_list, min_pages=min_pages, max_pages=max_pages)
    total = len(chunks)
    built: List[Dict[str, Any]] = []
    for chunk_index, chunk in enumerate(chunks, start=1):
        start_page = int(chunk[0]["page_number"])
        end_page = int(chunk[-1]["page_number"])
        body_parts: List[str] = []
        for page in chunk:
            page_no = int(page["page_number"])
            page_md = str(page.get("markdown") or "").strip()
            body_parts.append(
                f"<!-- [Cilt: {cilt}, Sayfa: {page_no}] -->\n\n{page_md}".strip()
            )
        frontmatter = build_frontmatter(meta, source)
        card = build_title_card(meta, source)
        note = (
            f"> **NotebookLM Bölümü:** {chunk_index}/{total} · "
            f"Cilt {cilt} · Sayfa {start_page}–{end_page} "
            f"({len(chunk)} sayfa)"
        )
        chunk_markdown = (
            f"{frontmatter}\n\n{card}\n\n{note}\n\n"
            + "\n\n---\n\n".join(body_parts)
            + "\n"
        )
        raw_name = (
            f"{base_name}_Bolum_{chunk_index:02d}_"
            f"Sayfa_{start_page:03d}-{end_page:03d}.md"
        )
        filename = sanitize_filename(raw_name)
        built.append(
            {
                "filename": filename,
                "markdown": chunk_markdown,
                "chunk_no": chunk_index,
                "chunk_count": total,
                "start_page": start_page,
                "end_page": end_page,
                "page_count": len(chunk),
            }
        )
    return built


def build_notebooklm_package(
    pages: Any = None,
    metadata: Optional[Dict[str, Any]] = None,
    source_filename: str = "",
    markdown: str = "",
    min_pages: int = 40,
    max_pages: int = 50,
) -> Tuple[bytes, List[Dict[str, Any]]]:
    """``(zip_baytlari, parca_listesi)`` döndürür."""
    chunks = build_notebooklm_chunks(
        pages=pages,
        metadata=metadata,
        source_filename=source_filename,
        markdown=markdown,
        min_pages=min_pages,
        max_pages=max_pages,
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for chunk in chunks:
            archive.writestr(
                str(chunk["filename"]), str(chunk["markdown"]).encode("utf-8")
            )
    return buffer.getvalue(), chunks


def build_notebooklm_zip(
    pages: Any = None,
    metadata: Optional[Dict[str, Any]] = None,
    source_filename: str = "",
    markdown: str = "",
    min_pages: int = 40,
    max_pages: int = 50,
) -> bytes:
    """NotebookLM için bölünmüş paketi ZIP baytları olarak döndürür."""
    zip_bytes, _chunks = build_notebooklm_package(
        pages=pages,
        metadata=metadata,
        source_filename=source_filename,
        markdown=markdown,
        min_pages=min_pages,
        max_pages=max_pages,
    )
    return zip_bytes


def build_notebooklm_zip_name(
    metadata: Optional[Dict[str, Any]] = None, source_filename: str = ""
) -> str:
    meta = metadata or {}
    source = source_filename or str(meta.get("kaynak_dosya") or "")
    base_name = str(meta.get("onerilen_dosya_adi") or Path(source).stem or "Kitap")
    if base_name.lower().endswith(".md"):
        base_name = base_name[:-3]
    return f"{_safe_zip_component(base_name)}_NotebookLM_Paketi.zip"


# ─────────────────────────────────────────────────────────────────────────────
# EVREN HTTP İSTEMCİSİ
# ─────────────────────────────────────────────────────────────────────────────


class EvrenClient:
    """EVREN ``dots-ocr`` uç noktası için çoklu anahtar destekli, iş parçacığı
    güvenli HTTP istemcisi.

    * Kullanım şartlarını (``/terms/accept``) anahtar başına bir kez onaylar.
    * 429 eşzamanlı istek sınırında anahtarı devre dışı bırakmadan kısa bekleyip
      tekrar dener.
    * 401/402/403 durumunda sıradaki anahtara geçer.
    * 5xx / ağ hatalarında üstel geri çekilmeyle tekrar dener.
    """

    def __init__(
        self,
        api_keys: Any,
        base_url: str = EVREN_API_BASE_URL,
        timeout: float = OCR_HTTP_TIMEOUT_SEC,
    ) -> None:
        self.api_keys = parse_api_keys(api_keys)
        if not self.api_keys:
            raise ValueError("EVREN OCR için en az bir API anahtarı gerekir.")
        self.base_url = (base_url or EVREN_API_BASE_URL).rstrip("/")
        self.timeout = float(timeout)
        self._lock = threading.Lock()
        self._cursor = 0
        self._dead: Dict[str, str] = {}
        self._terms_accepted: set[str] = set()
        self._clients: List[httpx.Client] = []
        self._local = threading.local()

    # -- HTTP istemcisi -----------------------------------------------------

    def _client(self) -> httpx.Client:
        client = getattr(self._local, "client", None)
        if client is None:
            client = httpx.Client(
                timeout=httpx.Timeout(self.timeout, connect=20.0),
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            )
            self._local.client = client
            with self._lock:
                self._clients.append(client)
        return client

    def close(self) -> None:
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            try:
                client.close()
            except Exception:
                pass

    # -- Anahtar yönetimi ---------------------------------------------------

    def _next_key(self) -> Optional[str]:
        with self._lock:
            total = len(self.api_keys)
            if total == 0:
                return None
            for offset in range(total):
                key = self.api_keys[(self._cursor + offset) % total]
                if key not in self._dead:
                    self._cursor = (self._cursor + offset + 1) % total
                    return key
            return None

    def _mark_dead(self, key: str, reason: str) -> None:
        with self._lock:
            self._dead[key] = reason[:300]

    def alive_key_count(self) -> int:
        with self._lock:
            return sum(1 for key in self.api_keys if key not in self._dead)

    def _headers(self, key: str) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _accept_terms(self, key: str) -> bool:
        with self._lock:
            if key in self._terms_accepted:
                return True
        try:
            response = self._client().post(
                f"{self.base_url}/terms/accept",
                headers=self._headers(key),
                json={"accept": True, "accepted": True},
            )
            ok = response.status_code < 400 or response.status_code == 409
        except Exception:
            ok = False
        if ok:
            with self._lock:
                self._terms_accepted.add(key)
        return ok

    # -- Yanıt ayrıştırma ---------------------------------------------------

    @staticmethod
    def _extract_text(data: Any, raw_text: str) -> str:
        if isinstance(data, dict):
            for key in ("text", "markdown", "content", "result", "output"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return value
                if isinstance(value, dict):
                    nested = EvrenClient._extract_text(value, "")
                    if nested.strip():
                        return nested
            pages = data.get("pages")
            if isinstance(pages, list):
                collected: List[str] = []
                for page in pages:
                    if isinstance(page, dict):
                        page_text = (
                            page.get("text")
                            or page.get("markdown")
                            or page.get("content")
                            or ""
                        )
                        if page_text:
                            collected.append(str(page_text))
                    elif isinstance(page, str):
                        collected.append(page)
                if collected:
                    return "\n\n".join(collected)
            choices = data.get("choices")
            if isinstance(choices, list) and choices:
                first = choices[0]
                if isinstance(first, dict):
                    message = first.get("message") or {}
                    if isinstance(message, dict) and message.get("content"):
                        return str(message["content"])
                    if first.get("text"):
                        return str(first["text"])
            inner = data.get("data")
            if inner is not None:
                nested = EvrenClient._extract_text(inner, "")
                if nested.strip():
                    return nested
        return raw_text

    # -- OCR çağrısı --------------------------------------------------------

    def ocr_page(self, jpeg_bytes: bytes) -> str:
        """Tek bir gri-JPEG sayfayı EVREN ``dots-ocr`` ile okur ve Markdown metnini döndürür."""
        if not jpeg_bytes:
            return ""
        b64_image = base64.b64encode(jpeg_bytes).decode("ascii")
        payload = {
            "model": EVREN_OCR_MODEL,
            "image": f"data:image/jpeg;base64,{b64_image}",
        }

        last_detail = ""
        concurrency_retries = 0

        for attempt in range(1, OCR_MAX_ATTEMPTS + 1):
            key = self._next_key()
            if key is None:
                raise EvrenAuthError(
                    "EVREN API anahtarlarının tamamı geçersiz veya tükendi. "
                    f"Son hata: {last_detail or 'bilinmiyor'}"
                )

            self._accept_terms(key)

            try:
                response = self._client().post(
                    f"{self.base_url}/ocr",
                    headers=self._headers(key),
                    json=payload,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_detail = f"{type(exc).__name__}: {exc}"
                time.sleep(min(1.5 * attempt, 6.0))
                continue
            except Exception as exc:
                last_detail = f"{type(exc).__name__}: {exc}"
                time.sleep(min(1.5 * attempt, 6.0))
                continue

            status = response.status_code
            body_text = (response.text or "").strip()
            low_body = body_text.lower()

            if status < 400:
                data: Any = None
                try:
                    data = response.json()
                except ValueError:
                    data = None
                text = self._extract_text(data, body_text)
                return _strip_code_fences(text)

            detail = body_text.replace("\n", " ")[:600]
            last_detail = f"HTTP {status}: {detail}"

            # Kullanım şartları onayı gerekiyor → onayla ve aynı anahtarla tekrar dene.
            if status in (400, 403, 451) and (
                "terms" in low_body or "şart" in low_body or "accept" in low_body
            ):
                with self._lock:
                    self._terms_accepted.discard(key)
                self._accept_terms(key)
                continue

            # Eşzamanlı istek sınırı (HTTP 429) → anahtarı yakmadan kısa bekle.
            if status == 429 and (
                "eşzamanlı" in low_body
                or "eszamanli" in low_body
                or "concurrency" in low_body
                or "concurrent" in low_body
            ):
                concurrency_retries += 1
                if concurrency_retries > 12:
                    raise EvrenError(
                        "EVREN eşzamanlı istek sınırı aşıldı ve denemeler tükendi. "
                        f"Son hata: {last_detail}"
                    )
                time.sleep(OCR_CONCURRENCY_WAIT_SEC)
                continue

            # Kredi / kota / yetki hataları → anahtarı devre dışı bırak, sıradakine geç.
            if status == 402 or any(
                token in low_body
                for token in (
                    "insufficient",
                    "credit",
                    "kredi",
                    "balance",
                    "bakiye",
                    "billing",
                    "quota",
                    "daily limit",
                    "günlük",
                )
            ):
                self._mark_dead(key, last_detail)
                continue

            if status in (401, 403):
                self._mark_dead(key, last_detail)
                continue

            if status == 429:
                # Dakikalık hız limiti → biraz bekle ve sıradaki anahtarı dene.
                time.sleep(min(2.0 * attempt, 10.0))
                continue

            if status >= 500:
                time.sleep(min(1.5 * attempt, 8.0))
                continue

            # Diğer 4xx: istek/parametre hatası; tekrar denemek anlamsız.
            raise EvrenError(f"EVREN OCR hatası: {last_detail}")

        raise EvrenError(
            f"EVREN OCR {OCR_MAX_ATTEMPTS} denemede tamamlanamadı. Son hata: {last_detail}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# DÖNÜŞÜM SONUCU
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class ConversionResult:
    """Bir dosyanın dönüştürme sonucu."""

    markdown: str
    pages: List[Dict[str, Any]]
    filename: str
    total_pages: int
    processed_pages: int
    elapsed_sec: float
    stats: Dict[str, int] = field(default_factory=dict)
    engine: str = "EVREN dots-ocr"
    cancelled: bool = False
    errors: List[str] = field(default_factory=list)
    file_hash: str = ""

    @property
    def fixed_loops_total(self) -> int:
        stats = self.stats or {}
        return int(
            stats.get("dot_loops_collapsed", 0)
            + stats.get("footnote_runs_collapsed", 0)
            + stats.get("duplicate_blocks_removed", 0)
            + stats.get("salawat_fixes", 0)
        )


ProgressCallback = Callable[[Dict[str, Any]], None]


# ─────────────────────────────────────────────────────────────────────────────
# YEREL BELGE DÖNÜŞTÜRÜCÜLERİ (OCR DEĞİL, 0 API ÇAĞRISI)
# ─────────────────────────────────────────────────────────────────────────────


def decode_text_bytes(raw: bytes) -> str:
    """UTF-8 / UTF-16 / windows-1256 / windows-1254 kodlamalarını otomatik çözer."""
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    sample = raw[:8192]
    probe_1256 = sample.decode("cp1256", errors="replace")
    if len(_ARABIC_LETTER_RE.findall(probe_1256)) >= 3:
        return raw.decode("cp1256", errors="replace")
    probe_1254 = sample.decode("cp1254", errors="replace")
    if sum(1 for ch in probe_1254 if ch in "çğıöşüÇĞİÖŞÜ") >= 3:
        return raw.decode("cp1254", errors="replace")
    return raw.decode("cp1256", errors="replace")


def _html_fragment_to_markdown(fragment: str) -> str:
    from bs4 import BeautifulSoup

    try:
        soup = BeautifulSoup(fragment, "lxml")
    except Exception:
        soup = BeautifulSoup(fragment, "html.parser")

    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    parts: List[str] = []
    for element in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "blockquote"]):
        text = re.sub(r"\s+", " ", element.get_text(" ", strip=True))
        if not text:
            continue
        name = element.name.lower()
        if name.startswith("h") and len(name) == 2 and name[1].isdigit():
            parts.append(f"{'#' * int(name[1])} {text}")
        elif name == "li":
            parts.append(f"- {text}")
        elif name == "blockquote":
            parts.append(f"> {text}")
        else:
            parts.append(text)

    if parts:
        return "\n\n".join(parts).strip()
    return re.sub(r"\n{3,}", "\n\n", soup.get_text("\n", strip=True)).strip()


def _docx_to_markdown(file_bytes: bytes) -> str:
    """DOCX dosyasını paragraf, başlık ve tablolarıyla Markdown'a çevirir."""
    try:
        import docx  # python-docx

        document = docx.Document(io.BytesIO(file_bytes))
        parts: List[str] = []
        for paragraph in document.paragraphs:
            text = (paragraph.text or "").strip()
            if not text:
                continue
            style_name = (getattr(paragraph.style, "name", "") or "").lower()
            if style_name.startswith("heading"):
                digits = re.findall(r"\d+", style_name)
                level = min(6, max(1, int(digits[0]) if digits else 1))
                parts.append(f"{'#' * level} {text}")
            elif style_name in ("title", "subtitle"):
                parts.append(f"# {text}" if style_name == "title" else f"## {text}")
            else:
                parts.append(text)

        for table in document.tables:
            rows: List[str] = []
            for row in table.rows:
                cells = [re.sub(r"\s+", " ", cell.text or "").strip() for cell in row.cells]
                if any(cells):
                    rows.append("| " + " | ".join(cells) + " |")
            if rows:
                parts.append("\n".join(rows))
        return "\n\n".join(parts).strip()
    except Exception:
        pass

    # Yedek: word/document.xml içinden w:p / w:t metinlerini çek.
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as archive:
            xml_bytes = archive.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paragraphs: List[str] = []
        for paragraph in root.iter(f"{ns}p"):
            texts = [node.text or "" for node in paragraph.iter(f"{ns}t")]
            line = "".join(texts).strip()
            if line:
                paragraphs.append(line)
        return "\n\n".join(paragraphs).strip()
    except Exception as exc:
        raise ValueError(f"DOCX dosyası okunamadı: {exc}") from exc


def _epub_to_markdown(file_bytes: bytes) -> str:
    """EPUB dosyasını omurga (spine) sırasına göre Markdown'a çevirir."""
    try:
        import ebooklib
        from ebooklib import epub

        book = epub.read_epub(io.BytesIO(file_bytes))
        parts: List[str] = []
        for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
            content = item.get_content()
            if isinstance(content, bytes):
                content = content.decode("utf-8", errors="replace")
            markdown = _html_fragment_to_markdown(content)
            if markdown:
                parts.append(markdown)
        if parts:
            return "\n\n".join(parts).strip()
    except Exception:
        pass

    # Yedek: ZIP içindeki .xhtml/.html dosyalarını doğal sırayla oku.
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as archive:
            names = sorted(
                (
                    name
                    for name in archive.namelist()
                    if name.lower().endswith((".xhtml", ".html", ".htm"))
                ),
                key=lambda value: [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", value)],
            )
            parts = []
            for name in names:
                fragment = archive.read(name).decode("utf-8", errors="replace")
                markdown = _html_fragment_to_markdown(fragment)
                if markdown:
                    parts.append(markdown)
        return "\n\n".join(parts).strip()
    except Exception as exc:
        raise ValueError(f"EPUB dosyası okunamadı: {exc}") from exc


def convert_local_document(file_bytes: bytes, filename: str) -> str:
    """DOCX / EPUB / HTML / TXT / MD dosyalarını yerel olarak Markdown'a çevirir."""
    ext = Path(filename).suffix.lower()
    if ext == ".docx":
        return _docx_to_markdown(file_bytes)
    if ext == ".epub":
        return _epub_to_markdown(file_bytes)
    if ext in (".htm", ".html"):
        return _html_fragment_to_markdown(decode_text_bytes(file_bytes))
    if ext in (".txt", ".md"):
        text = decode_text_bytes(file_bytes)
        if ext == ".md":
            return text.strip()
        paragraphs = [re.sub(r"[ \t]+", " ", line).strip() for line in text.replace("\r\n", "\n").split("\n")]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(paragraphs)).strip()
    raise ValueError(f"Desteklenmeyen yerel belge türü: {ext}")


# ─────────────────────────────────────────────────────────────────────────────
# ANA DÖNÜŞTÜRÜCÜ
# ─────────────────────────────────────────────────────────────────────────────


class EvrenOCRConverter:
    """PDF, görsel ve belgeleri yalnızca EVREN ``dots-ocr`` ile Markdown'a çevirir."""

    def __init__(
        self,
        api_keys: Any,
        base_url: str = EVREN_API_BASE_URL,
        dpi: int = DEFAULT_RENDER_DPI,
        jpeg_quality: int = DEFAULT_JPEG_QUALITY,
        max_workers: int = DEFAULT_WORKERS,
        timeout: float = OCR_HTTP_TIMEOUT_SEC,
        use_preprocessing: bool = True,
        use_cache: bool = True,
        cache_db_path: Optional[Path] = None,
    ) -> None:
        self.client = EvrenClient(api_keys, base_url=base_url, timeout=timeout)
        self.dpi = int(dpi or DEFAULT_RENDER_DPI)
        self.jpeg_quality = int(jpeg_quality or DEFAULT_JPEG_QUALITY)
        self.max_workers = max(MIN_WORKERS, min(MAX_WORKERS, int(max_workers or DEFAULT_WORKERS)))
        self.use_preprocessing = bool(use_preprocessing)
        self.use_cache = bool(use_cache)
        self.cache: Optional[OCRPageCache] = None
        if self.use_cache:
            try:
                self.cache = OCRPageCache(cache_db_path)
            except Exception:
                self.cache = None

    def close(self) -> None:
        self.client.close()
        if self.cache is not None:
            try:
                self.cache.close()
            except Exception:
                pass
            self.cache = None

    def __enter__(self) -> "EvrenOCRConverter":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # -- Tek sayfa işleme ---------------------------------------------------

    def _process_page(
        self,
        page_number: int,
        jpeg_bytes: bytes,
        image: Image.Image,
    ) -> Dict[str, Any]:
        """Bir sayfayı (gerekirse OpenCV ön-iyileştirme sonrası) EVREN'e gönderir;
        gerekirse sayfayı ortadan bölüp yeniden okur."""
        preprocessed = False
        if self.use_preprocessing:
            try:
                processed_bytes = preprocess_arabic_page(jpeg_bytes)
                if processed_bytes and processed_bytes != jpeg_bytes:
                    jpeg_bytes = processed_bytes
                    processed_image = load_image_grayscale(processed_bytes)
                    if processed_image is not None:
                        image = processed_image
                        preprocessed = True
            except Exception:
                preprocessed = False

        raw_text = self.client.ocr_page(jpeg_bytes)
        stats = _empty_stats()
        split_used = False
        split_clean = ""

        should_split, split_reason = should_split_page(raw_text, image)
        if should_split:
            top_img, bottom_img = split_image_halves(image)
            try:
                top_raw = self.client.ocr_page(
                    image_to_jpeg_bytes(top_img, self.jpeg_quality)
                )
                bottom_raw = self.client.ocr_page(
                    image_to_jpeg_bytes(bottom_img, self.jpeg_quality)
                )
                merged = merge_split_texts(top_raw, bottom_raw)
                split_clean, split_stats = clean_ocr_text(merged)

                # Bölme sonucu boş/anlamsız çıktıysa orijinal okumaya geri dön.
                if meaningful_arabic_length(split_clean) >= 20 or not raw_text.strip():
                    raw_text = merged
                    stats = split_stats
                    split_used = True
                else:
                    stats = _empty_stats()
            except Exception:
                # Bölme denemesi başarısız olsa bile ilk okuma kaybolmaz.
                stats = _empty_stats()

        if split_used:
            cleaned = split_clean
        else:
            cleaned, clean_stats = clean_ocr_text(raw_text)
            _add_stats(stats, clean_stats)
        stats["split_pages"] = 1 if split_used else 0
        stats["preprocessed_pages"] = 1 if preprocessed else 0

        return {
            "page_number": page_number,
            "markdown": cleaned,
            "stats": stats,
            "split": split_used,
            "split_reason": split_reason if split_used else "",
            "error": "",
        }

    # -- İlerleme bildirimi -------------------------------------------------

    @staticmethod
    def _progress_payload(
        filename: str,
        done: int,
        total: int,
        page_number: int,
        elapsed: float,
        stats: Dict[str, int],
        preview_text: str,
        errors: List[str],
        status: str = "ocr",
    ) -> Dict[str, Any]:
        speed = (done / elapsed * 60.0) if elapsed > 0 and done > 0 else 0.0
        remaining = max(0, total - done)
        eta = (remaining / (done / elapsed)) if elapsed > 0 and done > 0 and remaining > 0 else 0.0
        return {
            "file": filename,
            "done": done,
            "total": total,
            "page_number": page_number,
            "elapsed_sec": elapsed,
            "speed_pages_per_min": speed,
            "eta_sec": eta,
            "fixed_loops": int(
                stats.get("dot_loops_collapsed", 0)
                + stats.get("footnote_runs_collapsed", 0)
                + stats.get("duplicate_blocks_removed", 0)
                + stats.get("salawat_fixes", 0)
            ),
            "split_pages": int(stats.get("split_pages", 0)),
            "cache_hits": int(stats.get("cache_hits", 0)),
            "preprocessed_pages": int(stats.get("preprocessed_pages", 0)),
            "errors": len(errors),
            "preview_text": preview_text,
            "preview_page": page_number,
            "status": status,
        }

    # -- PDF dönüştürme -----------------------------------------------------

    def convert_pdf(
        self,
        pdf_bytes: bytes,
        filename: str = "belge.pdf",
        start_page: int = 1,
        end_page: Optional[int] = None,
        progress_cb: Optional[ProgressCallback] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> ConversionResult:
        """PDF'in seçilen sayfalarını EVREN ``dots-ocr`` ile Markdown'a çevirir."""
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        t_start = time.perf_counter()
        try:
            total_doc_pages = len(doc)
            if total_doc_pages == 0:
                raise ValueError("PDF içinde sayfa bulunamadı.")

            s_page = max(1, int(start_page or 1))
            e_page = min(total_doc_pages, int(end_page or total_doc_pages))
            if s_page > e_page:
                raise ValueError(
                    f"Başlangıç sayfası ({s_page}) bitiş sayfasından ({e_page}) büyük olamaz."
                )

            selected_pages = list(range(s_page, e_page + 1))
            total_selected = len(selected_pages)
            file_hash = compute_file_hash(pdf_bytes)
            page_results: Dict[int, Dict[str, Any]] = {}
            aggregate_stats = _empty_stats()
            errors: List[str] = []
            cancelled = False

            def _consume_result(page_number: int, future: concurrent.futures.Future) -> None:
                nonlocal cancelled
                try:
                    result = future.result()
                except EvrenAuthError:
                    raise
                except EvrenError:
                    raise
                except Exception as exc:  # pragma: no cover - beklenmeyen ağ/parse hatası
                    detail = f"Sayfa {page_number}: {type(exc).__name__}: {exc}"
                    errors.append(detail)
                    result = {
                        "page_number": page_number,
                        "markdown": (
                            f"> ⚠️ **Sayfa {page_number} okunamadı.**\n>\n> {detail}"
                        ),
                        "stats": _empty_stats(),
                        "split": False,
                        "split_reason": "",
                        "error": detail,
                    }

                page_results[page_number] = result
                _add_stats(aggregate_stats, result.get("stats", {}))
                if progress_cb:
                    progress_cb(
                        self._progress_payload(
                            filename=filename,
                            done=len(page_results),
                            total=total_selected,
                            page_number=page_number,
                            elapsed=time.perf_counter() - t_start,
                            stats=aggregate_stats,
                            preview_text=result.get("markdown", ""),
                            errors=errors,
                            status="ocr",
                        )
                    )

            def _process_and_store(
                page_number: int, jpeg_bytes: bytes, pil_image: Image.Image
            ) -> Dict[str, Any]:
                """Sayfayı işler ve sonucu EVREN yanıtı alınır alınmaz SQLite'a yazar."""
                result = self._process_page(page_number, jpeg_bytes, pil_image)
                if self.cache is not None and not result.get("error"):
                    try:
                        self.cache.set_page(
                            file_hash,
                            page_number,
                            str(result.get("markdown") or ""),
                            stats=result.get("stats") or {},
                            split=bool(result.get("split")),
                            split_reason=str(result.get("split_reason") or ""),
                        )
                    except Exception:
                        pass
                return result

            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=self.max_workers, thread_name_prefix="evren-ocr"
            )
            futures: Dict[concurrent.futures.Future, int] = {}
            window = self.max_workers * 3
            fatal_error: Optional[BaseException] = None

            try:
                for page_index in selected_pages:
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        break

                    # 1) SQLite önbelleğinde bu sayfa varsa EVREN'e hiç sorma.
                    cached = (
                        self.cache.get_page(file_hash, page_index)
                        if self.cache is not None
                        else None
                    )
                    if cached is not None:
                        cached_stats = _empty_stats()
                        stored_stats = cached.get("stats") or {}
                        if isinstance(stored_stats, dict):
                            for key, value in stored_stats.items():
                                try:
                                    cached_stats[str(key)] = int(value or 0)
                                except (TypeError, ValueError):
                                    continue
                        cached_stats["cache_hits"] = 1
                        if cached.get("split") and not cached_stats.get("split_pages"):
                            cached_stats["split_pages"] = 1
                        cached_result = {
                            "page_number": page_index,
                            "markdown": str(cached.get("markdown") or ""),
                            "stats": cached_stats,
                            "split": bool(cached.get("split")),
                            "split_reason": str(cached.get("split_reason") or ""),
                            "error": "",
                            "from_cache": True,
                        }
                        page_results[page_index] = cached_result
                        _add_stats(aggregate_stats, cached_stats)
                        if progress_cb:
                            progress_cb(
                                self._progress_payload(
                                    filename=filename,
                                    done=len(page_results),
                                    total=total_selected,
                                    page_number=page_index,
                                    elapsed=time.perf_counter() - t_start,
                                    stats=aggregate_stats,
                                    preview_text=cached_result["markdown"],
                                    errors=errors,
                                    status="cache",
                                )
                            )
                        continue

                    page = doc[page_index - 1]
                    jpeg_bytes, pil_image = render_pdf_page_jpeg(
                        page, dpi=self.dpi, quality=self.jpeg_quality
                    )
                    future = executor.submit(
                        _process_and_store, page_index, jpeg_bytes, pil_image
                    )
                    futures[future] = page_index

                    if len(futures) >= window:
                        done, _ = concurrent.futures.wait(
                            futures,
                            return_when=concurrent.futures.FIRST_COMPLETED,
                        )
                        for finished in done:
                            pno = futures.pop(finished)
                            try:
                                _consume_result(pno, finished)
                            except BaseException as exc:
                                fatal_error = exc
                                break
                        if fatal_error is not None:
                            break

                if fatal_error is None:
                    for finished in concurrent.futures.as_completed(list(futures)):
                        pno = futures.pop(finished)
                        try:
                            _consume_result(pno, finished)
                        except BaseException as exc:
                            fatal_error = exc
                            break
            finally:
                if fatal_error is not None or cancelled:
                    for pending in futures:
                        pending.cancel()
                executor.shutdown(wait=True, cancel_futures=True)

            if fatal_error is not None:
                if page_results:
                    # Bir kısmı okunduysa kısmi sonucu hata notuyla döndür.
                    errors.append(f"Kritik hata: {type(fatal_error).__name__}: {fatal_error}")
                else:
                    raise fatal_error

            if not page_results:
                if cancelled:
                    return ConversionResult(
                        markdown="",
                        pages=[],
                        filename=filename,
                        total_pages=total_doc_pages,
                        processed_pages=0,
                        elapsed_sec=time.perf_counter() - t_start,
                        stats=aggregate_stats,
                        cancelled=True,
                        errors=errors,
                        file_hash=file_hash,
                    )
                raise EvrenError("Hiçbir sayfa okunamadı.")

            pages_output: List[Dict[str, Any]] = []
            markdown_parts: List[str] = []
            for page_number in sorted(page_results):
                page_md = (page_results[page_number].get("markdown") or "").strip()
                pages_output.append(
                    {
                        "page_number": page_number,
                        "markdown": page_md,
                        "from_cache": bool(page_results[page_number].get("from_cache")),
                    }
                )
                if page_md:
                    markdown_parts.append(f"<!-- Sayfa {page_number} -->\n\n{page_md}")
                else:
                    markdown_parts.append(
                        f"<!-- Sayfa {page_number} -->\n\n> ⚠️ **Bu sayfada metin bulunamadı.**"
                    )

            full_markdown = "\n\n---\n\n".join(markdown_parts).strip()
            # Belge genelinde de mükerrer blok / nokta döngüsü temizliği uygula.
            full_markdown, final_stats = clean_ocr_text(full_markdown)
            _add_stats(aggregate_stats, final_stats)

            return ConversionResult(
                markdown=full_markdown,
                pages=pages_output,
                filename=filename,
                total_pages=total_doc_pages,
                processed_pages=len(page_results),
                elapsed_sec=time.perf_counter() - t_start,
                stats=aggregate_stats,
                cancelled=cancelled,
                errors=errors,
                file_hash=file_hash,
            )
        finally:
            doc.close()

    # -- Görsel dönüştürme --------------------------------------------------

    def convert_image(
        self,
        image_bytes: bytes,
        filename: str = "belge.jpg",
        progress_cb: Optional[ProgressCallback] = None,
    ) -> ConversionResult:
        """Tek veya çok kareli görselleri EVREN ``dots-ocr`` ile Markdown'a çevirir."""
        t_start = time.perf_counter()
        pages_output: List[Dict[str, Any]] = []
        markdown_parts: List[str] = []
        aggregate_stats = _empty_stats()
        errors: List[str] = []

        with Image.open(io.BytesIO(image_bytes)) as source:
            frame_count = max(1, int(getattr(source, "n_frames", 1) or 1))
            for frame_index in range(frame_count):
                source.seek(frame_index)
                frame = _to_grayscale_on_white(ImageOps.exif_transpose(source).copy())
                jpeg_bytes = image_to_jpeg_bytes(frame, self.jpeg_quality)
                try:
                    result = self._process_page(frame_index + 1, jpeg_bytes, frame)
                except EvrenAuthError:
                    raise
                except Exception as exc:
                    detail = f"Görsel {frame_index + 1}: {type(exc).__name__}: {exc}"
                    errors.append(detail)
                    result = {
                        "page_number": frame_index + 1,
                        "markdown": f"> ⚠️ **Görsel okunamadı.**\n>\n> {detail}",
                        "stats": _empty_stats(),
                        "split": False,
                        "error": detail,
                    }
                page_md = (result.get("markdown") or "").strip()
                pages_output.append({"page_number": frame_index + 1, "markdown": page_md})
                markdown_parts.append(
                    f"<!-- Sayfa {frame_index + 1} -->\n\n{page_md}"
                    if page_md
                    else f"<!-- Sayfa {frame_index + 1} -->\n\n> ⚠️ **Bu görselde metin bulunamadı.**"
                )
                _add_stats(aggregate_stats, result.get("stats", {}))
                if progress_cb:
                    progress_cb(
                        self._progress_payload(
                            filename=filename,
                            done=frame_index + 1,
                            total=frame_count,
                            page_number=frame_index + 1,
                            elapsed=time.perf_counter() - t_start,
                            stats=aggregate_stats,
                            preview_text=page_md,
                            errors=errors,
                            status="ocr",
                        )
                    )

        full_markdown = "\n\n---\n\n".join(markdown_parts).strip()
        return ConversionResult(
            markdown=full_markdown,
            pages=pages_output,
            filename=filename,
            total_pages=frame_count,
            processed_pages=len(pages_output),
            elapsed_sec=time.perf_counter() - t_start,
            stats=aggregate_stats,
            errors=errors,
        )

    # -- Yerel belge dönüştürme --------------------------------------------

    def convert_local(
        self,
        file_bytes: bytes,
        filename: str,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> ConversionResult:
        """DOCX / EPUB / HTML / TXT / MD dosyalarını yerel olarak (OCR'siz) çevirir."""
        t_start = time.perf_counter()
        markdown = convert_local_document(file_bytes, filename)
        elapsed = time.perf_counter() - t_start
        stats = _empty_stats()
        if progress_cb:
            progress_cb(
                self._progress_payload(
                    filename=filename,
                    done=1,
                    total=1,
                    page_number=1,
                    elapsed=max(elapsed, 0.001),
                    stats=stats,
                    preview_text=markdown,
                    errors=[],
                    status="local",
                )
            )
        return ConversionResult(
            markdown=markdown,
            pages=[{"page_number": 1, "markdown": markdown}],
            filename=filename,
            total_pages=1,
            processed_pages=1,
            elapsed_sec=elapsed,
            stats=stats,
            engine="Yerel belge dönüştürücü (OCR yok)",
        )

    # -- Dosya türüne göre dağıtım -----------------------------------------

    def convert_file(
        self,
        file_bytes: bytes,
        filename: str,
        start_page: int = 1,
        end_page: Optional[int] = None,
        progress_cb: Optional[ProgressCallback] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> ConversionResult:
        """Uzantıya göre PDF / görsel / yerel belge dönüşümünü başlatır."""
        ext = Path(filename).suffix.lower()
        if ext == ".pdf":
            return self.convert_pdf(
                file_bytes,
                filename=filename,
                start_page=start_page,
                end_page=end_page,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
        if ext in SUPPORTED_IMAGE_EXTENSIONS:
            return self.convert_image(file_bytes, filename=filename, progress_cb=progress_cb)
        if ext in SUPPORTED_DOCUMENT_EXTENSIONS:
            return self.convert_local(file_bytes, filename=filename, progress_cb=progress_cb)
        raise ValueError(
            f"Desteklenmeyen dosya türü: {ext or 'uzantısız'}. "
            "Desteklenenler: PDF, PNG, JPG, WEBP, TIFF, DOCX, EPUB, TXT, MD."
        )


# ─────────────────────────────────────────────────────────────────────────────
# YARDIMCI FONKSİYONLAR (UI VE TEST İÇİN)
# ─────────────────────────────────────────────────────────────────────────────


def is_supported_file(filename: str) -> bool:
    return Path(filename).suffix.lower() in SUPPORTED_EXTENSIONS


def get_page_count(file_bytes: bytes, filename: str) -> int:
    """Dosyanın sayfa (veya görsel kare) sayısını döndürür; bilinemiyorsa 1."""
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        try:
            with fitz.open(stream=file_bytes, filetype="pdf") as doc:
                return int(len(doc))
        except Exception:
            return 0
    if ext in SUPPORTED_IMAGE_EXTENSIONS:
        try:
            with Image.open(io.BytesIO(file_bytes)) as image:
                return max(1, int(getattr(image, "n_frames", 1) or 1))
        except Exception:
            return 1
    return 1


def format_bytes(num_bytes: int) -> str:
    value = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} GB"


__all__ = [
    "ConversionResult",
    "EvrenAuthError",
    "EvrenClient",
    "EvrenCreditError",
    "EvrenError",
    "EvrenOCRConverter",
    "EvrenTermsError",
    "OCRPageCache",
    "OCR_CACHE_DB_PATH",
    "OCR_CACHE_PATH",
    "PROJECT_ROOT",
    "DEFAULT_DPI",
    "DEFAULT_JPEG_QUALITY",
    "DEFAULT_WORKERS",
    "EVREN_API_BASE_URL",
    "EVREN_OCR_MODEL",
    "SUPPORTED_EXTENSIONS",
    "apply_fihrist",
    "apply_fihrist_to_document",
    "apply_fihrist_to_markdown",
    "apply_serlevha_cleanup",
    "build_fihrist_toc",
    "build_notebooklm_chunks",
    "build_notebooklm_package",
    "build_notebooklm_zip",
    "build_notebooklm_zip_name",
    "clean_corrupted_serlevha",
    "clean_ocr_text",
    "clear_file_cache",
    "collapse_dot_runs",
    "collapse_footnote_symbol_runs",
    "compute_file_hash",
    "convert_arabic_headings",
    "convert_arabic_headings_to_markdown",
    "convert_local_document",
    "dedupe_repeated_blocks",
    "estimate_ink_ratio",
    "fix_salawat_errors",
    "format_bytes",
    "get_cached_page_count",
    "get_page_count",
    "has_dot_loop",
    "image_to_jpeg_bytes",
    "init_ocr_cache",
    "is_supported_file",
    "load_image_grayscale",
    "mask_api_key",
    "meaningful_arabic_length",
    "merge_split_texts",
    "normalize_arabic_for_match",
    "parse_api_keys",
    "preprocess_arabic_page",
    "remove_corrupted_serlevha",
    "render_pdf_page_jpeg",
    "should_split_page",
    "split_image_halves",
]
