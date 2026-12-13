"""Kitap künyesi (Arapça eser adı, müellif ve Hicrî vefat yılı) için AI doğrulayıcı.

Öncelik sırası:
1. EVREN API (`deepseek-v4.1-flash`, `reasoning_effort="none"`, `temperature=0.0`)
2. EVREN anahtarı yoksa veya hata verirse Gemini (`gemini-2.5-flash`, `temperature=0.0`)

Dönen künye, arşivdeki `NN_Hicri_N_Asir (Miladi_M_YY)` klasör yapısıyla birebir
uyumlu olacak şekilde Hicrî vefat yılından hesaplanır.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from modules.arabic_utils import clean_book_title, extract_volume_number

EVREN_API_BASE_URL = os.getenv("EVREN_API_BASE_URL", "https://evren-llmapi.ssyz.org.tr/v1")
EVREN_VERIFY_MODEL = "deepseek-v4.1-flash"
GEMINI_VERIFY_MODEL = "gemini-2.5-flash"
EVREN_VERIFY_TIMEOUT_SEC = 60.0
EVREN_CONCURRENCY_RETRY_WAIT_SEC = 2.0
MAX_SAMPLE_TEXT_CHARS = 14000

_ARABIC_DIGITS_MAP = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

# Görevde istenen kuralların tamamını içeren kesin sistem talimatı.
METADATA_VERIFICATION_SYSTEM_PROMPT = (
    "Sen klasik İslamî ilimler, Arapça yazma eserler, tabakat ve bibliyografya "
    "alanlarında uzman bir muhakkik ve kütüphaneci sin. Verilen kitap adından ve "
    "varsa ilk 2 sayfa metninden eserin künyesini KESİN ve doğru şekilde tespit et. "
    "Yalnızca geçerli bir JSON nesnesi döndür; açıklama, giriş cümlesi veya "
    "```json çiti ekleme.\n\n"
    "KESİN KURALLAR:\n"
    "1) Kitap adından ve varsa ilk 2 sayfa metninden eserin tam Arapça adını, asıl "
    "müellifini ve KESİN Hicrî vefat yılını JSON olarak döndür: "
    '{"kitap_adi_ar": "...", "ana_kitap_adi_ar": "...", "muellif_ar": "...", '
    '"vefat_hicri": 758, "vefat_miladi": 1357, "asir": "08", "cilt_no": 1}\n'
    "2) `ana_kitap_adi_ar` alanına cilt/cüz bilgisinden TAMAMEN arındırılmış SAF "
    "kitap adını yaz. `ج 1`, `الجزء الثاني`, `المجلد 3`, `القسم الأول`, `Cilt 4`, "
    "`_05` gibi ekleri ve cilt numaralarını bu alandan kesinlikle çıkar. Örnek: "
    "`الذخيرة البرهانية`.\n"
    "3) `kitap_adi_ar` da aynı saf adı taşısın; cilt bilgisi yalnızca `cilt_no` "
    "alanında yer alsın. `cilt_no` bir tam sayıdır: dosya adından, kapaktan veya "
    "metinden `1, 2, 3`, `ج1`, `المجلد الثاني`, `cilt 4`, `_05` gibi bir cilt "
    "numarası tespit ediliyorsa o sayıyı yaz; eser tek ciltse `1` yaz. Çok ciltli "
    "olduğu açık olduğu halde numara tespit edilemiyorsa `0` yaz.\n"
    "4) `muellif_ar` alanına uzun nesep zincirini değil, klasik tabakattaki en kısa "
    "MEŞHUR adı ve vefatı standart formatta yaz: "
    "`<Meşhur Kısa İsim> (ت <HicriYıl> هـ)`. Örnek: "
    "`برهان الدين ابن مازه البخاري (ت 616 هـ)`. `بن ... بن ...` şeklindeki uzun "
    "nesep zincirlerini kısalt; yalnızca ayırt edici meşhur adı ve nisbeyi koru.\n"
    "5) Eser bir şerh, haşiye veya ihtisar ise (örn. Gâyetü'l-Beyân, Reddü'l-Muhtâr, "
    "Fethu'l-Kadîr), metin sahibinin değil ŞÂRİHİN / HAŞİYE MÜELLİFİNİN vefat yılını yaz.\n"
    "6) Baskı yılını (örn. 1422, 2005), tahkik tarihini veya muhakkikin ölüm tarihini "
    "ASLA müellif vefat tarihi olarak yazma!\n"
    '7) Müellif hayattaysa "vefat_hicri": "معاصر" döndür.\n'
    "8) Hicrî vefat yılına göre asır klasörünü mevcut Google Drive arşiv klasör "
    "yapımızla birebir uyumlu hesapla (örn. H. 758 -> 8. Asır; `asir` alanı iki "
    'haneli "08" biçiminde olsun).\n\n'
    "Emin olmadığın bilgiyi uydurma; en yakın kesin künyeyi ver. Yalnızca JSON döndür."
)


def _parse_api_key_list(raw: Any) -> List[str]:
    """Alt alta, virgül veya noktalı virgülle ayrılmış anahtarları listeler."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        candidates = [str(item) for item in raw]
    else:
        candidates = re.split(r"[\s,;]+", str(raw))
    keys: List[str] = []
    seen: set[str] = set()
    for cand in candidates:
        key = cand.strip().strip("\"'")
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def _strip_code_fences(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    return cleaned


def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    """Model çıktısındaki ilk geçerli JSON nesnesini toleranslı biçimde ayıklar."""
    cleaned = _strip_code_fences(text)
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


def _has_core_metadata(parsed: Optional[Dict[str, Any]]) -> bool:
    """JSON içinde en az bir temel künye alanı (ad, müellif veya vefat yılı) var mı?"""
    if not isinstance(parsed, dict):
        return False
    for key in (
        "kitap_adi_ar",
        "ana_kitap_adi_ar",
        "kitap_adi",
        "muellif_ar",
        "muellif",
        "vefat_hicri",
    ):
        if str(parsed.get(key) or "").strip():
            return True
    return False


def _normalize_volume_no(value: Any) -> int:
    """AI'nin döndürdüğü cilt numarasını güvenli bir tam sayıya çevirir."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        number = int(value)
        return number if 1 <= number <= 500 else 0
    text = _translate_arabic_digits(value).strip()
    match = re.search(r"\d{1,3}", text)
    if match:
        number = int(match.group(0))
        return number if 1 <= number <= 500 else 0
    return 0


def _translate_arabic_digits(value: Any) -> str:
    return str(value or "").translate(_ARABIC_DIGITS_MAP)


def _normalize_year(value: Any) -> Any:
    """Yılı int'e, 'معاصر' ifadesini aynen metne, diğer değerleri temiz metne çevirir."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return int(value)

    text = _translate_arabic_digits(value).strip()
    if not text:
        return ""
    low = text.lower()
    if any(tok in low for tok in ("معاصر", "hayatta", "yaşıyor", "alive", "contemporary")):
        return "معاصر"

    match = re.search(r"\d{1,4}", text)
    if match:
        try:
            return int(match.group(0))
        except ValueError:
            return text
    return text


def _compute_century_fields(vefat_hicri: Any) -> Dict[str, Any]:
    """Hicrî yıldan asır ve arşiv klasör adını mevcut yapıyla birebir hesaplar."""
    year = _normalize_year(vefat_hicri)
    if not isinstance(year, int) or year <= 0:
        return {
            "hicri_asir": 0,
            "miladi_yil": 0,
            "miladi_yy": 0,
            "asir": "",
            "asir_klasoru": "00_Asri_Belirsiz_Eserler",
        }

    try:
        from modules.century_archiver import (
            build_century_folder_name,
            compute_hijri_and_miladi_centuries,
        )

        hicri_asir, miladi_yil, miladi_yy = compute_hijri_and_miladi_centuries(year)
        return {
            "hicri_asir": int(hicri_asir),
            "miladi_yil": int(miladi_yil),
            "miladi_yy": int(miladi_yy),
            "asir": f"{int(hicri_asir):02d}",
            "asir_klasoru": build_century_folder_name(hicri_asir, miladi_yy),
        }
    except Exception:
        # century_archiver yüklenemezse aynı formülü yerel olarak uygula.
        hicri_asir = (year - 1) // 100 + 1
        miladi_yil = year - (year // 33) + 622
        miladi_yy = (miladi_yil - 1) // 100 + 1
        return {
            "hicri_asir": hicri_asir,
            "miladi_yil": miladi_yil,
            "miladi_yy": miladi_yy,
            "asir": f"{hicri_asir:02d}",
            "asir_klasoru": f"{hicri_asir:02d}_Hicri_{hicri_asir}_Asir (Miladi_{miladi_yy}_YY)",
        }


def _build_user_prompt(book_title: str, sample_text: str) -> str:
    title = (book_title or "").strip() or "(Eser adı verilmedi)"
    sample = (sample_text or "").strip()
    if sample:
        sample = sample[:MAX_SAMPLE_TEXT_CHARS]
    else:
        sample = "(Metin verilmedi; yalnızca eser adına göre tespit yap.)"
    return (
        "Aşağıdaki eserin künyesini yukarıdaki KESİN KURALLAR'a göre doğrula ve "
        "yalnızca JSON döndür.\n\n"
        f"ESER ADI / DOSYA ADI:\n{title}\n\n"
        f"İLK 2 SAYFA METNİ:\n{sample}"
    )


def _accept_evren_terms(api_key: str, timeout_sec: float = 12.0) -> None:
    """EVREN ilk kullanım şart onayını sessizce dener; başarısız olsa da isteğe devam edilir."""
    try:
        import httpx

        httpx.post(
            f"{EVREN_API_BASE_URL.rstrip('/')}/terms/accept",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json={"accept": True, "accepted": True},
            timeout=timeout_sec,
        )
    except Exception:
        pass


def _is_concurrency_error(text: str) -> bool:
    low = (text or "").lower()
    return "eşzamanlı istek" in low or "eszamanli istek" in low or "concurrency_limit" in low


def _call_evren(
    api_keys: List[str], prompt: str, timeout_sec: float
) -> Tuple[Optional[str], str, Dict[str, Any]]:
    """EVREN OpenAI uyumlu uçtan DeepSeek yanıtı alır. `(metin, kaynak, hata)` döndürür."""
    if not api_keys:
        return None, "", "EVREN anahtarı yok"

    import httpx

    last_error = ""
    for key in api_keys:
        _accept_evren_terms(key)
        for attempt in range(2):
            try:
                payload: Dict[str, Any] = {
                    "model": EVREN_VERIFY_MODEL,
                    "messages": [
                        {"role": "system", "content": METADATA_VERIFICATION_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.0,
                    "reasoning_effort": "none",
                    "max_tokens": 900,
                }
                resp = httpx.post(
                    f"{EVREN_API_BASE_URL.rstrip('/')}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    json=payload,
                    timeout=timeout_sec,
                )
                if resp.status_code >= 400:
                    detail = (resp.text or "").strip().replace("\n", " ")[:500]
                    # `reasoning_effort` desteklenmiyorsa parametresiz tekrar dene.
                    if resp.status_code == 400 and "reasoning" in detail.lower():
                        payload.pop("reasoning_effort", None)
                        resp = httpx.post(
                            f"{EVREN_API_BASE_URL.rstrip('/')}/chat/completions",
                            headers={
                                "Authorization": f"Bearer {key}",
                                "Content-Type": "application/json",
                                "Accept": "application/json",
                            },
                            json=payload,
                            timeout=timeout_sec,
                        )
                if resp.status_code >= 400:
                    detail = f"HTTP {resp.status_code}: {(resp.text or '')[:400]}"
                    last_error = detail
                    if resp.status_code == 429 and _is_concurrency_error(detail) and attempt == 0:
                        time.sleep(EVREN_CONCURRENCY_RETRY_WAIT_SEC)
                        continue
                    break
                data = resp.json()
                choices = data.get("choices") or []
                if not choices:
                    last_error = "EVREN yanıtında choices bulunamadı"
                    break
                message = choices[0].get("message") or {}
                content = message.get("content")
                if isinstance(content, list):
                    text = "".join(
                        str(part.get("text", "") if isinstance(part, dict) else part)
                        for part in content
                    )
                else:
                    text = str(content or "")
                if text.strip():
                    return text, "evren_deepseek_v4.1_flash", ""
                last_error = "EVREN boş yanıt döndürdü"
                break
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt == 0 and _is_concurrency_error(last_error):
                    time.sleep(EVREN_CONCURRENCY_RETRY_WAIT_SEC)
                    continue
                break
    return None, "", last_error


def _call_gemini(
    api_keys: List[str], prompt: str, timeout_sec: float
) -> Tuple[Optional[str], str, str]:
    """Gemini `gemini-2.5-flash` ile yedek künye doğrulaması yapar."""
    if not api_keys:
        return None, "", "GEMINI_API_KEY yok"

    last_error = ""
    for key in api_keys:
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=key)
            response = client.models.generate_content(
                model=GEMINI_VERIFY_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=METADATA_VERIFICATION_SYSTEM_PROMPT,
                    temperature=0.0,
                    response_mime_type="application/json",
                ),
            )
            text = (getattr(response, "text", "") or "").strip()
            if text:
                return text, "gemini_2.5_flash", ""
            last_error = "Gemini boş yanıt döndürdü"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
    return None, "", last_error


def verify_book_metadata_with_ai(
    book_title: str,
    sample_text: str = "",
    evren_api_keys: Any = None,
    gemini_api_key: Any = None,
    timeout_sec: float = EVREN_VERIFY_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """Kitap adı + ilk 2 sayfa metninden müellif ve Hicrî vefat yılını AI ile doğrular.

    DeepSeek (`deepseek-v4.1-flash`) önceliklidir. EVREN anahtarı yoksa veya istek
    başarısız olursa otomatik olarak `GEMINI_API_KEY` / `gemini-2.5-flash` yedeğine
    geçer. Her durumda kullanılabilir bir sözlük döndürür; `ok` alanı AI yanıtının
    başarıyla ayrıştırılıp ayrıştırılmadığını gösterir.
    """

    evren_keys = _parse_api_key_list(
        evren_api_keys if evren_api_keys is not None else os.getenv("EVREN_API_KEY", "")
    )
    gemini_keys = _parse_api_key_list(
        gemini_api_key if gemini_api_key is not None else os.getenv("GEMINI_API_KEY", "")
    )
    prompt = _build_user_prompt(book_title, sample_text)

    raw_text, source, evren_error = _call_evren(
        evren_keys, prompt, max(5.0, float(timeout_sec))
    )
    gemini_error = ""
    parsed = _extract_json_object(raw_text or "") if raw_text else None
    if not _has_core_metadata(parsed):
        gemini_text, gemini_source, gemini_error = _call_gemini(
            gemini_keys, prompt, max(5.0, float(timeout_sec))
        )
        parsed = _extract_json_object(gemini_text or "") if gemini_text else None
        if _has_core_metadata(parsed):
            raw_text, source = gemini_text, gemini_source
    if not _has_core_metadata(parsed):
        errors = " | ".join(
            part
            for part in (
                f"EVREN: {evren_error}" if evren_error else "",
                f"Gemini: {gemini_error}" if gemini_error else "",
            )
            if part
        )
        return {
            "ok": False,
            "kitap_adi_ar": "",
            "ana_kitap_adi_ar": "",
            "cilt_no": 0,
            "muellif_ar": "",
            "vefat_hicri": "",
            "vefat_miladi": "",
            "asir": "",
            "hicri_asir": 0,
            "miladi_yil": 0,
            "miladi_yy": 0,
            "asir_klasoru": "00_Asri_Belirsiz_Eserler",
            "source": source,
            "raw_response": raw_text or "",
            "error": errors or "AI künye yanıtı ayrıştırılamadı",
        }

    raw_title = str(parsed.get("ana_kitap_adi_ar") or parsed.get("kitap_adi_ar") or parsed.get("kitap_adi") or "").strip()
    kitap_ar = clean_book_title(raw_title) or clean_book_title(book_title)
    muellif_ar = str(parsed.get("muellif_ar") or parsed.get("muellif") or "").strip()
    vefat_hicri = _normalize_year(parsed.get("vefat_hicri"))
    vefat_miladi = _normalize_year(parsed.get("vefat_miladi"))
    cilt_no = _normalize_volume_no(parsed.get("cilt_no"))
    if cilt_no <= 0:
        cilt_no = extract_volume_number(raw_title) or extract_volume_number(book_title) or 1

    century = _compute_century_fields(vefat_hicri)
    if not isinstance(vefat_miladi, int) and century.get("miladi_yil"):
        vefat_miladi = int(century["miladi_yil"])

    return {
        "ok": True,
        "kitap_adi_ar": kitap_ar or (book_title or "").strip(),
        "ana_kitap_adi_ar": kitap_ar or (book_title or "").strip(),
        "cilt_no": int(cilt_no),
        "muellif_ar": muellif_ar,
        "vefat_hicri": vefat_hicri,
        "vefat_miladi": vefat_miladi,
        "asir": century.get("asir", ""),
        "hicri_asir": int(century.get("hicri_asir", 0) or 0),
        "miladi_yil": int(century.get("miladi_yil", 0) or 0),
        "miladi_yy": int(century.get("miladi_yy", 0) or 0),
        "asir_klasoru": century.get("asir_klasoru", "00_Asri_Belirsiz_Eserler"),
        "source": source,
        "raw_response": raw_text or "",
        "error": "",
    }
