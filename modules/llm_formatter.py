"""Standart Tekil Markdown Formatlayıcı (llm_formatter).

Onaylanan metni parçalara bölmeden ve `_TAM.md` veya `LLM_Bolumleri` oluşturmadan:
1. En başına Arapça/Urduca + Türkçe standart kitap künye bloğunu ekler.
2. Çok sayfalı eserlerde sayfa geçişlerine `<!-- [Cilt: X, Sayfa: Y] -->` çapasını yerleştirir.
3. Doğrudan ilgili Hicrî asır klasörüne kaydedilmek üzere temiz tek bir `.md` dosyası üretir:
   - Müstakil / tek cilt eserlerde: `{kitap_adi_arapca} - {kitap_adi_turkce}.md`
   - Çok ciltli eserlerde: `{kitap_adi_arapca} - {kitap_adi_turkce} - {cilt_no}. Cilt ({cilt_adi_arapca}).md`
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List

from modules.arabic_utils import clean_book_title, standard_volume_filename

from modules.gdrive_manager import sanitize_filename

_ARABIC_ORDINAL_VOLUMES: Dict[int, str] = {
    1: "الجزء الأول",
    2: "الجزء الثاني",
    3: "الجزء الثالث",
    4: "الجزء الرابع",
    5: "الجزء الخامس",
    6: "الجزء السادس",
    7: "الجزء السابع",
    8: "الجزء الثامن",
    9: "الجزء التاسع",
    10: "الجزء العاشر",
    11: "الجزء الحادي عشر",
    12: "الجزء الثاني عشر",
    13: "الجزء الثالث عشر",
    14: "الجزء الرابع عشر",
    15: "الجزء الخامس عشر",
    16: "الجزء السادس عشر",
    17: "الجزء السابع عشر",
    18: "الجزء الثامن عشر",
    19: "الجزء التاسع عشر",
    20: "الجزء العشرون",
    21: "الجزء الحادي والعشرون",
    22: "الجزء الثاني والعشرون",
    23: "الجزء الثالث والعشرون",
    24: "الجزء الرابع والعشرون",
    25: "الجزء الخامس والعشرون",
    26: "الجزء السادس والعشرون",
    27: "الجزء السابع والعشرون",
    28: "الجزء الثامن والعشرون",
    29: "الجزء التاسع والعشرون",
    30: "الجزء الثلاثون",
}
_TO_EASTERN_ARABIC = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def default_arabic_volume_name(cilt_no: int) -> str:
    """Cilt numarasından standart Arapça cilt adı üretir (örn. 1 -> `الجزء الأول`)."""
    n = max(1, int(cilt_no or 1))
    if n in _ARABIC_ORDINAL_VOLUMES:
        return _ARABIC_ORDINAL_VOLUMES[n]
    return f"المجلد {str(n).translate(_TO_EASTERN_ARABIC)}"


def build_bilingual_title_prefix(metadata: Dict[str, Any]) -> str:
    """`{kitap_adi_arapca} - {kitap_adi_turkce}` birleşik başlık önekini üretir."""
    ar = (metadata.get("kitap_adi_arapca") or "").strip()
    tr = (
        metadata.get("kitap_adi_turkce")
        or metadata.get("kitap_adi")
        or ""
    ).strip()

    if ar and tr and ar != tr:
        return f"{ar} - {tr}"
    if ar:
        return ar
    if tr:
        return tr
    return "İsimsiz Eser"


def build_volume_markdown_filename(cilt_no: int = 1, book_title_ar: str = "") -> str:
    """4. Katman standart cilt dosya adını üretir.

    Kitap adı verildiğinde `01_<KitapAdi>_Cilt_01.md`; verilmediğinde eski
    uyumluluk için `المجلد 01.md` biçimini döndürür.
    """
    n = max(1, int(cilt_no or 1))
    title = clean_book_title(book_title_ar)
    if title:
        return sanitize_filename(standard_volume_filename(n, title), max_length=220)
    return f"المجلد {n:02d}.md"


def build_output_names(metadata: Dict[str, Any]) -> Dict[str, str]:
    """4 katmanlı arşiv yapısının en alt katmanı olan standart cilt dosya adını üretir.

    Yeni adlandırma: `01_<Saf Kitap Adı>_Cilt_01.md`, `02_<...>_Cilt_02.md`.
    """
    cilt_no = max(1, int(metadata.get("cilt_no", 1) or 1))
    cilt_ar = (
        metadata.get("cilt_adi_arapca") or ""
    ).strip() or default_arabic_volume_name(cilt_no)
    title_prefix = build_bilingual_title_prefix(metadata)
    book_title_ar = (
        metadata.get("ana_kitap_adi_ar")
        or metadata.get("kitap_adi_arapca")
        or ""
    ).strip()
    md_filename = build_volume_markdown_filename(cilt_no, book_title_ar)

    return {
        "cilt_no_str": str(cilt_no),
        "cilt_adi_arapca": cilt_ar,
        "title_prefix": title_prefix,
        "md_filename": md_filename,
        "tam_filename": md_filename,
    }


def _normalize_page_markdown(text: str) -> str:
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"\n{4,}", "\n\n\n", cleaned)
    return cleaned.strip()


def build_metadata_header(
    metadata: Dict[str, Any],
    start_page: int,
    end_page: int,
    conversion_method: str = "",
) -> str:
    """Eserin en başına eklenen çift dilli standart künye bloğunu üretir."""
    kitap_ar = (metadata.get("kitap_adi_arapca") or "").strip()
    kitap_tr = (
        metadata.get("kitap_adi_turkce")
        or metadata.get("kitap_adi")
        or "Bilinmeyen Eser"
    ).strip()
    display_title = build_bilingual_title_prefix(metadata)
    muellif = (metadata.get("muellif") or "Bilinmeyen Müellif").strip()
    vefat_h = metadata.get("vefat_hicri", "Belirsiz")
    vefat_m = metadata.get("vefat_miladi", "Belirsiz")
    hicri_asir = int(metadata.get("hicri_asir", 0) or 0)
    miladi_yy = int(metadata.get("miladi_yy", 0) or 0)
    cilt_no = max(1, int(metadata.get("cilt_no", 1) or 1))
    cilt_ar = (
        metadata.get("cilt_adi_arapca") or ""
    ).strip() or default_arabic_volume_name(cilt_no)
    tarih = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    safe_ar = kitap_ar.replace('"', "'")
    safe_tr = kitap_tr.replace('"', "'")
    safe_muellif = muellif.replace('"', "'")
    safe_cilt_ar = cilt_ar.replace('"', "'")

    donem_text = (
        f"Hicrî {hicri_asir}. Asır / Miladî {miladi_yy}. Yüzyıl"
        if hicri_asir > 0
        else "Asrı Belirsiz"
    )

    lines = [
        "---",
        f'kitap_adi_arapca: "{safe_ar}"',
        f'ana_kitap_adi_ar: "{safe_ar}"',
        f'kitap_adi_turkce: "{safe_tr}"',
        f'muellif: "{safe_muellif}"',
        f'vefat_hicri: "{vefat_h}"',
        f'vefat_miladi: "{vefat_m}"',
        f"hicri_asir: {hicri_asir}",
        f"miladi_yy: {miladi_yy}",
        f"cilt_no: {cilt_no}",
        f'cilt_adi_arapca: "{safe_cilt_ar}"',
        f'sayfa_araligi: "{start_page}-{end_page}"',
    ]
    if conversion_method:
        safe_method = conversion_method.replace('"', "'")
        lines.append(f'donusturme_yontemi: "{safe_method}"')
    lines.append(f'arsiv_tarihi: "{tarih}"')
    lines.append("---")
    lines.append("")

    title_line = f"# {display_title}"
    if bool(metadata.get("cok_ciltli")) or cilt_no > 1:
        title_line += f" — {cilt_no}. Cilt ({cilt_ar})"

    lines.extend(
        [
            title_line,
            "",
            f"> **Orijinal Adı:** {kitap_ar or '-'} | **Türkçe / Latin:** {kitap_tr}  ",
            f"> **Müellif:** {muellif} (v. {vefat_h} H / {vefat_m} M)  ",
            f"> **Dönem:** {donem_text} | **Sayfa:** {start_page}–{end_page}",
            "",
            "---",
            "",
        ]
    )
    return "\n".join(lines)


def _join_pages_markdown(pages: List[Dict[str, Any]], cilt_no: int) -> str:
    """Sayfaları tek bir düz Markdown metninde birleştirir."""
    if len(pages) == 1:
        body = _normalize_page_markdown(pages[0].get("markdown", ""))
        return (body + "\n") if body else ""

    blocks: List[str] = []
    for idx, page in enumerate(pages):
        p_num = int(page.get("page_number", idx + 1))
        body = _normalize_page_markdown(page.get("markdown", ""))
        anchor = f"<!-- [Cilt: {cilt_no}, Sayfa: {p_num}] -->"
        if body:
            blocks.append(f"{anchor}\n\n{body}")
        else:
            blocks.append(anchor)
    return "\n\n".join(blocks).strip() + "\n"


def format_full_volume(
    pages: List[Dict[str, Any]],
    metadata: Dict[str, Any],
    conversion_method: str = "",
) -> str:
    """Kitabın/cildin tamamını içeren tek ve düz `.md` metnini oluşturur."""
    if not pages:
        return ""

    cilt_no = max(1, int(metadata.get("cilt_no", 1) or 1))
    start_page = int(pages[0].get("page_number", 1))
    end_page = int(pages[-1].get("page_number", len(pages)))

    header = build_metadata_header(
        metadata=metadata,
        start_page=start_page,
        end_page=end_page,
        conversion_method=conversion_method,
    )
    body = _join_pages_markdown(pages, cilt_no=cilt_no)
    return header + body


def build_all_outputs(
    pages: List[Dict[str, Any]],
    metadata: Dict[str, Any],
    conversion_method: str = "",
) -> Dict[str, Any]:
    """Parçalama yapmadan doğrudan tekil `Kitap_Adi.md` adını ve içeriğini üretir."""
    names = build_output_names(metadata)
    md_content = format_full_volume(
        pages=pages,
        metadata=metadata,
        conversion_method=conversion_method,
    )
    return {
        "md_filename": names["md_filename"],
        "md_content": md_content,
        "tam_filename": names["md_filename"],
        "tam_content": md_content,
        "page_count": len(pages),
        "start_page": int(pages[0].get("page_number", 1)) if pages else 1,
        "end_page": int(pages[-1].get("page_number", 1)) if pages else 1,
    }
