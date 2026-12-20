"""Gemini ile otomatik kitap künyesi, dosya adı ve Markdown frontmatter üretimi.

Akış:
1. EVREN ``dots-ocr`` dönüşümü biter.
2. İlk 1-6 dolu sayfanın metni (en fazla 4000 karakter) ve dosya adı
   Gemini'ye gönderilir; dosya adı jenerik/anlamsızsa yalnızca sayfa içeriği
   esas alınır.
3. Gemini'den JSON olarak Arapça/Latin kitap adı, müellif, vefat tarihleri,
   cilt numarası ve önerilen dosya adı alınır.
4. Markdown dosyasının başına YAML frontmatter + H1 kitap başlık kartı eklenir
   ve dosya ``output/`` klasörüne yeni adıyla kaydedilir.

Bu modül **Vertex AI kullanmaz**. Yalnızca Google AI Studio ``google-genai``
SDK'sı ve ``GEMINI_API_KEY`` ile çalışır. Model sırası:
``gemini-3.5-flash-lite`` → yedek ``gemini-2.5-flash-lite``.

API anahtarı yoksa veya Gemini hata verirse sistem çökmez; güvenli yerel
fallback isimlendirme ile dosya kayıpsız teslim edilir.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = PROJECT_ROOT / "output"

GEMINI_MODELS: Tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
)

MAX_SAMPLE_PAGES = 6
MAX_SAMPLE_CHARS = 4000
MAX_OUTPUT_TOKENS = 2048

_ARABIC_LETTER_RE = re.compile(
    r"[\u0621-\u064A\u066E-\u06D3\u06FA-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]"
)
_DIACRITICS_RE = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

_FORBIDDEN_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")
_UNDERSCORE_RE = re.compile(r"_+")


class GeminiNamerError(RuntimeError):
    """Gemini künye/isimlendirme aşamasında oluşan hata."""


# ─────────────────────────────────────────────────────────────────────────────
# DOSYA ADI ANLAMLI MI? (İsim Var / İsim Yok Karar Mantığı)
# ─────────────────────────────────────────────────────────────────────────────

_GENERIC_FILENAME_WORDS = {
    "scan", "scanned", "scanner", "camscanner", "cam", "tarama", "img",
    "image", "picture", "pic", "photo", "foto", "resim", "doc", "document",
    "dosya", "belge", "file", "kitap", "book", "cilt", "volume", "vol",
    "jild", "mujallad", "pdf", "page", "sayfa", "whatsapp", "telegram",
    "download", "indir", "indirilen", "tmp", "temp", "untitled", "adsiz",
    "isimsiz", "screenshot", "ekran", "capture", "new", "yeni", "copy",
    "kopya", "final", "son", "test", "deneme", "output", "cikti",
    "book1", "kitap1", "at", "unknown", "bilinmeyen",
    # Arapça jenerik kelimeler
    "كتاب", "مجلد", "جزء", "صفحة", "وثيقة", "صورة", "ملف", "نسخة", "نسخه",
    "مخطوط", "مخطوطة", "تحميل", "تنزيل",
}

_GENERIC_FILENAME_RE = re.compile(
    r"^(?:"
    r"scan|scanned|scanner|camscanner|tarama|img|image|picture|pic|photo|foto|resim|"
    r"doc|document|dosya|belge|file|kitap|book|cilt|volume|vol|jild|"
    r"pdf|page|sayfa|whatsapp|telegram|download|indir|tmp|temp|"
    r"untitled|adsiz|isimsiz|screenshot|ekran|capture|new|yeni|copy|kopya|"
    r"final|son|test|deneme|output|cikti|"
    r"كتاب|مجلد|جزء|صفحة|وثيقة|صورة|ملف|نسخة|مخطوط|مخطوطة|تحميل|تنزيل"
    r")[\s_\-().]*\d*$",
    re.IGNORECASE,
)

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_LONG_HEX_RE = re.compile(r"^[0-9a-f]{16,}$", re.IGNORECASE)


def _strip_copy_suffix(stem: str) -> str:
    """``dosya (1)``, ``dosya - kopya``, ``dosya_copy`` eklerini temizler."""
    cleaned = stem.strip()
    cleaned = re.sub(r"\s*\(\d+\)\s*$", "", cleaned)
    cleaned = re.sub(r"[\s_\-]+(?:copy|kopya|kopyası|kopyasi)\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[\s_\-]+\d+$", "", cleaned)
    return cleaned.strip(" ._-")


def is_meaningful_filename(filename: str) -> bool:
    """Yüklenen dosya adının anlamlı bir kitap adı içerip içermediğini belirler.

    ``غاية البيان ج1.pdf``, ``Gayetul_Beyan_Cilt_17.pdf`` → True
    ``scan001.pdf``, ``12345.pdf``, ``document(1).pdf``, ``whatsapp_doc.pdf``,
    ``cilt1.pdf``, ``kitap.pdf``, UUID / rastgele rakam → False
    """
    stem = Path(str(filename or "")).stem.strip()
    if not stem:
        return False

    low = stem.lower().strip()
    base = _strip_copy_suffix(low)
    if len(base) < 3:
        return False

    if (
        _UUID_RE.match(stem)
        or _UUID_RE.match(base)
        or _LONG_HEX_RE.match(stem)
        or _LONG_HEX_RE.match(base)
    ):
        return False

    if not re.search(r"[a-zçğıöşü\u0600-\u06FF]", base):
        return False

    if _GENERIC_FILENAME_RE.match(base):
        return False

    tokens = [token for token in re.split(r"[\s_\-().]+", base) if token]
    if tokens and all(
        token in _GENERIC_FILENAME_WORDS or token.isdigit() or len(token) <= 1
        for token in tokens
    ):
        return False

    # Rastgele uzun hash / kimlik benzeri dizgiler (sesli harf az veya rakam baskın).
    if len(base) >= 12 and re.fullmatch(r"[a-z0-9]+", base):
        digits = sum(1 for ch in base if ch.isdigit())
        vowels = len(re.findall(r"[aeıioöuü]", base))
        if not vowels or (digits >= 3 and digits / len(base) >= 0.25):
            return False

    return True


def is_meaningless_filename(stem: str) -> bool:
    """Dosya adı kökü anlamsız/jenerik mi?

    ``is_meaningful_filename`` fonksiyonunun tersidir: 3 karakterden kısa,
    yalnızca rakam/tarih/tire/alt çizgi/UUID olan veya ``scan``, ``doc``,
    ``document``, ``pdf``, ``kitap``, ``book``, ``untitled``, ``adsiz``,
    ``yeni``, ``output``, ``file``, ``indir``, ``download``, ``whatsapp``,
    ``telegram``, ``camscanner``, ``cilt`` gibi jenerik kelimelerden ibaret
    adlar için ``True`` döndürür.
    """
    return not is_meaningful_filename(stem)


# ─────────────────────────────────────────────────────────────────────────────
# CİLT NUMARASI TESPİTİ
# ─────────────────────────────────────────────────────────────────────────────

_UNITS = {
    1: "الأول", 2: "الثاني", 3: "الثالث", 4: "الرابع", 5: "الخامس",
    6: "السادس", 7: "السابع", 8: "الثامن", 9: "التاسع",
}
_TEENS = {
    10: "العاشر", 11: "الحادي عشر", 12: "الثاني عشر", 13: "الثالث عشر",
    14: "الرابع عشر", 15: "الخامس عشر", 16: "السادس عشر",
    17: "السابع عشر", 18: "الثامن عشر", 19: "التاسع عشر",
}
_TENS = {
    20: "العشرون", 30: "الثلاثون", 40: "الأربعون", 50: "الخمسون",
    60: "الستون", 70: "السبعون", 80: "الثمانون", 90: "التسعون",
}


def _build_arabic_ordinals() -> List[Tuple[str, int]]:
    items: List[Tuple[str, int]] = []
    for number, word in _UNITS.items():
        items.append((word, number))
    for number, word in _TEENS.items():
        items.append((word, number))
    for tens_value, tens_word in _TENS.items():
        items.append((tens_word, tens_value))
        for unit_value, unit_word in _UNITS.items():
            if tens_value + unit_value <= 99:
                items.append((f"{unit_word} و{tens_word}", tens_value + unit_value))
    items.append(("المائة", 100))
    items.append(("المئة", 100))
    # Uzun ifadeler önce denenmeli: "السابع عشر" → 17, "السابع" → 7.
    items.sort(key=lambda pair: len(pair[0]), reverse=True)
    return items


_ARABIC_ORDINALS = _build_arabic_ordinals()
_ORDINAL_LOOKUP = {phrase: number for phrase, number in _ARABIC_ORDINALS}


def _to_int(value: Any, min_value: int = 1, max_value: int = 999) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    else:
        text = normalize_digits_to_ascii(str(value))
        match = re.search(r"\d+", text)
        if not match:
            return None
        number = int(match.group(0))
    if min_value <= number <= max_value:
        return number
    return None


def extract_volume_from_filename(filename: str) -> Optional[int]:
    """Dosya adından cilt numarasını çıkarır: ``Cilt_17``, ``cilt 17``, ``ج17``, ``volume 3``."""
    stem = normalize_digits_to_ascii(Path(str(filename or "")).stem)
    patterns = (
        r"(?:cilt|volume|vol|jild|mujallad|مجلد|جزء|ج)\s*[_\-.]?\s*(\d{1,3})",
        r"(\d{1,3})\s*[_\-.]?\s*(?:cilt|volume|vol|jild|مجلد|جزء)",
    )
    for pattern in patterns:
        match = re.search(pattern, stem, flags=re.IGNORECASE)
        if match:
            number = int(match.group(1))
            if 1 <= number <= 999:
                return number
    return None


def extract_volume_from_text(text: str) -> Optional[int]:
    """Arapça kapak/iç kapak metninden cilt numarasını çıkarır.

    Örnek: ``المجلد السابع عشر`` → 17, ``الجزء الثالث`` → 3, ``المجلد 5`` → 5.
    """
    if not text:
        return None
    plain = _DIACRITICS_RE.sub("", text)
    plain = normalize_digits_to_ascii(plain)

    candidates: List[Tuple[int, int, int]] = []  # (position, -phrase_length, value)

    for phrase, number in _ARABIC_ORDINALS:
        pattern = re.compile(
            rf"(?:المجلد|الجزء|مجلد|جزء)[ \t]+(?:ال)?{re.escape(phrase)}(?![A-Za-z\u0621-\u064A])"
        )
        for match in pattern.finditer(plain):
            candidates.append((match.start(), -len(phrase), number))

    digit_pattern = re.compile(r"(?:المجلد|الجزء|مجلد|جزء)[ \t]+(\d{1,3})")
    for match in digit_pattern.finditer(plain):
        candidates.append((match.start(), -1, int(match.group(1))))

    j_pattern = re.compile(r"(?:^|[ \t])ج[ \t]*(\d{1,3})(?![0-9])")
    for match in j_pattern.finditer(plain):
        candidates.append((match.start(), -1, int(match.group(1))))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    number = candidates[0][2]
    return number if 1 <= number <= 999 else None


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
# ÖRNEK METİN VE PROMPT
# ─────────────────────────────────────────────────────────────────────────────


def _iter_page_entries(pages: Any) -> List[Tuple[int, str]]:
    """Sayfa listesi/sözlüğünü ``(sayfa_no, ham_metin)`` çiftlerine dönüştürür."""
    entries: List[Tuple[int, str]] = []
    if isinstance(pages, dict):
        raw_items: List[Tuple[int, Any]] = []
        for position, (key, value) in enumerate(pages.items(), start=1):
            try:
                page_number = int(key)
            except (TypeError, ValueError):
                page_number = position
            raw_items.append((page_number, value))
        raw_items.sort(key=lambda pair: pair[0])
        for page_number, value in raw_items:
            if isinstance(value, dict):
                raw = str(
                    value.get("markdown")
                    or value.get("text")
                    or value.get("content")
                    or ""
                )
            else:
                raw = str(value or "")
            entries.append((page_number, raw))
        return entries

    if isinstance(pages, Iterable):
        for index, page in enumerate(pages, start=1):
            if isinstance(page, dict):
                try:
                    page_number = int(
                        page.get("page_number", page.get("page_num", index)) or index
                    )
                except (TypeError, ValueError):
                    page_number = index
                raw = str(
                    page.get("markdown")
                    or page.get("text")
                    or page.get("content")
                    or ""
                )
            else:
                page_number = index
                raw = str(page or "")
            entries.append((page_number, raw))
    return entries


def extract_first_pages_sample(pages_dict: Any, max_chars: int = 4000) -> str:
    """Çevrilen sayfalar içinden 1-6 arası boş olmayan ilk sayfaların metnini
    sayfa etiketleriyle birleştirir ve en fazla ``max_chars`` karakter döndürür.

    ``pages_dict`` bir sayfa listesi (``{"page_number": 1, "markdown": ...}``)
    veya sayfa numarası anahtarlı bir sözlük olabilir. 1-6 aralığında hiç
    dolu sayfa yoksa (ör. özel sayfa aralığı 10'dan başlıyorsa) ilk dolu
    sayfalardan yine en fazla 6 tanesi kullanılır.
    """
    limit = max(0, int(max_chars))
    if limit == 0:
        return ""
    if isinstance(pages_dict, str):
        text = _HTML_COMMENT_RE.sub("", pages_dict).strip()
        return text[:limit]

    cleaned_entries: List[Tuple[int, str]] = []
    for page_number, raw in _iter_page_entries(pages_dict):
        clean = _HTML_COMMENT_RE.sub("", raw).strip()
        if not re.sub(r"[\s\-\|]+", "", clean):
            continue
        cleaned_entries.append((page_number, clean))

    selected = [
        (page_number, text)
        for page_number, text in cleaned_entries
        if 1 <= page_number <= 6
    ]
    if not selected:
        selected = cleaned_entries
    selected = selected[:MAX_SAMPLE_PAGES]

    collected: List[str] = []
    total = 0
    for page_number, clean in selected:
        remaining = limit - total
        if remaining <= 0:
            break
        block = f"--- Sayfa {page_number} ---\n{clean}"
        if len(block) > remaining:
            block = block[:remaining]
        if not block.strip():
            break
        collected.append(block)
        total += len(block) + 2
        if total >= limit:
            break
    return "\n\n".join(collected).strip()[:limit]


def extract_sample_text(pages: Any, max_chars: int = MAX_SAMPLE_CHARS) -> str:
    """Geriye dönük uyumluluk sarmalayıcısı: ``extract_first_pages_sample``."""
    return extract_first_pages_sample(pages, max_chars=max_chars)


def _prompt_sample_escape(sample_text: str) -> str:
    return (sample_text or "").replace("```", "'''").strip()


def build_gemini_prompt(filename: str, sample_text: str) -> str:
    """Gemini'ye gönderilecek Türkçe künye çıkarma prompt'unu oluşturur."""
    meaningful = is_meaningful_filename(filename)
    if meaningful:
        filename_block = (
            f'DOSYA ADI: "{filename}"\n'
            "DOSYA ADI DEĞERLENDİRMESİ: Dosya adı anlamlı görünüyor; kitabın gerçek "
            "adını doğrulamak ve zenginleştirmek için dosya adını ilk dolu sayfalardaki "
            "metinle birlikte kullanabilirsin. Çelişki varsa sayfa içeriği esastır."
        )
    else:
        filename_block = (
            "DOSYA ADI DEĞERLENDİRMESİ: Dosya adı jenerik/anlamsız; dosya adı "
            "bilgisini tamamen yok say ve yalnızca aşağıdaki ilk dolu sayfaların "
            "içeriğini doğrudan esas al."
        )
    sample = _prompt_sample_escape(sample_text)
    return f"""Sen klasik İslamî el yazmaları ve matbu Arapça kitaplar konusunda uzman bir kütüphanecisin.

Görevin: Aşağıdaki OCR metninden (ve yalnızca anlamlıysa dosya adından) kitabın resmî künyesini çıkarıp SADECE geçerli bir JSON nesnesi döndürmek.

{filename_block}

KESİN KURALLAR:
1. Tüm künye alanlarını (kitap adı, müellif, cilt) ve dosya adını yalnızca orijinal Arapça olarak döndür; Türkçe çeviri veya Latin harfli transkripsiyon yazma.
2. Yalnızca verilen dosya adına ve OCR metnine dayan. Uydurma yapma; metinde açıkça bulunmayan bilgiyi boş string "" olarak bırak.
3. "kitap_adi_arapca": Kapak / iç kapak / ilk sayfada geçen tam Arapça başlık (alt başlık ve şerh ifadesi dahil). Örn. "غاية البيان ونادرة الأقران في فهم معاني الهداية".
4. "kisa_kitap_adi_arapca": Kitabın yaygın kısa Arapça adı. Örn. "غاية البيان" veya "الفتاوى الكبرى".
5. "kitap_adi_turkce_latin": Her zaman boş string "" bırak (Türkçe veya Latin harfli ad yazma).
6. "muellif_arapca": Müellifin tam Arapça adı, lakabı ve nisbesi. Örn. "قوام الدين أمير كاتب الإتقاني الحنفي".
7. "muellif_latin": Her zaman boş string "" bırak (Türkçe veya Latin harfli ad yazma).
8. "vefat_hicri" ve "vefat_miladi": Sadece rakam (örn. "758", "1357"). Bilinmiyorsa "".
9. "cilt_no": İç kapakta "المجلد السابع عشر" gibi açık bir cilt ifadesi varsa onu rakama çevir (17). Yoksa dosya adı anlamlıysa oradaki cilt bilgisini kullan. O da yoksa "1".
10. "onerilen_dosya_adi": Kesinlikle Türkçe veya Latin harfli kitap adı KULLANMA. Yalnızca temiz Arapça kısa kitap adı ve cilt bilgisiyle şu kalıba tam uy: "{{kisa_kitap_adi_arapca}}_ج{{cilt_no}}.md" (örnek: "الفتاوى_الكبرى_ج1.md"). Boşluk yerine "_" kullan; yasaklı karakterleri (< > : " / \\ | ? *) kullanma.
11. Kapak sayfasında OCR kaynaklı harf bozulmaları olabilir (örneğin 'شرح الهداية' yerine 'شرح الهلالات' veya 'غاية البيان' yerine 'غاية النبيين' yazmış olabilir). İlk sayfalardaki müellif adından, vefat tarihinden, bab başlıklarından ve iktibas edilen kaynaklardan kitabın GERÇEK klasik Arapça adını tespit et.
12. Yalnızca JSON döndür. Açıklama, giriş cümlesi veya ```markdown çiti ekleme.

JSON ŞEMASI:
{{
  "kitap_adi_arapca": "...",
  "kisa_kitap_adi_arapca": "...",
  "kitap_adi_turkce_latin": "",
  "muellif_arapca": "...",
  "muellif_latin": "",
  "vefat_hicri": "...",
  "vefat_miladi": "...",
  "cilt_no": "...",
  "onerilen_dosya_adi": "..."
}}

OCR ÖRNEK METNİ (ilk 1-6 dolu sayfa, en fazla 4000 karakter):
<<<METIN_BASLANGICI>>>
{sample}
<<<METIN_BITIS>>>"""


# ─────────────────────────────────────────────────────────────────────────────
# GEMINI ÇAĞRISI
# ─────────────────────────────────────────────────────────────────────────────


def _strip_code_fences(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*[ \t]*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```[ \t]*$", "", cleaned).strip()
    return cleaned


def _response_text(response: Any) -> str:
    text = getattr(response, "text", None)
    if isinstance(text, str) and text.strip():
        return text
    candidates = getattr(response, "candidates", None) or []
    for candidate in candidates:
        content = getattr(candidate, "content", None)
        parts = getattr(content, "parts", None) or []
        collected: List[str] = []
        for part in parts:
            part_text = getattr(part, "text", None)
            if part_text:
                collected.append(str(part_text))
        if collected:
            return "\n".join(collected)
    return ""


def _parse_json_response(text: str) -> Optional[Dict[str, Any]]:
    cleaned = _strip_code_fences(text)
    if not cleaned:
        return None

    # İlk { ... son } arasını dene.
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidate = cleaned[start : end + 1]
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            # Bazen sondaki virgül veya kaçış hataları olabilir.
            repaired = re.sub(r",\s*([}\]])", r"\1", candidate)
            try:
                data = json.loads(repaired)
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError:
                pass

    # Yedek: alanları tek tek regex ile çıkar.
    extracted: Dict[str, Any] = {}
    for field_name in (
        "kitap_adi_arapca",
        "kisa_kitap_adi_arapca",
        "kitap_adi_turkce_latin",
        "muellif_arapca",
        "muellif_latin",
        "vefat_hicri",
        "vefat_miladi",
        "cilt_no",
        "onerilen_dosya_adi",
    ):
        match = re.search(
            rf'"{field_name}"\s*:\s*"((?:\\.|[^"\\])*)"',
            cleaned,
        )
        if match:
            try:
                extracted[field_name] = json.loads(f'"{match.group(1)}"')
            except json.JSONDecodeError:
                extracted[field_name] = match.group(1)
    return extracted or None


def _call_gemini_json(
    api_key: str,
    prompt: str,
    model_names: Sequence[str] = GEMINI_MODELS,
) -> Tuple[Optional[Dict[str, Any]], str, str]:
    """Gemini'yi sırayla dener; ``(json_verisi, kullanılan_model, hata)`` döndürür."""
    key = (api_key or "").strip()
    if not key:
        return None, "", "GEMINI_API_KEY girilmedi"

    try:
        from google import genai
    except Exception as exc:
        return None, "", f"google-genai SDK yüklenemedi: {type(exc).__name__}: {exc}"

    types = getattr(genai, "types", None)
    if types is None:
        return None, "", "google-genai SDK types modülü bulunamadı"

    errors: List[str] = []
    # AIza... anahtarları için Vertex Express tamamen atlanır, doğrudan standart AI Studio kullanılır.
    # AQ. ile başlayan anahtarlar için önce Vertex Express (`vertexai=True`), ardından AI Studio denenir.
    if key.startswith("AIza"):
        client_modes: List[Tuple[str, bool]] = [("AI Studio", False)]
    elif key.startswith("AQ."):
        client_modes = [("Vertex Express", True), ("AI Studio", False)]
    else:
        client_modes = [("AI Studio", False)]

    for mode_label, use_vertex in client_modes:
        try:
            client = (
                genai.Client(vertexai=True, api_key=key)
                if use_vertex
                else genai.Client(api_key=key)
            )
        except Exception as exc:
            errors.append(f"{mode_label} istemci hatası: {type(exc).__name__}: {exc}")
            continue

        for model in model_names:
            try:
                config = types.GenerateContentConfig(
                    temperature=0.1,
                    max_output_tokens=MAX_OUTPUT_TOKENS,
                    response_mime_type="application/json",
                )
            except Exception as exc:
                return None, "", f"Gemini JSON yapılandırması oluşturulamadı: {type(exc).__name__}: {exc}"

            try:
                response = client.models.generate_content(
                    model=model, contents=prompt, config=config
                )
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                errors.append(f"{mode_label}/{model}: {detail}")
                # Fatura/yetki (403) veya geçersiz anahtar (401) hatasında aynı istemcide diğer modelleri boşuna deneme
                err_low = detail.lower()
                if "permission_denied" in err_low or "api_key_invalid" in err_low or "403" in err_low or "401" in err_low:
                    break
                continue

            text = _response_text(response)
            data = _parse_json_response(text)
            if data:
                return data, model, ""
            errors.append(f"{mode_label}/{model}: yanıt geçerli JSON değil")

    return None, "", " | ".join(errors)


# ─────────────────────────────────────────────────────────────────────────────
# METADATA NORMALİZASYONU VE FALLBACK
# ─────────────────────────────────────────────────────────────────────────────


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFC", str(value))
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _clean_arabic(value: Any) -> str:
    return _clean_text(value)


def _extract_death_year(value: Any) -> str:
    text = normalize_digits_to_ascii(_clean_text(value))
    match = re.search(r"\d{2,4}", text)
    return match.group(0) if match else ""


def _first_arabic_heading(sample_text: str) -> str:
    """Fallback için örnek metnin ilk kısa Arapça başlık satırını bulur.

    Dipnot sembol dizileri (``و«ف»، و«ر»...``), nokta tekrarları ve sayısal
    satırlar başlık olarak seçilmez.
    """
    plain = _HTML_COMMENT_RE.sub("", sample_text or "")
    for line in plain.splitlines():
        line = re.sub(r"^\s*(?:#{1,6}|>|[-*])\s*", "", line).strip()
        line = _clean_text(line)
        if not line or len(line) > 140:
            continue
        if "«" in line or "»" in line or "…" in line:
            continue
        arabic_letters = len(_ARABIC_LETTER_RE.findall(line))
        if arabic_letters < 4:
            continue
        visible_chars = len(re.sub(r"\s+", "", line))
        if visible_chars == 0 or (arabic_letters / visible_chars) < 0.6:
            continue
        if line.count(".") >= 2:
            continue
        if line.endswith((".", "،", "؛", ":", "؟", "!")):
            continue
        if re.search(r"([^\w\s])\1{2,}", line):
            continue
        if line.startswith(("قال ", "عن ", "حدثنا ", "أخبرنا ")):
            continue
        return line
    return ""


def _short_arabic_title(full_title: str) -> str:
    title = _clean_text(full_title)
    if not title:
        return ""
    # "غاية البيان ونادرة الأقران..." → "غاية البيان"
    head = re.split(r"\s+و(?=\S)", title, maxsplit=1)[0].strip()
    words = head.split()
    if len(words) > 4:
        words = words[:3]
    return " ".join(words)


def _sanitize_component(value: str, max_len: int = 80) -> str:
    """Dosya adı bileşenini Windows/macOS güvenli hale getirir."""
    text = _clean_text(value)
    text = _DIACRITICS_RE.sub("", text)
    text = _FORBIDDEN_FILENAME_CHARS_RE.sub("", text)
    text = text.replace("'", "").replace("’", "").replace("‘", "").replace("`", "")
    text = text.replace("&", " ve ")
    text = text.replace(",", " ").replace(";", " ").replace("(", " ").replace(")", " ")
    text = text.replace("[", " ").replace("]", " ").replace("{", " ").replace("}", " ")
    text = text.replace("–", "-").replace("—", "-")
    text = _WHITESPACE_RE.sub("_", text.strip())
    text = _UNDERSCORE_RE.sub("_", text)
    text = text.strip("._-")
    if len(text) > max_len:
        text = text[:max_len].rstrip("._-")
    return text


_WINDOWS_RESERVED_FILENAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def sanitize_filename(name: str) -> str:
    """Dosya adındaki ``/ \\ : * ? " < > |`` ve kontrol karakterlerini temizler,
    Windows/macOS için güvenli hale getirir ve ``.md`` uzantısını garanti eder.
    """
    raw = _clean_text(name)
    # Yasaklı karakterler ve yol ayırıcıları tamamen kaldırılır; böylece
    # "../../x" gibi girdiler dizin dışına taşamaz.
    raw = _FORBIDDEN_FILENAME_CHARS_RE.sub("", raw)
    raw = raw.replace("'", "").replace("’", "").replace("‘", "").replace("`", "")
    raw = raw.replace("/", "").replace("\\", "")
    raw = _WHITESPACE_RE.sub("_", raw.strip())
    raw = _UNDERSCORE_RE.sub("_", raw)
    raw = raw.strip(" ._-")

    if raw.lower().endswith(".md"):
        stem = raw[:-3].strip(" ._-")
    elif raw.lower().endswith(".markdown"):
        stem = raw[:-9].strip(" ._-")
    else:
        stem = raw
    stem = stem.strip(" ._-")
    if not stem:
        stem = "Kitap"
    if stem.split(".")[0].upper() in _WINDOWS_RESERVED_FILENAMES:
        stem = f"_{stem}"
    if len(stem) > 170:
        stem = stem[:170].rstrip(" ._-")
    if not stem:
        stem = "Kitap"
    return f"{stem}.md"


def build_recommended_filename(metadata: Dict[str, Any]) -> str:
    """Künyeden yalnızca temiz Arapça kitap adı ve cilt bilgisiyle dosya adı üretir:
    ``{cilt_no_2haneli}_{kisa_kitap_adi_arapca}_ج{cilt_no}.md``.
    Arapça başlık yoksa Türkçe/Latin uydurma ifade eklemez; orijinal dosya adını temizleyip kullanır.
    """
    cilt = _to_int(metadata.get("cilt_no")) or 1
    raw_ar = str(
        metadata.get("kisa_kitap_adi_arapca")
        or metadata.get("kitap_adi_arapca")
        or ""
    ).strip()
    short_ar = _sanitize_component(raw_ar, max_len=70)
    if short_ar and _ARABIC_LETTER_RE.search(short_ar):
        stem = f"{short_ar}_ج{cilt}"
        return sanitize_filename(stem + ".md")

    source_stem = Path(str(metadata.get("kaynak_dosya") or "")).stem.strip()
    clean_source = _sanitize_component(source_stem, max_len=120)
    return sanitize_filename((clean_source or "document") + ".md")


def _is_valid_recommended_name(name: str, cilt: int) -> bool:
    candidate = _clean_text(name)
    if not candidate.lower().endswith(".md"):
        return False
    if _FORBIDDEN_FILENAME_CHARS_RE.search(candidate):
        return False
    stem = candidate[:-3]
    # Türkçe veya Latin harf içeren önerileri reddet (yalnızca Arapça + rakam + ayraç)
    if re.search(r"[A-Za-zçğıöşüÇĞİÖŞÜâîûÂÎÛ]", stem):
        return False
    if not _ARABIC_LETTER_RE.search(stem):
        return False
    return len(candidate) <= 180


def normalize_metadata(
    raw: Dict[str, Any],
    filename: str,
    sample_text: str,
    source: str = "gemini",
    model: str = "",
) -> Dict[str, Any]:
    """Gemini JSON'ını güvenli, eksiksiz metadata sözlüğüne dönüştürür."""
    data = raw if isinstance(raw, dict) else {}

    cilt = _to_int(data.get("cilt_no"))
    if cilt is None:
        cilt = extract_volume_from_text(sample_text)
    if cilt is None and is_meaningful_filename(filename):
        cilt = extract_volume_from_filename(filename)
    if cilt is None:
        cilt = 1

    title_ar = _clean_arabic(data.get("kitap_adi_arapca"))
    short_ar = _clean_arabic(data.get("kisa_kitap_adi_arapca"))
    if not title_ar:
        title_ar = _first_arabic_heading(sample_text)
    if not short_ar:
        short_ar = _short_arabic_title(title_ar)

    muellif_ar = _clean_arabic(data.get("muellif_arapca"))
    vefat_hicri = _extract_death_year(data.get("vefat_hicri"))
    vefat_miladi = _extract_death_year(data.get("vefat_miladi"))

    metadata: Dict[str, Any] = {
        "kitap_adi_arapca": title_ar,
        "kisa_kitap_adi_arapca": short_ar,
        "kitap_adi_turkce_latin": "",
        "muellif_arapca": muellif_ar,
        "muellif_latin": "",
        "vefat_hicri": vefat_hicri,
        "vefat_miladi": vefat_miladi,
        "cilt_no": str(cilt),
        "kaynak_dosya": str(filename or ""),
        "metadata_source": source,
        "gemini_model": model,
        "gemini_error": "",
    }

    gemini_name = _clean_text(data.get("onerilen_dosya_adi"))
    if _is_valid_recommended_name(gemini_name, cilt):
        metadata["onerilen_dosya_adi"] = sanitize_filename(gemini_name)
    else:
        metadata["onerilen_dosya_adi"] = build_recommended_filename(metadata)
    return metadata


def fallback_metadata(
    filename: str,
    sample_text: str = "",
    reason: str = "",
) -> Dict[str, Any]:
    """Gemini yoksa / hata verirse Türkçe ifade eklemeden orijinal dosya adını temizleyip kullanır."""
    stem = Path(str(filename or "")).stem.strip()
    meaningful = is_meaningful_filename(filename)
    has_arabic_stem = bool(_ARABIC_LETTER_RE.search(stem))

    title_ar = ""
    if meaningful and has_arabic_stem:
        title_ar = _clean_text(stem)
    if not title_ar:
        heading = _first_arabic_heading(sample_text)
        if heading:
            title_ar = heading

    cilt = (
        extract_volume_from_text(sample_text)
        or (extract_volume_from_filename(filename) if meaningful else None)
        or 1
    )

    clean_orig_stem = _sanitize_component(stem, max_len=140)
    fallback_filename = sanitize_filename((clean_orig_stem or "document") + ".md")

    metadata: Dict[str, Any] = {
        "kitap_adi_arapca": title_ar,
        "kisa_kitap_adi_arapca": _short_arabic_title(title_ar),
        "kitap_adi_turkce_latin": "",
        "muellif_arapca": "",
        "muellif_latin": "",
        "vefat_hicri": "",
        "vefat_miladi": "",
        "cilt_no": str(cilt),
        "kaynak_dosya": str(filename or ""),
        "metadata_source": "fallback",
        "gemini_model": "",
        "gemini_error": reason,
        "onerilen_dosya_adi": fallback_filename,
    }
    return metadata


# ─────────────────────────────────────────────────────────────────────────────
# MARKDOWN FRONTMATTER + H1 KART + KAYIT
# ─────────────────────────────────────────────────────────────────────────────


def _yaml_quote(value: Any) -> str:
    """YAML için güvenli çift tırnaklı skaler üretir (JSON string sözdizimi YAML'da geçerlidir)."""
    return json.dumps(_clean_text(value), ensure_ascii=False)


def _compute_hijri_century_info(vefat_hicri: str, vefat_miladi: str = "") -> Tuple[int, int, str]:
    """Hicrî vefat yılından `(hicri_asir, miladi_yy, asir_klasoru)` hesaplar (eski CenturyArchiver formülü)."""
    h_year = _to_int(vefat_hicri, min_value=1, max_value=1600)
    if h_year:
        h_asir = (h_year - 1) // 100 + 1
        m_year = _to_int(vefat_miladi, min_value=500, max_value=2200) or (
            h_year - (h_year // 33) + 622
        )
        m_yy = (m_year - 1) // 100 + 1
        return h_asir, m_yy, f"{h_asir:02d}_Hicri_{h_asir}_Asir (Miladi_{m_yy}_YY)"
    return 0, 0, "00_Asri_Belirsiz_Eserler"


def _arabic_volume_label(cilt_no: int) -> str:
    n = max(1, int(cilt_no or 1))
    ordinals = {
        1: "الجزء الأول", 2: "الجزء الثاني", 3: "الجزء الثالث", 4: "الجزء الرابع",
        5: "الجزء الخامس", 6: "الجزء السادس", 7: "الجزء السابع", 8: "الجزء الثامن",
        9: "الجزء التاسع", 10: "الجزء العاشر",
    }
    if n in ordinals:
        return ordinals[n]
    return f"المجلد {n}"


def build_frontmatter(metadata: Dict[str, Any], source_filename: str) -> str:
    """Markdown dosyasının başına eklenecek standart Arapça YAML frontmatter bloğunu üretir."""
    cilt = _to_int(metadata.get("cilt_no")) or 1
    vefat_h = str(metadata.get("vefat_hicri") or "")
    vefat_m = str(metadata.get("vefat_miladi") or "")
    h_asir, m_yy, asir_klasoru = _compute_hijri_century_info(vefat_h, vefat_m)
    cilt_ar = str(metadata.get("cilt_adi_arapca") or _arabic_volume_label(cilt))
    kitap_ar = str(metadata.get("kitap_adi_arapca") or "")
    kisa_ar = str(metadata.get("kisa_kitap_adi_arapca") or kitap_ar)
    muellif_ar = str(metadata.get("muellif_arapca") or "")
    source = "Gemini" if metadata.get("metadata_source") == "gemini" else "Yerel yedek"
    fields: List[Tuple[str, Any]] = [
        ("kitap_adi_arapca", kitap_ar),
        ("ana_kitap_adi_ar", kisa_ar),
        ("muellif_arapca", muellif_ar),
        ("vefat_hicri", vefat_h),
        ("vefat_miladi", vefat_m),
        ("hicri_asir", h_asir),
        ("miladi_yy", m_yy),
        ("asir_klasoru", asir_klasoru),
        ("cilt_no", cilt),
        ("cilt_adi_arapca", cilt_ar),
        ("kaynak_dosya", str(source_filename or metadata.get("kaynak_dosya") or "")),
        ("ocr_motoru", "EVREN dots-ocr"),
        ("metadata_kaynagi", source),
        ("arsiv_tarihi", datetime.now().strftime("%Y-%m-%d")),
    ]
    lines = ["---"]
    for key, value in fields:
        if isinstance(value, int):
            lines.append(f"{key}: {value}")
        else:
            lines.append(f"{key}: {_yaml_quote(value)}")
    lines.append("---")
    return "\n".join(lines)


def _strip_existing_frontmatter(markdown: str) -> str:
    text = (markdown or "").lstrip("\ufeff").strip()
    if text.startswith("---"):
        match = re.match(r"^---\s*\n.*?\n---\s*\n?", text, flags=re.DOTALL)
        if match:
            text = text[match.end() :].lstrip()
    return text


def _strip_placeholder_h1(markdown: str, metadata: Dict[str, Any]) -> str:
    lines = markdown.splitlines()
    if not lines:
        return markdown
    first_index = 0
    while first_index < len(lines) and not lines[first_index].strip():
        first_index += 1
    if first_index >= len(lines):
        return markdown
    first = lines[first_index].strip()
    if not first.startswith("# "):
        return markdown
    heading = first[2:].strip()
    target = str(metadata.get("kitap_adi_arapca") or "").strip()
    if heading in ("غير محدد", "عنوان غير محدد", target) or len(heading) < 3:
        return "\n".join(lines[:first_index] + lines[first_index + 1 :]).lstrip()
    return markdown


def build_title_card(metadata: Dict[str, Any], source_filename: str) -> str:
    """Markdown içindeki yalnızca Arapça H1 kitap başlık kartını üretir."""
    title_ar = _clean_text(metadata.get("kitap_adi_arapca"))
    heading = title_ar or Path(str(source_filename or "document")).stem

    author_ar = _clean_text(metadata.get("muellif_arapca")) or "—"

    hicri = _clean_text(metadata.get("vefat_hicri"))
    miladi = _clean_text(metadata.get("vefat_miladi"))
    h_asir, m_yy, _ = _compute_hijri_century_info(hicri, miladi)
    if hicri and miladi:
        death = f"{hicri} هـ / {miladi} م"
    elif hicri:
        death = f"{hicri} هـ"
    elif miladi:
        death = f"{miladi} م"
    else:
        death = "—"

    cilt = _to_int(metadata.get("cilt_no")) or 1
    cilt_ar = _clean_text(metadata.get("cilt_adi_arapca")) or _arabic_volume_label(cilt)
    source = _clean_text(source_filename or metadata.get("kaynak_dosya") or "—").replace("`", "'")
    donem = f"القرن {h_asir} هـ / {m_yy} م" if h_asir > 0 else "—"

    lines = [
        f"# {heading}",
        "",
        f"> **المؤلف:** {author_ar} ({death})",
        f"> **المجلد:** {cilt_ar} ({cilt}) · **العصر:** {donem}",
        f"> **المصدر:** `{source}` · **OCR:** EVREN `dots-ocr`",
    ]
    return "\n".join(lines)


def apply_metadata_to_markdown(
    markdown_body: str,
    metadata: Dict[str, Any],
    source_filename: str,
    toc_markdown: str = "",
) -> str:
    """Gövdenin başındaki eski frontmatter/placeholder H1'i kaldırıp yeni künyeyi ekler.

    ``toc_markdown`` verilirse YAML künyesi ve H1 kartının hemen altına,
    asıl sayfa içeriğinden önce tıklanabilir İçindekiler listesi eklenir.
    """
    body = _strip_existing_frontmatter(markdown_body or "")
    body = _strip_placeholder_h1(body, metadata)
    frontmatter = build_frontmatter(metadata, source_filename)
    card = build_title_card(metadata, source_filename)
    parts = [frontmatter, card]
    toc = (toc_markdown or "").strip()
    if toc:
        parts.append(toc)
    body = body.strip()
    if body:
        parts.append(body)
    return "\n\n".join(parts) + "\n"


def _unique_output_path(directory: Path, filename: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_filename(filename)
    stem = safe_name[:-3]
    candidate = directory / safe_name
    counter = 2
    while candidate.exists():
        candidate = directory / f"{stem}_{counter}.md"
        counter += 1
    return candidate


@dataclass
class FinalizedDocument:
    """Künye + frontmatter + kayıt sonucu."""

    markdown: str
    metadata: Dict[str, Any]
    download_name: str
    output_path: Optional[Path] = None
    save_error: str = ""


def finalize_document(
    markdown_body: str,
    metadata: Dict[str, Any],
    source_filename: str,
    output_dir: Path = OUTPUT_DIR,
    save: bool = True,
    toc_markdown: str = "",
) -> FinalizedDocument:
    """Markdown'ı frontmatter + H1 kartı (+ varsa Fihrist) ile tamamlar,
    güvenli yeni dosya adıyla ``output/`` altına kaydeder.
    """
    full_markdown = apply_metadata_to_markdown(
        markdown_body, metadata, source_filename, toc_markdown=toc_markdown
    )
    download_name = sanitize_filename(str(metadata.get("onerilen_dosya_adi") or "Kitap.md"))
    output_path: Optional[Path] = None
    save_error = ""

    if save:
        try:
            output_path = _unique_output_path(Path(output_dir), download_name)
            output_path.write_text(full_markdown, encoding="utf-8", newline="\n")
            download_name = output_path.name
            metadata["onerilen_dosya_adi"] = download_name
        except Exception as exc:
            save_error = f"{type(exc).__name__}: {exc}"
            output_path = None

    return FinalizedDocument(
        markdown=full_markdown,
        metadata=metadata,
        download_name=download_name,
        output_path=output_path,
        save_error=save_error,
    )


def generate_book_metadata(
    api_key: str,
    filename: str,
    sample_text: str,
    model_names: Sequence[str] = GEMINI_MODELS,
) -> Tuple[Optional[Dict[str, Any]], str, str]:
    """Gemini'den kitap künyesini JSON olarak alır; başarısızsa ``(None, "", hata)``."""
    prompt = build_gemini_prompt(filename, sample_text)
    data, model, error = _call_gemini_json(api_key, prompt, model_names=model_names)
    if not data:
        return None, model, error
    metadata = normalize_metadata(data, filename, sample_text, source="gemini", model=model)
    return metadata, model, ""


def generate_and_finalize(
    markdown_body: str,
    source_filename: str,
    pages: Any,
    use_gemini: bool = True,
    api_key: str = "",
    output_dir: Path = OUTPUT_DIR,
    save: bool = True,
    apply_serlevha: bool = True,
    apply_fihrist: bool = True,
) -> FinalizedDocument:
    """Dönüşüm bittiğinde çağrılan ana giriş noktası.

    1. İlk 1-6 dolu sayfadan (en fazla 4000 karakter) örnek metin hazırlar.
    2. Gemini açıksa künyeyi alır; değilse / hata varsa yerel fallback kullanır.
    3. Gemini'nin tespit ettiği Arapça kitap adıyla bozuk serlevha temizliği
       ve otomatik Fihrist (bâb/fasıl) dönüşümünü uygular.
    4. Frontmatter + H1 kartını (+ Fihrist) ekler ve ``output/`` altına kaydeder.
    """
    sample_text = extract_first_pages_sample(pages)
    metadata: Optional[Dict[str, Any]] = None
    error = ""

    if use_gemini and (api_key or "").strip():
        metadata, _model, error = generate_book_metadata(
            api_key=api_key,
            filename=source_filename,
            sample_text=sample_text,
        )
        if metadata is None:
            metadata = fallback_metadata(
                filename=source_filename,
                sample_text=sample_text,
                reason=error,
            )
    else:
        reason = "Gemini isimlendirme kapalı" if not use_gemini else "GEMINI_API_KEY girilmedi"
        metadata = fallback_metadata(
            filename=source_filename,
            sample_text=sample_text,
            reason=reason,
        )

    metadata["serlevha_removed"] = 0
    metadata["fihrist_headings"] = 0
    metadata["fihrist_entries"] = 0
    toc_markdown = ""
    if apply_serlevha or apply_fihrist:
        try:
            from . import smart_converter as _sc
        except ImportError:  # pragma: no cover - doğrudan modül çalıştırma
            import smart_converter as _sc  # type: ignore[no-redef]

        if apply_serlevha:
            markdown_body, removed = _sc.apply_serlevha_cleanup(
                markdown_body, pages, metadata
            )
            metadata["serlevha_removed"] = int(removed)
        if apply_fihrist:
            markdown_body, toc_markdown, heading_count = _sc.apply_fihrist_to_document(
                markdown_body, pages, metadata
            )
            metadata["fihrist_headings"] = int(heading_count)
            metadata["fihrist_entries"] = int(heading_count)

    return finalize_document(
        markdown_body=markdown_body,
        metadata=metadata,
        source_filename=source_filename,
        output_dir=output_dir,
        save=save,
        toc_markdown=toc_markdown,
    )


__all__ = [
    "FinalizedDocument",
    "GEMINI_MODELS",
    "MAX_SAMPLE_CHARS",
    "MAX_SAMPLE_PAGES",
    "OUTPUT_DIR",
    "apply_metadata_to_markdown",
    "build_frontmatter",
    "build_gemini_prompt",
    "build_recommended_filename",
    "build_title_card",
    "extract_first_pages_sample",
    "extract_sample_text",
    "extract_volume_from_filename",
    "extract_volume_from_text",
    "fallback_metadata",
    "finalize_document",
    "generate_and_finalize",
    "generate_book_metadata",
    "is_meaningful_filename",
    "is_meaningless_filename",
    "normalize_digits_to_ascii",
    "normalize_metadata",
    "sanitize_filename",
]
