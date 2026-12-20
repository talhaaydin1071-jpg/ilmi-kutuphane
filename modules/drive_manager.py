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
    """Google Drive yükleme sonucu."""

    success: bool = False
    file_id: str = ""
    file_name: str = ""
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

    def upload_markdown(
        self,
        filename: str,
        markdown_text: str,
        source_sha256: str = "",
        source_md5: str = "",
        original_pdf_name: str = "",
    ) -> DriveUploadResult:
        """Oluşturulan `.md` dosyasını hedef Google Drive klasörüne yükler."""
        if not self.connected or self._service is None:
            return DriveUploadResult(
                success=False,
                error=self.error or "Google Drive bağlı değil.",
            )

        safe_name = str(filename or "Kitap.md").strip()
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

            # Hedef klasörde aynı isimli `.md` dosyası zaten varsa güncelle
            q_existing = (
                f"name = '{_escape_query_value(safe_name)}' "
                f"and '{_escape_query_value(self.folder_id)}' in parents "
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
                file_id = existing_files[0]["id"]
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
                return DriveUploadResult(
                    success=True,
                    file_id=str(updated.get("id") or file_id),
                    file_name=str(updated.get("name") or safe_name),
                    web_view_link=self._build_file_link(updated),
                    updated_existing=True,
                )

            create_body: Dict[str, Any] = {
                "name": safe_name,
                "parents": [self.folder_id],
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
            return DriveUploadResult(
                success=True,
                file_id=str(created.get("id") or ""),
                file_name=str(created.get("name") or safe_name),
                web_view_link=self._build_file_link(created),
                updated_existing=False,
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
