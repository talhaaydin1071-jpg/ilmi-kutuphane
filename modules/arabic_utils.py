"""Arapça kitap/müellif metinleri için ortak normalizasyon ve cilt temizleme yardımcıları.

Bu modül özellikle şu işler için kullanılır:
- Müellif klasör adlarındaki `(ت 616 هـ)` gibi vefat bilgisini ayrıştırmak.
- `أ/إ/آ -> ا`, `ة -> ه`, `ى -> ي` normalizasyonu ile aynı ismin farklı
  yazımlarını karşılaştırmak.
- Kitap adlarından `ج 1`, `الجزء الثاني`, `المجلد 3`, `Cilt 4`, `_05`
  gibi cilt/cüz eklerini kesin olarak temizlemek ve cilt numarasını çıkarmak.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from rapidfuzz import fuzz

_ARABIC_DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_EASTERN_DIGITS_MAP = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"
)
_NON_WORD_RE = re.compile(r"[^\w\s\u0600-\u06FF\u0750-\u077F]+", re.UNICODE)

# Cilt numarası olarak yorumlanabilecek Arapça/Urduca sıra sayıları
_ARABIC_VOLUME_ORDINALS: Dict[str, int] = {
    "الأول": 1,
    "الاول": 1,
    "الأولى": 1,
    "الاولى": 1,
    "اول": 1,
    "أول": 1,
    "الثاني": 2,
    "الثانى": 2,
    "الثانية": 2,
    "الثانیة": 2,
    "دوم": 2,
    "دومین": 2,
    "الثالث": 3,
    "الثالثة": 3,
    "سوم": 3,
    "سومین": 3,
    "الرابع": 4,
    "الرابعة": 4,
    "چہارم": 4,
    "چهارم": 4,
    "الخامس": 5,
    "الخامسة": 5,
    "پنجم": 5,
    "السادس": 6,
    "السادسة": 6,
    "ششم": 6,
    "السابع": 7,
    "السابعة": 7,
    "ہفتم": 7,
    "هفتم": 7,
    "الثامن": 8,
    "الثامنة": 8,
    "ہشتم": 8,
    "هشتم": 8,
    "التاسع": 9,
    "التاسعة": 9,
    "نہم": 9,
    "نهم": 9,
    "العاشر": 10,
    "العاشرة": 10,
    "دہم": 10,
    "دهم": 10,
    "الحادي عشر": 11,
    "الحادى عشر": 11,
    "الثاني عشر": 12,
    "الثانى عشر": 12,
    "الثالث عشر": 13,
    "الرابع عشر": 14,
    "الخامس عشر": 15,
    "السادس عشر": 16,
    "السابع عشر": 17,
    "الثامن عشر": 18,
    "التاسع عشر": 19,
    "العشرون": 20,
    "العشرين": 20,
    "الحادي والعشرون": 21,
    "الحادي والعشرين": 21,
    "الثاني والعشرون": 22,
    "الثاني والعشرين": 22,
    "الثالث والعشرون": 23,
    "الثالث والعشرين": 23,
    "الرابع والعشرون": 24,
    "الرابع والعشرين": 24,
    "الخامس والعشرون": 25,
    "الخامس والعشرين": 25,
    "السادس والعشرون": 26,
    "السادس والعشرين": 26,
    "السابع والعشرون": 27,
    "السابع والعشرين": 27,
    "الثامن والعشرون": 28,
    "الثامن والعشرين": 28,
    "التاسع والعشرون": 29,
    "التاسع والعشرين": 29,
    "الثلاثون": 30,
    "الثلاثين": 30,
}

_ORDINAL_PATTERN = "|".join(
    re.escape(word) for word in sorted(_ARABIC_VOLUME_ORDINALS, key=len, reverse=True)
)

_VOLUME_WORD_PATTERN = (
    r"(?:الجزء|المجلد|الجلد|القسم|جزء|مجلد|جلد|قسم|حصہ|حصه|باب|کتاب|كتاب)"
)

# Müellif isimlerinde ortak olan ve tek başına kimlik belirtmeyen kelimeler.
_AUTHOR_STOPWORDS: Set[str] = {
    "ابن",
    "بن",
    "بنت",
    "ابو",
    "ابي",
    "ام",
    "الام",
    "الدين",
    "دين",
    "الله",
    "عبد",
    "الشيخ",
    "شيخ",
    "الاسلام",
    "اسلام",
    "الامام",
    "امام",
    "الحافظ",
    "حافظ",
    "الفقيه",
    "فقيه",
    "المحدث",
    "محدث",
    "العلامه",
    "علامه",
    "القاضي",
    "قاضي",
    "المفتي",
    "مفتي",
    "رحمه",
    "تعالى",
    "عز",
    "وجل",
    "صلى",
    "عليه",
    "وسلم",
    # Çok yaygın özel adlar tek başına kimlik vermez.
    "محمد",
    "احمد",
    "علي",
    "الحسن",
    "حسن",
    "الحسين",
    "حسين",
    "عمر",
    "عثمان",
    "يوسف",
    "ابراهيم",
    "اسماعيل",
    "يعقوب",
    "اسحاق",
    "موسي",
    "عيسي",
    "بكر",
}

_UNKNOWN_AUTHOR_MARKERS = {
    "مؤلف غير معروف",
    "مولف غير معروف",
    "مؤلف مجهول",
    "مولف مجهول",
    "مجهول",
    "belirsiz",
    "bilinmeyen muellif",
    "muellifi belirsiz",
}


def normalize_arabic_key(text: str) -> str:
    """Arapça/Urduca metni karşılaştırma için normalize eder."""
    cleaned = unicodedata.normalize("NFKC", str(text or "")).translate(
        _EASTERN_DIGITS_MAP
    )
    cleaned = _ARABIC_DIACRITICS_RE.sub("", cleaned)
    cleaned = (
        cleaned.replace("أ", "ا")
        .replace("إ", "ا")
        .replace("آ", "ا")
        .replace("ٱ", "ا")
        .replace("ة", "ه")
        .replace("ۃ", "ه")
        .replace("ى", "ي")
        .replace("ؤ", "و")
        .replace("ئ", "ي")
    )
    cleaned = cleaned.casefold()
    cleaned = _NON_WORD_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def strip_author_death_suffix(text: str) -> str:
    """Müellif adındaki `(ت 616 هـ)` ve benzeri vefat kalıplarını temizler."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    cleaned = _ARABIC_DIACRITICS_RE.sub("", cleaned).translate(_EASTERN_DIGITS_MAP)
    death_labels = (
        r"(?:المتوفى|المتوفي|متوفی|متوفى|وفاته|وفات|سن\s*وفات|تاریخ\s*وفات|"
        r"توفي|توفی|ت|v\.|ö\.|d\.)"
    )
    # `(ت 616 هـ)`, `(المتوفى: 616)` gibi parantezli kalıplar
    cleaned = re.sub(
        rf"[\(\[]\s*{death_labels}[^)\]]*[\)\]]",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Parantezsiz `ت 616 هـ`, `وفاة 616` kalıpları
    cleaned = re.sub(
        rf"(?<![\w\u0600-\u06FF]){death_labels}\s*[:：.\-_]?\s*"
        r"\d{1,4}\s*(?:هـ|ه|ھ|ہ|ہجری|هجري|hijri|h|م|m)?"
        r"(?![\w\u0600-\u06FF])",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Yalnız kalmış boş parantezler ve çift boşluklar
    cleaned = re.sub(r"[\(\[]\s*[\)\]]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip(" -،,۔:：;؛")


def extract_death_year(folder_name: str) -> Optional[Tuple[int, str]]:
    """Müellif klasör adından `(yıl, 'hicri'|'miladi')` çıkarır."""
    text = str(folder_name or "").translate(_EASTERN_DIGITS_MAP)
    if not text:
        return None
    text = _ARABIC_DIACRITICS_RE.sub("", text)

    def _calendar(raw_suffix: Optional[str]) -> str:
        suffix = (raw_suffix or "").strip().lower()
        if suffix in {"م", "m"}:
            return "miladi"
        return "hicri"

    patterns = [
        re.compile(
            r"[\(\[]\s*(?:المتوفى|المتوفي|متوفی|متوفى|وفاته|وفات|توفي|توفی|ت|v\.|ö\.|d\.)"
            r"\s*[:：.\-_]?\s*(\d{2,4})\s*(هـ|ه|ھ|ہ|ہجری|هجري|hijri|h|م|m)?\s*[\)\]]",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?<![\w\u0600-\u06FF])(?:المتوفى|المتوفي|متوفی|متوفى|وفاته|وفات|توفي|توفی|ت|v\.|ö\.|d\.)"
            r"\s*[:：.\-_]?\s*(\d{2,4})\s*(هـ|ه|ھ|ہ|ہجری|هجري|hijri|h|م|m)?"
            r"(?![\w\u0600-\u06FF])",
            re.IGNORECASE,
        ),
        # `(616 هـ)` veya `(616)` biçiminde yalnız yıl bulunan parantezler
        re.compile(
            r"[\(\[]\s*(\d{3,4})\s*(هـ|ه|ھ|ہ|ہجری|هجري|hijri|h|م|m)?\s*[\)\]]",
            re.IGNORECASE,
        ),
    ]
    for pattern in patterns:
        for match in pattern.finditer(text):
            try:
                year = int(match.group(1))
            except (TypeError, ValueError):
                continue
            if 1 <= year <= 1500:
                return year, _calendar(match.group(2) if match.lastindex and match.lastindex >= 2 else "")
    return None


def normalize_author_name(text: str) -> str:
    """Müellif adını vefat eki ve fazlalıklardan arındırıp normalize eder."""
    cleaned = strip_author_death_suffix(text)
    normalized = normalize_arabic_key(cleaned)
    if normalized in _UNKNOWN_AUTHOR_MARKERS:
        return "muekkit bilinmeyen"
    return normalized


def select_short_author_base(bases: Iterable[str]) -> str:
    """Müellif adı adayları arasından en kısa ve ayırt edici meşhur adı seçer.

    Girdi olarak vefat eki temizlenmiş adlar beklenir. Amaç uzun nesep zinciri
    yerine kısa meşhur adı korumaktır: `برهان الدين ابن مازه البخاري` yerine
    `ابن مازه`, `أبو حامد محمد الغزالي` yerine `الغزالي`.

    Seçim sırası:
    1. Ayırt edici çekirdek kelimesi olan adlar,
    2. başka adayın çekirdek kelimelerinin alt kümesi olan (daha kısa) adlar,
    3. en az çekirdek kelimeye sahip ad,
    4. eşitlikte `ابن` gibi yapıları koruyan daha çok kelimeli ad,
    5. en kısa yazım.
    """
    candidates: List[Dict[str, Any]] = []
    for raw in bases:
        base = strip_author_death_suffix(str(raw or ""))
        norm = normalize_author_name(base)
        if not norm:
            continue
        tokens = norm.split()
        core = _author_core_tokens(norm)
        candidates.append(
            {
                "base": base,
                "norm": norm,
                "tokens": tokens,
                "core": core,
            }
        )
    if not candidates:
        return ""

    all_cores = [c["core"] for c in candidates if c["core"]]

    def _score(candidate: Dict[str, Any]) -> Tuple[int, int, int, int, int, int, int]:
        core = candidate["core"]
        is_subset = any(core and core < other for other in all_cores)
        meaningful = any(len(token) >= 3 for token in core)
        return (
            0 if core else 1,
            0 if meaningful else 1,
            0 if is_subset else 1,
            len(core),
            -len(candidate["tokens"]),
            len(candidate["norm"]),
            len(candidate["base"]),
        )

    best = min(candidates, key=_score)
    return str(best["base"]) or str(best["norm"])


def _author_core_tokens(normalized_name: str) -> Set[str]:
    tokens = [t for t in normalized_name.split() if len(t) >= 2]
    return {t for t in tokens if t not in _AUTHOR_STOPWORDS and not t.isdigit()}


def author_name_similarity(name_a: str, name_b: str) -> float:
    """İki müellif adı arasındaki 0-100 arası benzerlik puanını döndürür."""
    norm_a = normalize_author_name(name_a)
    norm_b = normalize_author_name(name_b)
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 100.0
    ratio = max(
        float(fuzz.ratio(norm_a, norm_b)),
        float(fuzz.token_sort_ratio(norm_a, norm_b)),
        float(fuzz.token_set_ratio(norm_a, norm_b)),
        float(fuzz.partial_ratio(norm_a, norm_b)) * 0.97,
    )
    core_a = _author_core_tokens(norm_a)
    core_b = _author_core_tokens(norm_b)
    if core_a and core_b:
        common = core_a & core_b
        if not common:
            # Yalnızca "ابن/الدين/محمد" gibi ortak kelimeler varsa puanı düşür.
            ratio = min(ratio, 72.0)
        elif len(common) == 1 and len(core_a) > 2 and len(core_b) > 2:
            ratio = max(ratio, 78.0)
    return round(min(100.0, ratio), 2)


def author_folders_match(folder_a: str, folder_b: str) -> Tuple[bool, float, str]:
    """İki müellif klasörünün aynı müellife ait olup olmadığını döndürür.

    Dönüş: `(eşleşti_mi, puan, gerekçe)`.
    Aynı Hicrî/Miladî vefat yılı, kullanıcı talebi doğrultusunda güçlü bir
    birleştirme sinyalidir. Farklı yıllarda ise yüksek isim benzerliği aranır.
    """
    name_a = normalize_author_name(folder_a)
    name_b = normalize_author_name(folder_b)
    if not name_a or not name_b:
        return False, 0.0, ""
    if name_a == name_b:
        return True, 100.0, "ayni_ad"

    score = author_name_similarity(folder_a, folder_b)
    death_a = extract_death_year(folder_a)
    death_b = extract_death_year(folder_b)

    if death_a and death_b:
        year_a, cal_a = death_a
        year_b, cal_b = death_b
        if cal_a == cal_b and year_a == year_b:
            # Aynı vefat yılı: farklı yazımlar aynı müellif kabul edilir.
            return True, max(score, 65.0), f"ayni_vefat_yili:{year_a}"
        if score >= 90.0:
            return True, score, "isim_benzerligi"
        return False, score, ""

    if score >= 86.0:
        return True, score, "isim_benzerligi"
    if score >= 78.0:
        core_a = _author_core_tokens(name_a)
        core_b = _author_core_tokens(name_b)
        if core_a & core_b:
            return True, score, "ortak_ozel_ad"
    return False, score, ""


def _resolve_ordinal(raw: str) -> Optional[int]:
    key = _ARABIC_DIACRITICS_RE.sub("", str(raw or "")).strip()
    if key in _ARABIC_VOLUME_ORDINALS:
        return _ARABIC_VOLUME_ORDINALS[key]
    normalized = normalize_arabic_key(key)
    for word, number in _ARABIC_VOLUME_ORDINALS.items():
        if normalize_arabic_key(word) == normalized:
            return number
    return None


def extract_volume_number(text: str) -> Optional[int]:
    """Metinden (dosya/klasör/kitap adı) açık cilt numarasını çıkarır."""
    raw = str(text or "").strip()
    if not raw:
        return None
    raw = _ARABIC_DIACRITICS_RE.sub("", raw).translate(_EASTERN_DIGITS_MAP)
    # Uzantıyı koru ama karşılaştırmada dosya kökünü de dene.
    candidates = [raw]
    if "." in raw:
        candidates.append(raw.rsplit(".", 1)[0])

    ordinal_group = _ORDINAL_PATTERN
    patterns = [
        # `الجزء الثاني`, `المجلد ٣`, `ج 1`, `جلد 4`, `حصہ 2`
        re.compile(
            rf"(?<![\w\u0600-\u06FF])(?:الجزء|المجلد|الجلد|القسم|جزء|مجلد|جلد|قسم|حصہ|حصه)"
            rf"\s*[:：.\-_]?\s*({ordinal_group}|\d{{1,3}})(?![\w\u0600-\u06FF])",
            re.IGNORECASE,
        ),
        re.compile(
            rf"(?<![\w\u0600-\u06FF])ج\s*[:：.\-_]?\s*({ordinal_group}|\d{{1,3}})(?![\w\u0600-\u06FF])",
            re.IGNORECASE,
        ),
        # `Cilt 4`, `Vol. 3`, `Part 2`, `1. Cilt`, `Cilt IV`
        re.compile(
            r"(?<![A-Za-z0-9])(?:cilt|clt|vol(?:ume)?|tome|tom|part|book|kitap|kitab|bölüm|bolum)"
            r"\s*[:：.\-_]?\s*(\d{1,3}|[ivxlcdm]+)(?![A-Za-z0-9])",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?<![A-Za-z0-9])(\d{1,3}|[ivxlcdm]+)\s*[\.\)]?\s*"
            r"(?:cilt|clt|vol(?:ume)?|tome|tom|part|book|kitap|kitab|bölüm|bolum)(?![A-Za-z0-9])",
            re.IGNORECASE,
        ),
    ]
    for candidate in candidates:
        for pattern in patterns:
            for match in pattern.finditer(candidate):
                token = match.group(1)
                if token.isdigit():
                    value = int(token)
                else:
                    value = _resolve_ordinal(token)
                    if value is None and re.fullmatch("[ivxlcdmIVXLCDM]+", token):
                        value = _roman_to_int(token)
                if value and 1 <= value <= 500:
                    return value

    # Yalnızca sonda kalan `_05`, `- 3`, ` 2`, `(2)` gibi ekler
    for candidate in candidates:
        match = re.search(r"(?:^|[\s_\-–—.\(])(0*\d{1,3})\s*[\)]?\s*$", candidate)
        if match:
            value = int(match.group(1))
            if 1 <= value <= 500:
                return value
        # Sonda yalnız kalan Arapça sıra sayısı: `... الثاني`
        match = re.search(
            rf"(?:^|[\s_\-–—])({ordinal_group})\s*$", candidate, re.IGNORECASE
        )
        if match:
            value = _resolve_ordinal(match.group(1))
            if value:
                return value
    return None


