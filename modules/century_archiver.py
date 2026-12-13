"""Sıfır Kota Yerel Künye & Asır Tespit Motoru ve Bağımsız Kitap Arşivleyici (CenturyArchiver).

TEMEL MİMARİ KURALLARI:
1. HER DOSYA AYRI BİR KİTAPTIR: Çoklu dosya yüklendiğinde (`001.htm`, `002.htm`...
   309 adet dosya) dosyalar KESİNLİKLE birbirine eklenmez / tek dosyada birleştirilmez!
   Her dosya bağımsız bir kitap olarak işlenir, kendi künyesi kendi metninden çıkarılır
   ve kendi asır klasörünün içine AYRI KİTAP KLASÖRÜ ve AYRI `_TAM.md` olarak kaydedilir.
2. SIFIR KOTA YEREL KÜNYE VE ASIR MOTORU (0 API İSTEĞİ):
   - Toplu çeviride ve varsayılan künye tespitinde Google Gemini API KULLANILMAZ;
     böylece günlük/dakikalık Rate Limit hatasına asla takılmaz!
   - Metnin ilk 4000 karakterinden (veya HTML `<title>`, `<h1>`, Şamile künye satırlarından):
     * Kitap Adı (`الكتاب:`, `<title>`, `<h1>` veya ilk anlamlı başlık)
     * Müellif (`المؤلف:`)
     * Vefat Hicrî Yılı (`المتوفى`, `وفاته`, `ت` veya parantez içi `(... هـ)`, Arapça `٠-٩` dahil)
     * Hicrî Asır: `(hicri_yil - 1) // 100 + 1`, Miladî Yıl: `hicri_yil - hicri_yil // 33 + 622`
       -> `10_Hicri_10_Asir (Miladi_16_YY)`. Tarih yoksa -> `00_Asri_Belirsiz_Eserler`.
     * Yerel Arapça -> Türkçe transliterasyon ile `{kitap_adi_arapca} - {kitap_adi_turkce}_TAM.md`.
"""

from __future__ import annotations

import concurrent.futures
import html
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from modules.arabic_utils import (
    author_folders_match,
    author_name_similarity,
    book_titles_match,
    clean_book_title,
    extract_death_year,
    extract_volume_number,
    normalize_arabic_key,
    normalize_author_name,
    strip_author_death_suffix,
)
from modules.drive_lookup import (
    DriveLookup,
    compute_sha256,
    extract_volume_hint,
    is_meaningless_filename,
    normalize_title,
)
from modules.gdrive_manager import (
    ARCHIVE_INDEX_FILENAME,
    StorageManager,
    sanitize_filename,
)
from modules.llm_formatter import (
    build_all_outputs,
    build_bilingual_title_prefix,
    build_output_names,
    default_arabic_volume_name,
)
from modules.quota_guard import QuotaGuard
from modules.smart_converter import (
    BASEER_DEFAULT_MODEL,
    BASEER_DEFAULT_WORKERS,
    EVREN_DEFAULT_MODEL,
    EVREN_DEFAULT_WORKERS,
    GEMINI_OCR_MODEL,
    LOCAL_ZERO_QUOTA_EXTENSIONS,
    SmartConverter,
    analyze_pdf,
    fast_html_bytes_to_markdown,
    find_suspicious_items,
    natural_sort_key,
    parse_api_key_list,
    render_pdf_page_png,
)

BOOK_CATALOG_FILENAME = "künye_ve_fihrist.json"
UNKNOWN_CENTURY_FOLDER = "00_Asri_Belirsiz_Eserler"

_ARABIC_CHARS_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F]")
_ARABIC_DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670\u0640]")
_EASTERN_DIGITS_MAP = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

# Şemsî (Güneş) harfler: "el-" harf-i tarifini kendi sesine benzeştirir (er-Risâle, es-Salât, eş-Şehâde)
_SUN_LETTERS: Dict[str, str] = {
    "ت": "et-",
    "ث": "es-",
    "د": "ed-",
    "ذ": "ez-",
    "ر": "er-",
    "ز": "ez-",
    "س": "es-",
    "ش": "eş-",
    "ص": "es-",
    "ض": "ed-",
    "ط": "et-",
    "ظ": "ez-",
    "ل": "el-",
    "ن": "en-",
}

# Klasik Arapça eser adlarında çok sık geçen kelime ve edatların doğru Türkçe ilmî karşılıkları
_COMMON_WORDS_TR: Dict[str, str] = {
    "في": "fî",
    "فى": "fî",
    "عن": "an",
    "من": "min",
    "إلى": "ilâ",
    "الى": "ilâ",
    "على": "alâ",
    "علي": "Alî",
    "مع": "maa",
    "معها": "maahâ",
    "بين": "beyne",
    "تحت": "tahte",
    "فوق": "fevka",
    "قبل": "kable",
    "بعد": "ba'de",
    "عند": "inde",
    "بلا": "bilâ",
    "لا": "lâ",
    "ما": "mâ",
    "فيما": "fîmâ",
    "فيمن": "fîmen",
    "بما": "bimâ",
    "عما": "ammâ",
    "مما": "mimmâ",
    "وما": "ve mâ",
    "ولا": "ve lâ",
    "أو": "ev",
    "او": "ev",
    "أم": "em",
    "إذ": "iz",
    "إذا": "izâ",
    "اذا": "izâ",
    "كيف": "keyfe",
    "كل": "küll",
    "بعض": "ba'z",
    "غير": "gayr",
    "دون": "dûne",
    "حول": "havle",
    "ضد": "zıdd",
    "نحو": "nahv",
    "أهل": "ehl",
    "اهل": "ehl",
    "آل": "âl",
    "أبي": "Ebî",
    "ابي": "Ebî",
    "أبو": "Ebû",
    "ابو": "Ebû",
    "ابن": "İbn",
    "بن": "b.",
    "بنت": "Bint",
    "أم": "Ümm",
    "ام": "Ümm",
    "كتاب": "Kitâbü",
    "الكتاب": "el-Kitâb",
    "رسالة": "Risâle",
    "الرسالة": "er-Risâle",
    "رسائل": "Resâil",
    "الرسائل": "er-Resâil",
    "شرح": "Şerhu",
    "الشرح": "eş-Şerh",
    "حاشية": "Hâşiyetü",
    "الحاشية": "el-Hâşiye",
    "مختصر": "Muhtasaru",
    "المختصر": "el-Muhtasar",
    "تفسير": "Tefsîru",
    "التفسير": "et-Tefsîr",
    "فتاوى": "Fetâvâ",
    "الفتاوى": "el-Fetâvâ",
    "فتوى": "Fetvâ",
    "مسألة": "Mes'ele",
    "مساله": "Mes'ele",
    "مسائل": "Mesâil",
    "المسائل": "el-Mesâil",
    "حكم": "Hükmü",
    "الحكم": "el-Hükm",
    "أحكام": "Ahkâmü",
    "احكام": "Ahkâmü",
    "الأحكام": "el-Ahkâm",
    "بيان": "Beyânü",
    "البيان": "el-Beyân",
    "رفع": "Ref'u",
    "رد": "Reddü",
    "ردع": "Red'u",
    "فتح": "Fethu",
    "الفتح": "el-Feth",
    "نور": "Nûru",
    "النور": "en-Nûr",
    "درر": "Dürerü",
    "الدرر": "ed-Dürer",
    "غرر": "Gurerü",
    "الاستصحاب": "el-İstishâb",
    "الإستصحاب": "el-İstishâb",
    "الاشباه": "el-Eşbâh",
    "الأشباه": "el-Eşbâh",
    "والنظائر": "ve'n-Nezâir",
    "صحيح": "Sahîhu",
    "الصحيح": "es-Sahîh",
    "سنن": "Sünenü",
    "السنن": "es-Sünen",
    "مسند": "Müsnedü",
    "المسند": "el-Müsned",
    "جامع": "Câmiu",
    "الجامع": "el-Câmi",
    "مجموع": "Mecmûu",
    "المجموع": "el-Mecmû",
    "تاريخ": "Târîhu",
    "التاريخ": "et-Târîh",
    "طبقات": "Tabakâtü",
    "الطبقات": "et-Tabakât",
    "سير": "Siyeru",
    "السير": "es-Siyer",
    "عمدة": "Umdetü",
    "العمدة": "el-Umde",
    "غاية": "Gâyetü",
    "الغاية": "el-Gâye",
    "نهاية": "Nihâyetü",
    "النهاية": "en-Nihâye",
    "بداية": "Bidâyetü",
    "البداية": "el-Bidâye",
    "هدية": "Hediyyetü",
    "تحفة": "Tuhfetü",
    "التحفة": "et-Tuhfe",
    "خلاصة": "Hulâsatü",
    "كشف": "Keşfü",
    "إبراز": "İbrâzü",
    "ابراز": "İbrâzü",
    "ترويح": "Tervîhu",
    "قوت": "Kûtü",
    "خير": "Hayru",
    "الخبر": "el-Haber",
    "البشر": "el-Beşer",
    "أذان": "Ezân",
    "اذان": "Ezân",
    "صلاة": "Salât",
    "الصلاة": "es-Salât",
    "زكاة": "Zekât",
    "الزكاة": "ez-Zekât",
    "صوم": "Savm",
    "الصوم": "es-Savm",
    "حج": "Hacc",
    "الحج": "el-Hacc",
    "نكاح": "Nikâh",
    "النكاح": "en-Nikâh",
    "طلاق": "Talâk",
    "الطلاق": "et-Talâk",
    "وقف": "Vakf",
    "الوقف": "el-Vakf",
    "بيع": "Bey'",
    "البيع": "el-Bey'",
    "دعوى": "Da'vâ",
    "الدعوى": "ed-Da'vâ",
    "شهادة": "Şehâde",
    "الشهادة": "eş-Şehâde",
    "يمين": "Yemîn",
    "اليمين": "el-Yemîn",
    "نذر": "Nezr",
    "النذر": "en-Nezr",
    "شرب": "Şürb",
    "الدخان": "ed-Duhân",
    "رمضان": "Ramazân",
    "جمعة": "Cum'a",
    "الجمعة": "el-Cum'a",
    "العصر": "el-Asr",
    "والعشاء": "ve'l-İşâ",
    "العشاء": "el-İşâ",
    "القبلة": "el-Kıble",
    "القبر": "el-Kabr",
    "الميت": "el-Meyyit",
    "المبسوط": "el-Mebsut",
    "الهداية": "el-Hidâye",
    "المغني": "el-Muğnî",
    "الموطأ": "el-Muvatta",
    "المستصفى": "el-Müstasfâ",
    "المحصول": "el-Mahsûl",
    "الموافقات": "el-Muvâfakât",
    "الكشاف": "el-Keşşâf",
    # Urduca yaygın kelime ve edatlar (yalnızca Latin transliterasyon üretimi için)
    "کتاب": "Kitâb",
    "رسالہ": "Risâle",
    "فتاوی": "Fetâvâ",
    "تذکرہ": "Tezkire",
    "سیرت": "Sîret",
    "تاریخ": "Târîh",
    "معارف": "Maârif",
    "ملفوظات": "Melfûzât",
    "مکتوبات": "Mektûbât",
    "خطبات": "Hutabât",
    "افادات": "İfâdât",
    "جلد": "Cild",
    "حصہ": "Hisse",
    "کی": "kî",
    "کے": "ke",
    "کا": "kâ",
    "میں": "meyn",
    "اور": "aur",
    "پر": "per",
    "سے": "se",
    "کو": "ko",
    "نے": "ne",
}

