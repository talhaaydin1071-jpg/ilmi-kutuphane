"""Google Drive ön kontrol, akıllı yükleme ve arşiv indirme yöneticisi.

Projede kullanılan mevcut kimlik doğrulama ve ayar yapısını (`ayarlar.json`,
`token.json`, `st.secrets`, ortam değişkenleri ve isteğe bağlı Service Account)
temiz ve hafif bir arayüzle yeniden aktif eder.

Temel yetenekler:
1. Çift katmanlı PDF mükerrer kontrolü (`source_sha256` / `source_md5`
   `appProperties` sorgusu + hedef klasörde `md5Checksum` / dosya adı kontrolü).
2. Markdown (`.md`) dosyalarını `appProperties` parmak izleriyle hedef klasöre
   yükleme (aynı dosya varsa üzerine güncelleme).
3. Drive'daki mevcut `.md` dosyasını bellekten doğrudan indirme.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

try:
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2 import service_account
    from google.oauth2.credentials import Credentials as UserOAuthCredentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

    GOOGLE_API_AVAILABLE = True
except ImportError:
    GOOGLE_API_AVAILABLE = False

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = PROJECT_ROOT / "ayarlar.json"
TOKEN_PATH = PROJECT_ROOT / "token.json"
CLIENT_SECRET_PATH = PROJECT_ROOT / "client_secret.json"

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
_SETTINGS_LOCK = threading.Lock()
_MEMORY_TOKEN_CACHE: Dict[str, Dict[str, Any]] = {}


@dataclass
class DriveDuplicateResult:
    """PDF yükleme öncesi Google Drive mükerrer kontrol sonucu."""

    found: bool = False
    match_reason: str = ""
    file_id: str = ""
    file_name: str = ""
    relative_path: str = ""
    mime_type: str = ""
    web_view_link: str = ""
    is_markdown: bool = False
    modified_time: str = ""
    size: int = 0
    pdf_sha256: str = ""
    pdf_md5: str = ""
    error: str = ""


@dataclass
class DriveUploadResult:
    """Google Drive 4 katmanlı arşiv yükleme sonucu."""

    success: bool = False
    file_id: str = ""
    file_name: str = ""
    relative_path: str = ""
    century_folder: str = ""
    author_folder: str = ""
    book_folder: str = ""
    web_view_link: str = ""
    updated_existing: bool = False
    error: str = ""


def extract_drive_folder_id(raw_value: Optional[str]) -> str:
    """Tam Google Drive klasör URL'sinden veya ham metinden klasör ID'sini ayıklar."""
    val = str(raw_value or "").strip()
    if not val:
        return ""
    match = re.search(r"/folders/([a-zA-Z0-9_-]+)", val)
    if match:
        return match.group(1)
    m_id = re.search(r"[?&]id=([a-zA-Z0-9_-]+)", val)
    if m_id:
        return m_id.group(1)
    return val


def compute_pdf_hashes(data: bytes) -> Tuple[str, str]:
    """Dosya içeriğinin `(sha256_hex, md5_hex)` parmak izlerini tek geçişte hesaplar."""
    sha = hashlib.sha256()
    md5 = hashlib.md5()
    view = memoryview(data)
    step = 1024 * 1024
    for i in range(0, len(view), step):
        chunk = view[i : i + step]
        sha.update(chunk)
        md5.update(chunk)
    return sha.hexdigest(), md5.hexdigest()


_EASTERN_DIGITS_MAP = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
SYSTEM_FOLDER_NAME = "sistem_verisi"
ARCHIVE_INDEX_FILENAME = "arsiv_indeksi.json"
UNKNOWN_CENTURY_FOLDER = "00_Asri_Belirsiz_Eserler"


def _sanitize_drive_name(name: str, max_length: int = 150) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).rstrip(". ")
    return (cleaned or "document")[:max_length]


def compute_archive_hierarchy(
    metadata: Optional[Dict[str, Any]],
    source_filename: str = "",
) -> Dict[str, Any]:
    """Eski CenturyArchiver 4 katmanlı Drive klasör hiyerarşisini hesaplar:
    1. Asır Klasörü: `08_Hicri_8_Asir (Miladi_14_YY)` veya `00_Asri_Belirsiz_Eserler`
    2. Müellif Klasörü: `<Arapça Müellif> (ت <HicriYıl> هـ)` veya `مؤلف غير معروف`
    3. Kitap Klasörü: Cilt ekinden arındırılmış saf Arapça kitap adı
    """
    meta = dict(metadata or {})
    try:
        from modules.arabic_utils import (
            clean_book_title,
            extract_death_year,
            strip_author_death_suffix,
        )
    except Exception:
        clean_book_title = lambda s: str(s or "").strip()  # type: ignore[assignment]
        extract_death_year = lambda s: None  # type: ignore[assignment]
        strip_author_death_suffix = lambda s: str(s or "").strip()  # type: ignore[assignment]

    # 1. Hicrî vefat yılı ve Asır Klasörü
    raw_vh = str(meta.get("vefat_hicri") or "").strip().translate(_EASTERN_DIGITS_MAP)
    raw_vm = str(meta.get("vefat_miladi") or "").strip().translate(_EASTERN_DIGITS_MAP)
    raw_muellif = str(
        meta.get("muellif_arapca") or meta.get("muellif") or ""
    ).strip()

    m_vh = re.search(r"(\d{1,4})", raw_vh)
    m_vm = re.search(r"(\d{1,4})", raw_vm)
    if not m_vh and raw_muellif:
        parsed_d = extract_death_year(raw_muellif)
        if parsed_d and parsed_d[1] == "hicri":
            m_vh = re.match(r"(\d{1,4})", str(parsed_d[0]))
        elif parsed_d and not m_vm:
            m_vm = re.match(r"(\d{1,4})", str(parsed_d[0]))

    hicri_year = int(m_vh.group(1)) if m_vh and 1 <= int(m_vh.group(1)) <= 1600 else 0
    miladi_year = int(m_vm.group(1)) if m_vm and 500 <= int(m_vm.group(1)) <= 2200 else 0

    if hicri_year > 0:
        hicri_asir = (hicri_year - 1) // 100 + 1
        eff_miladi = miladi_year or (hicri_year - (hicri_year // 33) + 622)
        miladi_yy = (eff_miladi - 1) // 100 + 1
        century_folder = f"{hicri_asir:02d}_Hicri_{hicri_asir}_Asir (Miladi_{miladi_yy}_YY)"
    else:
        hicri_asir = 0
        miladi_yy = 0
        century_folder = UNKNOWN_CENTURY_FOLDER

    # 2. Müellif Klasörü (yalnızca Arapça + vefat yılı)
    unknown_authors = {"", "-", "?", "Müellifi Belirsiz", "Bilinmeyen Müellif", "Belirsiz"}
    if raw_muellif in unknown_authors:
        base_author = "مؤلف غير معروف"
    else:
        base_author = strip_author_death_suffix(raw_muellif) or raw_muellif

    if hicri_year > 0:
        author_raw = f"{base_author} (ت {hicri_year} هـ)"
    elif miladi_year > 0:
        author_raw = f"{base_author} (ت {miladi_year} م)"
    else:
        author_raw = base_author
    author_folder = _sanitize_drive_name(author_raw, max_length=150)

    # 3. Kitap Klasörü (cilt eklerinden arındırılmış saf Arapça eser adı)
    raw_book = str(
        meta.get("ana_kitap_adi_ar")
        or meta.get("kisa_kitap_adi_arapca")
        or meta.get("kitap_adi_arapca")
        or ""
    ).strip()
    cleaned_book = clean_book_title(raw_book) if raw_book else ""
    if not cleaned_book:
        src_stem = Path(str(source_filename or meta.get("kaynak_dosya") or "")).stem.strip()
        cleaned_book = clean_book_title(src_stem) or src_stem or "كتاب_بدون_عنوان"
    book_folder = _sanitize_drive_name(cleaned_book, max_length=150)

    cilt_raw = str(meta.get("cilt_no") or "1").translate(_EASTERN_DIGITS_MAP)
    m_cilt = re.search(r"\d+", cilt_raw)
    cilt_no = max(1, int(m_cilt.group(0))) if m_cilt else 1

    return {
        "century_folder": century_folder,
        "author_folder": author_folder,
        "book_folder": book_folder,
        "hicri_asir": hicri_asir,
        "miladi_yy": miladi_yy,
        "cilt_no": cilt_no,
    }


def _escape_query_value(value: str) -> str:
    return str(value or "").replace("\\", "\\\\").replace("'", "\\'")


def _truncate_utf8(text: str, max_bytes: int = 96) -> str:
    """Google Drive `appProperties` 124 bayt (key+value) sınırına uyacak şekilde UTF-8 kısaltır."""
    encoded = str(text or "").encode("utf-8")
    if len(encoded) <= max_bytes:
        return str(text or "")
    cut = encoded[:max_bytes]
    while cut:
        try:
            return cut.decode("utf-8")
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ""


def _read_streamlit_secret(key: str, default: Any = None) -> Any:
    try:
        import streamlit as st

        if key in st.secrets:
            return st.secrets[key]
    except Exception:
        pass
    return default


def _parse_json_mapping(raw_value: Any) -> Optional[Dict[str, Any]]:
    if raw_value is None:
        return None
    if isinstance(raw_value, Mapping):
        parsed = {str(k): v for k, v in raw_value.items()}
        if "scopes" in parsed and isinstance(parsed["scopes"], (list, tuple)):
            parsed["scopes"] = [str(s) for s in parsed["scopes"]]
        return parsed
    if isinstance(raw_value, str):
        cleaned = raw_value.strip()
        if not cleaned:
            return None
        try:
            candidate = json.loads(cleaned, strict=False)
            if isinstance(candidate, dict):
                return candidate
        except Exception:
            return None
    return None


def load_settings_json(settings_path: Union[str, Path] = SETTINGS_PATH) -> Dict[str, Any]:
    """Yerel `ayarlar.json` dosyasını güvenli şekilde okur."""
    path = Path(settings_path)
    if not path.exists():
        return {}
    try:
        with _SETTINGS_LOCK:
            data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings_json(
    updates: Dict[str, Any],
    settings_path: Union[str, Path] = SETTINGS_PATH,
) -> Dict[str, Any]:
    """`ayarlar.json` dosyasını mevcut alanları koruyarak günceller."""
    current = load_settings_json(settings_path)
    merged = {**current, **updates}
    if "drive_root_folder_id" in merged:
        merged["drive_root_folder_id"] = extract_drive_folder_id(
            str(merged.get("drive_root_folder_id") or "")
        )
    merged["son_guncelleme"] = datetime.now(timezone.utc).isoformat()
    path = Path(settings_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _SETTINGS_LOCK:
        path.write_text(
            json.dumps(merged, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return merged


def resolve_drive_folder_id(override: str = "") -> Tuple[str, str]:
    """Hedef Google Drive klasör ID'sini öncelik sırasıyla çözer."""
    clean_override = extract_drive_folder_id(override)
    if clean_override:
        return clean_override, "oturum"

    for env_key in ("DRIVE_ROOT_FOLDER_ID", "DRIVE_FOLDER_ID"):
        env_val = extract_drive_folder_id(os.getenv(env_key, ""))
        if env_val:
            return env_val, "ortam değişkeni"

    for sec_key in ("DRIVE_FOLDER_ID", "DRIVE_ROOT_FOLDER_ID"):
        sec_val = extract_drive_folder_id(str(_read_streamlit_secret(sec_key, "") or ""))
        if sec_val:
            return sec_val, "Streamlit secrets"

    settings = load_settings_json()
    json_val = extract_drive_folder_id(str(settings.get("drive_root_folder_id") or ""))
    if json_val:
        return json_val, "ayarlar.json"

    return "", ""


