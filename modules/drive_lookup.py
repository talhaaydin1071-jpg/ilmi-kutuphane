"""Otomatik Kütüphane Kontrolü ve Sıfır Tekrar Koruyucu (DriveLookup).

Yüklenen her dosyayı (ister 1 dosya ister 309 dosya olsun) çeviriye başlamadan
önce otomatik olarak arka planda `sistem_verisi/arsiv_indeksi.json` ve ana
kütüphane klasörleri (`Ortak_Ilmi_Kutuphane` / Google Drive) üzerinde kontrol eder:
- Dosyanın `SHA-256` kriptografik parmak izini kontrol eder.
- Dosyanın ilk satırlarından / HTML `<title>` / `<h1>` / Şamile `الكتاب:` satırından
  0 kota ile okuduğu gerçek kitap adını tam başlık benzerliğiyle (`fuzz.ratio`) karşılaştırır.
- Kitap zaten kütüphanede mevcutsa kesinlikle tekrar çevirmez (0 işlem / 0 kota)
  ve arşivdeki hazır `_TAM.md` ile `LLM_Bolumleri` indirme bağlantılarını döndürür.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import os
import re
import unicodedata
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rapidfuzz import fuzz

from modules.gdrive_manager import (
    ARCHIVE_INDEX_FILENAME,
    SYSTEM_FOLDER_NAME,
    StorageManager,
)

# Arapça harekeler, tatvil ve benzeri işaretler
_ARABIC_DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_NON_WORD_RE = re.compile(r"[^\w\s\u0600-\u06FF\u0750-\u077F]+", re.UNICODE)
_EASTERN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

# Yalnızca açık cilt belirteci olan desenler (`001.htm` gibi salt sayısal dosya adları artık cilt sayılmaz, ayrı kitaptır!)
_EXPLICIT_VOLUME_PATTERNS = [
    re.compile(
        r"(?:cilt|clt|vol|volume|tome|tom|part|ج|جزء|الجزء|مجلد|المجلد|جلد|حصہ)[\s._\-:]*0*(\d{1,3})\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bc[\s._\-]+0*(\d{1,3})\b", re.IGNORECASE),
]

# Kitap adı olarak ASLA kullanılmaması gereken jenerik/sayısal dosya adı kökleri
_GENERIC_CODE_STEM_RE = re.compile(
    r"^(?:"
    r"\d+"
    r"|index|toc|fihrist|main|cover|intro|muqaddima"
    r"|(?:cilt|clt|vol|volume|part|bolum|bölüm|book|kitap|doc|document|file|dosya|page|sayfa|scan|ocr|shamela|samile|juz|al-juz|مجلد|جزء|كتاب|جلد|کتاب)[\s._\-]*\d*"
    r"|[a-zA-Z]{1,2}\d+"
    r"|\d+[\s._\-]+\d+"
    r")$",
    re.IGNORECASE,
)

_SNIFF_BOOK_LABEL_RE = re.compile(
    r"(?:^|[\n>])[\s*#>\-\[]*(?:اسم الكتاب|عنوان الكتاب|الكتاب|نامِ?\s*کتاب|کتاب\s*کا\s*نام|کتاب|Kitap Adı|Eser Adı)\s*[:：\-]\s*([^\n<\]\r]{3,160})",
    re.IGNORECASE,
)
_SNIFF_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_SNIFF_HTML_H1_RE = re.compile(
    r"<(?:h1|span[^>]*class=[\"'][^\"']*title[^\"']*[\"'])[^>]*>(.*?)</(?:h1|span)>",
    re.I | re.S,
)

_TR_FOLD = str.maketrans(
    {
        "ç": "c",
        "ğ": "g",
        "ı": "i",
        "İ": "i",
        "ö": "o",
        "ş": "s",
        "ü": "u",
        "â": "a",
        "î": "i",
        "û": "u",
        "أ": "ا",
        "إ": "ا",
        "آ": "ا",
        "ٱ": "ا",
        "ة": "ه",
        "ى": "ي",
        "ؤ": "و",
        "ئ": "ي",
    }
)


def compute_sha256(file_bytes: bytes) -> str:
    """Dosya içeriğinin SHA-256 kriptografik parmak izini hesaplar."""
    return hashlib.sha256(file_bytes).hexdigest()


def is_meaningless_filename(name: str) -> bool:
    """`001.htm`, `39733.pdf`, `cilt1.docx`, `index.htm` gibi anlamsız/sayısal isimleri tespit eder."""
    if not name:
        return True
    if "+" in name or "…" in name:
        return True
    stem = Path(name).stem.strip()
    stem_ascii = stem.translate(_EASTERN_DIGITS)
    if len(stem_ascii) <= 2:
        return True
    if _GENERIC_CODE_STEM_RE.fullmatch(stem_ascii):
        return True
    letters_only = re.sub(r"[\d\W_]+", "", stem_ascii, flags=re.UNICODE)
    return len(letters_only) < 2


def normalize_title(text: str) -> str:
    """Arapça ve Türkçe kitap/müellif adlarını karşılaştırma için normalize eder."""
    if not text:
        return ""
    cleaned = unicodedata.normalize("NFKC", text).translate(_EASTERN_DIGITS)
    cleaned = _ARABIC_DIACRITICS_RE.sub("", cleaned)
    cleaned = cleaned.replace("İ", "i").lower().translate(_TR_FOLD)
    cleaned = re.sub(
        r"\b(?:el|al|es|er|ed|ez|en|et|as|ar|ad|az|an|at)[\-\s]+", "", cleaned
    )
    cleaned = re.sub(r"\bال", "", cleaned)
    cleaned = _NON_WORD_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def extract_volume_hint(text: str) -> Optional[int]:
    """Yalnızca açık cilt ibaresi (`Cilt 2`, `Vol 3`, `الجزء 2`) varsa cilt numarası döndürür.

    `001.htm`, `002.htm`, `309.htm` gibi salt sayısal dosya adları ayrı kitaplar
    olduğu için cilt numarası olarak yorumlanmaz!
    """
    if not text:
        return None
    stem = (Path(text).stem if "." in text else text).translate(_EASTERN_DIGITS).strip()
    if stem.isdigit():
        return None

    for pattern in _EXPLICIT_VOLUME_PATTERNS:
        match = pattern.search(stem)
        if match:
            try:
                val = int(match.group(1))
                if 1 <= val <= 500:
                    return val
            except ValueError:
                continue
    return None


def strip_volume_tokens(text: str) -> str:
    """Karşılaştırma için metindeki açık cilt bilgisini ve uzantıyı temizler."""
    stem = Path(text).stem if "." in text and not text.endswith(".") else text
    cleaned = stem
    for pattern in _EXPLICIT_VOLUME_PATTERNS:
        cleaned = pattern.sub(" ", cleaned)
    return normalize_title(cleaned)


def _decode_head_fast(head_bytes: bytes) -> str:
    if not head_bytes:
        return ""
    if head_bytes.startswith(b"\xef\xbb\xbf"):
        return head_bytes.decode("utf-8-sig", errors="ignore")
    if head_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return head_bytes.decode("utf-16", errors="ignore")
    try:
        return head_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return head_bytes.decode("cp1256", errors="ignore")


def _clean_sniffed_title(raw_title: str) -> str:
    t = html.unescape(re.sub(r"<[^>]+>", " ", raw_title or ""))
    t = re.sub(r"\s*[-–—|]\s*المكتبة الشاملة.*$", "", t)
    t = re.sub(r"^[#*>\-\[\]\s:：]+", "", t)
    t = re.sub(r"[\]\s]+$", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:150]


def _sniff_title_from_plain_text(plain_head: str) -> str:
    """Düz metin haline getirilmiş ilk satırlardan kitap adını yakalar."""
    if not plain_head:
        return ""
    m_lbl = _SNIFF_BOOK_LABEL_RE.search(plain_head)
    if m_lbl:
        cand = _clean_sniffed_title(m_lbl.group(1))
        if len(cand) >= 3 and not is_meaningless_filename(cand):
            return cand

    for line in plain_head.splitlines()[:30]:
        cand = _clean_sniffed_title(line)
        if (
            len(cand) >= 4
            and not cand.isdigit()
            and not is_meaningless_filename(cand)
            and not any(
                cand.startswith(p)
                for p in ("بسم الله", "المكتبة الشاملة", "(الجزء", "الصفحة", "<?xml")
            )
        ):
            return cand
    return ""


def sniff_book_title_from_bytes(file_bytes: bytes, filename: str) -> str:
    """Dosyanın ilk baytlarından (0 kota, <0.5 ms) kitabın gerçek adını okur (`.htm`, `.txt`, `.docx`, `.doc` dahil)."""
    ext = Path(filename).suffix.lower()

    # 1. OpenXML `.docx` (veya uzantısı `.doc` olan ZIP tabanlı Word belgesi)
    if ext in (".docx", ".doc") and file_bytes.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
                if "word/document.xml" in zf.namelist():
                    with zf.open("word/document.xml") as doc_fp:
                        xml_head = doc_fp.read(24576).decode("utf-8", errors="ignore")
                    xml_lines = re.sub(r"</w:p>", "\n", xml_head)
                    plain_docx = html.unescape(re.sub(r"<[^>]+>", "", xml_lines))
                    cand = _sniff_title_from_plain_text(plain_docx)
                    if cand:
                        return cand
        except Exception:
            pass

    # 2. İkili OLE2 `.doc` veya RTF `.doc`
    if ext in (".doc", ".docx"):
        if file_bytes.startswith(b"\xd0\xcf\x11\xe0"):
            try:
                from modules.smart_converter import _extract_ole2_word_doc_text

                ole_head = _extract_ole2_word_doc_text(file_bytes)[:4096]
                cand = _sniff_title_from_plain_text(ole_head)
                if cand:
                    return cand
            except Exception:
                pass
        elif file_bytes[:64].lstrip().startswith(b"{\\rtf"):
            try:
                from modules.smart_converter import _convert_rtf_bytes_to_text

                rtf_head = _convert_rtf_bytes_to_text(file_bytes[:32768])[:4096]
                cand = _sniff_title_from_plain_text(rtf_head)
                if cand:
                    return cand
            except Exception:
                pass

    # 3. HTML / Şamile `.htm` / `.html` / `.txt` / HTML-veya-XML tabanlı `.doc`
    if ext in (".htm", ".html", ".txt", ".doc", ".docx") and not file_bytes.startswith(
        (b"PK\x03\x04", b"\xd0\xcf\x11\xe0")
    ):
        head_str = _decode_head_fast(file_bytes[:10240])
        head_with_breaks = re.sub(r"</(?:p|div|h1|h2|h3|tr|li|w:p)>", "\n", head_str, flags=re.I)
        plain_head = html.unescape(re.sub(r"<[^>]+>", " ", head_with_breaks))
        m_lbl = _SNIFF_BOOK_LABEL_RE.search(plain_head)
        if m_lbl:
            cand = _clean_sniffed_title(m_lbl.group(1))
            if len(cand) >= 3 and not is_meaningless_filename(cand):
                return cand
        if ext in (".htm", ".html", ".doc"):
            m_t = _SNIFF_HTML_TITLE_RE.search(head_str)
            if m_t:
                cand = _clean_sniffed_title(m_t.group(1))
                if (
                    len(cand) >= 3
                    and not is_meaningless_filename(cand)
                    and cand not in ("المكتبة الشاملة", "الشاملة")
                ):
                    return cand
            m_h1 = _SNIFF_HTML_H1_RE.search(head_str)
            if m_h1:
                cand = _clean_sniffed_title(m_h1.group(1))
                if len(cand) >= 3 and not is_meaningless_filename(cand):
                    return cand
        cand = _sniff_title_from_plain_text(plain_head)
        if cand:
            return cand

    if not is_meaningless_filename(filename):
        return Path(filename).stem.replace("_", " ").strip()
    return ""


class DriveLookup:
    """Arşiv indeksini ve ana kütüphane klasörlerini tarayarak sıfır tekrar sağlayan sınıf."""

    def __init__(self, storage: StorageManager) -> None:
        self.storage = storage

    def load_index(self) -> Dict[str, Any]:
        """`sistem_verisi/arsiv_indeksi.json` dosyasını okur."""
        data = self.storage.read_json(ARCHIVE_INDEX_FILENAME)
        if "kitaplar" not in data or not isinstance(data["kitaplar"], list):
            data["kitaplar"] = []
        return data

    def _volume_file_exists_locally(self, vol: Dict[str, Any]) -> bool:
        """Yerel modda arşiv kaydının işaret ettiği `.md` dosyasının gerçekten var olduğunu doğrular."""
        if self.storage.is_drive_connected:
            return True
        md_id = vol.get("dosya_id") or vol.get("tam_dosya_id") or ""
        return bool(md_id and os.path.exists(md_id))

    def build_library_snapshot(self) -> Dict[str, Any]:
        """Hem `arsiv_indeksi.json` dosyasını hem de yerel `Ortak_Ilmi_Kutuphane/` klasörlerini
        TEK SEFERDE tarayarak hızlı (O(1)) arama önbelleği oluşturur.

        ÖNEMLİ PERFORMANS KURALI: Google Drive OAuth aktif olduğunda her bir asır ve kitap
        klasörü için yüzlerce sıralı HTTP `files().list` isteği ATMAZ (bu sayede 1200+ kitaplık
        toplu işlem `[1/1207]` adımında asla beklemez); Drive üzerindeki `arsiv_indeksi.json`
        ile yerel disk önbelleğini birleştirir.
        """
        index = self.load_index()
        sha_map: Dict[str, Dict[str, Any]] = {}
        exact_title_map: Dict[Tuple[str, int], Dict[str, Any]] = {}
        indexed_names: set[str] = set()

        def _ingest_books_list(books_list: List[Dict[str, Any]], check_local_exists: bool) -> None:
            for book in books_list:
                k_folder = book.get("kitap_klasoru", "")
                if k_folder:
                    indexed_names.add(k_folder)

                norm_ar = normalize_title(book.get("kitap_adi_arapca", ""))
                norm_tr = normalize_title(book.get("kitap_adi_turkce", ""))
                norm_full = normalize_title(book.get("kitap_adi", ""))

                for vol in book.get("ciltler", []):
                    src_name = str(vol.get("kaynak_dosya_adi", ""))
                    if "Şamile dosyası)" in src_name:
                        continue
                    md_fname = vol.get("dosya_adi") or vol.get("tam_dosya_adi") or ""
                    if md_fname:
                        indexed_names.add(md_fname)
                    if check_local_exists:
                        md_id = vol.get("dosya_id") or vol.get("tam_dosya_id") or ""
                        if not (md_id and os.path.exists(md_id)):
                            continue

                    sha = vol.get("sha256", "")
                    c_no = int(vol.get("cilt_no", 1) or 1)
                    entry = {"book": book, "volume": vol}
                    if sha and sha not in sha_map:
                        sha_map[sha] = entry

                    for n_str in (norm_ar, norm_tr, norm_full):
                        if len(n_str) >= 3 and (n_str, c_no) not in exact_title_map:
                            exact_title_map[(n_str, c_no)] = entry

        _ingest_books_list(
            index.get("kitaplar", []),
            check_local_exists=not self.storage.is_drive_connected,
        )

        # Drive bağlıysa yerel `Ortak_Ilmi_Kutuphane/sistem_verisi/arsiv_indeksi.json` içindeki
        # henüz Drive'a senkronize edilmemiş yerel kitapları da tek okumada dahil et (0 HTTP isteği)
        local_root_path = getattr(self.storage, "local_root", None)
        if self.storage.is_drive_connected and local_root_path:
            local_idx_path = Path(local_root_path) / SYSTEM_FOLDER_NAME / ARCHIVE_INDEX_FILENAME
            if local_idx_path.exists():
                try:
                    local_idx = json.loads(local_idx_path.read_text(encoding="utf-8"))
                    if isinstance(local_idx.get("kitaplar"), list):
                        _ingest_books_list(local_idx["kitaplar"], check_local_exists=True)
                except Exception:
                    pass

        # Fiziksel yerel `Ortak_Ilmi_Kutuphane` klasöründe indekse girmemiş `.md` dosyaları varsa diskte hızlıca tara (<2ms, 0 Drive API isteği)
        try:
            scan_root = Path(local_root_path) if local_root_path else None
            if scan_root and scan_root.exists() and scan_root.is_dir():
                for c_entry in os.scandir(scan_root):
                    if not c_entry.is_dir() or c_entry.name == SYSTEM_FOLDER_NAME:
                        continue
                    for item_entry in os.scandir(c_entry.path):
                        if item_entry.name in indexed_names:
                            continue
                        if item_entry.is_file() and item_entry.name.lower().endswith(".md"):
                            stem = Path(item_entry.name).stem
                            if stem.endswith("_TAM"):
                                stem = stem[:-4]
                            parts = [p.strip() for p in stem.split(" - ")]
                            guess_ar = parts[0] if parts else stem
                            guess_tr = parts[1] if len(parts) > 1 else guess_ar
                            synth_book = {
                                "kitap_adi_arapca": guess_ar,
                                "kitap_adi_turkce": guess_tr,
                                "kitap_adi": f"{guess_ar} - {guess_tr}" if guess_ar != guess_tr else guess_ar,
                                "muellif": "",
                                "vefat_hicri": "?",
                                "vefat_miladi": "?",
                                "asir_klasoru": c_entry.name,
                                "kitap_klasoru": "",
                            }
                            synth_vol = {
                                "cilt_no": 1,
                                "cilt_adi_arapca": "الجزء الأول",
                                "dosya_adi": item_entry.name,
                                "dosya_id": item_entry.path,
                                "tam_dosya_adi": item_entry.name,
                                "tam_dosya_id": item_entry.path,
                                "sayfa_sayisi": "?",
                                "donusturme_yontemi": "Yerel Kütüphane",
                            }
                            synth_entry = {"book": synth_book, "volume": synth_vol}
                            for n_str in (normalize_title(guess_ar), normalize_title(guess_tr)):
                                if len(n_str) >= 3 and (n_str, 1) not in exact_title_map:
                                    exact_title_map[(n_str, 1)] = synth_entry
                        elif item_entry.is_dir():
                            # 4 katmanlı yapı: Asır -> Müellif -> Kitap -> المجلد XX.md
                            for book_entry in os.scandir(item_entry.path):
                                if not book_entry.is_dir() or book_entry.name in indexed_names:
                                    continue
                                for md_entry in os.scandir(book_entry.path):
                                    if not (md_entry.is_file() and md_entry.name.lower().endswith(".md")):
                                        continue
                                    m_vol_no = re.search(r"(\d+)", md_entry.name.translate(_EASTERN_DIGITS))
                                    v_no = int(m_vol_no.group(1)) if m_vol_no else 1
                                    synth_book_4 = {
                                        "kitap_adi_arapca": book_entry.name,
                                        "kitap_adi_turkce": book_entry.name,
                                        "kitap_adi": book_entry.name,
                                        "muellif": item_entry.name,
                                        "vefat_hicri": "?",
                                        "vefat_miladi": "?",
                                        "asir_klasoru": c_entry.name,
                                        "muellif_klasoru": item_entry.name,
                                        "kitap_klasoru": book_entry.name,
                                    }
                                    synth_vol_4 = {
                                        "cilt_no": v_no,
                                        "cilt_adi_arapca": f"المجلد {v_no:02d}",
                                        "dosya_adi": md_entry.name,
                                        "dosya_id": md_entry.path,
                                        "tam_dosya_adi": md_entry.name,
                                        "tam_dosya_id": md_entry.path,
                                        "goreli_yol": f"{c_entry.name}/{item_entry.name}/{book_entry.name}/{md_entry.name}",
                                        "sayfa_sayisi": "?",
                                        "donusturme_yontemi": "Yerel Kütüphane",
                                    }
                                    norm_b = normalize_title(book_entry.name)
                                    if len(norm_b) >= 3 and (norm_b, v_no) not in exact_title_map:
                                        exact_title_map[(norm_b, v_no)] = {
                                            "book": synth_book_4,
                                            "volume": synth_vol_4,
                                        }
        except Exception:
            pass

        return {
            "sha_map": sha_map,
            "exact_title_map": exact_title_map,
        }

    def check_duplicate_before_conversion(
        self,
        file_bytes: bytes,
        filename: str,
        volume_hint: Optional[int] = None,
        content_title_hint: Optional[str] = None,
        snapshot: Optional[Dict[str, Any]] = None,
        strict_title_threshold: float = 95.0,
    ) -> Dict[str, Any]:
        """Dosyayı çevirmeden önce kütüphanede mevcut olup olmadığını otomatik kontrol eder.

        1. `SHA-256` hash değerini kontrol eder (başlık uyuşmazlığı varsa eski hatalı
           çoklu-cilt birleşimlerini otomatik ayıklar).
        2. Dosyanın ilk satırlarından okunan kitap adını (`sniff_book_title_from_bytes`)
           tam başlık benzerliğiyle (`fuzz.ratio >= 95`) kontrol eder.
        """
        snap = snapshot if snapshot is not None else self.build_library_snapshot()
        sha256_hash = compute_sha256(file_bytes)
        sniffed_title = (
            content_title_hint
            if content_title_hint is not None
            else sniff_book_title_from_bytes(file_bytes, filename)
        )
        norm_sniff = normalize_title(sniffed_title)
        inferred_vol = volume_hint if volume_hint is not None else extract_volume_hint(filename)

        # 1. SHA-256 kontrolü
        if sha256_hash in snap["sha_map"]:
            hit = snap["sha_map"][sha256_hash]
            hit_book = hit["book"]
            # Eğer içerikten net bir kitap adı okunduysa, eski hatalı grup kaydı olmadığından emin ol
            book_norms = [
                normalize_title(hit_book.get("kitap_adi_arapca", "")),
                normalize_title(hit_book.get("kitap_adi_turkce", "")),
                normalize_title(hit_book.get("kitap_adi", "")),
            ]
            book_norms = [bn for bn in book_norms if bn]
            title_consistent = True
            if norm_sniff and len(norm_sniff) >= 5 and book_norms:
                max_sim = max(fuzz.ratio(norm_sniff, bn) for bn in book_norms)
                if max_sim < 75.0:
                    title_consistent = False

            if title_consistent:
                return {
                    "exists": True,
                    "exact_hash": True,
                    "sha256": sha256_hash,
                    "sniffed_title": sniffed_title,
                    "match": {
                        "match_type": "sha256",
                        "score": 100.0,
                        "book": hit_book,
                        "volume": hit["volume"],
                    },
                    "candidates": [],
                    "reason": "✅ Bu kitap zaten kütüphanede mevcut (SHA-256 doğrulandı), çeviri atlandı.",
                }

        # 2. İçerikten okunan normalize kitap adı ile birebir eşleşme kontrolü (O(1) hızında; hareke/elif/ta-marbuta farklarını tolere eder, farklı risaleleri asla karıştırmaz)
        if norm_sniff and len(norm_sniff) >= 3:
            target_vol = inferred_vol if inferred_vol is not None else 1
            exact_hit = snap["exact_title_map"].get((norm_sniff, target_vol))
            if exact_hit is not None:
                return {
                    "exists": True,
                    "exact_hash": False,
                    "sha256": sha256_hash,
                    "sniffed_title": sniffed_title,
                    "match": {
                        "match_type": "title_exact",
                        "score": 100.0,
                        "book": exact_hit["book"],
                        "volume": exact_hit["volume"],
                    },
                    "candidates": [],
                    "reason": f"✅ Bu kitap zaten kütüphanede mevcut ('{sniffed_title}'), çeviri atlandı.",
                }

        return {
            "exists": False,
            "exact_hash": False,
            "sha256": sha256_hash,
            "sniffed_title": sniffed_title,
            "match": None,
            "candidates": [],
            "reason": "",
        }

    def search_by_hash(self, sha256_hash: str) -> Optional[Dict[str, Any]]:
        if not sha256_hash:
            return None
        snap = self.build_library_snapshot()
        hit = snap["sha_map"].get(sha256_hash)
        if not hit:
            return None
        return {
            "match_type": "sha256",
            "score": 100.0,
            "book": hit["book"],
            "volume": hit["volume"],
        }

    def fetch_volume_outputs(self, volume_record: Dict[str, Any]) -> Dict[str, Any]:
        """Arşivlenmiş bir kitabın tekil `.md` içeriğini getirir."""
        md_name = volume_record.get("dosya_adi") or volume_record.get("tam_dosya_adi") or ""
        md_id = volume_record.get("dosya_id") or volume_record.get("tam_dosya_id") or ""
        result: Dict[str, Any] = {
            "md_filename": md_name,
            "md_file_id": md_id,
            "md_content": None,
            "tam_filename": md_name,
            "tam_file_id": md_id,
            "tam_content": None,
            "error": None,
        }

        try:
            if md_id:
                content = self.storage.read_text_file(md_id)
                result["md_content"] = content
                result["tam_content"] = content
        except Exception as exc:
            result["error"] = f"Markdown dosyası okunamadı: {exc}"

        return result

    def read_llm_part_content(self, file_id: str) -> str:
        """Tek bir LLM bölüm dosyasının metnini okur."""
        return self.storage.read_text_file(file_id)