_FAMOUS_ARABIC_TITLES_TR: Dict[str, str] = {
    "المبسوط": "el-Mebsut",
    "الهداية": "el-Hidâye",
    "بدائع الصنائع": "Bedâiu's-Sanâi",
    "رد المحتار": "Reddü'l-Muhtâr",
    "فتح القدير": "Fethu'l-Kadîr",
    "البحر الرائق": "el-Bahrü'r-Râik",
    "فتاوى ابن نجيم": "Fetâvâ İbn Nüceym",
    "الأشباه والنظائر": "el-Eşbâh ve'n-Nezâir",
    "المغني": "el-Muğnî",
    "المجموع": "el-Mecmû",
    "الأم": "el-Ümm",
    "الرسالة": "er-Risâle",
    "الموطأ": "el-Muvatta",
    "صحيح البخاري": "Sahîhu'l-Buhârî",
    "صحيح مسلم": "Sahîh-i Müslim",
    "فتح الباري": "Fethu'l-Bârî",
    "عمدة القاري": "Umdetü'l-Kârî",
    "عمدة الرعاية على شرح الوقاية": "Umdetü'r-Riâye alâ Şerhi'l-Vikâye",
    "إحياء علوم الدين": "İhyâu Ulûmi'd-Dîn",
}

_AR_TO_TR_MAP: Dict[str, str] = {
    "ا": "a",
    "أ": "e",
    "إ": "i",
    "آ": "â",
    "ٱ": "a",
    "ب": "b",
    "ت": "t",
    "ث": "s",
    "ج": "c",
    "ح": "h",
    "خ": "h",
    "د": "d",
    "ذ": "z",
    "ر": "r",
    "ز": "z",
    "س": "s",
    "ش": "ş",
    "ص": "s",
    "ض": "d",
    "ط": "t",
    "ظ": "z",
    "ع": "'",
    "غ": "ğ",
    "ف": "f",
    "ق": "k",
    "ك": "k",
    "ل": "l",
    "م": "m",
    "ن": "n",
    "ه": "h",
    "ة": "e",
    "و": "v",
    "ؤ": "ü",
    "ي": "y",
    "ى": "â",
    "ئ": "i",
    "ء": "'",
    # Urduca (Nestalik / UTF-8) özel harflerin Latin harf karşılıkları
    # (Orijinal Urduca metin ve `kitap_adi_arapca` alanında Urduca harfler %100 korunur!)
    "پ": "p",
    "ٹ": "t",
    "چ": "ç",
    "ڈ": "d",
    "ڑ": "r",
    "ژ": "j",
    "ک": "k",
    "گ": "g",
    "ں": "n",
    "ھ": "h",
    "ہ": "h",
    "ۂ": "e-i",
    "ۃ": "e",
    "ی": "y",
    "ے": "e",
    "ۓ": "ye",
}

_ARABIC_WORD_TO_VOL: Dict[str, int] = {
    "الأول": 1,
    "الاول": 1,
    "الأولى": 1,
    "اول": 1,
    "الثاني": 2,
    "الثانى": 2,
    "دوم": 2,
    "الثالث": 3,
    "سوم": 3,
    "الرابع": 4,
    "چہارم": 4,
    "چهارم": 4,
    "الخامس": 5,
    "پنجم": 5,
    "السادس": 6,
    "ششم": 6,
    "السابع": 7,
    "ہفتم": 7,
    "الثامن": 8,
    "ہشتم": 8,
    "التاسع": 9,
    "نہم": 9,
    "العاشر": 10,
    "دہم": 10,
    "الحادي عشر": 11,
    "الثاني عشر": 12,
    "الثالث عشر": 13,
    "الرابع عشر": 14,
    "الخامس عشر": 15,
    "السادس عشر": 16,
    "السابع عشر": 17,
    "الثامن عشر": 18,
    "التاسع عشر": 19,
    "العشرون": 20,
}


class BookMetadataSchema(BaseModel):
    kitap_adi_arapca: str = Field(description="Eserin özgün Arapça adı")
    ana_kitap_adi_ar: str = Field(
        description="Cilt/cüz bilgisinden arındırılmış saf Arapça kitap adı"
    )
    kitap_adi_turkce: str = Field(description="Eserin Türkçe/Latin okunuşu")
    muellif: str = Field(description="Müellifin kısa meşhur adı ve vefatı")
    vefat_hicri: str = Field(description="Müellifin Hicrî vefat yılı (sayı veya 'Belirsiz')")
    vefat_miladi: str = Field(description="Müellifin Miladî vefat yılı (sayı veya 'Belirsiz')")
    hicri_asir: int = Field(description="Hicrî asır (tarih yoksa 0)")
    miladi_yy: int = Field(description="Miladî yüzyıl (tarih yoksa 0)")
    cilt_no: int = Field(description="Cilt numarası (müstakil eserse 1, belirsizse 0)")
    cilt_adi_arapca: str = Field(description="Arapça cilt ibaresi")


