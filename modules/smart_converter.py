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
  `google-genai` SDK (`gemini-2.5-flash`) ile sayfa sayfa muhakkik OCR yapar.
"""

from __future__ import annotations

import collections
import concurrent.futures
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

# Katı Muhakkik OCR Sistem Talimatı (Arapça + Urduca Nestalik + Osmanlıca — 250 DPI, temperature=0.0)
MUKABELE_SYSTEM_PROMPT = (
    "Sen klasik Arapça, Urduca ve Osmanlıca matbu eserler üzerinde uzman bir muhakkiksin. "
    "Sayfadaki ana metni ve çizgi altındaki tüm dipnotları tek bir kelime bile atlamadan, özetlemeden ve harfleri "
    "(özellikle noktalı harfler ve Urduca پ، چ، ڈ، ڑ، ژ، ٹ، ک، گ، ں، ے، ہ، ھ، ی karakterlerini) asla bozmadan "
    "birebir Markdown formatına aktar. Başlıkları #, ## ile işaretle; çizgi altındaki dipnotları sayfa sonunda koru. "
    "Kesinlikle kelime uydurma veya tahmin yürütme; emin olamadığın silik kelimelerin yanına `[?]` işareti koy ki mukabelede görünsün."
)

GEMINI_OCR_MODEL = "gemini-2.5-flash"
GEMINI_FALLBACK_OCR_MODEL = "gemini-2.0-flash"
OCR_RENDER_DPI = 150
OCR_JPEG_QUALITY = 85
DEFAULT_OCR_MAX_WORKERS = 24
OCR_SLIDING_WINDOW_SIZE = 32
OCR_CHECKPOINT_INTERVAL = 20
OCR_CHUNK_SIZE = OCR_CHECKPOINT_INTERVAL
OCR_HTTP_TIMEOUT_MS = 45000
OCR_FUTURE_TIMEOUT_SEC = 55.0
OCR_MAX_PAGE_RETRIES = 2

# `[?]`, `[⚠️ŞÜPHELİ: ...]` veya `[Sayfa X OCR zaman aşımı ...]` etiketlerini yakalar
SUSPICIOUS_TAG_RE = re.compile(
    r"(?:\[\s*⚠️?\s*ŞÜPHELİ\s*:[^\]]*\]|\[\s*Sayfa\s+\d+\s+OCR\s+zaman\s+aşımı[^\]]*\]|\[\?\](?!\())",
    re.IGNORECASE | re.UNICODE,
)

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
        if "ŞÜPHELİ" not in text and "şüpheli" not in text and "Şüphel" not in text:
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
    ) -> None:
        self.quota_guard = quota_guard
        self.gemini_api_key = (gemini_api_key or os.getenv("GEMINI_API_KEY") or "").strip()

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

    def _resolve_ocr_model_and_config(self, types_mod: Any) -> Tuple[str, Any]:
        """`gemini-2.5-flash` üzerinde `thinking_budget=0` (gizli düşünme tokenı = 0) ve
        `temperature=0.0` ayarını ZORUNLU aktif eder; SDK sürümü `thinking_config` desteklemiyorsa
        doğrudan doğal 0-thinking çalışan `gemini-2.0-flash` modeline geçer.
        """
        if hasattr(types_mod, "ThinkingConfig"):
            try:
                cfg = types_mod.GenerateContentConfig(
                    system_instruction=MUKABELE_SYSTEM_PROMPT,
                    temperature=0.0,
                    thinking_config=types_mod.ThinkingConfig(thinking_budget=0),
                )
                return GEMINI_OCR_MODEL, cfg
            except Exception:
                pass
        try:
            cfg = types_mod.GenerateContentConfig(
                system_instruction=MUKABELE_SYSTEM_PROMPT,
                temperature=0.0,
                thinking_config={"thinking_budget": 0},
            )
            return GEMINI_OCR_MODEL, cfg
        except Exception:
            cfg_fallback = types_mod.GenerateContentConfig(
                system_instruction=MUKABELE_SYSTEM_PROMPT,
                temperature=0.0,
            )
            return GEMINI_FALLBACK_OCR_MODEL, cfg_fallback

    def _get_checkpoint_dir(self) -> Path:
        """Geçici OCR paket (checkpoint) dosyalarının kaydedileceği klasörü döndürür."""
        storage = getattr(self.quota_guard, "storage", None)
        if storage is not None and getattr(storage, "local_root", None) is not None:
            ckpt_dir = Path(storage.local_root) / "sistem_verisi" / "ocr_checkpoints"
        else:
            ckpt_dir = Path(tempfile.gettempdir()) / "ilmi_kutuphane_ocr_checkpoints"
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        return ckpt_dir

    def _get_checkpoint_paths(self, pdf_bytes: bytes) -> Tuple[str, Path, Path]:
        sha_short = hashlib.sha256(pdf_bytes).hexdigest()[:24]
        ckpt_dir = self._get_checkpoint_dir()
        return (
            sha_short,
            ckpt_dir / f"ocr_ckpt_{sha_short}.json",
            ckpt_dir / f"ocr_partial_{sha_short}.md",
        )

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

    def clear_ocr_checkpoint(self, pdf_bytes: bytes) -> None:
        """Belirtilen PDF için kayıtlı geçici OCR checkpoint dosyalarını temizler."""
        _, ckpt_json_path, partial_md_path = self._get_checkpoint_paths(pdf_bytes)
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
        chunk_size: int = OCR_CHECKPOINT_INTERVAL,
        max_in_flight: int = OCR_SLIDING_WINDOW_SIZE,
        use_checkpoint: bool = True,
        progress_callback: Optional[Callable[[int, int, int, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """TIER-1 TAM HIZ KESİNTİSİZ KAYAR PENCERE (SLIDING WINDOW) OCR MOTORU:

        1. PAKET BEKLEME BARİYERİ YOKTUR:
           - Tek bir paylaşımlı `genai.Client` (HTTP bağlantı havuzu ortak) ve
             `ThreadPoolExecutor(max_workers=24)` kullanılır.
           - Aynı anda en fazla 32 aktif sayfa (`max_in_flight=32`) havuzda tutulur.
           - Bir sayfa tamamlandığı saniye diğer kanalları beklemeden sıradaki sayfa
             ANA THREAD üzerinde 150 DPI Gri-JPEG (`%85` kalite) olarak üretilip havuza beslenir.
        2. SIFIR PYMUPDF THREAD ÇAKIŞMASI & DÜŞÜK RAM:
           - `fitz.Document` yalnızca ana thread'de okunur; worker thread'lere sadece saf
             `jpeg_bytes` gönderilir. Bellekte aynı anda en fazla 32 sayfanın JPEG verisi bulunur.
        3. ARKA PLAN CHECKPOINT (HER 20 SAYFADA BİR):
           - Her 20 yeni sayfada bir ayrı tek-kanallı arka plan yazıcısı (`ckpt_pool`)
             hem JSON checkpoint'i hem sıralı kısmi `.md` dosyasını ve kota sayacını
             ana kayar pencereyi hiç duraklatmadan diske kaydeder.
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

        from google import genai
        from google.genai import types

        fitz_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        total_doc_pages = len(fitz_doc)

        s_page = max(1, int(start_page))
        e_page = min(total_doc_pages, int(end_page or total_doc_pages))
        if s_page > e_page:
            fitz_doc.close()
            raise ValueError("Başlangıç sayfası bitiş sayfasından büyük olamaz.")

        target_page_numbers = list(range(s_page, e_page + 1))
        total_selected = len(target_page_numbers)
        workers = max(1, min(int(max_workers or DEFAULT_OCR_MAX_WORKERS), 24, total_selected))
        window_limit = max(workers, min(int(max_in_flight or OCR_SLIDING_WINDOW_SIZE), 32))
        ckpt_every = max(5, int(chunk_size or OCR_CHECKPOINT_INTERVAL))

        active_model_box = [GEMINI_OCR_MODEL]
        model_init, ocr_gen_config = self._resolve_ocr_model_and_config(types)
        active_model_box[0] = model_init
        cfg_box = [ocr_gen_config]
        model_switch_lock = threading.Lock()

        # Tek bir paylaşımlı `genai.Client` nesnesi (TLS ve HTTP havuzu tüm 24 kanalda ortak kullanılır)
        try:
            shared_client = genai.Client(
                api_key=self.gemini_api_key,
                http_options=types.HttpOptions(timeout=OCR_HTTP_TIMEOUT_MS),
            )
        except Exception:
            shared_client = genai.Client(
                api_key=self.gemini_api_key,
                http_options={"timeout": OCR_HTTP_TIMEOUT_MS},
            )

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
                            }
            except Exception:
                completed_pages_map = {}

        pending_pages: List[int] = []
        for p_no in target_page_numbers:
            if p_no in completed_pages_map:
                resumed_count += 1
            else:
                pending_pages.append(p_no)

        recent_api_latencies: collections.deque[float] = collections.deque(maxlen=24)
        rate_limit_lock = threading.Lock()
        rate_limit_429_box = [0]
        timeout_pages_count = 0
        total_in_tokens = 0
        total_candidates_tokens = 0
        total_thoughts_tokens = 0
        unflushed_in_tok = 0
        unflushed_cand_tok = 0
        unflushed_thought_tok = 0
        unflushed_pages_cnt = 0
        last_ckpt_done_count = 0
        total_jpeg_bytes = 0
        fresh_done_count = 0
        running_cost = 0.0
        stopped_due_to_quota = False
        initial_remaining = float(initial_status["kalan_usd"])
        lock_threshold = float(initial_status.get("kilit_esigi_usd", 0.50))
        t_ocr_start = time.perf_counter()

        if resumed_count > 0 and progress_callback:
            progress_callback(
                resumed_count,
                total_selected,
                target_page_numbers[min(resumed_count - 1, total_selected - 1)],
                {
                    "cost_usd": 0.0,
                    "running_cost_usd": 0.0,
                    "pages_per_sec": 0.0,
                    "avg_api_latency_16_sec": 0.0,
                    "rate_limit_429_count": 0,
                    "avg_jpeg_kb": 0.0,
                    "resumed_from_checkpoint": resumed_count,
                    "timeout_count": 0,
                    "status": initial_status,
                },
            )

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

        started_tracker: Dict[concurrent.futures.Future[Dict[str, Any]], float] = {}
        tracker_lock = threading.Lock()

        def _single_page_api_worker(
            page_num: int,
            jpeg_bytes: bytes,
            attempt_idx: int,
            fut_box: List[Any],
        ) -> Dict[str, Any]:
            """Paylaşımlı `shared_client` üzerinden tek sayfayı OCR yapar (`fitz` nesnesi içermez)."""
            if attempt_idx > 0:
                time.sleep(1.2 * attempt_idx + random.uniform(0.05, 0.35))

            t_req0 = time.perf_counter()
            with tracker_lock:
                if fut_box:
                    started_tracker[fut_box[0]] = t_req0

            user_prompt = (
                f"Bu görüntü eserin {page_num}. sayfasıdır (tek bağımsız sayfa). "
                "Sayfadaki ana metni ve çizgi altındaki tüm dipnotları tek bir kelime veya satır bile atlamadan, "
                "özetlemeden, Arapça/Urduca/Osmanlıca noktalı harfleri (پ، چ، ڈ، ڑ، ژ، ٹ، ک، گ، ں، ے، ہ، ھ، ی) "
                "asla bozmadan birebir Markdown formatına aktar. Emin olamadığın silik kelimelerin yanına `[?]` koy. "
                "Ek açıklama, giriş cümlesi veya kod bloğu çiti (```markdown) ekleme."
            )

            with model_switch_lock:
                cur_model = active_model_box[0]
                cur_cfg = cfg_box[0]

            try:
                response = shared_client.models.generate_content(
                    model=cur_model,
                    contents=[
                        types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"),
                        user_prompt,
                    ],
                    config=cur_cfg,
                )
            except Exception as exc:
                err_low = str(exc).lower()
                if (
                    ("thinking" in err_low or "not found" in err_low or "404" in err_low)
                    and cur_model == GEMINI_OCR_MODEL
                ):
                    with model_switch_lock:
                        active_model_box[0] = GEMINI_FALLBACK_OCR_MODEL
                        cfg_box[0] = types.GenerateContentConfig(
                            system_instruction=MUKABELE_SYSTEM_PROMPT,
                            temperature=0.0,
                        )
                        fb_model = active_model_box[0]
                        fb_cfg = cfg_box[0]
                    response = shared_client.models.generate_content(
                        model=fb_model,
                        contents=[
                            types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"),
                            user_prompt,
                        ],
                        config=fb_cfg,
                    )
                else:
                    if "429" in err_low or "resource_exhausted" in err_low or "quota" in err_low:
                        with rate_limit_lock:
                            rate_limit_429_box[0] += 1
                    raise

            api_lat = time.perf_counter() - t_req0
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
            }

        def _emit_live_progress(last_page_no: int, page_cost_val: float) -> None:
            if not progress_callback:
                return
            done_total = resumed_count + fresh_done_count
            elapsed_s = max(0.001, time.perf_counter() - t_ocr_start)
            avg_lat = (
                sum(recent_api_latencies) / len(recent_api_latencies)
                if recent_api_latencies
                else 0.0
            )
            with rate_limit_lock:
                cur_429 = rate_limit_429_box[0]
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
                    "rate_limit_429_count": cur_429,
                    "avg_jpeg_kb": round(
                        (total_jpeg_bytes / max(1, fresh_done_count)) / 1024.0, 1
                    ),
                    "resumed_from_checkpoint": resumed_count,
                    "timeout_count": timeout_pages_count,
                    "status": {
                        **initial_status,
                        "kalan_usd": live_rem,
                    },
                },
            )

        ckpt_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)

        def _schedule_bg_checkpoint(
            pages_snapshot: Dict[int, Dict[str, Any]],
            in_tok_delta: int,
            cand_tok_delta: int,
            thought_tok_delta: int,
            pages_delta: int,
            model_name: str,
        ) -> None:
            def _writer() -> None:
                if use_checkpoint and pages_snapshot:
                    try:
                        self._save_ocr_checkpoint_atomic(
                            ckpt_json_path=ckpt_json_path,
                            partial_md_path=partial_md_path,
                            filename=filename,
                            sha_short=sha_short,
                            dpi=dpi,
                            pages_dict=pages_snapshot,
                        )
                    except Exception:
                        pass
                if (in_tok_delta + cand_tok_delta + thought_tok_delta) > 0:
                    try:
                        self.quota_guard.record_usage(
                            usage_metadata={
                                "prompt_token_count": in_tok_delta,
                                "candidates_token_count": cand_tok_delta,
                                "thoughts_token_count": thought_tok_delta,
                            },
                            pages_processed=pages_delta,
                            operation="cloud_ocr",
                            note=(
                                f"{filename} (+{pages_delta} sayfa, {dpi} DPI Gri-JPEG, "
                                f"{model_name}, 24-kanal kayar pencere)"
                            ),
                        )
                    except Exception:
                        pass

            ckpt_pool.submit(_writer)

        # ── KESİNTİSİZ KAYAR PENCERE (24 WORKER · MAX 32 AKTİF SAYFA) ──
        work_queue: collections.deque[Tuple[int, int]] = collections.deque(
            (p_no, 0) for p_no in pending_pages
        )
        in_flight: Dict[
            concurrent.futures.Future[Dict[str, Any]], Tuple[int, int, float]
        ] = {}

        pool = (
            concurrent.futures.ThreadPoolExecutor(max_workers=workers)
            if pending_pages
            else None
        )
        try:
            def _feed_sliding_window() -> None:
                nonlocal stopped_due_to_quota
                if pool is None:
                    return
                while work_queue and len(in_flight) < window_limit:
                    if (initial_remaining - running_cost) < lock_threshold:
                        stopped_due_to_quota = True
                        work_queue.clear()
                        break
                    next_pno, att_idx = work_queue.popleft()
                    # Ana thread'de 150 DPI Gri-JPEG üret (MuPDF C-thread çakışması %0)
                    jpeg_data = self._render_page_grayscale_jpeg(
                        fitz_doc[next_pno - 1], dpi=dpi, jpg_quality=OCR_JPEG_QUALITY
                    )
                    fut_box: List[Any] = []
                    fut = pool.submit(
                        _single_page_api_worker,
                        next_pno,
                        jpeg_data,
                        att_idx,
                        fut_box,
                    )
                    fut_box.append(fut)
                    in_flight[fut] = (next_pno, att_idx, time.perf_counter())

            _feed_sliding_window()

            while in_flight:
                done_futs, _ = concurrent.futures.wait(
                    list(in_flight.keys()),
                    timeout=0.5,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )

                for fut in done_futs:
                    meta_item = in_flight.pop(fut, None)
                    if meta_item is None:
                        continue
                    p_no, att_idx, _ = meta_item
                    with tracker_lock:
                        started_tracker.pop(fut, None)

                    try:
                        res_p = fut.result(timeout=1.0)
                        md_txt = res_p["markdown"]
                        p_t = int(res_p["prompt_tokens"])
                        c_t = int(res_p["candidates_tokens"])
                        th_t = int(res_p["thoughts_tokens"])

                        total_in_tokens += p_t
                        total_candidates_tokens += c_t
                        total_thoughts_tokens += th_t
                        unflushed_in_tok += p_t
                        unflushed_cand_tok += c_t
                        unflushed_thought_tok += th_t
                        p_cost = calculate_gemini_cost_usd(p_t, c_t, th_t)
                        running_cost = round(running_cost + p_cost, 6)

                        if not md_txt and att_idx < OCR_MAX_PAGE_RETRIES:
                            work_queue.append((p_no, att_idx + 1))
                            continue

                        completed_pages_map[p_no] = {
                            "markdown": md_txt,
                            "timed_out": False,
                        }
                        recent_api_latencies.append(float(res_p["api_latency_sec"]))
                        total_jpeg_bytes += int(res_p["jpeg_bytes_len"])
                        fresh_done_count += 1
                        unflushed_pages_cnt += 1
                        _emit_live_progress(p_no, p_cost)

                        # Her 20 sayfada bir arka planda checkpoint + kota kaydı
                        if (fresh_done_count - last_ckpt_done_count) >= ckpt_every:
                            last_ckpt_done_count = fresh_done_count
                            _schedule_bg_checkpoint(
                                pages_snapshot=dict(completed_pages_map),
                                in_tok_delta=unflushed_in_tok,
                                cand_tok_delta=unflushed_cand_tok,
                                thought_tok_delta=unflushed_thought_tok,
                                pages_delta=unflushed_pages_cnt,
                                model_name=active_model_box[0],
                            )
                            unflushed_in_tok = 0
                            unflushed_cand_tok = 0
                            unflushed_thought_tok = 0
                            unflushed_pages_cnt = 0

                    except Exception as exc:
                        err_l = str(exc).lower()
                        is_auth_err = any(
                            tok in err_l
                            for tok in (
                                "api_key_invalid",
                                "invalid api key",
                                "permission_denied",
                                "401",
                                "403",
                            )
                        )
                        if is_auth_err:
                            work_queue.clear()
                            for r_f in list(in_flight.keys()):
                                r_f.cancel()
                            in_flight.clear()
                            raise

                        if att_idx < OCR_MAX_PAGE_RETRIES:
                            work_queue.append((p_no, att_idx + 1))
                        else:
                            timeout_pages_count += 1
                            fresh_done_count += 1
                            completed_pages_map[p_no] = {
                                "markdown": f"[Sayfa {p_no} OCR zaman aşımı - tekrar denenecek]",
                                "timed_out": True,
                            }
                            _emit_live_progress(p_no, 0.0)

                # Asılı kalmış (55 sn üstü) aktif görevleri düşür ve yeniden kuyruğa al
                now_t = time.perf_counter()
                expired_futs: List[concurrent.futures.Future[Dict[str, Any]]] = []
                with tracker_lock:
                    for r_fut, (_, _, sub_ts) in list(in_flight.items()):
                        st_ts = started_tracker.get(r_fut)
                        if st_ts is not None and (now_t - st_ts) > OCR_FUTURE_TIMEOUT_SEC:
                            expired_futs.append(r_fut)
                        elif st_ts is None and (now_t - sub_ts) > (OCR_FUTURE_TIMEOUT_SEC * 3):
                            expired_futs.append(r_fut)

                for t_fut in expired_futs:
                    t_meta = in_flight.pop(t_fut, None)
                    with tracker_lock:
                        started_tracker.pop(t_fut, None)
                    t_fut.cancel()
                    if t_meta is not None:
                        t_pno, t_att, _ = t_meta
                        if t_att < OCR_MAX_PAGE_RETRIES:
                            work_queue.append((t_pno, t_att + 1))
                        else:
                            timeout_pages_count += 1
                            fresh_done_count += 1
                            completed_pages_map[t_pno] = {
                                "markdown": f"[Sayfa {t_pno} OCR zaman aşımı - tekrar denenecek]",
                                "timed_out": True,
                            }
                            _emit_live_progress(t_pno, 0.0)

                # Biten her sayfanın yerine anında sıradaki 150 DPI sayfayı havuza besle!
                _feed_sliding_window()

        finally:
            fitz_doc.close()
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
            # Kalan son sayfa/token bakiyesini arka plan yazıcısına gönder ve tamamlanmasını bekle
            if unflushed_pages_cnt > 0 or (
                unflushed_in_tok + unflushed_cand_tok + unflushed_thought_tok
            ) > 0 or timeout_pages_count > 0 or stopped_due_to_quota:
                _schedule_bg_checkpoint(
                    pages_snapshot=dict(completed_pages_map),
                    in_tok_delta=unflushed_in_tok,
                    cand_tok_delta=unflushed_cand_tok,
                    thought_tok_delta=unflushed_thought_tok,
                    pages_delta=unflushed_pages_cnt,
                    model_name=active_model_box[0],
                )
            ckpt_pool.shutdown(wait=True)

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
            self.clear_ocr_checkpoint(pdf_bytes)

        total_out_tokens = total_candidates_tokens + total_thoughts_tokens
        total_cost = calculate_gemini_cost_usd(
            total_in_tokens, total_candidates_tokens, total_thoughts_tokens
        )
        total_elapsed = max(0.001, time.perf_counter() - t_ocr_start)

        return {
            "pages": pages,
            "method": (
                f"{active_model_box[0]} Tier-1 Kayar Pencere OCR "
                f"({dpi} DPI Gri-JPEG, {workers} Kanal, Pencere={window_limit}, 0-Thinking)"
            ),
            "is_cloud_ocr": True,
            "total_cost_usd": total_cost,
            "total_input_tokens": total_in_tokens,
            "total_output_tokens": total_out_tokens,
            "total_thoughts_tokens": total_thoughts_tokens,
            "resumed_from_checkpoint": resumed_count,
            "timeout_pages_count": timeout_pages_count,
            "elapsed_sec": round(total_elapsed, 2),
            "pages_per_sec": round(fresh_done_count / total_elapsed, 2) if fresh_done_count else 0.0,
            "rate_limit_429_count": rate_limit_429_box[0],
            "stopped_due_to_quota": stopped_due_to_quota,
            "suspicious_summary": find_suspicious_items(pages),
        }