def _iter_oauth_token_candidates() -> List[Tuple[Dict[str, Any], str, Optional[Path]]]:
    """Mevcut tüm OAuth 2.0 token kaynaklarını öncelik sırasıyla döndürür.

    Yerel `token.json` süresi dolmuş/iptal edilmişse (`invalid_grant`),
    otomatik olarak ortam değişkeni veya `st.secrets['GOOGLE_TOKEN_JSON']`
    kaynağını da dener.
    """
    candidates: List[Tuple[Dict[str, Any], str, Optional[Path]]] = []

    if TOKEN_PATH.exists():
        try:
            data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"), strict=False)
            if isinstance(data, dict) and (data.get("refresh_token") or data.get("token")):
                rt = str(data.get("refresh_token") or "")
                resolved = _MEMORY_TOKEN_CACHE[rt] if (rt and rt in _MEMORY_TOKEN_CACHE) else data
                candidates.append((resolved, "token.json", TOKEN_PATH))
        except Exception:
            pass

    for env_key in ("GOOGLE_TOKEN_JSON", "GOOGLE_OAUTH_TOKEN_JSON"):
        parsed = _parse_json_mapping(os.getenv(env_key))
        if parsed and (parsed.get("refresh_token") or parsed.get("token")):
            rt = str(parsed.get("refresh_token") or "")
            resolved = _MEMORY_TOKEN_CACHE[rt] if (rt and rt in _MEMORY_TOKEN_CACHE) else parsed
            candidates.append((resolved, f"env:{env_key}", None))

    for sec_key in ("GOOGLE_TOKEN_JSON", "GOOGLE_OAUTH_TOKEN_JSON"):
        parsed = _parse_json_mapping(_read_streamlit_secret(sec_key))
        if parsed and (parsed.get("refresh_token") or parsed.get("token")):
            rt = str(parsed.get("refresh_token") or "")
            resolved = _MEMORY_TOKEN_CACHE[rt] if (rt and rt in _MEMORY_TOKEN_CACHE) else parsed
            candidates.append((resolved, f"st.secrets:{sec_key}", None))

    return candidates