def compute_hijri_and_miladi_centuries(hijri_year: int) -> Tuple[int, int, int]:
    """Hicrî vefat yılından `(hicri_asir, miladi_yil, miladi_yy)` hesaplar.

    Formül:
      - `hicri_asir = (hicri_yil - 1) // 100 + 1`
      - `miladi_yil = hicri_yil - hicri_yil // 33 + 622`
      - `miladi_yy = (miladi_yil - 1) // 100 + 1`
    """
    h_asir = (hijri_year - 1) // 100 + 1
    m_yil = hijri_year - (hijri_year // 33) + 622
    m_yy = (m_yil - 1) // 100 + 1
    return h_asir, m_yil, m_yy


def compute_century_from_year(year_str: str, default_century: int = 0) -> int:
    normalized = str(year_str or "").translate(_EASTERN_DIGITS_MAP)
    match = re.search(r"(\d{1,4})", normalized)
    if not match:
        return default_century
    year = int(match.group(1))
    if year <= 0:
        return default_century
    return ((year - 1) // 100) + 1


def build_century_folder_name(hicri_asir: int, miladi_yy: int) -> str:
    """Tarih varsa `10_Hicri_10_Asir (Miladi_16_YY)`, yoksa `00_Asri_Belirsiz_Eserler` üretir."""
    h = int(hicri_asir or 0)
    m = int(miladi_yy or 0)
    if h <= 0:
        return UNKNOWN_CENTURY_FOLDER
    if m <= 0:
        approx_m_year = (h * 100 - 50) - ((h * 100 - 50) // 33) + 622
        m = (approx_m_year - 1) // 100 + 1
    return f"{h:02d}_Hicri_{h}_Asir (Miladi_{m}_YY)"


def build_author_folder_name(metadata: Dict[str, Any]) -> str:
    """2. Katman (Müellif Klasörü): Kısa meşhur Arapça ad + vefat yılı.

    Standart biçim: `<Meşhur Kısa İsim> (ت <HicriYıl> هـ)`; örn.
    `برهان الدين ابن مازه البخاري (ت 616 هـ)`.
    """
    raw_muellif = (
        metadata.get("muellif_kisa")
        or metadata.get("muellif")
        or ""
    ).strip()
    unknown_authors = {"", "-", "?", "Müellifi Belirsiz", "Bilinmeyen Müellif", "Belirsiz"}
    if raw_muellif in unknown_authors:
        base_author = "مؤلف غير معروف"
    else:
        base_author = strip_author_death_suffix(raw_muellif) or raw_muellif

    vh = str(metadata.get("vefat_hicri") or "").strip().translate(_EASTERN_DIGITS_MAP)
    vm = str(metadata.get("vefat_miladi") or "").strip().translate(_EASTERN_DIGITS_MAP)
    unknown_years = {"", "?", "-", "Bilinmiyor", "Belirsiz", "0", "معاصر"}
    vh_digits = re.search(r"(\d{1,4})", vh) if vh not in unknown_years else None
    vm_digits = re.search(r"(\d{1,4})", vm) if vm not in unknown_years else None
    # Müellif metninin kendi içinde `(ت 616 هـ)` varsa onu da yakala.
    if not vh_digits:
        parsed_death = extract_death_year(raw_muellif)
        if parsed_death:
            if parsed_death[1] == "hicri":
                vh_digits = re.match(r"(\d{1,4})", str(parsed_death[0]))
            elif not vm_digits:
                vm_digits = re.match(r"(\d{1,4})", str(parsed_death[0]))

    if vh_digits:
        folder_raw = f"{base_author} (ت {vh_digits.group(1)} هـ)"
    elif vm_digits:
        folder_raw = f"{base_author} (ت {vm_digits.group(1)} م)"
    else:
        folder_raw = base_author
    return sanitize_filename(folder_raw, max_length=150)


def build_arabic_book_folder_name(metadata: Dict[str, Any]) -> str:
    """3. Katman (Kitap Klasörü): Cilt eklerinden arındırılmış saf Arapça eser adı.

    Örn. `الذخيرة البرهانية` (asla `الذخيرة البرهانية ج2` değil).
    """
    ar = (
        metadata.get("ana_kitap_adi_ar")
        or metadata.get("kitap_adi_arapca")
        or ""
    ).strip()
    if ar and " - " in ar:
        parts = [p.strip() for p in ar.split(" - ") if p.strip()]
        if len(parts) >= 2 and _ARABIC_CHARS_RE.search(parts[0]) and not _ARABIC_CHARS_RE.search(parts[1]):
            ar = parts[0]
    ar = clean_book_title(ar)
    if not ar:
        fallback = (
            metadata.get("kitap_adi")
            or metadata.get("kitap_adi_turkce")
            or ""
        ).strip()
        if " - " in fallback:
            first_part = fallback.split(" - ", 1)[0].strip()
            if _ARABIC_CHARS_RE.search(first_part):
                fallback = first_part
        ar = clean_book_title(fallback) or fallback or "كتاب بدون عنوان"
    return sanitize_filename(ar, max_length=150)


def build_book_folder_name(metadata: Dict[str, Any]) -> str:
    """Saf Arapça kitap klasörü adını döndürür (3. Katman uyumluluğu)."""
    return build_arabic_book_folder_name(metadata)


def transliterate_arabic_to_turkish(arabic_title: str) -> str:
    """Yerel (0 Kota) Arapça -> Türkçe/Latin ilmî transliterasyon motoru."""
    cleaned = _ARABIC_DIACRITICS_RE.sub("", arabic_title or "").strip()
    if not cleaned:
        return ""
    if cleaned in _FAMOUS_ARABIC_TITLES_TR:
        return _FAMOUS_ARABIC_TITLES_TR[cleaned]

    tokens = re.split(r"(\s+)", cleaned)
    out_words: List[str] = []
    vowels = set("aeıioöuüâîû")

    for tok in tokens:
        if not tok or tok.isspace():
            continue
        punct_prefix = ""
        punct_suffix = ""
        w = tok
        while w and w[0] in "([«\"'":
            punct_prefix += w[0]
            w = w[1:]
        while w and w[-1] in ")]»\"'،,.:؛;?؟":
            punct_suffix = w[-1] + punct_suffix
            w = w[:-1]
        if not w:
            continue

        w_digits = w.translate(_EASTERN_DIGITS_MAP)
        if w_digits.isdigit():
            out_words.append(f"{punct_prefix}{w_digits}{punct_suffix}")
            continue

        if w in _COMMON_WORDS_TR:
            out_words.append(f"{punct_prefix}{_COMMON_WORDS_TR[w]}{punct_suffix}")
            continue

        # "و" bağlacı bitişikse (örn. والنظائر, وخصومة)
        conj = ""
        if w.startswith("وال") and len(w) > 4:
            first_after = w[3]
            art = _SUN_LETTERS.get(first_after, "el-")
            # ve + el- -> ve'l-, ve + en- -> ve'n-
            conj = "ve'" + art[1:]
            w_rest = w[3:]
            if w[2:] in _COMMON_WORDS_TR:
                tr_base = _COMMON_WORDS_TR[w[2:]]
                if tr_base.lower().startswith("el-") or tr_base[2:3] == "-":
                    out_words.append(f"{punct_prefix}ve'{tr_base[1:]}{punct_suffix}")
                    continue
            w = w_rest
        elif w.startswith("بال") and len(w) > 4:
            first_after = w[3]
            art = _SUN_LETTERS.get(first_after, "el-")
            conj = "bi'" + art[1:]
            w = w[3:]
        elif w.startswith("لل") and len(w) > 3:
            conj = "li'l-"
            w = w[2:]
        elif w.startswith("ال") and len(w) > 2:
            first_after = w[2]
            conj = _SUN_LETTERS.get(first_after, "el-")
            w = w[2:]

        if not conj and w in _COMMON_WORDS_TR:
            out_words.append(f"{punct_prefix}{_COMMON_WORDS_TR[w]}{punct_suffix}")
            continue

        # Kelime gövdesi harf dönüşümü
        chars: List[str] = []
        n_len = len(w)
        idx = 0
        while idx < n_len:
            ch = w[idx]
            nxt = w[idx + 1] if idx + 1 < n_len else ""

            # "وا" / "وى" (örn. فتاوى, دعوى) -> "vâ"
            if ch == "و" and nxt in ("ا", "ى") and idx > 0:
                if chars and chars[-1] not in vowels:
                    chars.append("e")
                chars.append("vâ")
                idx += 2
                continue
            # "يا" / "ية" (örn. مصرية, غورية) -> "iyye" / "yâ"
            if ch == "ي" and nxt == "ة" and idx > 0:
                chars.append("iyye")
                idx += 2
                continue

            if ch == "و":
                if idx == 0:
                    chars.append("v")
                else:
                    chars.append("û")
            elif ch in ("ي", "ی"):
                if idx == 0:
                    chars.append("y")
                else:
                    chars.append("î")
            elif ch == "ے":
                chars.append("e")
            elif ch == "ا":
                if idx == 0:
                    chars.append("i" if nxt in ("س", "ن", "ج", "ب", "ت", "ف") else "a")
                else:
                    chars.append("â")
            elif ch in ("ة", "ۃ"):
                if chars and chars[-1] not in vowels:
                    chars.append("e")
                elif not chars:
                    chars.append("e")
            elif ch == "ہ":
                # Urduca kelime sonu 'ہ' (örn. تذکرہ، رسالہ) -> 'e', kelime başı/ortası -> 'h'
                if idx == n_len - 1 and chars and chars[-1] not in vowels:
                    chars.append("e")
                else:
                    chars.append("h")
            elif ch == "ع":
                if idx == 0:
                    chars.append("a")
                else:
                    chars.append("'")
            else:
                mapped = _AR_TO_TR_MAP.get(ch, ch)
                if (
                    len(chars) >= 2
                    and mapped not in vowels
                    and chars[-1] not in vowels
                    and chars[-2] not in vowels
                ):
                    chars.insert(-1, "e")
                chars.append(mapped)
            idx += 1

        trans = "".join(chars).strip("'")
        if trans:
            if len(trans) >= 2 and trans[0] not in vowels and trans[1] not in vowels:
                trans = trans[0] + "e" + trans[1:]
            trans = trans[0].upper() + trans[1:]
        word_final = f"{conj}{trans}" if trans else conj.rstrip("-")
        out_words.append(f"{punct_prefix}{word_final}{punct_suffix}")

    result = " ".join(out_words)
    result = result.replace("،", ",").replace("؛", ";").replace("؟", "?").replace("۔", ".")
    return re.sub(r"\s+", " ", result).strip()


def _clean_extracted_field(val: str) -> str:
    val = html.unescape(re.sub(r"<[^>]+>", " ", val or ""))
    val = re.sub(r"\s*[-–—|]\s*المكتبة الشاملة.*$", "", val)
    val = re.sub(r"^[#*>\-\[\]\s:：]+", "", val)
    val = re.sub(r"\*+", "", val)
    val = re.sub(r"\[[^\]]*\]$", "", val).strip(" []۔")
    return re.sub(r"\s+", " ", val)[:150].strip()


def _extract_hijri_death_year(search_zone: str) -> Optional[int]:
    """Metnin ilk 4000 karakterinden Arapça ve Urduca Hicrî vefat yılını yakalar
    (`٠١٢٣٤٥٦٧٨٩` ve Urduca `۰۱۲۳۴۵۶۷۸۹` rakamları ile `ھ / ہ / هـ` işaretleri dahil).
    """
    norm_zone = _ARABIC_DIACRITICS_RE.sub("", search_zone).translate(_EASTERN_DIGITS_MAP)

    # 1. Doğum - Vefat aralığı: `(850 - 970 هـ)` veya `(۱۲۹۰ - ۱۳۶۲ھ)` -> ikinci sayı vefat yılıdır!
    m_range = re.search(
        r"[\(\[（]?\s*\d{2,4}\s*[-–—/]\s*(\d{2,4})\s*(?:ھ|ہ|هـ|ه\b|ہجری|هجري|H\b)",
        norm_zone,
        re.IGNORECASE,
    )
    if m_range:
        yr = int(m_range.group(1))
        if 1 <= yr <= 1500:
            return yr

    # 2. Açık Arapça & Urduca vefat etiketleri:
    #    Arapça: `المتوفى: 970هـ`, `وفاته: 1304 هـ`, `(ت 483 هـ)`
    #    Urduca: `وفات: ۱۳۶۲ھ`, `متوفی: ۱۳۰۴ ہ`, `سن وفات: ۱۲۹۷ھ`
    patterns = [
        re.compile(
            r"(?:المتوفى|المتوفي|متوفی|متوفى|وفاته|وفات|سن\s*وفات|سنہ\s*وفات|سال\s*وفات|تاریخ\s*وفات|توفي|سنة\s*وفاته|v\.|ö\.)"
            r"\s*(?:سنة|سنہ|عام|في|:|：|\-)*\s*(\d{2,4})\s*(?:ھ|ہ|هـ|ه\b|ہجری|هجري|هجرية|H\b)?",
            re.IGNORECASE,
        ),
        re.compile(
            r"[\(\[（،,\s]ت\s*[:：\-]?\s*(\d{2,4})\s*(?:ھ|ہ|هـ|ه(?=[\s\)\]）،,.۔])|ہجری|هجري|H\b)?",
            re.IGNORECASE,
        ),
        # 3. Parantez içinde `(... 970 هـ)` veya `(... ۱۳۶۲ھ)`
        re.compile(
            r"[\(\[（][^)\]）]{0,35}?(\d{2,4})\s*(?:ھ|ہ(?=[\s\)\]）۔،,.])|هـ|ه(?=[\s\)\]）۔،,.])|ہجری|هجري)",
            re.IGNORECASE,
        ),
    ]
    for pat in patterns:
        for m in pat.finditer(norm_zone):
            yr = int(m.group(1))
            if 1 <= yr <= 1500:
                return yr
    return None


def extract_metadata_from_content_regex(
    filename: str,
    pages: List[Dict[str, Any]],
    volume_override: Optional[int] = None,
    raw_html_head: str = "",
    fallback_index: Optional[int] = None,
) -> Dict[str, Any]:
    """%100 Yerel (0 API İsteği / 0 Kota) Künye ve Asır Tespit Motoru.

    Metnin ilk 4000 karakterini (ve varsa HTML `<title>`, `<h1>`, Şamile künye satırlarını)
    tarayarak kitap adını, müellifini, Hicrî vefat yılını, Hicrî/Miladî asrını ve
    Arapça -> Türkçe transliterasyonunu milisaniyeler içinde çıkarır.
    Tarih bulunamazsa `00_Asri_Belirsiz_Eserler` için `hicri_asir = 0` döndürür.
    """
    joined_pages = "\n".join((p.get("markdown") or "") for p in pages[:5])
    first_4000 = joined_pages[:4500]

    kitap_ar = ""
    kitap_tr = ""
    muellif = "Müellifi Belirsiz"
    vefat_h = "Belirsiz"
    vefat_m = "Belirsiz"
    hicri_asir = 0
    miladi_yy = 0
    cok_ciltli = False

    # 1. HTML `<title>` ve `<h1>` ön taraması (varsa)
    html_title_candidate = ""
    if raw_html_head:
        m_ht = re.search(r"<title[^>]*>(.*?)</title>", raw_html_head, re.I | re.S)
        if m_ht:
            cand = _clean_extracted_field(m_ht.group(1))
            if (
                len(cand) >= 3
                and not is_meaningless_filename(cand)
                and cand not in ("المكتبة الشاملة", "الشاملة")
            ):
                html_title_candidate = cand

    # 2. Şamile Arapça (`الكتاب:`) ve Urduca (`کتاب:` / `نام کتاب:`) kitap adı satırları
    m_book = re.search(
        r"(?:^|\n)\s*[*#>\-\[]*\s*(?:اسم الكتاب|عنوان الكتاب|الكتاب|نامِ?\s*کتاب|کتاب\s*کا\s*نام|کتاب|نامِ?\s*رسالہ)\s*[:：\-]\s*(.+)",
        first_4000,
    )
    if m_book:
        candidate = _clean_extracted_field(m_book.group(1).split("\n")[0])
        if _ARABIC_CHARS_RE.search(candidate):
            kitap_ar = candidate
        else:
            kitap_tr = candidate

    m_book_tr = re.search(
        r"(?:^|\n)\s*[*#>\-\[]*\s*(?:Kitap Adı|Eser Adı|Kitap|Eser)\s*[:：\-]\s*(.+)",
        first_4000,
        re.IGNORECASE,
    )
    if m_book_tr:
        cand_tr = _clean_extracted_field(m_book_tr.group(1).split("\n")[0])
        if _ARABIC_CHARS_RE.search(cand_tr) and not kitap_ar:
            kitap_ar = cand_tr
        elif not kitap_tr:
            kitap_tr = cand_tr

    # 3. Müellif — Arapça (`المؤلف:` / `المصنف:` / `تأليف:`) ve Urduca (`مصنف:` / `مؤلف:` / `تالیف:`)
    author_line_raw = ""
    m_author = re.search(
        r"(?:^|\n)\s*[*#>\-\[]*\s*(?:المؤلف|المصنف|تأليف|تالیف|تألیف|مصنفہ?|مؤلفہ?|مرتبہ?|نگارش|افادات|جمع وترتيب|Müellif|Yazar)\s*[:：\-]\s*(.+)",
        first_4000,
        re.IGNORECASE,
    )
    if m_author:
        author_line_raw = m_author.group(1).split("\n")[0]
        cleaned_author = _clean_extracted_field(author_line_raw)
        # Müellif satırındaki `(المتوفى: 970هـ)` veya `(متوفی: ۱۳۶۲ھ)` / `(وفات: ...)` parantezini ayır
        cleaned_author_no_death = re.sub(
            r"\(\s*(?:المتوفى|المتوفي|متوفیٰ?|وفاته|وفات|سنِ?\s*وفات|ت|v\.|ö\.)[^)]*\)",
            "",
            cleaned_author,
        ).strip(" -،,۔")
        if cleaned_author_no_death:
            muellif = cleaned_author_no_death[:100]
        elif cleaned_author:
            muellif = cleaned_author[:100]

    # 4. Vefat Hicrî Yılı ve Hicrî/Miladî Asır Hesabı
    hijri_year = _extract_hijri_death_year(
        f"{author_line_raw}\n{first_4000}"
    )
    if hijri_year is not None:
        vefat_h = str(hijri_year)
        h_asir, m_yil, m_yy = compute_hijri_and_miladi_centuries(hijri_year)
        vefat_m = str(m_yil)
        hicri_asir = h_asir
        miladi_yy = m_yy

    # 5. Cilt bilgisi — Arapça (`الجزء` / `المجلد`) ve Urduca (`جلد` / `حصہ`)
    cilt_no: Optional[int] = volume_override
    cilt_source = "volume_override" if volume_override is not None else ""
    cilt_ar = ""

    m_num_vols = re.search(
        r"(?:عدد الأجزاء|کل جلدیں)\s*[:：\-]\s*([0-9٠-٩۰-۹]{1,3})", first_4000
    )
    if m_num_vols:
        total_v = int(m_num_vols.group(1).translate(_EASTERN_DIGITS_MAP))
        if total_v > 1:
            cok_ciltli = True

    m_juz_phrase = re.search(
        r"((?:الجزء|المجلد|جلد|حصہ)\s*[:：]?\s*(?:الحادي عشر|الثاني عشر|الثالث عشر|الرابع عشر|الخامس عشر|"
        r"السادس عشر|السابع عشر|الثامن عشر|التاسع عشر|العشرون|الأول|الاول|اول|الثاني|الثانى|دوم|"
        r"الثالث|سوم|الرابع|چہارم|چهارم|الخامس|پنجم|السادس|ششم|السابع|ہفتم|الثامن|ہشتم|"
        r"التاسع|نہم|العاشر|دہم|[0-9٠-٩۰-۹]{1,3}))",
        first_4000,
    )
    if m_juz_phrase:
        cilt_ar = m_juz_phrase.group(1).strip()
        if cilt_no is None:
            parsed_cilt = extract_volume_number(cilt_ar)
            if parsed_cilt:
                cilt_no = parsed_cilt
                cilt_source = "metin"
        if cilt_no and cilt_no > 1:
            cok_ciltli = True

    if cilt_no is None:
        filename_hint = extract_volume_hint(filename)
        if filename_hint is None:
            filename_hint = extract_volume_number(Path(filename).stem)
        if filename_hint:
            cilt_no = filename_hint
            cilt_source = "dosya_adi"
            if cilt_no > 1:
                cok_ciltli = True

    # 6. `الكتاب:` bulunamadıysa HTML `<title>`, `# Başlık` veya ilk anlamlı satırı al
    if not kitap_ar and not kitap_tr:
        if html_title_candidate:
            if _ARABIC_CHARS_RE.search(html_title_candidate):
                kitap_ar = html_title_candidate
            else:
                kitap_tr = html_title_candidate

    if not kitap_ar and not kitap_tr:
        ignore_phrases = (
            "بسم الله الرحمن الرحيم",
            "المكتبة الشاملة",
            "فهرس الموضوعات",
            "مقدمة",
            "الصفحة",
        )
        headings = [
            _clean_extracted_field(m.group(1))
            for m in re.finditer(r"(?m)^#{1,2}\s+(.+)$", first_4000)
        ]
        headings = [
            h
            for h in headings
            if len(h) >= 3
            and not h.isdigit()
            and not any(h == ig for ig in ignore_phrases)
            and not is_meaningless_filename(h)
        ]
        chosen = headings[0] if headings else ""
        if not chosen:
            for line in first_4000.splitlines()[:40]:
                s = _clean_extracted_field(line)
                if len(s) < 4 or len(s) > 120:
                    continue
                if s.isdigit() or re.fullmatch(r"[\d\s./\-()٠-٩]+", s):
                    continue
                if any(
                    s == ig
                    or s.startswith("بسم الله")
                    or s.startswith("الجزء")
                    or s.startswith("المجلد")
                    or s.startswith("(الجزء")
                    for ig in ignore_phrases
                ):
                    continue
                chosen = s
                break

        if chosen:
            if _ARABIC_CHARS_RE.search(chosen):
                kitap_ar = chosen
            else:
                kitap_tr = chosen

    # 7. Yalnızca dosya adı anlamlı gerçek bir kitap adıysa yedek al
    if not kitap_ar and not kitap_tr and not is_meaningless_filename(filename):
        stem = Path(filename).stem.replace("_", " ").strip()
        if _ARABIC_CHARS_RE.search(stem):
            kitap_ar = stem
        else:
            kitap_tr = stem

    # 8. Yerel Arapça -> Türkçe transliterasyon
    if kitap_ar and not kitap_tr:
        kitap_tr = transliterate_arabic_to_turkish(kitap_ar)

    # 8b. Cilt eklerini kitap adından kesin olarak temizle ve cilt numarasını yakala
    title_volume = extract_volume_number(kitap_ar) or extract_volume_number(kitap_tr)
    if cilt_no is None and title_volume:
        cilt_no = title_volume
        cilt_source = "kitap_adi"
        if cilt_no > 1:
            cok_ciltli = True
    ana_kitap_adi_ar = clean_book_title(kitap_ar) or kitap_ar
    cleaned_kitap_tr = clean_book_title(kitap_tr) or kitap_tr
    if ana_kitap_adi_ar:
        kitap_ar = ana_kitap_adi_ar
    if cleaned_kitap_tr:
        kitap_tr = cleaned_kitap_tr

    # 9. Hiçbir başlık çıkmadıysa iki dosyanın birbirini ezmemesi için benzersiz isim ver
    if not kitap_tr and not kitap_ar:
        suffix = f"_{fallback_index:03d}" if fallback_index is not None else ""
        kitap_tr = f"İsimsiz_Eser{suffix}"

    cilt_belirsiz = cilt_no is None
    if cilt_no is None:
        cilt_no = 1
    if not cilt_ar:
        cilt_ar = default_arabic_volume_name(cilt_no)

    display_combined = build_bilingual_title_prefix(
        {"kitap_adi_arapca": kitap_ar, "kitap_adi_turkce": kitap_tr}
    )

    return {
        "kitap_adi_arapca": kitap_ar,
        "ana_kitap_adi_ar": kitap_ar,
        "kitap_adi_turkce": kitap_tr,
        "kitap_adi": display_combined,
        "muellif": muellif,
        "vefat_hicri": vefat_h,
        "vefat_miladi": vefat_m,
        "hicri_asir": hicri_asir,
        "miladi_yy": miladi_yy,
        "cilt_no": max(1, int(cilt_no or 1)),
        "cilt_adi_arapca": cilt_ar,
        "cok_ciltli": cok_ciltli,
        "_cilt_no_belirsiz": cilt_belirsiz,
        "_cilt_kaynagi": cilt_source or "yok",
        "_has_explicit_book_label": bool(m_book or m_book_tr),
        "_source": "yerel_regex_0_kota",
    }


class CenturyArchiver:
    """Yerel 0-Kotalı Künye Motoru (ve isteğe bağlı tekil Gemini zenginleştirmesi) ile
    asır bazlı bağımsız kitap arşivleme yöneticisi.
    """

    def __init__(
        self,
        storage: StorageManager,
        quota_guard: QuotaGuard,
        gemini_api_key: Optional[str] = None,
        drive_reference_storage: Optional[StorageManager] = None,
    ) -> None:
        self.storage = storage
        self.quota_guard = quota_guard
        # Toplu yerel ön-arşivlemede, mevcut Drive müellif/kitap klasörlerini
        # görebilmek için canlı Drive depolama referansı.
        self.drive_reference_storage = drive_reference_storage
        self._ref_children_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._ref_loaded_paths: set[str] = set()
        self._book_files_cache: Dict[str, List[Dict[str, Any]]] = {}
        _gem_keys = parse_api_key_list(gemini_api_key or os.getenv("GEMINI_API_KEY") or "")
        self.gemini_api_key = _gem_keys[0] if _gem_keys else ""

    def extract_metadata_local(
        self,
        filename: str,
        pages: List[Dict[str, Any]],
        volume_override: Optional[int] = None,
        raw_html_head: str = "",
        fallback_index: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Hiçbir dış API'ye bağlanmadan (0 Kota) %100 yerel Regex ile künye ve asır çıkarır."""
        return extract_metadata_from_content_regex(
            filename=filename,
            pages=pages,
            volume_override=volume_override,
            raw_html_head=raw_html_head,
            fallback_index=fallback_index,
        )

    def extract_metadata_with_gemini(
        self,
        filename: str,
        pages: List[Dict[str, Any]],
        source_pdf_bytes: Optional[bytes] = None,
        volume_override: Optional[int] = None,
        timeout_sec: float = 5.0,
        use_gemini: bool = False,
    ) -> Dict[str, Any]:
        """Varsayılan olarak (`use_gemini=False`) %100 yerel 0-kotalı künye motorunu çalıştırır.

        Yalnızca tekil kitapta kullanıcı açıkça Gemini ile künye zenginleştirme isterse
        veya taranmış kapak görseli için `use_gemini=True` verilirse Gemini'ye başvurur.
        """
        regex_meta = extract_metadata_from_content_regex(
            filename=filename, pages=pages, volume_override=volume_override
        )
        if not use_gemini or not self.gemini_api_key or not self.quota_guard.is_quota_available():
            return regex_meta

        def _gemini_worker() -> Any:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=self.gemini_api_key)
            first_pages = pages[:3]
            first_text = "\n\n---\n\n".join(
                f"[Sayfa {p.get('page_number', i + 1)}]\n{(p.get('markdown') or '')[:2800]}"
                for i, p in enumerate(first_pages)
            )
            prompt = (
                "Sen İslamî ilimler, Şamile metinleri ve bibliyografya uzmanısın.\n"
                "Metnin içinden eserin gerçek Arapça adını, Türkçe okunuşunu, müellifini, "
                "Hicrî/Miladî vefat yılını (tarih yoksa 'Belirsiz' ve asır 0) tespit et ve JSON döndür.\n\n"
                f"METİN:\n{first_text[:8000]}"
            )
            contents: List[Any] = [prompt]
            if source_pdf_bytes:
                for p in first_pages[:2]:
                    p_idx = max(0, int(p.get("page_number", 1)) - 1)
                    try:
                        png = render_pdf_page_png(source_pdf_bytes, page_index=p_idx, dpi=110)
                        contents.append(types.Part.from_bytes(data=png, mime_type="image/png"))
                    except Exception:
                        continue

            return client.models.generate_content(
                model=GEMINI_OCR_MODEL,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=BookMetadataSchema,
                    temperature=0.1,
                ),
            )

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = executor.submit(_gemini_worker)
        try:
            response = future.result(timeout=max(1.0, float(timeout_sec)))
        except Exception as exc:
            regex_meta["_error"] = f"Gemini zaman aşımı/atlandı ({exc})"
            return regex_meta
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        try:
            self.quota_guard.record_usage(
                usage_metadata=getattr(response, "usage_metadata", None),
                pages_processed=0,
                operation="metadata_extraction",
                note=f"Künye tespiti: {filename}",
            )
            parsed = json.loads((getattr(response, "text", "") or "").strip())
            kitap_ar = str(parsed.get("kitap_adi_arapca") or regex_meta["kitap_adi_arapca"]).strip()
            kitap_tr = str(parsed.get("kitap_adi_turkce") or regex_meta["kitap_adi_turkce"]).strip()
            if is_meaningless_filename(kitap_tr):
                kitap_tr = regex_meta["kitap_adi_turkce"]

            vh = str(parsed.get("vefat_hicri") or regex_meta["vefat_hicri"]).strip()
            vm = str(parsed.get("vefat_miladi") or regex_meta["vefat_miladi"]).strip()
            hicri_asir = int(parsed.get("hicri_asir") or 0)
            miladi_yy = int(parsed.get("miladi_yy") or 0)
            if hicri_asir <= 0 and vh.isdigit():
                hicri_asir, m_calc, miladi_yy = compute_hijri_and_miladi_centuries(int(vh))
                if vm in ("", "Belirsiz", "Bilinmiyor", "?"):
                    vm = str(m_calc)

            cilt_no = (
                int(volume_override)
                if volume_override is not None
                else max(1, int(parsed.get("cilt_no") or regex_meta["cilt_no"] or 1))
            )
            cilt_ar = str(parsed.get("cilt_adi_arapca") or "").strip() or default_arabic_volume_name(cilt_no)
            combined_display = build_bilingual_title_prefix(
                {"kitap_adi_arapca": kitap_ar, "kitap_adi_turkce": kitap_tr}
            )
            return {
                "kitap_adi_arapca": kitap_ar,
                "kitap_adi_turkce": kitap_tr,
                "kitap_adi": combined_display,
                "muellif": str(parsed.get("muellif") or regex_meta["muellif"]).strip(),
                "vefat_hicri": vh,
                "vefat_miladi": vm,
                "hicri_asir": hicri_asir,
                "miladi_yy": miladi_yy,
                "cilt_no": cilt_no,
                "cilt_adi_arapca": cilt_ar,
                "cok_ciltli": cilt_no > 1 or regex_meta.get("cok_ciltli", False),
                "_source": "gemini_2_5_flash",
            }
        except Exception as exc:
            regex_meta["_error"] = str(exc)
            return regex_meta

    def find_existing_book_record(
        self, index_data: Dict[str, Any], metadata: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Aynı müellif ve saf kitap adına sahip mevcut kitap kaydını döndürür.

        Cilt ekleri (`ج2`, `الجزء الثاني`, `Cilt 3`, `_05`) karşılaştırmadan önce
        temizlenir. Müellif klasörü/vefat yılı uyumsuzsa kayıt eşleştirilmez.
        """
        target_ar = normalize_title(
            clean_book_title(
                metadata.get("ana_kitap_adi_ar")
                or metadata.get("kitap_adi_arapca", "")
            )
        )
        target_tr = normalize_title(
            clean_book_title(
                metadata.get("kitap_adi_turkce") or metadata.get("kitap_adi", "")
            )
        )
        if not target_ar and not target_tr:
            return None
        if target_tr.startswith("isimsiz eser"):
            return None

        target_author_folder = build_author_folder_name(metadata)
        target_author_norm = normalize_author_name(target_author_folder)
        best_book: Optional[Dict[str, Any]] = None
        best_score = 0.0

        for book in index_data.get("kitaplar", []):
            existing_author_folder = (
                book.get("muellif_klasoru") or book.get("muellif") or ""
            )
            if target_author_norm and existing_author_folder:
                author_matched, _, _ = author_folders_match(
                    existing_author_folder, target_author_folder
                )
                if not author_matched:
                    continue
            ex_ar = normalize_title(
                clean_book_title(book.get("kitap_adi_arapca", ""))
            )
            ex_tr = normalize_title(
                clean_book_title(
                    book.get("kitap_adi_turkce") or book.get("kitap_adi", "")
                )
            )
            scores: List[float] = []
            if target_ar and ex_ar:
                scores.append(fuzz.ratio(target_ar, ex_ar))
            if target_tr and ex_tr:
                scores.append(fuzz.ratio(target_tr, ex_tr))
            if not scores:
                continue
            score = max(scores)
            if score >= 95.0 and score > best_score:
                best_score = score
                best_book = book

        return best_book

    def _find_index_record_by_folder_names(
        self,
        index_data: Dict[str, Any],
        century_name: str,
        author_name: str,
        book_name: str,
    ) -> Optional[Dict[str, Any]]:
        """Gerçek Drive klasör adlarıyla birebir eşleşen indeks kaydını bulur."""
        target_author = normalize_author_name(author_name)
        for book in index_data.get("kitaplar", []):
            if str(book.get("asir_klasoru") or "") != century_name:
                continue
            existing_author = normalize_author_name(
                str(book.get("muellif_klasoru") or "")
            )
            if target_author and existing_author and target_author != existing_author:
                continue
            matched, _ = book_titles_match(
                str(book.get("kitap_klasoru") or ""), book_name
            )
            if matched:
                return book
        return None

    def _resolve_centuries_from_meta(self, metadata: Dict[str, Any]) -> Tuple[int, int]:
        """Müellif Hicrî vefat yılından Hicrî asır ve Miladî yüzyılı kesin olarak doğrular."""
        hicri_asir = max(0, int(metadata.get("hicri_asir", 0) or 0))
        miladi_yy = max(0, int(metadata.get("miladi_yy", 0) or 0))
        vh_raw = str(metadata.get("vefat_hicri") or "").strip().translate(_EASTERN_DIGITS_MAP)
        m_yr = re.search(r"(\d{1,4})", vh_raw)
        if m_yr:
            yr_val = int(m_yr.group(1))
            if 1 <= yr_val <= 1600:
                calc_h, _, calc_m_yy = compute_hijri_and_miladi_centuries(yr_val)
                if hicri_asir <= 0:
                    hicri_asir = calc_h
                if miladi_yy <= 0:
                    miladi_yy = calc_m_yy
        return hicri_asir, miladi_yy

    # ─────────────────────────────────────────────────────────────────────
    # Drive/yerel klasör eşleştirme yardımcıları
    # ─────────────────────────────────────────────────────────────────────
    def _folder_backend(self) -> StorageManager:
        """Mevcut arşiv yerel ön-klasörleme aşamasındaysa canlı Drive'ı referans alır."""
        if (
            not self.storage.is_drive_connected
            and self.drive_reference_storage is not None
            and self.drive_reference_storage.is_drive_connected
        ):
            return self.drive_reference_storage
        return self.storage

    def clear_folder_caches(self) -> None:
        """Dışarıdan klasör taşıma/silme sonrası tüm eşleştirme önbelleklerini temizler."""
        self._ref_children_cache.clear()
        self._ref_loaded_paths.clear()
        self._book_files_cache.clear()
        try:
            with self.storage._cache_lock:  # type: ignore[attr-defined]
                self.storage._folder_cache.clear()  # type: ignore[attr-defined]
        except Exception:
            pass
        if self.drive_reference_storage is not None:
            try:
                with self.drive_reference_storage._cache_lock:  # type: ignore[attr-defined]
                    self.drive_reference_storage._folder_cache.clear()  # type: ignore[attr-defined]
            except Exception:
                pass

    def _raw_children(self, parent_id: str) -> List[Dict[str, Any]]:
        backend = self._folder_backend()
        cache_key = f"id:{parent_id}"
        if cache_key in self._ref_children_cache:
            return self._ref_children_cache[cache_key]
        try:
            items = backend.list_files(parent_id)
        except Exception:
            items = []
        self._ref_children_cache[cache_key] = items
        return items

    def _resolve_folder_at_path(self, path_key: str) -> Optional[Dict[str, Any]]:
        """`Asır/Müellif/Kitap` yolunu gerçek klasör kaydına çevirir (oluşturmaz)."""
        backend = self._folder_backend()
        current = {"id": backend.root_id, "name": "", "is_folder": True}
        parts = [p for p in str(path_key or "").strip("/").split("/") if p]
        for part in parts:
            children = self._raw_children(str(current["id"]))
            found = next(
                (
                    item
                    for item in children
                    if item.get("is_folder") and item.get("name") == part
                ),
                None,
            )
            if not found:
                return None
            current = found
        return current

    def _list_folders_at_path(self, path_key: str) -> List[Dict[str, Any]]:
        path_key = str(path_key or "").strip("/")
        cache_key = f"path:{path_key}"
        if cache_key in self._ref_children_cache:
            return self._ref_children_cache[cache_key]
        folder = self._resolve_folder_at_path(path_key)
        if not folder:
            self._ref_children_cache[cache_key] = []
            return []
        items = [
            item
            for item in self._raw_children(str(folder["id"]))
            if item.get("is_folder")
        ]
        self._ref_children_cache[cache_key] = items
        return items

    def _list_files_at_path(self, path_key: str) -> List[Dict[str, Any]]:
        folder = self._resolve_folder_at_path(path_key)
        if not folder:
            return []
        fid = str(folder["id"])
        cache_key = f"files:{fid}"
        if cache_key in self._book_files_cache:
            return self._book_files_cache[cache_key]
        try:
            items = self._folder_backend().list_files(fid, files_only=True)
        except Exception:
            items = []
        self._book_files_cache[cache_key] = items
        return items

    def find_matching_author_folder(
        self, century_folder_name: str, metadata: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Asır klasöründeki mevcut müellif klasörleri arasından en uygun olanı seçer.

        Aynı vefat yılı veya yüksek Arapça isim benzerliği varsa yeni klasör
        açılmaz; mevcut klasörün adı ve ID'si kullanılır.
        """
        target_name = build_author_folder_name(metadata)
        target_norm = normalize_author_name(target_name)
        folders = self._list_folders_at_path(century_folder_name)
        best: Optional[Dict[str, Any]] = None
        for folder in folders:
            existing_name = str(folder.get("name") or "")
            matched, score, reason = author_folders_match(existing_name, target_name)
            if not matched:
                continue
            existing_norm = normalize_author_name(existing_name)
            if existing_norm and existing_norm == target_norm:
                score += 5.0
            if "(ت" in existing_name or "ت " in existing_name:
                score += 1.0
            candidate = {
                "id": folder.get("id"),
                "name": existing_name,
                "score": round(score, 2),
                "reason": reason,
                "target_name": target_name,
            }
            if best is None or candidate["score"] > best["score"]:
                best = candidate
        return best

    def find_matching_book_folder(
        self,
        century_folder_name: str,
        author_folder_name: str,
        metadata: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Müellif klasörü içindeki mevcut kitap klasörlerini normalize Arapça ile eşleştirir."""
        target_title = clean_book_title(
            metadata.get("ana_kitap_adi_ar")
            or metadata.get("kitap_adi_arapca")
            or metadata.get("kitap_adi_turkce")
            or ""
        )
        if not target_title:
            return None
        author_path = f"{century_folder_name}/{author_folder_name}".strip("/")
        folders = self._list_folders_at_path(author_path)
        best: Optional[Dict[str, Any]] = None
        for folder in folders:
            existing_name = str(folder.get("name") or "")
            matched, score = book_titles_match(existing_name, target_title)
            if not matched:
                continue
            candidate = {
                "id": folder.get("id"),
                "name": existing_name,
                "score": score,
                "target_name": target_title,
            }
            if best is None or candidate["score"] > best["score"]:
                best = candidate
        return best

    def _collect_existing_volume_numbers(
        self,
        book_folder_path: str,
        existing_book: Optional[Dict[str, Any]] = None,
    ) -> List[int]:
        """Kitap klasöründeki mevcut cilt numaralarını (dosya adı + indeks) toplar."""
        numbers: set[int] = set()
        for vol in (existing_book or {}).get("ciltler", []) or []:
            try:
                number = int(vol.get("cilt_no", 0) or 0)
            except (TypeError, ValueError):
                number = 0
            if number > 0:
                numbers.add(number)
        for item in self._list_files_at_path(book_folder_path):
            number = extract_volume_number(str(item.get("name") or ""))
            if number:
                numbers.add(number)
        return sorted(numbers)

    def _next_volume_number(
        self,
        book_folder_path: str,
        existing_book: Optional[Dict[str, Any]] = None,
    ) -> int:
        numbers = self._collect_existing_volume_numbers(book_folder_path, existing_book)
        return (max(numbers) + 1) if numbers else 1

    def preview_target_folders(self, metadata: Dict[str, Any]) -> Dict[str, Any]:
        """Kaydetmeden önce 4 katmanlı hedef yolu ve sıradaki cilt numarasını önizletir."""
        index_data = self.storage.read_json(ARCHIVE_INDEX_FILENAME)
        existing_book = self.find_existing_book_record(index_data, metadata)
        hicri_asir, miladi_yy = self._resolve_centuries_from_meta(metadata)
        century_name = build_century_folder_name(hicri_asir, miladi_yy)

        if existing_book and existing_book.get("muellif_klasoru") and existing_book.get("kitap_klasoru"):
            century_name = existing_book.get("asir_klasoru") or century_name
            author_name = existing_book["muellif_klasoru"]
            book_name = existing_book["kitap_klasoru"]
        else:
            author_name = build_author_folder_name(metadata)
            matched_author = self.find_matching_author_folder(century_name, metadata)
            if matched_author:
                author_name = matched_author["name"]
            book_name = build_arabic_book_folder_name(metadata)
            matched_book = self.find_matching_book_folder(
                century_name, author_name, metadata
            )
            if matched_book:
                book_name = matched_book["name"]
            existing_book = self._find_index_record_by_folder_names(
                index_data, century_name, author_name, book_name
            ) or existing_book

        effective_meta = dict(metadata)
        if existing_book:
            effective_meta["kitap_adi_arapca"] = clean_book_title(
                existing_book.get("kitap_adi_arapca")
                or metadata.get("kitap_adi_arapca", "")
            )
            effective_meta["ana_kitap_adi_ar"] = effective_meta["kitap_adi_arapca"]
            effective_meta["kitap_adi_turkce"] = existing_book.get(
                "kitap_adi_turkce", metadata.get("kitap_adi_turkce", "")
            )
            effective_meta["muellif"] = existing_book.get(
                "muellif", metadata.get("muellif")
            )
            effective_meta["vefat_hicri"] = existing_book.get(
                "vefat_hicri", metadata.get("vefat_hicri")
            )
            effective_meta["vefat_miladi"] = existing_book.get(
                "vefat_miladi", metadata.get("vefat_miladi")
            )
            effective_meta["cok_ciltli"] = True
        else:
            effective_meta["ana_kitap_adi_ar"] = clean_book_title(
                metadata.get("ana_kitap_adi_ar")
                or metadata.get("kitap_adi_arapca")
                or ""
            ) or metadata.get("ana_kitap_adi_ar", "")
            effective_meta["kitap_adi_arapca"] = effective_meta["ana_kitap_adi_ar"]

        book_path = f"{century_name}/{author_name}/{book_name}"
        if metadata.get("_cilt_no_belirsiz"):
            preview_cilt = self._next_volume_number(book_path, existing_book)
        else:
            preview_cilt = max(1, int(metadata.get("cilt_no", 1) or 1))
        effective_meta["cilt_no"] = preview_cilt
        effective_meta["cilt_adi_arapca"] = (
            metadata.get("cilt_adi_arapca")
            if metadata.get("cilt_adi_arapca") and not metadata.get("_cilt_no_belirsiz")
            else default_arabic_volume_name(preview_cilt)
        )
        effective_meta["kitap_adi"] = build_bilingual_title_prefix(effective_meta)

        out_names = build_output_names(effective_meta)
        rel_path = f"{century_name}/{author_name}/{book_name}/{out_names['md_filename']}"
        existing_numbers = self._collect_existing_volume_numbers(book_path, existing_book)
        return {
            "reusing_existing_book": bool(existing_book),
            "century_folder_name": century_name,
            "author_folder_name": author_name,
            "book_folder_name": book_name,
            "md_filename": out_names["md_filename"],
            "tam_filename": out_names["md_filename"],
            "relative_path": rel_path,
            "existing_volumes": existing_numbers,
            "next_volume_number": preview_cilt,
            "cilt_no": preview_cilt,
        }

    def archive_volume(
        self,
        pages: List[Dict[str, Any]],
        metadata: Dict[str, Any],
        sha256: str,
        source_filename: str,
        conversion_method: str,
        index_data_in_memory: Optional[Dict[str, Any]] = None,
        flush_index_to_disk: bool = True,
        force_separate_book: bool = False,
        century_folder_cache: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """4 Katmanlı Arşiv Mimarisi ile hem yerel diske hem Google Drive'a kaydeder:

        1. Katman: Asır Klasörü (`10_Hicri_10_Asir (Miladi_16_YY)`)
        2. Katman: Müellif Klasörü (`<Kısa Meşhur Ad> (ت <HicriYıl> هـ)`)
        3. Katman: Kitap Klasörü (cilt eklerinden arındırılmış saf Arapça ad)
        4. Katman: Cilt dosyası (`01_<Kitap>_Cilt_01.md`, `02_<Kitap>_Cilt_02.md`)

        Aynı müellif farklı yazımlarla veya aynı kitap farklı cilt adlarıyla daha önce
        arşivlenmişse mevcut klasör yeniden kullanılır; yeni cilt sıradaki numarayla
        yazılır. Aynı cilt yeniden üretilirse eski dosyanın üzerine yazılır ve eski
        adlandırmadaki (`المجلد NN.md`) dosya temizlenir.
        """
        index_data = (
            index_data_in_memory
            if index_data_in_memory is not None
            else self.storage.read_json(ARCHIVE_INDEX_FILENAME)
        )
        if "kitaplar" not in index_data or not isinstance(index_data["kitaplar"], list):
            index_data["kitaplar"] = []

        hicri_asir, miladi_yy = self._resolve_centuries_from_meta(metadata)

        kitap_ar = clean_book_title(
            metadata.get("ana_kitap_adi_ar")
            or metadata.get("kitap_adi_arapca")
            or ""
        )
        kitap_tr = clean_book_title(
            metadata.get("kitap_adi_turkce") or metadata.get("kitap_adi") or ""
        )
        if not kitap_ar and not kitap_tr:
            kitap_tr = "İsimsiz Eser"

        effective_meta: Dict[str, Any] = {
            **metadata,
            "kitap_adi_arapca": kitap_ar,
            "ana_kitap_adi_ar": kitap_ar,
            "kitap_adi_turkce": kitap_tr,
            "kitap_adi": build_bilingual_title_prefix(
                {"kitap_adi_arapca": kitap_ar, "kitap_adi_turkce": kitap_tr}
            ),
            "hicri_asir": hicri_asir,
            "miladi_yy": miladi_yy,
        }

        existing_book = (
            None
            if force_separate_book
            else self.find_existing_book_record(index_data, metadata)
        )

        century_folder_name = (
            existing_book.get("asir_klasoru")
            if existing_book and existing_book.get("asir_klasoru")
            else build_century_folder_name(hicri_asir, miladi_yy)
        )
        author_folder_name = (
            existing_book.get("muellif_klasoru")
            if existing_book and existing_book.get("muellif_klasoru")
            else build_author_folder_name(effective_meta)
        )
        book_folder_name = (
            existing_book.get("kitap_klasoru")
            if existing_book and existing_book.get("kitap_klasoru")
            else build_arabic_book_folder_name(effective_meta)
        )

        if not force_separate_book:
            # Aynı müellifin farklı yazımla açılmış mevcut klasörünü yeniden kullan.
            matched_author = self.find_matching_author_folder(
                century_folder_name, effective_meta
            )
            if matched_author:
                author_folder_name = matched_author["name"]
            # Müellif klasöründeki normalize Arapça eşleşen kitap klasörünü yeniden kullan.
            matched_book = self.find_matching_book_folder(
                century_folder_name, author_folder_name, effective_meta
            )
            if matched_book:
                book_folder_name = matched_book["name"]
            if existing_book is None:
                existing_book = self._find_index_record_by_folder_names(
                    index_data,
                    century_folder_name,
                    author_folder_name,
                    book_folder_name,
                )
        else:
            # Zorla ayrı kitap isteniyorsa aynı yolun üzerine yazmayı engelle.
            used_paths = {
                (
                    b.get("asir_klasoru"),
                    b.get("muellif_klasoru"),
                    b.get("kitap_klasoru"),
                )
                for b in index_data["kitaplar"]
            }
            if (century_folder_name, author_folder_name, book_folder_name) in used_paths:
                book_folder_name = sanitize_filename(
                    f"{book_folder_name} [{sha256[:6]}]", max_length=155
                )

        def _cached_subfolder(folder_name: str, parent_id: str, rel_key: str) -> str:
            if century_folder_cache is not None and rel_key in century_folder_cache:
                return century_folder_cache[rel_key]
            fid = self.storage.get_or_create_folder(folder_name, parent_id)
            if century_folder_cache is not None:
                century_folder_cache[rel_key] = fid
            return fid

        # 1. Katman -> 2. Katman -> 3. Katman klasörlerini oluştur/getir
        century_folder_id = _cached_subfolder(
            century_folder_name, self.storage.root_id, century_folder_name
        )
        author_rel_key = f"{century_folder_name}/{author_folder_name}"
        author_folder_id = _cached_subfolder(
            author_folder_name, century_folder_id, author_rel_key
        )
        book_rel_key = f"{author_rel_key}/{book_folder_name}"
        book_folder_id = _cached_subfolder(
            book_folder_name, author_folder_id, book_rel_key
        )
        book_path = f"{century_folder_name}/{author_folder_name}/{book_folder_name}"

        # Cilt numarası: AI/regex sayı bulamadıysa mevcut ciltlerin sonrakini ata.
        if metadata.get("_cilt_no_belirsiz"):
            existing_numbers = set(
                self._collect_existing_volume_numbers(book_path, existing_book)
            )
            try:
                for item in self.storage.list_files(book_folder_id, files_only=True):
                    number = extract_volume_number(str(item.get("name") or ""))
                    if number:
                        existing_numbers.add(number)
            except Exception:
                pass
            cilt_no = (max(existing_numbers) + 1) if existing_numbers else 1
        else:
            cilt_no = max(1, int(metadata.get("cilt_no", 1) or 1))

        cilt_ar = (
            str(metadata.get("cilt_adi_arapca") or "").strip()
            if not metadata.get("_cilt_no_belirsiz")
            else ""
        ) or default_arabic_volume_name(cilt_no)

        effective_meta["cilt_no"] = cilt_no
        effective_meta["cilt_adi_arapca"] = cilt_ar
        effective_meta["cok_ciltli"] = bool(
            metadata.get("cok_ciltli") or cilt_no > 1 or existing_book
        )

        # Aynı cildin eski dosyalarını (eski `المجلد NN.md` adları dahil) tespit et.
        previous_volume_names: set[str] = set()
        if existing_book:
            for vol in existing_book.get("ciltler", []) or []:
                try:
                    vol_no = int(vol.get("cilt_no", 0) or 0)
                except (TypeError, ValueError):
                    vol_no = 0
                if vol_no == cilt_no:
                    for key in ("dosya_adi", "tam_dosya_adi"):
                        old_name = str(vol.get(key) or "").strip()
                        if old_name:
                            previous_volume_names.add(old_name)
        try:
            for item in self.storage.list_files(book_folder_id, files_only=True):
                item_name = str(item.get("name") or "")
                if extract_volume_number(item_name) == cilt_no:
                    previous_volume_names.add(item_name)
        except Exception:
            pass

        # 4. Katman: `NN_<Kitap>_Cilt_NN.md`
        formatted = build_all_outputs(
            pages=pages,
            metadata=effective_meta,
            conversion_method=conversion_method,
        )
        target_md_name = formatted["md_filename"]

        md_uploaded = self.storage.upload_text_file(
            filename=target_md_name,
            content=formatted["md_content"],
            folder_id=book_folder_id,
            mime_type="text/markdown",
        )

        # Eski adlandırmadaki aynı cilt dosyalarını temizle (yeni dosya kalsın).
        removed_old_files: List[str] = []
        for old_name in sorted(previous_volume_names):
            if old_name == md_uploaded["name"]:
                continue
            try:
                found = self.storage.find_file(old_name, book_folder_id)
                if found and not found.get("is_folder"):
                    self.storage.delete_item(found["id"])
                    removed_old_files.append(old_name)
            except Exception:
                continue

        now_iso = datetime.now(timezone.utc).isoformat()
        relative_path = f"{century_folder_name}/{author_folder_name}/{book_folder_name}/{md_uploaded['name']}"
        volume_entry = {
            "cilt_no": cilt_no,
            "cilt_adi_arapca": cilt_ar,
            "sha256": sha256,
            "kaynak_dosya_adi": source_filename,
            "donusturme_yontemi": conversion_method,
            "sayfa_sayisi": formatted["page_count"],
            "sayfa_araligi": f"{formatted['start_page']}-{formatted['end_page']}",
            "dosya_adi": md_uploaded["name"],
            "dosya_id": md_uploaded["id"],
            "tam_dosya_adi": md_uploaded["name"],
            "tam_dosya_id": md_uploaded["id"],
            "goreli_yol": relative_path,
            "kayit_tarihi": now_iso,
        }

        updated_existing_volume = any(
            not (vol.get("dosya_adi") == md_uploaded["name"] and vol.get("sha256") == sha256)
            for vol in (existing_book or {}).get("ciltler", [])
            if int(vol.get("cilt_no", 0) or 0) == cilt_no
        )
        if not updated_existing_volume and previous_volume_names:
            updated_existing_volume = any(
                name != md_uploaded["name"] for name in previous_volume_names
            )

        if existing_book:
            existing_book["kitap_adi_arapca"] = effective_meta["kitap_adi_arapca"]
            existing_book["ana_kitap_adi_ar"] = effective_meta["ana_kitap_adi_ar"]
            existing_book["kitap_adi_turkce"] = effective_meta["kitap_adi_turkce"]
            existing_book["kitap_adi"] = effective_meta["kitap_adi"]
            existing_book["muellif"] = effective_meta.get(
                "muellif", existing_book.get("muellif")
            )
            existing_book["vefat_hicri"] = effective_meta.get(
                "vefat_hicri", existing_book.get("vefat_hicri")
            )
            existing_book["vefat_miladi"] = effective_meta.get(
                "vefat_miladi", existing_book.get("vefat_miladi")
            )
            existing_book["asir_klasoru"] = century_folder_name
            existing_book["asir_klasoru_id"] = century_folder_id
            existing_book["muellif_klasoru"] = author_folder_name
            existing_book["muellif_klasoru_id"] = author_folder_id
            existing_book["kitap_klasoru"] = book_folder_name
            existing_book["kitap_klasoru_id"] = book_folder_id
            existing_book["son_guncelleme"] = now_iso

            ciltler = [
                c
                for c in existing_book.get("ciltler", [])
                if int(c.get("cilt_no", 0) or 0) != cilt_no
            ]
            ciltler.append(volume_entry)
            ciltler.sort(key=lambda v: int(v.get("cilt_no", 0) or 0))
            existing_book["ciltler"] = ciltler
            book_record = existing_book
        else:
            book_record = {
                "kitap_adi_arapca": effective_meta["kitap_adi_arapca"],
                "ana_kitap_adi_ar": effective_meta["ana_kitap_adi_ar"],
                "kitap_adi_turkce": effective_meta["kitap_adi_turkce"],
                "kitap_adi": effective_meta["kitap_adi"],
                "muellif": effective_meta.get("muellif", ""),
                "vefat_hicri": effective_meta.get("vefat_hicri", ""),
                "vefat_miladi": effective_meta.get("vefat_miladi", ""),
                "hicri_asir": hicri_asir,
                "miladi_yy": miladi_yy,
                "asir_klasoru": century_folder_name,
                "asir_klasoru_id": century_folder_id,
                "muellif_klasoru": author_folder_name,
                "muellif_klasoru_id": author_folder_id,
                "kitap_klasoru": book_folder_name,
                "kitap_klasoru_id": book_folder_id,
                "olusturma_tarihi": now_iso,
                "son_guncelleme": now_iso,
                "ciltler": [volume_entry],
            }
            index_data["kitaplar"].append(book_record)

        if flush_index_to_disk:
            index_data["kitaplar"].sort(
                key=lambda b: (
                    int(b.get("hicri_asir", 99) or 99) if int(b.get("hicri_asir", 0) or 0) > 0 else 999,
                    str(b.get("kitap_adi_turkce") or b.get("kitap_adi", "")).lower(),
                )
            )
            index_data["guncelleme_tarihi"] = now_iso
            self.storage.write_json(ARCHIVE_INDEX_FILENAME, index_data)

        return {
            "reused_existing_book": bool(existing_book),
            "updated_existing_volume": updated_existing_volume,
            "removed_old_files": removed_old_files,
            "century_folder_name": century_folder_name,
            "author_folder_name": author_folder_name,
            "book_folder_name": book_folder_name,
            "md_filename": md_uploaded["name"],
            "relative_path": relative_path,
            "cilt_no": cilt_no,
            "book_record": book_record,
            "volume_entry": volume_entry,
            "md_content": formatted["md_content"],
            "tam_content": formatted["md_content"],
        }


def run_batch_convert_and_archive(
    files: List[Tuple[str, bytes]],
    converter: SmartConverter,
    archiver: CenturyArchiver,
    lookup: DriveLookup,
    quota_guard: QuotaGuard,
    gemini_api_key: str = "",
    progress_callback: Optional[Callable[[int, int, str, str], None]] = None,
    auto_sync_to_drive: bool = True,
    drive_sync_workers: int = 8,
    drive_sync_progress_callback: Optional[Callable[[int, int, str], None]] = None,
    row_callback: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
    ocr_engine: str = "gemini",
    evren_model: str = EVREN_DEFAULT_MODEL,
    evren_workers: int = EVREN_DEFAULT_WORKERS,
    gemini_model: str = GEMINI_OCR_MODEL,
    gemini_workers: int = 20,
    baseer_url: str = "",
    baseer_model: str = BASEER_DEFAULT_MODEL,
    baseer_workers: int = BASEER_DEFAULT_WORKERS,
) -> Dict[str, Any]:
    """Yüksek Hızlı Toplu Bağımsız Kitap Çeviri ve Arşivleme Motoru (0 Gemini Künye Kotası).

    Mimari:
    1. ÖNCE YEREL DİSKE SANİYELER İÇİNDE ÇEVİR:
       - Yüklenen 1200+ dosyanın HER BİRİNİ AYRI BİR KİTAP olarak işler; kesinlikle birleştirmez!
       - Google Drive OAuth aktif olduğunda (veya 10+ kitap toplu çeviride) her kitapta Drive API'yi
         senkron bekletmez; önce tüm kitapları saniyeler içinde yerel `Ortak_Ilmi_Kutuphane/`
         klasörüne çevirir ve ilerleme çubuğunda kitap adını + hızını anlık gösterir
         (`[45/1207] Kitap Adı çevrildi`).
       - `arsiv_indeksi.json` dosyasını her kitapta değil, tüm çeviri bittiğinde TEK SEFERDE yazar.
    2. PARALEL (8 İŞ PARÇACIĞI) DRIVE SENKRONİZASYONU:
       - Yerel çeviri biter bitmez (Drive bağlıysa ve `auto_sync_to_drive=True` ise) asır/kitap
         klasör ID'lerini önbelleğe alarak `ThreadPoolExecutor(max_workers=8)` ile paralel yükler.
    """
    ordered_files = sorted(files, key=lambda item: natural_sort_key(item[0]))
    total_files = len(ordered_files)
    if total_files == 0:
        return {
            "total_files": 0,
            "archived_count": 0,
            "suspicious_count": 0,
            "skipped_dup_count": 0,
            "skipped_locked_count": 0,
            "error_count": 0,
            "total_cost_usd": 0.0,
            "elapsed_local_sec": 0.0,
            "books_per_sec": 0.0,
            "used_local_first": False,
            "drive_sync_result": None,
            "century_summary": [],
            "folder_summary": [],
            "rows": [],
            "already_existing_items": [],
            "suspicious_queue": [],
        }

    # Drive aktif olduğunda toplu işlemi (özellikle >1 dosya / 1200+ kitap) önce yerel diske saniyeler içinde yaz!
    drive_is_active = archiver.storage.is_drive_connected
    use_local_first = drive_is_active and (total_files > 1)

    if use_local_first:
        local_stage_storage = StorageManager(
            local_root=archiver.storage.local_root,
        )
        stage_archiver = CenturyArchiver(
            storage=local_stage_storage,
            quota_guard=quota_guard,
            gemini_api_key=gemini_api_key,
            drive_reference_storage=archiver.storage,
        )
        # Hem Drive'daki hem yereldeki mevcut kitap indeksini birleştir (yalnızca 1 okuma)
        drive_idx = lookup.load_index()
        local_idx = local_stage_storage.read_json(ARCHIVE_INDEX_FILENAME)

        def _idx_key(bk: Dict[str, Any]) -> str:
            c_f = bk.get("asir_klasoru", "")
            m_f = bk.get("muellif_klasoru", "")
            b_f = bk.get("kitap_klasoru", "")
            if m_f and b_f:
                return f"{c_f}/{m_f}/{b_f}"
            vols = bk.get("ciltler", [])
            md_n = (vols[0].get("dosya_adi") or vols[0].get("tam_dosya_adi") or "") if vols else ""
            return f"{c_f}/{b_f or md_n or bk.get('kitap_adi', '')}"

        merged_by_folder: Dict[str, Dict[str, Any]] = {}
        for b in drive_idx.get("kitaplar", []):
            merged_by_folder[_idx_key(b)] = b
        for b in local_idx.get("kitaplar", []):
            merged_by_folder[_idx_key(b)] = b
        index_data: Dict[str, Any] = {
            "surum": "1.0",
            "guncelleme_tarihi": datetime.now(timezone.utc).isoformat(),
            "kitaplar": list(merged_by_folder.values()),
        }
    else:
        stage_archiver = archiver
        index_data = lookup.load_index()

    # Kütüphane anlık görüntüsünü döngü başında SADECE 1 KEZ yükle (0 rekürsif Drive HTTP çağrısı)
    snapshot = lookup.build_library_snapshot()
    century_folder_cache: Dict[str, str] = {}
    century_book_counts: Dict[str, int] = {}

    summary_rows: List[Dict[str, Any]] = []
    already_existing_items: List[Dict[str, Any]] = []
    suspicious_queue: List[Dict[str, Any]] = []

    archived_count = 0
    skipped_dup_count = 0
    skipped_locked_count = 0
    error_count = 0
    total_cost_usd = 0.0

    t_batch_start = time.perf_counter()
    # İlerleme çubuğu güncelleme sıklığı (1200+ kitapta arayüzü boğmadan akıcı canlı kitap adı ve hız)
    ui_step = 1 if total_files <= 40 else (3 if total_files <= 250 else 5)

    for idx, (fname, fbytes) in enumerate(ordered_files):
        seq_no = idx + 1
        ext = Path(fname).suffix.lower()
        should_emit_progress = bool(
            progress_callback
            and (seq_no == 1 or seq_no % ui_step == 0 or seq_no == total_files)
        )

        try:
            # 1. ÇEVİRİ ÖNCESİ OTOMATİK KÜTÜPHANE KONTROLÜ (SHA-256 + İçerik Kitap Adı)
            dup_info = lookup.check_duplicate_before_conversion(
                file_bytes=fbytes,
                filename=fname,
                snapshot=snapshot,
            )
            if dup_info["exists"] and dup_info["match"]:
                m_book = dup_info["match"]["book"]
                m_vol = dup_info["match"]["volume"]
                dup_title = build_bilingual_title_prefix(m_book)
                skipped_dup_count += 1
                already_existing_items.append(
                    {"source_filename": fname, "book": m_book, "volume": m_vol}
                )
                summary_rows.append(
                    {
                        "Sıra": seq_no,
                        "Kaynak Dosya": fname,
                        "Kitap Adı (Arapça - Türkçe)": dup_title,
                        "Müellif": m_book.get("muellif", "-"),
                        "Vefat (H)": m_book.get("vefat_hicri", "-"),
                        "Asır Klasörü": m_book.get("asir_klasoru", "-"),
                        "Markdown Dosyası": m_vol.get("dosya_adi") or m_vol.get("tam_dosya_adi", "-"),
                        "Durum": "✅ Zaten Kütüphanede Mevcut (Çeviri Atlandı — 0 Kota)",
                    }
                )
                if should_emit_progress:
                    if progress_callback:
                        elapsed_now = max(0.001, time.perf_counter() - t_batch_start)
                        speed_now = seq_no / elapsed_now
                        progress_callback(
                            seq_no,
                            total_files,
                            dup_title,
                            f"zaten mevcut, atlandı ({speed_now:.1f} kitap/sn)",
                        )
                    if row_callback:
                        row_callback(summary_rows)
                continue

            # 2. BAĞIMSIZ KİTAP DÖNÜŞÜMÜ (KESİNLİKLE BİRLEŞTİRME YOK!)
            raw_html_head = ""
            if ext in (".htm", ".html"):
                raw_html_head = (
                    fbytes[:6144].decode("utf-8", errors="ignore")
                    or fbytes[:6144].decode("cp1256", errors="ignore")
                )
                conv_res = converter.convert_html_local(fbytes, fname)
            elif ext in LOCAL_ZERO_QUOTA_EXTENSIONS:
                conv_res = converter.convert_any_local(fbytes, fname)
            elif ext == ".pdf":
                pdf_info = analyze_pdf(fbytes)
                if not pdf_info["is_scanned"]:
                    conv_res = converter.convert_digital_pdf_local(fbytes)
                else:
                    engine_sel = (ocr_engine or "gemini").strip().lower()
                    if engine_sel == "evren":
                        engine_ready = bool(converter.evren_api_keys or converter.gemini_api_keys)
                    elif engine_sel == "dual":
                        engine_ready = bool(converter.evren_api_keys and converter.gemini_api_keys)
                    elif engine_sel == "baseer":
                        engine_ready = bool((baseer_url or converter.baseer_gpu_url or "").strip())
                    else:
                        engine_ready = quota_guard.is_quota_available() and bool(
                            (gemini_api_key or "").strip()
                        )
                    if not engine_ready:
                        skipped_locked_count += 1
                        summary_rows.append(
                            {
                                "Sıra": seq_no,
                                "Kaynak Dosya": fname,
                                "Kitap Adı (Arapça - Türkçe)": "-",
                                "Müellif": "-",
                                "Vefat (H)": "-",
                                "Asır Klasörü": "-",
                                "Markdown Dosyası": "-",
                                "Durum": "🔒 Atlandı (Taranmış PDF — Kota/API Anahtarı Yok)",
                            }
                        )
                        continue
                    def _on_batch_pdf_ocr(
                        done_p: int, tot_p: int, p_num_cur: int, u_diag: Dict[str, Any]
                    ) -> None:
                        if progress_callback:
                            progress_callback(
                                seq_no,
                                total_files,
                                fname,
                                (
                                    f"OCR {done_p}/{tot_p} sayfa | "
                                    f"⚡ Hız: {u_diag.get('pages_per_sec', 0.0):.1f} sayfa/sn | "
                                    f"Son 16 sayfa ort. API yanıtı: {u_diag.get('avg_api_latency_16_sec', 0.0):.2f} sn | "
                                    f"429 Bekleme (Rate Limit): {u_diag.get('rate_limit_429_count', 0)} kez"
                                ),
                            )

                    if engine_sel == "evren":
                        conv_res = converter.convert_scanned_pdf_with_evren(
                            pdf_bytes=fbytes,
                            start_page=1,
                            end_page=pdf_info["total_pages"],
                            filename=fname,
                            model=evren_model,
                            max_workers=evren_workers,
                            progress_callback=_on_batch_pdf_ocr,
                        )
                    elif engine_sel == "dual":
                        conv_res = converter.convert_scanned_pdf_dual(
                            pdf_bytes=fbytes,
                            start_page=1,
                            end_page=pdf_info["total_pages"],
                            filename=fname,
                            evren_model=evren_model,
                            evren_workers=evren_workers,
                            gemini_model=gemini_model,
                            gemini_workers=gemini_workers,
                            progress_callback=_on_batch_pdf_ocr,
                        )
                    elif engine_sel == "baseer":
                        conv_res = converter.convert_scanned_pdf_with_baseer(
                            pdf_bytes=fbytes,
                            start_page=1,
                            end_page=pdf_info["total_pages"],
                            filename=fname,
                            base_url=baseer_url or converter.baseer_gpu_url,
                            model=baseer_model,
                            max_workers=baseer_workers,
                            progress_callback=_on_batch_pdf_ocr,
                        )
                    else:
                        conv_res = converter.convert_scanned_pdf_with_gemini(
                            pdf_bytes=fbytes,
                            start_page=1,
                            end_page=pdf_info["total_pages"],
                            filename=fname,
                            max_workers=gemini_workers,
                            model=gemini_model,
                            progress_callback=_on_batch_pdf_ocr,
                        )
            else:
                raise ValueError(f"Desteklenmeyen uzantı: {ext}")

            total_cost_usd = round(
                total_cost_usd + float(conv_res.get("total_cost_usd", 0.0)), 6
            )

            # 3. %100 YEREL KÜNYE VE ASIR TESPİTİ (0 GEMİNİ API İSTEĞİ!)
            book_meta = extract_metadata_from_content_regex(
                filename=fname,
                pages=conv_res["pages"],
                raw_html_head=raw_html_head,
                fallback_index=seq_no,
            )
            detected_title = build_bilingual_title_prefix(book_meta)

            sus_count = int(conv_res["suspicious_summary"]["total_count"])
            sha256 = dup_info["sha256"]

            # 4. YEREL DİSKE HIZLI KAYIT (DOĞRUDAN ASIR KLASÖRÜ İÇİNE TEKİL `Kitap_Adi.md` OLARAK!)
            if sus_count == 0:
                arch_res = stage_archiver.archive_volume(
                    pages=conv_res["pages"],
                    metadata=book_meta,
                    sha256=sha256,
                    source_filename=fname,
                    conversion_method=conv_res["method"],
                    index_data_in_memory=index_data,
                    flush_index_to_disk=False,
                    century_folder_cache=century_folder_cache,
                )
                archived_count += 1
                c_folder = arch_res["century_folder_name"]
                century_book_counts[c_folder] = century_book_counts.get(c_folder, 0) + 1
                vol_entry = arch_res["volume_entry"]

                # Aynı oturum içinde mükerrer yüklenen kopyaları da yakalamak için snapshot'ı güncelle
                new_snap_entry = {
                    "book": arch_res["book_record"],
                    "volume": vol_entry,
                }
                snapshot["sha_map"][sha256] = new_snap_entry
                c_no_snap = int(arch_res.get("cilt_no", book_meta.get("cilt_no", 1)) or 1)
                for n_str in (
                    normalize_title(book_meta.get("kitap_adi_arapca", "")),
                    normalize_title(book_meta.get("kitap_adi_turkce", "")),
                ):
                    if len(n_str) >= 3:
                        snapshot["exact_title_map"][(n_str, c_no_snap)] = new_snap_entry

                summary_rows.append(
                    {
                        "Sıra": seq_no,
                        "Kaynak Dosya": fname,
                        "Kitap Adı (Arapça - Türkçe)": detected_title,
                        "Müellif": book_meta.get("muellif", "-"),
                        "Vefat (H)": book_meta.get("vefat_hicri", "Belirsiz"),
                        "Asır Klasörü": c_folder,
                        "Markdown Dosyası": f"{arch_res['author_folder_name']} / {arch_res['book_folder_name']} / {vol_entry['dosya_adi']}",
                        "Durum": "✅ Arşivlendi",
                    }
                )
            else:
                preview_info = stage_archiver.preview_target_folders(book_meta)
                suspicious_queue.append(
                    {
                        "job": {
                            "filename": fname,
                            "file_ext": ext,
                            "source_bytes": fbytes,
                            "sha256": sha256,
                            "pages": conv_res["pages"],
                            "method": conv_res["method"],
                            "is_cloud_ocr": conv_res["is_cloud_ocr"],
                            "total_cost_usd": conv_res["total_cost_usd"],
                            "volume_override": int(book_meta["cilt_no"]),
                            "dual_ocr": conv_res.get("dual_ocr"),
                            "approved": False,
                        },
                        "metadata": book_meta,
                        "suspicious_count": sus_count,
                    }
                )
                summary_rows.append(
                    {
                        "Sıra": seq_no,
                        "Kaynak Dosya": fname,
                        "Kitap Adı (Arapça - Türkçe)": detected_title,
                        "Müellif": book_meta.get("muellif", "-"),
                        "Vefat (H)": book_meta.get("vefat_hicri", "Belirsiz"),
                        "Asır Klasörü": preview_info["century_folder_name"],
                        "Markdown Dosyası": f"{preview_info['author_folder_name']} / {preview_info['book_folder_name']} / {preview_info['md_filename']}",
                        "Durum": f"⚠️ Mukabeleye Ayrıldı ({sus_count} şüpheli kelime)",
                    }
                )

            if should_emit_progress:
                if progress_callback:
                    elapsed_now = max(0.001, time.perf_counter() - t_batch_start)
                    speed_now = seq_no / elapsed_now
                    progress_callback(
                        seq_no,
                        total_files,
                        detected_title,
                        f"çevrildi ({speed_now:.1f} kitap/sn)",
                    )
                if row_callback:
                    row_callback(summary_rows)

        except Exception as exc:
            error_count += 1
            summary_rows.append(
                {
                    "Sıra": seq_no,
                    "Kaynak Dosya": fname,
                    "Kitap Adı (Arapça - Türkçe)": "-",
                    "Müellif": "-",
                    "Vefat (H)": "-",
                    "Asır Klasörü": "-",
                    "Markdown Dosyası": "-",
                    "Durum": f"❌ Hata: {exc}",
                }
            )
            if should_emit_progress:
                if progress_callback:
                    elapsed_now = max(0.001, time.perf_counter() - t_batch_start)
                    speed_now = seq_no / elapsed_now
                    progress_callback(
                        seq_no,
                        total_files,
                        fname,
                        f"hata oluştu ({speed_now:.1f} kitap/sn)",
                    )
                if row_callback:
                    row_callback(summary_rows)

    elapsed_local_sec = max(0.001, time.perf_counter() - t_batch_start)
    books_per_sec = round(total_files / elapsed_local_sec, 1)

    # Döngü bittiğinde `arsiv_indeksi.json` dosyasını SADECE 1 KEZ yaz!
    if archived_count > 0:
        now_iso = datetime.now(timezone.utc).isoformat()
        index_data["kitaplar"].sort(
            key=lambda b: (
                int(b.get("hicri_asir", 99) or 99)
                if int(b.get("hicri_asir", 0) or 0) > 0
                else 999,
                str(b.get("kitap_adi_turkce") or b.get("kitap_adi", "")).lower(),
            )
        )
        index_data["guncelleme_tarihi"] = now_iso
        stage_archiver.storage.write_json(ARCHIVE_INDEX_FILENAME, index_data)

    # 5. PARALEL (8 İŞ PARÇACIĞI) GOOGLE DRIVE SENKRONİZASYONU
    drive_sync_result: Optional[Dict[str, Any]] = None
    if use_local_first and auto_sync_to_drive and archived_count > 0:
        drive_sync_result = archiver.storage.sync_local_library_to_drive(
            max_workers=drive_sync_workers,
            progress_callback=drive_sync_progress_callback,
        )

    century_summary = [
        {"Asır Klasörü": c_name, "Kaydedilen Yeni Kitap Sayısı": count}
        for c_name, count in sorted(century_book_counts.items())
    ]

    return {
        "total_files": total_files,
        "archived_count": archived_count,
        "suspicious_count": len(suspicious_queue),
        "skipped_dup_count": skipped_dup_count,
        "skipped_locked_count": skipped_locked_count,
        "error_count": error_count,
        "total_cost_usd": total_cost_usd,
        "elapsed_local_sec": round(elapsed_local_sec, 2),
        "books_per_sec": books_per_sec,
        "used_local_first": use_local_first,
        "drive_sync_result": drive_sync_result,
        "century_summary": century_summary,
        "folder_summary": century_summary,
        "rows": summary_rows,
        "already_existing_items": already_existing_items,
        "suspicious_queue": suspicious_queue,
    }