def _roman_to_int(value: str) -> Optional[int]:
    text = str(value or "").upper()
    roman = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    if not text or any(ch not in roman for ch in text):
        return None
    total = 0
    prev = 0
    for ch in reversed(text):
        current = roman[ch]
        if current < prev:
            total -= current
        else:
            total += current
            prev = current
    return total


def clean_book_title(title: str) -> str:
    """Kitap adından cilt/cüz/parça eklerini temizleyip saf başlığı döndürür."""
    raw = str(title or "").strip()
    if not raw:
        return ""
    cleaned = _ARABIC_DIACRITICS_RE.sub("", raw).translate(_EASTERN_DIGITS_MAP)
    original = cleaned

    # 1. Cilt ibaresi içeren parantez ve köşeli ayraçlar: `(الجزء الثاني)`, `[ج2]`
    cleaned = re.sub(
        rf"[\(\[]\s*[^)\]]{{0,70}}?(?:{_VOLUME_WORD_PATTERN}|ج|Cilt|Vol(?:ume)?|Tome|Part)"
        rf"[^)\]]{{0,70}}?[\)\]]",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    # 2. Cilt sözcüğü + numara/sıra sayısı: `الجزء الثاني`, `المجلد 3`, `ج1`
    cleaned = re.sub(
        rf"(?<![\w\u0600-\u06FF]){_VOLUME_WORD_PATTERN}"
        rf"\s*[:：.\-_]?\s*(?:{_ORDINAL_PATTERN}|\d{{1,3}})"
        rf"(?![\w\u0600-\u06FF])",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        rf"(?<![\w\u0600-\u06FF])ج\s*[:：.\-_]?\s*(?:{_ORDINAL_PATTERN}|\d{{1,3}})"
        rf"(?![\w\u0600-\u06FF])",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    # 3. Latin/Urduca cilt ibareleri: `Cilt 4`, `1. Cilt`, `Vol. 3`
    cleaned = re.sub(
        r"(?<![A-Za-z0-9])(?:cilt|clt|vol(?:ume)?|tome|tom|part|book|kitap|kitab|bölüm|bolum)"
        r"\s*[:：.\-_]?\s*(?:\d{1,3}|[ivxlcdm]+)(?![A-Za-z0-9])",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"(?<![A-Za-z0-9])(?:\d{1,3}|[ivxlcdm]+)\s*[\.\)]?\s*"
        r"(?:cilt|clt|vol(?:ume)?|tome|tom|part|book|kitap|kitab|bölüm|bolum)(?![A-Za-z0-9])",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    # 4. Sonda yalnız kalan cilt sözcüğü: `... - الجزء`
    cleaned = re.sub(
        rf"(?<![\w\u0600-\u06FF]){_VOLUME_WORD_PATTERN}\s*$",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    # 5. Sonda yalnız kalan sıra sayısı: `... الثاني`
    cleaned = re.sub(
        rf"(?<![\w\u0600-\u06FF])(?:{_ORDINAL_PATTERN})\s*$",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    # 6. Sonda kalan sayı: `_05`, `- 3`, ` 2`, `(2)`
    cleaned = re.sub(r"(?:^|[\s_\-–—.\(])0*\d{1,3}\s*[\)]?\s*$", " ", cleaned)

    # 7. Başta kalan `01_` / `01.` gibi cilt sıra önekleri
    cleaned = re.sub(r"^\s*0*\d{1,3}\s*[_\-–—]\s*", " ", cleaned)
    cleaned = re.sub(r"^\s*0*\d{1,3}\s*[\.\)]\s+", " ", cleaned)

    # 8. Ayraç ve boşluk temizliği
    cleaned = re.sub(r"[_]+", " ", cleaned)
    cleaned = re.sub(r"\s*[-–—]\s*$", " ", cleaned)
    cleaned = re.sub(r"^\s*[-–—:：]\s*", " ", cleaned)
    cleaned = re.sub(r"[\(\)\[\]\{\}]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—:：،,.;؛")
    return cleaned or original.strip()


def book_titles_match(title_a: str, title_b: str) -> Tuple[bool, float]:
    """İki kitap klasörü adının aynı esere ait olup olmadığını ölçer."""
    clean_a = clean_book_title(title_a)
    clean_b = clean_book_title(title_b)
    norm_a = normalize_arabic_key(clean_a)
    norm_b = normalize_arabic_key(clean_b)
    if not norm_a or not norm_b:
        return False, 0.0
    if norm_a == norm_b:
        return True, 100.0
    ratio = max(
        float(fuzz.ratio(norm_a, norm_b)),
        float(fuzz.token_sort_ratio(norm_a, norm_b)),
        float(fuzz.token_set_ratio(norm_a, norm_b)) * 0.98,
    )
    shorter, longer = (norm_a, norm_b) if len(norm_a) <= len(norm_b) else (norm_b, norm_a)
    if len(shorter) >= 6 and shorter in longer:
        ratio = max(ratio, 96.0)
    return (ratio >= 90.0), round(ratio, 2)


def standard_volume_filename(cilt_no: int, book_title_ar: str) -> str:
    """Yeni standart cilt dosya adını üretir: `01_<Kitap>_Cilt_01.md`."""
    number = max(1, int(cilt_no or 1))
    title = clean_book_title(book_title_ar)
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip()
    title = re.sub(r"\s+", " ", title).rstrip(". ")
    if not title:
        return f"المجلد {number:02d}.md"
    # Dosya sistemi sınırları ve `.md` uzantısının korunması için başlığı sınırla.
    title = title[:120].rstrip(" -_.,;")
    return f"{number:02d}_{title}_Cilt_{number:02d}.md"