def save_token_json_payload(raw_data: Union[bytes, str, Dict[str, Any]]) -> Tuple[bool, str]:
    """Yeni bir `token.json` içeriğini doğrular ve proje kökündeki `token.json` dosyasına yazar."""
    try:
        if isinstance(raw_data, bytes):
            parsed = json.loads(raw_data.decode("utf-8"), strict=False)
        elif isinstance(raw_data, str):
            parsed = json.loads(raw_data, strict=False)
        else:
            parsed = dict(raw_data)
        if not isinstance(parsed, dict) or not (
            parsed.get("refresh_token") or parsed.get("token")
        ):
            return False, "Geçersiz token.json: `refresh_token` veya `token` alanı eksik."
        TOKEN_PATH.write_text(
            json.dumps(parsed, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        rt = str(parsed.get("refresh_token") or "")
        if rt:
            _MEMORY_TOKEN_CACHE[rt] = parsed
        return True, ""
    except Exception as exc:
        return False, f"token.json kaydedilemedi: {exc}"


def _resolve_service_account() -> Tuple[Optional[Dict[str, Any]], str]:
    """İkincil yöntem: Service Account JSON bilgisini çözer."""
    for env_key in ("GOOGLE_SERVICE_ACCOUNT_JSON", "GOOGLE_APPLICATION_CREDENTIALS"):
        raw = (os.getenv(env_key) or "").strip()
        if not raw:
            continue
        if raw.startswith("{"):
            parsed = _parse_json_mapping(raw)
            if parsed and parsed.get("type") == "service_account":
                return parsed, "env"
        elif Path(raw).exists():
            try:
                parsed = json.loads(Path(raw).read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and parsed.get("type") == "service_account":
                    return parsed, Path(raw).name
            except Exception:
                pass

    sec_sa = _parse_json_mapping(_read_streamlit_secret("GOOGLE_SERVICE_ACCOUNT_JSON"))
    if sec_sa and sec_sa.get("type") == "service_account":
        return sec_sa, "Streamlit secrets"

    sa_file = PROJECT_ROOT / "service_account.json"
    if sa_file.exists():
        try:
            parsed = json.loads(sa_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict) and parsed.get("type") == "service_account":
                return parsed, "service_account.json"
        except Exception:
            pass

    return None, ""


class DriveManager:
    """Google Drive v3 ön kontrol, akıllı yükleme ve indirme istemcisi."""

    def __init__(self, folder_id_override: str = "") -> None:
        self.folder_id, self.folder_source = resolve_drive_folder_id(folder_id_override)
        self.folder_name: str = ""
        self.folder_url: str = (
            f"https://drive.google.com/drive/folders/{self.folder_id}"
            if self.folder_id
            else ""
        )
        self.user_email: str = ""
        self.user_name: str = ""
        self.auth_method: str = ""
        self.auth_source: str = ""
        self.connected: bool = False
        self.error: str = ""

        self._service: Any = None
        self._credentials: Any = None
        self._token_save_path: Optional[Path] = None
        self._lock = threading.Lock()

        self._connect()

    def _persist_refreshed_token(self) -> None:
        if self.auth_method != "oauth2" or self._credentials is None:
            return
        try:
            new_tok = json.loads(self._credentials.to_json())
            if not new_tok.get("refresh_token") and getattr(
                self._credentials, "refresh_token", None
            ):
                new_tok["refresh_token"] = self._credentials.refresh_token
            if (
                not new_tok.get("refresh_token")
                and self._token_save_path
                and self._token_save_path.exists()
            ):
                old_tok = json.loads(
                    self._token_save_path.read_text(encoding="utf-8"), strict=False
                )
                if old_tok.get("refresh_token"):
                    new_tok["refresh_token"] = old_tok["refresh_token"]
            if new_tok.get("refresh_token"):
                _MEMORY_TOKEN_CACHE[str(new_tok["refresh_token"])] = new_tok
            if self._token_save_path is not None:
                self._token_save_path.write_text(
                    json.dumps(new_tok, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        except Exception:
            pass

    def _ensure_fresh_credentials(self) -> None:
        if self.auth_method != "oauth2" or self._credentials is None:
            return
        if not self._credentials.valid:
            with self._lock:
                if not self._credentials.valid and self._credentials.refresh_token:
                    self._credentials.refresh(GoogleAuthRequest())
                    self._persist_refreshed_token()

    def _connect(self) -> None:
        if not GOOGLE_API_AVAILABLE:
            self.error = "Google Drive API paketleri (google-api-python-client) kurulu değil."
            return
        if not self.folder_id:
            self.error = "Google Drive hedef klasör ID tanımlı değil (ayarlar.json)."
            return

        # 1. Eski çalışan `modules.gdrive_manager.load_storage_manager_from_env` yolunu birebir dene
        try:
            from modules.gdrive_manager import load_storage_manager_from_env

            legacy_sm = load_storage_manager_from_env(
                drive_root_folder_id=self.folder_id,
                settings_file=SETTINGS_PATH,
                oauth_token_file=TOKEN_PATH,
            )
            if legacy_sm.is_drive_connected and legacy_sm.service is not None:
                self._service = legacy_sm.service
                self._credentials = getattr(legacy_sm, "_credentials", None)
                self._token_save_path = getattr(legacy_sm, "oauth_token_save_path", None)
                self.auth_method = str(getattr(legacy_sm, "auth_method", "oauth2") or "oauth2")
                self.auth_source = str(getattr(legacy_sm, "auth_source", "gdrive_manager") or "gdrive_manager")
                self.folder_name = str(getattr(legacy_sm, "drive_root_folder_name", "") or "")
                self.user_email = str(getattr(legacy_sm, "drive_user_email", "") or "")
                self.user_name = str(getattr(legacy_sm, "drive_user_name", "") or "")
                self.connected = True
                self.error = ""
                return
        except Exception:
            pass

        oauth_errors: List[str] = []
        for token_dict, token_source, token_path in _iter_oauth_token_candidates():
            try:
                creds = UserOAuthCredentials.from_authorized_user_info(
                    token_dict, scopes=DRIVE_SCOPES
                )
                self._credentials = creds
                self._token_save_path = token_path
                self.auth_method = "oauth2"
                self.auth_source = token_source
                if not creds.valid:
                    if creds.refresh_token:
                        creds.refresh(GoogleAuthRequest())
                        self._persist_refreshed_token()
                    else:
                        raise ValueError("OAuth token süresi dolmuş ve refresh_token eksik.")
                service = build("drive", "v3", credentials=creds, cache_discovery=False)
                self._verify_connection(service)
                self._service = service
                self.connected = True
                self.error = ""
                return
            except Exception as exc:
                err_str = str(exc)
                if "invalid_grant" in err_str.lower():
                    oauth_errors.append(
                        f"{token_source}: Google OAuth oturumu süresi dolmuş veya iptal edilmiş (invalid_grant). "
                        "Yeni token.json ile yeniden bağlanın."
                    )
                else:
                    oauth_errors.append(f"{token_source}: {err_str}")

        if oauth_errors:
            self.error = " | ".join(oauth_errors)

        sa_dict, sa_source = _resolve_service_account()
        if sa_dict is not None:
            try:
                creds = service_account.Credentials.from_service_account_info(
                    sa_dict, scopes=DRIVE_SCOPES
                )
                self._credentials = creds
                self.auth_method = "service_account"
                self.auth_source = sa_source
                service = build("drive", "v3", credentials=creds, cache_discovery=False)
                self._verify_connection(service)
                self._service = service
                self.connected = True
                self.error = ""
                return
            except Exception as exc:
                self.error = f"Service Account Drive bağlantısı kurulamadı: {exc}"

        if not self.error:
            self.error = "Google Drive kimlik doğrulama dosyası (token.json / secrets) bulunamadı."

    def _verify_connection(self, service: Any) -> None:
        meta = (
            service.files()
            .get(
                fileId=self.folder_id,
                fields="id, name, mimeType, trashed, webViewLink",
                supportsAllDrives=True,
            )
            .execute()
        )
        if meta.get("trashed"):
            raise ValueError("Hedef Google Drive klasörü çöp kutusunda.")
        if meta.get("mimeType") != "application/vnd.google-apps.folder":
            raise ValueError("Belirtilen Drive ID bir klasöre ait değil.")
        self.folder_name = str(meta.get("name") or "")
        if meta.get("webViewLink"):
            self.folder_url = str(meta["webViewLink"])

        try:
            about = (
                service.about()
                .get(fields="user(displayName,emailAddress)")
                .execute()
            )
            user_info = about.get("user") or {}
            self.user_email = str(user_info.get("emailAddress") or "")
            self.user_name = str(user_info.get("displayName") or "")
        except Exception:
            pass

    @staticmethod
    def _build_file_link(item: Dict[str, Any]) -> str:
        link = str(item.get("webViewLink") or "").strip()
        if link:
            return link
        fid = str(item.get("id") or "").strip()
        return f"https://drive.google.com/file/d/{fid}/view" if fid else ""

    @staticmethod
    def _is_markdown_item(item: Dict[str, Any]) -> bool:
        name = str(item.get("name") or "").lower()
        mime = str(item.get("mimeType") or "").lower()
        return name.endswith(".md") or "markdown" in mime or mime == "text/plain"

    def _pick_best_candidate(
        self, items: List[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """Adaylar arasından önce hedef klasördeki `.md` dosyasını, yoksa ilk `.md` dosyasını seçer."""
        if not items:
            return None

        def _score(item: Dict[str, Any]) -> Tuple[int, int, str]:
            in_target = 1 if self.folder_id in (item.get("parents") or []) else 0
            is_md = 1 if self._is_markdown_item(item) else 0
            mod = str(item.get("modifiedTime") or "")
            return (is_md, in_target, mod)

        return max(items, key=_score)

    def check_pdf_duplicate(
        self,
        pdf_bytes: bytes,
        original_filename: str,
        pdf_sha256: str = "",
        pdf_md5: str = "",
    ) -> DriveDuplicateResult:
        """Çift katmanlı PDF mükerrer kontrolü (OCR başlamadan önce çağrılır).

        Katman 1: `appProperties` üzerinde `source_sha256` ve `source_md5` sorgusu.
        Katman 2: Hedef klasörde `md5Checksum`, aynı dosya adı (PDF veya `.md`)
                  veya `appProperties.original_pdf_name` kontrolü.
        """
        if not pdf_sha256 or not pdf_md5:
            pdf_sha256, pdf_md5 = compute_pdf_hashes(pdf_bytes)

        result = DriveDuplicateResult(
            found=False,
            pdf_sha256=pdf_sha256,
            pdf_md5=pdf_md5,
        )

        if not self.connected or self._service is None:
            result.error = self.error or "Google Drive bağlı değil."
            return result

        fields = (
            "nextPageToken, files(id, name, mimeType, webViewLink, "
            "md5Checksum, appProperties, size, modifiedTime, parents)"
        )

        try:
            self._ensure_fresh_credentials()

            # Katman 1A: appProperties.source_sha256 sorgusu
            q_sha = (
                f"appProperties has {{ key='source_sha256' and value='{_escape_query_value(pdf_sha256)}' }} "
                "and trashed = false"
            )
            resp_sha = (
                self._service.files()
                .list(
                    q=q_sha,
                    spaces="drive",
                    fields=fields,
                    pageSize=20,
                    includeItemsFromAllDrives=True,
                    supportsAllDrives=True,
                )
                .execute()
            )
            sha_files = resp_sha.get("files") or []
            best_sha = self._pick_best_candidate(sha_files)
            if best_sha is not None:
                return self._make_match(best_sha, "source_sha256", pdf_sha256, pdf_md5)

            # Katman 1B: appProperties.source_md5 sorgusu
            q_md5 = (
                f"appProperties has {{ key='source_md5' and value='{_escape_query_value(pdf_md5)}' }} "
                "and trashed = false"
            )
            resp_md5 = (
                self._service.files()
                .list(
                    q=q_md5,
                    spaces="drive",
                    fields=fields,
                    pageSize=20,
                    includeItemsFromAllDrives=True,
                    supportsAllDrives=True,
                )
                .execute()
            )
            md5_files = resp_md5.get("files") or []
            best_md5 = self._pick_best_candidate(md5_files)
            if best_md5 is not None:
                return self._make_match(best_md5, "source_md5", pdf_sha256, pdf_md5)

            # Katman 1C: sistem_verisi/arsiv_indeksi.json içindeki eski SHA-256 kayıtlarını kontrol et
            idx_hit = self._check_archive_index_by_sha256(pdf_sha256)
            if idx_hit is not None:
                return DriveDuplicateResult(
                    found=True,
                    match_reason="arsiv_indeksi_sha256",
                    file_id=idx_hit["file_id"],
                    file_name=idx_hit["file_name"],
                    relative_path=idx_hit["relative_path"],
                    mime_type="text/markdown",
                    web_view_link=(
                        f"https://drive.google.com/file/d/{idx_hit['file_id']}/view"
                        if idx_hit["file_id"]
                        else ""
                    ),
                    is_markdown=True,
                    pdf_sha256=pdf_sha256,
                    pdf_md5=pdf_md5,
                )

            # Katman 2: Hedef klasördeki dosyaları tara (md5Checksum, aynı ad PDF / .md, original_pdf_name)
            folder_files = self._list_folder_files(self.folder_id, fields=fields)
            orig_lower = original_filename.strip().lower()
            orig_stem_lower = Path(original_filename).stem.strip().lower()
            expected_md_lower = f"{orig_stem_lower}.md" if orig_stem_lower else ""

            md5_hits: List[Dict[str, Any]] = []
            orig_prop_hits: List[Dict[str, Any]] = []
            md_name_hits: List[Dict[str, Any]] = []
            pdf_name_hits: List[Dict[str, Any]] = []

            for item in folder_files:
                if item.get("mimeType") == "application/vnd.google-apps.folder":
                    continue
                item_name_lower = str(item.get("name") or "").strip().lower()
                item_md5 = str(item.get("md5Checksum") or "").strip().lower()
                props = item.get("appProperties") or {}

                if item_md5 and item_md5 == pdf_md5.lower():
                    md5_hits.append(item)
                if (
                    props.get("original_pdf_name")
                    and str(props.get("original_pdf_name")).strip().lower() == orig_lower
                ):
                    orig_prop_hits.append(item)
                if expected_md_lower and item_name_lower == expected_md_lower:
                    md_name_hits.append(item)
                if orig_lower and item_name_lower == orig_lower:
                    pdf_name_hits.append(item)

            if md5_hits:
                return self._make_match(
                    self._pick_best_candidate(md5_hits),  # type: ignore[arg-type]
                    "md5Checksum",
                    pdf_sha256,
                    pdf_md5,
                )
            if orig_prop_hits:
                return self._make_match(
                    self._pick_best_candidate(orig_prop_hits),  # type: ignore[arg-type]
                    "original_pdf_name",
                    pdf_sha256,
                    pdf_md5,
                )
            if md_name_hits:
                return self._make_match(
                    self._pick_best_candidate(md_name_hits),  # type: ignore[arg-type]
                    "filename_md",
                    pdf_sha256,
                    pdf_md5,
                )
            if pdf_name_hits:
                return self._make_match(
                    self._pick_best_candidate(pdf_name_hits),  # type: ignore[arg-type]
                    "filename_pdf",
                    pdf_sha256,
                    pdf_md5,
                )

            return result
        except Exception as exc:
            result.error = f"Drive ön kontrol hatası: {exc}"
            return result

    def _make_match(
        self,
        item: Dict[str, Any],
        reason: str,
        pdf_sha256: str,
        pdf_md5: str,
    ) -> DriveDuplicateResult:
        try:
            size_int = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size_int = 0
        return DriveDuplicateResult(
            found=True,
            match_reason=reason,
            file_id=str(item.get("id") or ""),
            file_name=str(item.get("name") or ""),
            mime_type=str(item.get("mimeType") or ""),
            web_view_link=self._build_file_link(item),
            is_markdown=self._is_markdown_item(item),
            modified_time=str(item.get("modifiedTime") or ""),
            size=size_int,
            pdf_sha256=pdf_sha256,
            pdf_md5=pdf_md5,
        )

    def _list_folder_files(
        self, folder_id: str, fields: str, max_pages: int = 5
    ) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        q = f"'{_escape_query_value(folder_id)}' in parents and trashed = false"
        for _ in range(max_pages):
            resp = (
                self._service.files()
                .list(
                    q=q,
                    spaces="drive",
                    fields=fields,
                    pageSize=1000,
                    pageToken=page_token,
                    includeItemsFromAllDrives=True,
                    supportsAllDrives=True,
                )
                .execute()
            )
            results.extend(resp.get("files") or [])
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return results

    def _list_subfolders(self, parent_id: str) -> List[Dict[str, Any]]:
        q = (
            f"'{_escape_query_value(parent_id)}' in parents "
            "and mimeType = 'application/vnd.google-apps.folder' "
            "and trashed = false"
        )
        resp = (
            self._service.files()
            .list(
                q=q,
                spaces="drive",
                fields="files(id, name)",
                pageSize=500,
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
            )
            .execute()
        )
        return resp.get("files") or []

    def _get_or_create_folder(self, folder_name: str, parent_id: str) -> Tuple[str, str]:
        """Verilen isimde alt klasörü bulur; yoksa oluşturur. `(folder_id, actual_name)` döndürür."""
        safe = _sanitize_drive_name(folder_name, max_length=150)
        q = (
            f"name = '{_escape_query_value(safe)}' "
            f"and '{_escape_query_value(parent_id)}' in parents "
            "and mimeType = 'application/vnd.google-apps.folder' "
            "and trashed = false"
        )
        resp = (
            self._service.files()
            .list(
                q=q,
                spaces="drive",
                fields="files(id, name)",
                pageSize=5,
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
            )
            .execute()
        )
        files = resp.get("files") or []
        if files:
            return str(files[0]["id"]), str(files[0]["name"])
        created = (
            self._service.files()
            .create(
                body={
                    "name": safe,
                    "mimeType": "application/vnd.google-apps.folder",
                    "parents": [parent_id],
                },
                fields="id, name",
                supportsAllDrives=True,
            )
            .execute()
        )
        return str(created["id"]), str(created["name"])

    def _find_or_create_author_folder(
        self, century_folder_id: str, author_folder_name: str
    ) -> Tuple[str, str]:
        """Aynı asır klasöründe farklı yazımla açılmış aynı müellif klasörünü yeniden kullanır."""
        try:
            from modules.arabic_utils import author_folders_match

            existing = self._list_subfolders(century_folder_id)
            for item in existing:
                cand_name = str(item.get("name") or "")
                if cand_name == author_folder_name or author_folders_match(
                    cand_name, author_folder_name
                ):
                    return str(item["id"]), cand_name
        except Exception:
            pass
        return self._get_or_create_folder(author_folder_name, century_folder_id)

    def _find_or_create_book_folder(
        self, author_folder_id: str, book_folder_name: str
    ) -> Tuple[str, str]:
        """Aynı müellif klasöründe normalize Arapça eşleşen kitap klasörünü yeniden kullanır."""
        try:
            from modules.arabic_utils import book_titles_match

            existing = self._list_subfolders(author_folder_id)
            for item in existing:
                cand_name = str(item.get("name") or "")
                if cand_name == book_folder_name or book_titles_match(
                    cand_name, book_folder_name
                ):
                    return str(item["id"]), cand_name
        except Exception:
            pass
        return self._get_or_create_folder(book_folder_name, author_folder_id)

    def _read_archive_index(self) -> Tuple[Dict[str, Any], Optional[str], Optional[str]]:
        """`sistem_verisi/arsiv_indeksi.json` dosyasını okur; `(data, system_folder_id, index_file_id)` döndürür."""
        default_data: Dict[str, Any] = {
            "surum": "1.0",
            "guncelleme_tarihi": datetime.now(timezone.utc).isoformat(),
            "kitaplar": [],
        }
        try:
            q_sys = (
                f"name = '{SYSTEM_FOLDER_NAME}' "
                f"and '{_escape_query_value(self.folder_id)}' in parents "
                "and mimeType = 'application/vnd.google-apps.folder' "
                "and trashed = false"
            )
            sys_resp = (
                self._service.files()
                .list(
                    q=q_sys,
                    spaces="drive",
                    fields="files(id, name)",
                    pageSize=5,
                    includeItemsFromAllDrives=True,
                    supportsAllDrives=True,
                )
                .execute()
            )
            sys_files = sys_resp.get("files") or []
            if not sys_files:
                return default_data, None, None
            sys_id = str(sys_files[0]["id"])

            q_idx = (
                f"name = '{ARCHIVE_INDEX_FILENAME}' "
                f"and '{_escape_query_value(sys_id)}' in parents "
                "and trashed = false"
            )
            idx_resp = (
                self._service.files()
                .list(
                    q=q_idx,
                    spaces="drive",
                    fields="files(id, name)",
                    pageSize=5,
                    includeItemsFromAllDrives=True,
                    supportsAllDrives=True,
                )
                .execute()
            )
            idx_files = idx_resp.get("files") or []
            if not idx_files:
                return default_data, sys_id, None
            idx_id = str(idx_files[0]["id"])
            raw_bytes, err = self.download_file_bytes(idx_id)
            if raw_bytes and not err:
                parsed = json.loads(raw_bytes.decode("utf-8"), strict=False)
                if isinstance(parsed, dict) and isinstance(parsed.get("kitaplar"), list):
                    return parsed, sys_id, idx_id
            return default_data, sys_id, idx_id
        except Exception:
            return default_data, None, None

    def _check_archive_index_by_sha256(self, pdf_sha256: str) -> Optional[Dict[str, str]]:
        if not pdf_sha256:
            return None
        try:
            index_data, _, _ = self._read_archive_index()
            for book in index_data.get("kitaplar") or []:
                for vol in book.get("ciltler") or []:
                    if str(vol.get("sha256") or "").strip().lower() == pdf_sha256.lower():
                        fid = str(vol.get("dosya_id") or vol.get("tam_dosya_id") or "")
                        fname = str(vol.get("dosya_adi") or vol.get("tam_dosya_adi") or "")
                        rel = str(vol.get("goreli_yol") or "")
                        if fid or fname:
                            return {
                                "file_id": fid,
                                "file_name": fname,
                                "relative_path": rel,
                            }
        except Exception:
            pass
        return None

    def _update_archive_index_entry(
        self,
        metadata: Dict[str, Any],
        hierarchy: Dict[str, Any],
        century_id: str,
        author_id: str,
        book_id: str,
        file_id: str,
        file_name: str,
        relative_path: str,
        source_sha256: str,
        original_filename: str,
    ) -> None:
        """Yeni yüklenen eseri Drive'daki `sistem_verisi/arsiv_indeksi.json` içine işler."""
        try:
            index_data, sys_id, idx_id = self._read_archive_index()
            if not sys_id:
                sys_id, _ = self._get_or_create_folder(SYSTEM_FOLDER_NAME, self.folder_id)

            now_iso = datetime.now(timezone.utc).isoformat()
            cilt_no = int(hierarchy["cilt_no"])
            vol_entry = {
                "cilt_no": cilt_no,
                "sha256": source_sha256,
                "kaynak_dosya_adi": original_filename,
                "donusturme_yontemi": "EVREN dots-ocr",
                "dosya_adi": file_name,
                "dosya_id": file_id,
                "tam_dosya_adi": file_name,
                "tam_dosya_id": file_id,
                "goreli_yol": relative_path,
                "kayit_tarihi": now_iso,
            }

            existing_book: Optional[Dict[str, Any]] = None
            for b in index_data.get("kitaplar") or []:
                if (
                    b.get("asir_klasoru") == hierarchy["century_folder"]
                    and b.get("muellif_klasoru") == hierarchy["author_folder"]
                    and b.get("kitap_klasoru") == hierarchy["book_folder"]
                ):
                    existing_book = b
                    break

            kitap_ar = str(
                metadata.get("kitap_adi_arapca")
                or metadata.get("kisa_kitap_adi_arapca")
                or hierarchy["book_folder"]
            )
            muellif_ar = str(metadata.get("muellif_arapca") or "")

            if existing_book is not None:
                ciltler = [
                    c
                    for c in (existing_book.get("ciltler") or [])
                    if int(c.get("cilt_no", 0) or 0) != cilt_no
                ]
                ciltler.append(vol_entry)
                ciltler.sort(key=lambda v: int(v.get("cilt_no", 0) or 0))
                existing_book["ciltler"] = ciltler
                existing_book["son_guncelleme"] = now_iso
            else:
                index_data.setdefault("kitaplar", []).append(
                    {
                        "kitap_adi_arapca": kitap_ar,
                        "ana_kitap_adi_ar": hierarchy["book_folder"],
                        "kitap_adi": kitap_ar,
                        "muellif": muellif_ar,
                        "vefat_hicri": str(metadata.get("vefat_hicri") or ""),
                        "vefat_miladi": str(metadata.get("vefat_miladi") or ""),
                        "hicri_asir": int(hierarchy["hicri_asir"]),
                        "miladi_yy": int(hierarchy["miladi_yy"]),
                        "asir_klasoru": hierarchy["century_folder"],
                        "asir_klasoru_id": century_id,
                        "muellif_klasoru": hierarchy["author_folder"],
                        "muellif_klasoru_id": author_id,
                        "kitap_klasoru": hierarchy["book_folder"],
                        "kitap_klasoru_id": book_id,
                        "olusturma_tarihi": now_iso,
                        "son_guncelleme": now_iso,
                        "ciltler": [vol_entry],
                    }
                )

            index_data["guncelleme_tarihi"] = now_iso
            payload = json.dumps(index_data, ensure_ascii=False, indent=2).encode("utf-8")
            media = MediaIoBaseUpload(
                io.BytesIO(payload), mimetype="application/json", resumable=False
            )
            if idx_id:
                self._service.files().update(
                    fileId=idx_id,
                    media_body=media,
                    supportsAllDrives=True,
                ).execute()
            else:
                self._service.files().create(
                    body={
                        "name": ARCHIVE_INDEX_FILENAME,
                        "parents": [sys_id],
                        "mimeType": "application/json",
                    },
                    media_body=media,
                    supportsAllDrives=True,
                ).execute()
        except Exception:
            pass

    def upload_markdown(
        self,
        filename: str,
        markdown_text: str,
        source_sha256: str = "",
        source_md5: str = "",
        original_pdf_name: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> DriveUploadResult:
        """Oluşturulan `.md` dosyasını eski 4 katmanlı Drive hiyerarşisine yükler:
        `Asır Klasörü / Müellif Klasörü / Kitap Klasörü / <Arapça>_جX.md`
        ve `sistem_verisi/arsiv_indeksi.json` dosyasını günceller.
        """
        if not self.connected or self._service is None:
            return DriveUploadResult(
                success=False,
                error=self.error or "Google Drive bağlı değil.",
            )

        safe_name = str(filename or "document.md").strip()
        if not safe_name.lower().endswith(".md"):
            safe_name += ".md"

        app_props: Dict[str, str] = {}
        if source_sha256:
            app_props["source_sha256"] = str(source_sha256).strip()
        if source_md5:
            app_props["source_md5"] = str(source_md5).strip()
        if original_pdf_name:
            app_props["original_pdf_name"] = _truncate_utf8(original_pdf_name, 96)

        payload_bytes = str(markdown_text or "").encode("utf-8")

        try:
            self._ensure_fresh_credentials()

            # Eski 4 katmanlı hiyerarşi: Asır -> Müellif -> Kitap
            hierarchy = compute_archive_hierarchy(
                metadata=metadata,
                source_filename=original_pdf_name or safe_name,
            )
            century_id, actual_century = self._get_or_create_folder(
                hierarchy["century_folder"], self.folder_id
            )
            author_id, actual_author = self._find_or_create_author_folder(
                century_id, hierarchy["author_folder"]
            )
            book_id, actual_book = self._find_or_create_book_folder(
                author_id, hierarchy["book_folder"]
            )
            hierarchy["century_folder"] = actual_century
            hierarchy["author_folder"] = actual_author
            hierarchy["book_folder"] = actual_book

            target_parent_id = book_id
            relative_path = f"{actual_century}/{actual_author}/{actual_book}/{safe_name}"

            # Kitap klasöründe aynı isimli dosya varsa üzerine güncelle
            q_existing = (
                f"name = '{_escape_query_value(safe_name)}' "
                f"and '{_escape_query_value(target_parent_id)}' in parents "
                "and trashed = false"
            )
            existing_resp = (
                self._service.files()
                .list(
                    q=q_existing,
                    spaces="drive",
                    fields="files(id, name, webViewLink)",
                    pageSize=5,
                    includeItemsFromAllDrives=True,
                    supportsAllDrives=True,
                )
                .execute()
            )
            existing_files = existing_resp.get("files") or []

            media = MediaIoBaseUpload(
                io.BytesIO(payload_bytes),
                mimetype="text/markdown",
                resumable=len(payload_bytes) > 5 * 1024 * 1024,
            )

            if existing_files:
                file_id = str(existing_files[0]["id"])
                update_body: Dict[str, Any] = {"name": safe_name}
                if app_props:
                    update_body["appProperties"] = app_props
                updated = (
                    self._service.files()
                    .update(
                        fileId=file_id,
                        body=update_body,
                        media_body=media,
                        fields="id, name, webViewLink",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
                final_id = str(updated.get("id") or file_id)
                final_name = str(updated.get("name") or safe_name)
                final_link = self._build_file_link(updated)
                updated_existing = True
            else:
                create_body: Dict[str, Any] = {
                    "name": safe_name,
                    "parents": [target_parent_id],
                    "mimeType": "text/markdown",
                }
                if app_props:
                    create_body["appProperties"] = app_props
                created = (
                    self._service.files()
                    .create(
                        body=create_body,
                        media_body=media,
                        fields="id, name, webViewLink",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
                final_id = str(created.get("id") or "")
                final_name = str(created.get("name") or safe_name)
                final_link = self._build_file_link(created)
                updated_existing = False

            # Arşiv indeksini güncelle (`sistem_verisi/arsiv_indeksi.json`)
            self._update_archive_index_entry(
                metadata=metadata or {},
                hierarchy=hierarchy,
                century_id=century_id,
                author_id=author_id,
                book_id=book_id,
                file_id=final_id,
                file_name=final_name,
                relative_path=relative_path,
                source_sha256=source_sha256,
                original_filename=original_pdf_name or safe_name,
            )

            return DriveUploadResult(
                success=True,
                file_id=final_id,
                file_name=final_name,
                relative_path=relative_path,
                century_folder=actual_century,
                author_folder=actual_author,
                book_folder=actual_book,
                web_view_link=final_link,
                updated_existing=updated_existing,
            )
        except Exception as exc:
            return DriveUploadResult(
                success=False,
                error=f"Google Drive yükleme hatası: {exc}",
            )

    def download_file_bytes(self, file_id: str) -> Tuple[Optional[bytes], str]:
        """Verilen Drive dosya ID'sinin ham baytlarını indirir."""
        if not self.connected or self._service is None:
            return None, self.error or "Google Drive bağlı değil."
        if not file_id:
            return None, "Geçersiz Drive dosya ID."
        try:
            self._ensure_fresh_credentials()
            request = self._service.files().get_media(
                fileId=file_id, supportsAllDrives=True
            )
            buf = io.BytesIO()
            downloader = MediaIoBaseDownload(buf, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()
            return buf.getvalue(), ""
        except Exception as exc:
            return None, f"Drive indirme hatası: {exc}"
