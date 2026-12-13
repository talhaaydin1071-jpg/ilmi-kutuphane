"""Hibrit Google Drive API v3 (OAuth 2.0 Birincil + Service Account İkincil) & Yerel Depolama Yöneticisi.

Kişisel Google hesaplarında (@gmail.com / Google AI Ultra 20 TB) Service Account'ların
kendi depolama kotası 0 byte olduğu için (`403 storageQuotaExceeded`), birincil kimlik
doğrulama yöntemi olarak **OAuth 2.0 (`client_secret.json` + kalıcı `token.json` / `refresh_token`)**
kullanılır. İlk kurulumda tek seferlik yetki verildikten sonra `refresh_token` ile
7/24 hiç soru sormadan erişim belirtecini otomatik yeniler ve doğrudan kurucu üyenin
20 TB Drive kotasına yazar. Drive henüz bağlanmadığında yerel `Ortak_Ilmi_Kutuphane/`
klasörü üzerinde birebir aynı hiyerarşiyle çalışır.
"""

from __future__ import annotations

import concurrent.futures
import copy
import http.server
import io
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.parse
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

# Google'ın önceden verilmiş ek kapsamları döndürmesi halinde oauthlib'in hata vermesini engelle
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

try:
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2 import service_account
    from google.oauth2.credentials import Credentials as UserOAuthCredentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

    GOOGLE_API_AVAILABLE = True
except ImportError:
    GOOGLE_API_AVAILABLE = False

try:
    from google_auth_oauthlib.flow import Flow, InstalledAppFlow

    OAUTHLIB_AVAILABLE = True
except ImportError:
    OAUTHLIB_AVAILABLE = False


DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
SYSTEM_FOLDER_NAME = "sistem_verisi"
ARCHIVE_INDEX_FILENAME = "arsiv_indeksi.json"
QUOTA_COUNTER_FILENAME = "kota_sayaci.json"
DRIVE_SYNC_LEDGER_FILENAME = "drive_senkron_kaydi.json"
DEFAULT_LOCAL_ROOT = "Ortak_Ilmi_Kutuphane"
DEFAULT_CLIENT_SECRET_FILE = "client_secret.json"
DEFAULT_OAUTH_TOKEN_FILE = "token.json"
DEFAULT_SETTINGS_FILE = "ayarlar.json"
DEFAULT_USAGE_QUOTA_FILE = "kullanim_kotasi.json"
MANUAL_OAUTH_REDIRECT_URI = "http://localhost:8085/"

# Bulut ortamında (st.secrets) yenilenen erişim belirteçlerini disk yazımı gerektirmeden bellekte tutar
_MEMORY_OAUTH_TOKEN_CACHE: Dict[str, Dict[str, Any]] = {}
_SETTINGS_FILE_LOCK = threading.Lock()


def extract_drive_folder_id(raw_value: Optional[str]) -> str:
    """Tam Google Drive klasör bağlantısından veya ham metinden klasör ID'sini ayıklar."""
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


def read_streamlit_secret(key: str, default: Any = None) -> Any:
    """`st.secrets` içinden güvenli okuma yapar; yerel `secrets.toml` yoksa hata fırlatmaz."""
    try:
        import streamlit as st

        if key in st.secrets:
            return st.secrets[key]
    except Exception:
        pass
    return default


def parse_oauth_token_payload(raw_value: Any) -> Optional[Dict[str, Any]]:
    """`st.secrets['GOOGLE_TOKEN_JSON']` veya ortam değişkenindeki JSON metnini/tablosunu sözlüğe çevirir."""
    if raw_value is None:
        return None
    parsed: Optional[Dict[str, Any]] = None
    if isinstance(raw_value, Mapping):
        parsed = {str(k): v for k, v in raw_value.items()}
        if "scopes" in parsed and isinstance(parsed["scopes"], (list, tuple)):
            parsed["scopes"] = [str(s) for s in parsed["scopes"]]
    elif isinstance(raw_value, str):
        cleaned = raw_value.strip()
        if not cleaned:
            return None
        try:
             candidate = json.loads(cleaned, strict=False)
             if isinstance(candidate, dict):
                 parsed = candidate
        except Exception:
            return None
    if parsed and (parsed.get("refresh_token") or parsed.get("token")):
        return parsed
    return None


def _secret_value_as_key_text(raw: Any) -> str:
    """`st.secrets` değerini (tek metin, virgüllü metin veya TOML dizisi) alt alta anahtar metnine çevirir."""
    if raw is None:
        return ""
    if isinstance(raw, (list, tuple, set)):
        return "\n".join(str(item).strip() for item in raw if str(item).strip())
    return str(raw).strip()


def resolve_cloud_gemini_api_key() -> str:
    """Önce ortam değişkeninden, yoksa `st.secrets['GEMINI_API_KEY']` üzerinden API anahtar(lar)ını okur.
    Birden fazla anahtar alt alta, virgülle veya TOML dizisi olarak verilebilir.
    """
    for env_key in ("GEMINI_API_KEY", "GEMINI_API_KEYS"):
        env_val = (os.getenv(env_key) or "").strip()
        if env_val:
            return env_val
    for sec_key in ("GEMINI_API_KEY", "GEMINI_API_KEYS"):
        sec_val = _secret_value_as_key_text(read_streamlit_secret(sec_key, None))
        if sec_val:
            return sec_val
    return ""


def resolve_cloud_evren_api_keys() -> str:
    """Ortam değişkeni veya `st.secrets['EVREN_API_KEY']` üzerinden EVREN anahtar havuzunu okur."""
    for env_key in ("EVREN_API_KEY", "EVREN_API_KEYS"):
        env_val = (os.getenv(env_key) or "").strip()
        if env_val:
            return env_val
    for sec_key in ("EVREN_API_KEY", "EVREN_API_KEYS"):
        sec_val = _secret_value_as_key_text(read_streamlit_secret(sec_key, None))
        if sec_val:
            return sec_val
    return ""


def resolve_cloud_drive_folder_id() -> str:
    """Ortam değişkeni veya `st.secrets['DRIVE_FOLDER_ID']` üzerinden Drive klasör ID'sini okur."""
    for env_key in ("DRIVE_ROOT_FOLDER_ID", "DRIVE_FOLDER_ID"):
        env_val = extract_drive_folder_id(os.getenv(env_key, ""))
        if env_val:
            return env_val
    for sec_key in ("DRIVE_FOLDER_ID", "DRIVE_ROOT_FOLDER_ID"):
        sec_val = extract_drive_folder_id(str(read_streamlit_secret(sec_key, "") or ""))
        if sec_val:
            return sec_val
    return ""


def resolve_cloud_oauth_token() -> Tuple[Optional[Dict[str, Any]], str]:
    """Ortam değişkeni veya `st.secrets['GOOGLE_TOKEN_JSON']` üzerinden OAuth token bilgisini okur.
    Bulutta daha önce yenilenmiş erişim belirteci bellekte varsa onu döndürür.
    """
    for env_key in ("GOOGLE_TOKEN_JSON", "GOOGLE_OAUTH_TOKEN_JSON"):
        parsed_env = parse_oauth_token_payload(os.getenv(env_key))
        if parsed_env:
            rt = str(parsed_env.get("refresh_token") or "")
            if rt and rt in _MEMORY_OAUTH_TOKEN_CACHE:
                return _MEMORY_OAUTH_TOKEN_CACHE[rt], "env"
            return parsed_env, "env"
    for sec_key in ("GOOGLE_TOKEN_JSON", "GOOGLE_OAUTH_TOKEN_JSON"):
        parsed_sec = parse_oauth_token_payload(read_streamlit_secret(sec_key))
        if parsed_sec:
            rt = str(parsed_sec.get("refresh_token") or "")
            if rt and rt in _MEMORY_OAUTH_TOKEN_CACHE:
                return _MEMORY_OAUTH_TOKEN_CACHE[rt], "st_secrets"
            return parsed_sec, "st_secrets"
    return None, ""


def is_running_on_localhost() -> bool:
    """Tarayıcı isteğinin yerel `localhost` / `127.0.0.1` üzerinden gelip gelmediğini tespit eder.
    Streamlit Community Cloud (`*.streamlit.app`) veya uzak sunucularda `False` döndürür.
    """
    try:
        import streamlit as st

        ctx = getattr(st, "context", None)
        headers = getattr(ctx, "headers", None) if ctx is not None else None
        if headers:
            lowered = {str(k).lower(): str(v) for k, v in headers.items()}
            raw_host = (
                lowered.get("x-forwarded-host")
                or lowered.get("host")
                or ""
            ).strip()
            if raw_host:
                # Virgüllü proxy zincirinde ilk hostu al, port numarasını ayır
                first_host = raw_host.split(",")[0].strip().lower()
                if first_host.startswith("["):
                    host_only = first_host.split("]")[0] + "]"
                else:
                    host_only = first_host.split(":")[0]
                return host_only in {
                    "localhost",
                    "127.0.0.1",
                    "::1",
                    "[::1]",
                    "0.0.0.0",
                }
    except Exception:
        pass

    # Bulut konteyner ortamı ipuçları (Streamlit Community Cloud: /mount/src)
    if Path("/mount/src").exists() or os.getenv("STREAMLIT_SHARING_MODE"):
        return False
    return False


def resolve_app_password(skip_on_localhost: bool = True) -> str:
    """Yalnızca bulutta (`st.secrets` aktifken ve `localhost` değilken) `APP_PASSWORD` şifresini döndürür."""
    if skip_on_localhost and is_running_on_localhost():
        return ""
    sec_pw = read_streamlit_secret("APP_PASSWORD", None)
    if sec_pw is not None and str(sec_pw).strip():
        return str(sec_pw).strip()
    return ""


def resolve_cloud_monthly_budget(default_budget_usd: float = 40.0) -> float:
    """`st.secrets['MONTHLY_BUDGET_USD']` veya ortam değişkeninden aylık bütçeyi okur."""
    for key in ("MONTHLY_BUDGET_USD", "AYLIK_BUTCE_USD"):
        raw = os.getenv(key) or read_streamlit_secret(key, None)
        if raw is not None:
            try:
                return max(0.0, float(raw))
            except (TypeError, ValueError):
                pass
    return float(default_budget_usd)


def load_persistent_settings(
    settings_path: Union[str, Path] = DEFAULT_SETTINGS_FILE,
    default_budget_usd: float = 40.0,
) -> Dict[str, Any]:
    """Yerel `ayarlar.json` dosyasından kalıcı ayarları okur; bulutta `ayarlar.json` yoksa
    otomatik olarak `st.secrets` (`GEMINI_API_KEY`, `DRIVE_FOLDER_ID`, `MONTHLY_BUDGET_USD`) değerlerini döndürür.
    """
    path = Path(settings_path)
    cloud_budget = resolve_cloud_monthly_budget(default_budget_usd)
    defaults: Dict[str, Any] = {
        "gemini_api_key": resolve_cloud_gemini_api_key(),
        "evren_api_keys": resolve_cloud_evren_api_keys(),
        "drive_root_folder_id": resolve_cloud_drive_folder_id(),
        "aylik_butce_usd": float(cloud_budget),
    }
    if not path.exists():
        return defaults

    try:
        with _SETTINGS_FILE_LOCK:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            return defaults

        raw_gem = loaded.get("gemini_api_key")
        gemini_key = (
            str(raw_gem).strip()
            if raw_gem is not None and str(raw_gem).strip() != ""
            else defaults["gemini_api_key"]
        )

        raw_drv = loaded.get("drive_root_folder_id")
        drive_id = (
            extract_drive_folder_id(str(raw_drv))
            if raw_drv is not None and str(raw_drv).strip() != ""
            else defaults["drive_root_folder_id"]
        )

        raw_evren = loaded.get("evren_api_keys")
        evren_keys_txt = (
            _secret_value_as_key_text(raw_evren)
            if raw_evren is not None and _secret_value_as_key_text(raw_evren) != ""
            else defaults["evren_api_keys"]
        )

        try:
            budget = max(
                0.0,
                float(
                    loaded.get("aylik_butce_usd")
                    if loaded.get("aylik_butce_usd") is not None
                    else cloud_budget
                ),
            )
        except (TypeError, ValueError):
            budget = float(cloud_budget)

        return {
            **loaded,
            "gemini_api_key": gemini_key,
            "evren_api_keys": evren_keys_txt,
            "drive_root_folder_id": drive_id,
            "aylik_butce_usd": round(budget, 2),
        }
    except Exception:
        return defaults


def save_persistent_settings(
    updates: Dict[str, Any],
    settings_path: Union[str, Path] = DEFAULT_SETTINGS_FILE,
    default_budget_usd: float = 40.0,
) -> Dict[str, Any]:
    """Değişen ayarları (`gemini_api_key`, `drive_root_folder_id`, `aylik_butce_usd`) anında `ayarlar.json` içine yazar."""
    current = load_persistent_settings(
        settings_path=settings_path, default_budget_usd=default_budget_usd
    )
    merged = {**current, **updates}
    merged["gemini_api_key"] = str(merged.get("gemini_api_key") or "").strip()
    merged["evren_api_keys"] = _secret_value_as_key_text(merged.get("evren_api_keys"))
    merged["drive_root_folder_id"] = extract_drive_folder_id(
        str(merged.get("drive_root_folder_id") or "")
    )
    try:
        merged["aylik_butce_usd"] = round(
            max(0.0, float(merged.get("aylik_butce_usd", default_budget_usd))), 2
        )
    except (TypeError, ValueError):
        merged["aylik_butce_usd"] = float(default_budget_usd)

    merged["son_guncelleme"] = datetime.now(timezone.utc).isoformat()

    path = Path(settings_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _SETTINGS_FILE_LOCK:
        path.write_text(
            json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return merged


def sanitize_filename(name: str, max_length: int = 180) -> str:
    """Windows ve Drive uyumlu güvenli dosya/klasör adı üretir."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.rstrip(". ")
    if not cleaned:
        cleaned = "isimsiz"
    return cleaned[:max_length]


def _escape_drive_query(value: str) -> str:
    """Google Drive API v3 sorgu dizgisi için tek tırnak ve ters bölü kaçışı."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _default_archive_index() -> Dict[str, Any]:
    return {
        "surum": "1.0",
        "guncelleme_tarihi": datetime.now(timezone.utc).isoformat(),
        "kitaplar": [],
    }


def _default_quota_data(default_budget_usd: float = 40.0) -> Dict[str, Any]:
    current_month = datetime.now().strftime("%Y-%m")
    return {
        "ay": current_month,
        "aylik_butce_usd": float(default_budget_usd),
        "harcanan_usd": 0.0,
        "toplam_input_token": 0,
        "toplam_output_token": 0,
        "toplam_ocr_sayfa": 0,
        "son_guncelleme": datetime.now(timezone.utc).isoformat(),
        "islem_gecmisi": [],
        "gecmis_aylar": {},
    }


def format_bytes_human(num_bytes: Optional[int]) -> str:
    """Bayt cinsinden Drive kotasını okunaklı (GB / TB) metne çevirir."""
    if num_bytes is None or num_bytes < 0:
        return "Sınırsız / Bilinmiyor"
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if val < 1024.0 or unit == "PB":
            return f"{val:.2f} {unit}" if unit in ("GB", "TB", "PB") else f"{val:.0f} {unit}"
        val /= 1024.0
    return f"{val:.2f} PB"


# ─────────────────────────────────────────────────────────────────────────────
# OAUTH 2.0 YARDIMCILARI (CLIENT_SECRET.JSON -> KALICI TOKEN.JSON / REFRESH_TOKEN)
# ─────────────────────────────────────────────────────────────────────────────


def validate_oauth_client_config(client_config: Dict[str, Any]) -> Dict[str, Any]:
    """Yüklenen `client_secret.json` sözlüğünü doğrular ve normalize eder."""
    if not isinstance(client_config, dict):
        raise ValueError("Geçersiz JSON yapısı: Bir sözlük (JSON nesnesi) bekleniyordu.")

    if client_config.get("type") == "service_account":
        raise ValueError(
            "Yüklediğiniz dosya bir 'Service Account' anahtarıdır! Kişisel 20 TB Drive kotasını "
            "kullanmak için Google Cloud Console -> 'APIs & Services -> Credentials -> Create Credentials -> "
            "OAuth client ID -> Desktop app (Masaüstü uygulaması)' seçerek indirdiğiniz "
            "`client_secret.json` dosyasını yükleyin."
        )

    if "installed" not in client_config and "web" not in client_config:
        raise ValueError(
            "Geçersiz OAuth `client_secret.json` dosyası: İçinde 'installed' (Masaüstü) veya "
            "'web' anahtarı bulunamadı."
        )

    normalized = copy.deepcopy(client_config)
    section_key = "installed" if "installed" in normalized else "web"
    section = normalized.get(section_key) or {}
    if not section.get("client_id") or not section.get("client_secret"):
        raise ValueError(
            "`client_secret.json` içinde `client_id` veya `client_secret` alanı eksik."
        )

    redirects = list(section.get("redirect_uris") or [])
    if "http://localhost" not in redirects:
        redirects.append("http://localhost")
    section["redirect_uris"] = redirects
    normalized[section_key] = section
    return normalized


def save_oauth_token_file(
    token_data: Union[Dict[str, Any], str],
    token_save_path: Union[str, Path] = DEFAULT_OAUTH_TOKEN_FILE,
) -> Path:
    """`refresh_token` içeren OAuth kimlik bilgilerini kalıcı `token.json` dosyasına kaydeder."""
    target = Path(token_save_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(token_data, str):
        parsed = json.loads(token_data)
    else:
        parsed = token_data
    target.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def _preserve_existing_refresh_token(
    token_dict: Dict[str, Any], token_save_path: Union[str, Path]
) -> Dict[str, Any]:
    """Google yeni yanıtta `refresh_token` döndürmediyse mevcut `token.json` içindekini korur."""
    if not token_dict.get("refresh_token") and Path(token_save_path).exists():
        try:
            old_tok = json.loads(Path(token_save_path).read_text(encoding="utf-8"))
            if old_tok.get("refresh_token"):
                token_dict["refresh_token"] = old_tok["refresh_token"]
        except Exception:
            pass
    return token_dict


def start_background_oauth_listener(
    client_config: Dict[str, Any],
    token_save_path: Union[str, Path] = DEFAULT_OAUTH_TOKEN_FILE,
    client_secret_save_path: Optional[Union[str, Path]] = DEFAULT_CLIENT_SECRET_FILE,
    force_restart: bool = False,
) -> Dict[str, Any]:
    """YÖNTEM A: Streamlit arayüzünü HİÇ KİLİTLEMEDEN arka planda boş bir `localhost` portu açar,
    PKCE (`code_verifier`) kullanmadan tıklanabilir Google İzin URL'sini anında döndürür ve
    kullanıcı tarayıcıda onay verdiğinde callback'i yakalayıp `token.json` dosyasını otomatik yazar.
    """
    if not OAUTHLIB_AVAILABLE:
        raise RuntimeError(
            "`google-auth-oauthlib` paketi kurulu değil. Lütfen `pip install google-auth-oauthlib` çalıştırın."
        )

    valid_cfg = validate_oauth_client_config(client_config)
    if client_secret_save_path:
        Path(client_secret_save_path).write_text(
            json.dumps(valid_cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    section = valid_cfg.get("installed") or valid_cfg.get("web") or {}
    client_id = section.get("client_id", "")

    existing: Optional[Dict[str, Any]] = getattr(sys, "_ilmi_oauth_bg_listener", None)
    if (
        existing is not None
        and not force_restart
        and existing.get("client_id") == client_id
        and existing.get("status") == "listening"
        and (time.time() - float(existing.get("started_at", 0))) < 600
    ):
        return existing

    # Önceki dinleyici açıksa temiz kapat
    if existing is not None and existing.get("server") is not None:
        try:
            threading.Thread(
                target=existing["server"].shutdown, daemon=True
            ).start()
        except Exception:
            pass

    flow_cfg = (
        valid_cfg if "installed" in valid_cfg else {"installed": valid_cfg["web"]}
    )

    listener_state: Dict[str, Any] = {
        "client_id": client_id,
        "status": "listening",  # "listening" | "completed" | "error"
        "error": None,
        "token_dict": None,
        "token_save_path": str(Path(token_save_path).resolve()),
        "started_at": time.time(),
        "server": None,
        "port": 0,
        "redirect_uri": "",
        "auth_url": "",
    }

    class _CallbackHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return  # Konsol kirliliğini önle

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path.startswith("/favicon"):
                self.send_response(204)
                self.end_headers()
                return

            qs = urllib.parse.parse_qs(parsed.query)
            if "error" in qs:
                err_val = qs["error"][0]
                listener_state["status"] = "error"
                listener_state["error"] = f"Google yetkilendirme reddedildi: {err_val}"
                self._write_html(
                    400,
                    f"<h2 style='color:#dc2626;'>❌ Google Yetkilendirme Hatası: {err_val}</h2>"
                    "<p>Uygulama sekmesine dönüp tekrar deneyebilirsiniz.</p>",
                )
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            if "code" not in qs or not qs["code"]:
                self._write_html(
                    200,
                    "<h3>Ortak İlmî Kütüphane OAuth Dinleyicisi Aktif</h3>"
                    "<p>Lütfen uygulamadaki Google İzin bağlantısına tıklayın.</p>",
                )
                return

            auth_code = qs["code"][0]
            try:
                exchange_flow = Flow.from_client_config(
                    flow_cfg,
                    scopes=DRIVE_SCOPES,
                    redirect_uri=listener_state["redirect_uri"],
                    autogenerate_code_verifier=False,
                )
                exchange_flow.fetch_token(code=auth_code)
                tok_dict = json.loads(exchange_flow.credentials.to_json())
                tok_dict = _preserve_existing_refresh_token(tok_dict, token_save_path)
                save_oauth_token_file(tok_dict, token_save_path=token_save_path)

                listener_state["token_dict"] = tok_dict
                listener_state["status"] = "completed"
                self._write_html(
                    200,
                    "<div style='font-family:Segoe UI,sans-serif;max-width:540px;margin:60px auto;"
                    "padding:28px;border-radius:16px;background:#f0fdf4;border:2px solid #16a34a;text-align:center;'>"
                    "<h2 style='color:#15803d;margin-top:0;'>✅ Google Drive Bağlantısı Tamamlandı!</h2>"
                    "<p style='color:#1e293b;font-size:16px;'>Kalıcı <code>token.json</code> başarıyla kaydedildi. "
                    "Artık bu sekmeyi kapatıp <b>Ortak İlmî Kütüphane</b> sekmesine dönebilirsiniz.</p>"
                    "</div>",
                )
            except Exception as exc:
                listener_state["status"] = "error"
                listener_state["error"] = str(exc)
                self._write_html(
                    500,
                    f"<h2 style='color:#dc2626;'>❌ Token Alma Hatası</h2><pre>{exc}</pre>",
                )
            finally:
                threading.Thread(target=self.server.shutdown, daemon=True).start()

        def _write_html(self, status_code: int, body_inner: str) -> None:
            payload = (
                "<!DOCTYPE html><html><head><meta charset='utf-8'>"
                "<title>Ortak İlmî Kütüphane - Google Drive Yetkilendirme</title></head>"
                f"<body>{body_inner}</body></html>"
            ).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    httpd = http.server.HTTPServer(("localhost", 0), _CallbackHandler)
    actual_port = httpd.server_port
    redirect_uri = f"http://localhost:{actual_port}/"

    init_flow = Flow.from_client_config(
        flow_cfg,
        scopes=DRIVE_SCOPES,
        redirect_uri=redirect_uri,
        autogenerate_code_verifier=False,
    )
    auth_url, _ = init_flow.authorization_url(
        access_type="offline",
        prompt="consent",
    )

    listener_state["server"] = httpd
    listener_state["port"] = actual_port
    listener_state["redirect_uri"] = redirect_uri
    listener_state["auth_url"] = auth_url

    bg_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    bg_thread.start()

    setattr(sys, "_ilmi_oauth_bg_listener", listener_state)
    return listener_state


def get_background_oauth_listener_state() -> Optional[Dict[str, Any]]:
    """Arka plandaki yerel OAuth callback dinleyicisinin güncel durumunu döndürür."""
    return getattr(sys, "_ilmi_oauth_bg_listener", None)


def run_oauth_local_server_flow(
    client_config: Dict[str, Any],
    token_save_path: Union[str, Path] = DEFAULT_OAUTH_TOKEN_FILE,
    client_secret_save_path: Optional[Union[str, Path]] = DEFAULT_CLIENT_SECRET_FILE,
    timeout_seconds: int = 180,
) -> Dict[str, Any]:
    """CLI veya senkron kullanım için PKCE'siz (`autogenerate_code_verifier=False`) yerel OAuth akışı."""
    if not OAUTHLIB_AVAILABLE:
        raise RuntimeError("`google-auth-oauthlib` paketi kurulu değil.")

    valid_cfg = validate_oauth_client_config(client_config)
    if client_secret_save_path:
        Path(client_secret_save_path).write_text(
            json.dumps(valid_cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    flow_cfg = (
        valid_cfg if "installed" in valid_cfg else {"installed": valid_cfg["web"]}
    )
    flow = InstalledAppFlow.from_client_config(
        flow_cfg,
        scopes=DRIVE_SCOPES,
        autogenerate_code_verifier=False,
    )
    creds = flow.run_local_server(
        host="localhost",
        port=0,
        access_type="offline",
        prompt="consent",
        open_browser=True,
        timeout_seconds=timeout_seconds,
    )
    token_dict = _preserve_existing_refresh_token(
        json.loads(creds.to_json()), token_save_path
    )
    save_oauth_token_file(token_dict, token_save_path=token_save_path)
    return token_dict


def build_oauth_manual_authorization_url(
    client_config: Dict[str, Any],
    redirect_uri: str = MANUAL_OAUTH_REDIRECT_URI,
) -> Tuple[str, Optional[str], str]:
    """YÖNTEM B: PKCE `code_verifier` OLMADAN (`autogenerate_code_verifier=False`)
    Streamlit oturum yenilemelerinden etkilenmeyen sabit yetkilendirme linki üretir.
    """
    if not OAUTHLIB_AVAILABLE:
        raise RuntimeError("`google-auth-oauthlib` paketi kurulu değil.")

    valid_cfg = validate_oauth_client_config(client_config)
    section = valid_cfg.get("installed") or valid_cfg.get("web") or {}
    configured_redirects = section.get("redirect_uris") or []
    effective_redirect = redirect_uri
    if "web" in valid_cfg and configured_redirects:
        non_bare = [r for r in configured_redirects if r != "http://localhost"]
        if non_bare:
            effective_redirect = non_bare[0]

    flow_cfg = (
        valid_cfg if "installed" in valid_cfg else {"installed": valid_cfg["web"]}
    )
    flow = Flow.from_client_config(
        flow_cfg,
        scopes=DRIVE_SCOPES,
        redirect_uri=effective_redirect,
        autogenerate_code_verifier=False,
    )
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        prompt="consent",
    )
    return auth_url, None, effective_redirect


def exchange_oauth_code_for_token(
    client_config: Dict[str, Any],
    code_or_redirect_url: str,
    redirect_uri: str = MANUAL_OAUTH_REDIRECT_URI,
    code_verifier: Optional[str] = None,
    token_save_path: Union[str, Path] = DEFAULT_OAUTH_TOKEN_FILE,
    client_secret_save_path: Optional[Union[str, Path]] = DEFAULT_CLIENT_SECRET_FILE,
) -> Dict[str, Any]:
    """YÖNTEM B: Yapıştırılan `http://localhost:XXXX/?code=...` URL'sini veya yetki kodunu
    `autogenerate_code_verifier=False` ile `invalid_grant` hatası olmadan `token.json`'a çevirir.
    """
    if not OAUTHLIB_AVAILABLE:
        raise RuntimeError("`google-auth-oauthlib` paketi kurulu değil.")

    raw_input = (code_or_redirect_url or "").strip()
    if not raw_input:
        raise ValueError(
            "Lütfen yetkilendirme kodunu veya tarayıcı adres çubuğundaki tam `http://localhost...` adresini yapıştırın."
        )

    # Eğer tam URL yapıştırıldıysa hem `code` değerini hem de birebir eşleşen `redirect_uri` adresini URL'den çıkar!
    auth_code = raw_input
    effective_redirect = redirect_uri
    if raw_input.startswith(("http://", "https://")) or "code=" in raw_input:
        full_url = (
            raw_input
            if "://" in raw_input
            else f"http://localhost:8085/?{raw_input.lstrip('?')}"
        )
        parsed_url = urllib.parse.urlparse(full_url)
        if raw_input.startswith(("http://", "https://")) and parsed_url.netloc:
            path_part = parsed_url.path if parsed_url.path else "/"
            effective_redirect = f"{parsed_url.scheme}://{parsed_url.netloc}{path_part}"

        qs = urllib.parse.parse_qs(parsed_url.query)
        if "error" in qs:
            raise ValueError(f"Google yetkilendirme hatası döndürdü: {qs['error'][0]}")
        if "code" not in qs or not qs["code"]:
            raise ValueError("Yapıştırılan URL içinde `code=` parametresi bulunamadı.")
        auth_code = qs["code"][0]

    valid_cfg = validate_oauth_client_config(client_config)
    if client_secret_save_path:
        Path(client_secret_save_path).write_text(
            json.dumps(valid_cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    flow_cfg = (
        valid_cfg if "installed" in valid_cfg else {"installed": valid_cfg["web"]}
    )
    flow = Flow.from_client_config(
        flow_cfg,
        scopes=DRIVE_SCOPES,
        redirect_uri=effective_redirect,
        autogenerate_code_verifier=False,
    )
    if code_verifier:
        flow.code_verifier = code_verifier

    try:
        flow.fetch_token(code=auth_code)
    except Exception as exc:
        # Eğer Yöntem A'nın arka plan dinleyicisi aynı tek-kullanımlık kodu 1 sn önce yakalayıp
        # token.json dosyasını zaten kaydettiyse, doğrudan hazır token.json'ı döndür!
        tok_path = Path(token_save_path)
        if "invalid_grant" in str(exc).lower() and tok_path.exists():
            age = time.time() - tok_path.stat().st_mtime
            if age < 120:
                saved = json.loads(tok_path.read_text(encoding="utf-8"))
                if saved.get("refresh_token") or saved.get("token"):
                    return saved
        raise

    creds = flow.credentials
    token_dict = _preserve_existing_refresh_token(
        json.loads(creds.to_json()), token_save_path
    )
    save_oauth_token_file(token_dict, token_save_path=token_save_path)
    return token_dict


class StorageManager:
    """Google Drive v3 (OAuth 2.0 birincil / Service Account ikincil) veya yerel depo yöneticisi."""

    def __init__(
        self,
        service_account_info: Optional[Union[Dict[str, Any], str, Path]] = None,
        root_folder_id: Optional[str] = None,
        local_root: Union[str, Path] = DEFAULT_LOCAL_ROOT,
        default_budget_usd: float = 40.0,
        oauth_token_info: Optional[Union[Dict[str, Any], str, Path]] = None,
        oauth_token_save_path: Optional[Union[str, Path]] = DEFAULT_OAUTH_TOKEN_FILE,
        auth_source: str = "local",
    ) -> None:
        self.local_root = Path(local_root).resolve()
        self.root_folder_id: Optional[str] = extract_drive_folder_id(root_folder_id) or None
        self.oauth_token_save_path: Optional[Path] = (
            Path(oauth_token_save_path) if oauth_token_save_path else None
        )

        self.mode: str = "local"
        self.auth_method: str = "local"  # "oauth2", "service_account" veya "local"
        self.auth_source: str = auth_source
        self.service: Any = None
        self._credentials: Any = None
        self._service_factory: Optional[Callable[[], Any]] = None
        self.connection_error: Optional[str] = None
        self._system_folder_id: Optional[str] = None

        # Çoklu iş parçacığı (ThreadPoolExecutor) güvenliği ve Drive klasör ID önbelleği
        self._auth_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._thread_local = threading.local()
        self._folder_cache: Dict[Tuple[str, str], str] = {}

        self.drive_user_email: Optional[str] = None
        self.drive_user_name: Optional[str] = None
        self.drive_quota_limit_bytes: Optional[int] = None
        self.drive_quota_usage_bytes: Optional[int] = None
        self.drive_root_folder_name: Optional[str] = None

        if self.root_folder_id:
            if oauth_token_info is not None:
                self._init_google_drive_oauth(oauth_token_info, self.root_folder_id)
            elif service_account_info is not None:
                self._init_google_drive_service_account(
                    service_account_info, self.root_folder_id
                )

        if self.mode == "local":
            self.local_root.mkdir(parents=True, exist_ok=True)
            self.root_id = str(self.local_root)
        else:
            self.root_id = self.root_folder_id  # type: ignore[assignment]

        self.ensure_system_files(default_budget_usd=default_budget_usd)

    @property
    def is_drive_connected(self) -> bool:
        return self.mode == "gdrive" and self.service is not None

    def _persist_refreshed_oauth_token(self) -> None:
        """Yenilenen OAuth `access_token` + `refresh_token` bilgisini belleğe ve varsa `token.json` dosyasına yazar."""
        if self.auth_method != "oauth2" or self._credentials is None:
            return
        try:
            new_tok = json.loads(self._credentials.to_json())
            if not new_tok.get("refresh_token") and self._credentials.refresh_token:
                new_tok["refresh_token"] = self._credentials.refresh_token
            if (
                not new_tok.get("refresh_token")
                and self.oauth_token_save_path
                and self.oauth_token_save_path.exists()
            ):
                old_tok = json.loads(
                    self.oauth_token_save_path.read_text(encoding="utf-8")
                )
                if old_tok.get("refresh_token"):
                    new_tok["refresh_token"] = old_tok["refresh_token"]
            if new_tok.get("refresh_token"):
                _MEMORY_OAUTH_TOKEN_CACHE[str(new_tok["refresh_token"])] = new_tok
            if self.oauth_token_save_path:
                save_oauth_token_file(new_tok, self.oauth_token_save_path)
        except Exception:
            pass

    def _ensure_fresh_credentials(self) -> None:
        """7/24 kesintisiz ve çoklu iş parçacığı (8-thread) güvenli OAuth belirteç yenileyici."""
        if self.auth_method != "oauth2" or self._credentials is None:
            return
        if not self._credentials.valid:
            with self._auth_lock:
                if not self._credentials.valid and self._credentials.refresh_token:
                    self._credentials.refresh(GoogleAuthRequest())
                    self._persist_refreshed_oauth_token()

    def _get_thread_service(self) -> Any:
        """`httplib2` iş parçacığı güvenli olmadığı için paralel yüklemede her thread'e özel
        `drive` v3 istemcisi oluşturur ve aynı thread içinde yeniden kullanır.
        """
        if threading.current_thread() is threading.main_thread() and self.service is not None:
            return self.service

        svc = getattr(self._thread_local, "service", None)
        if svc is not None:
            return svc

        if self._service_factory is not None:
            svc = self._service_factory()
            self._thread_local.service = svc
            return svc

        if self._credentials is not None and GOOGLE_API_AVAILABLE:
            self._ensure_fresh_credentials()
            svc = build("drive", "v3", credentials=self._credentials, cache_discovery=False)
            self._thread_local.service = svc
            return svc

        return self.service

    def _verify_drive_folder_and_quota(self, service: Any, root_folder_id: str) -> None:
        """Kök klasör erişimini ve bağlı Google hesabının Drive kota bilgisini doğrular."""
        folder_meta = (
            service.files()
            .get(
                fileId=root_folder_id,
                fields="id, name, mimeType, trashed",
                supportsAllDrives=True,
            )
            .execute()
        )
        if folder_meta.get("trashed"):
            raise ValueError("Belirtilen Google Drive kök klasörü çöp kutusunda.")
        if folder_meta.get("mimeType") != "application/vnd.google-apps.folder":
            raise ValueError("Belirtilen DRIVE_ROOT_FOLDER_ID bir klasöre ait değil.")
        self.drive_root_folder_name = folder_meta.get("name", "")

        try:
            about = (
                service.about()
                .get(fields="user(displayName,emailAddress),storageQuota(limit,usage)")
                .execute()
            )
            user_info = about.get("user") or {}
            quota_info = about.get("storageQuota") or {}
            self.drive_user_email = user_info.get("emailAddress")
            self.drive_user_name = user_info.get("displayName")
            if "limit" in quota_info and quota_info["limit"] is not None:
                self.drive_quota_limit_bytes = int(quota_info["limit"])
            if "usage" in quota_info and quota_info["usage"] is not None:
                self.drive_quota_usage_bytes = int(quota_info["usage"])
        except Exception:
            pass

    def _init_google_drive_oauth(
        self,
        oauth_token_info: Union[Dict[str, Any], str, Path],
        root_folder_id: str,
    ) -> None:
        """Birincil yöntem: OAuth 2.0 `token.json` (`refresh_token`) ile 20 TB kişisel Drive'a bağlanır."""
        if not GOOGLE_API_AVAILABLE:
            self.connection_error = (
                "Google Drive API paketleri (google-api-python-client / google-auth) yüklü değil."
            )
            self.mode = "local"
            return

        try:
            token_dict_resolved: Optional[Dict[str, Any]] = None
            if isinstance(oauth_token_info, Mapping):
                token_dict_resolved = dict(oauth_token_info)
            else:
                tok_str = str(oauth_token_info).strip()
                if tok_str.startswith("{"):
                    token_dict_resolved = json.loads(tok_str, strict=False)
                else:
                    tok_path = Path(tok_str)
                    if not tok_path.exists():
                        raise FileNotFoundError(
                            f"OAuth token dosyası bulunamadı: {tok_path}"
                        )
                    token_dict_resolved = json.loads(
                        tok_path.read_text(encoding="utf-8"), strict=False
                    )

            if not isinstance(token_dict_resolved, dict):
                raise ValueError("Geçersiz OAuth token verisi.")

            ref_tok = str(token_dict_resolved.get("refresh_token") or "")
            if ref_tok and ref_tok in _MEMORY_OAUTH_TOKEN_CACHE:
                token_dict_resolved = _MEMORY_OAUTH_TOKEN_CACHE[ref_tok]

            creds = UserOAuthCredentials.from_authorized_user_info(
                token_dict_resolved, scopes=DRIVE_SCOPES
            )

            self._credentials = creds
            self.auth_method = "oauth2"

            # Süresi dolmuşsa hiç soru sormadan refresh_token ile otomatik yenile
            if not creds.valid:
                if creds.refresh_token:
                    creds.refresh(GoogleAuthRequest())
                    self._persist_refreshed_oauth_token()
                else:
                    raise ValueError(
                        "OAuth `token.json` süresi dolmuş ve içinde `refresh_token` bulunmuyor. "
                        "Lütfen sol menüden tek seferlik 'Google Hesabıyla Drive'ı Bağla' butonuna basın."
                    )

            service = build("drive", "v3", credentials=creds, cache_discovery=False)
            self._verify_drive_folder_and_quota(service, root_folder_id)

            self.service = service
            self.mode = "gdrive"
            self.connection_error = None
        except Exception as exc:
            self.service = None
            self._credentials = None
            self.mode = "local"
            self.auth_method = "local"
            self.connection_error = (
                f"OAuth 2.0 Google Drive bağlantısı kurulamadı (Yerel moda geçildi): {exc}"
            )

    def _init_google_drive_service_account(
        self,
        service_account_info: Union[Dict[str, Any], str, Path],
        root_folder_id: str,
    ) -> None:
        """İkincil yöntem: Kurumsal Shared Drive için Service Account bağlantısı."""
        if not GOOGLE_API_AVAILABLE:
            self.connection_error = (
                "Google Drive API paketleri (google-api-python-client / google-auth) yüklü değil."
            )
            self.mode = "local"
            return

        try:
            if isinstance(service_account_info, dict):
                creds = service_account.Credentials.from_service_account_info(
                    service_account_info, scopes=DRIVE_SCOPES
                )
            else:
                sa_path = Path(service_account_info)
                if not sa_path.exists():
                    raise FileNotFoundError(
                        f"Service account dosyası bulunamadı: {sa_path}"
                    )
                creds = service_account.Credentials.from_service_account_file(
                    str(sa_path), scopes=DRIVE_SCOPES
                )

            self._credentials = creds
            self.auth_method = "service_account"
            service = build("drive", "v3", credentials=creds, cache_discovery=False)
            self._verify_drive_folder_and_quota(service, root_folder_id)

            self.service = service
            self.mode = "gdrive"
            self.connection_error = None
        except Exception as exc:
            self.service = None
            self._credentials = None
            self.mode = "local"
            self.auth_method = "local"
            self.connection_error = (
                f"Google Drive bağlantısı kurulamadı (Yerel moda geçildi): {exc}"
            )

    def ensure_system_files(self, default_budget_usd: float = 40.0) -> None:
        """`sistem_verisi/` klasörünü ve temel JSON dosyalarını otomatik oluşturur."""
        try:
            self._system_folder_id = self.get_or_create_folder(
                SYSTEM_FOLDER_NAME, self.root_id
            )
            if self.find_file(ARCHIVE_INDEX_FILENAME, self._system_folder_id) is None:
                self.write_json(ARCHIVE_INDEX_FILENAME, _default_archive_index())

            if self.find_file(QUOTA_COUNTER_FILENAME, self._system_folder_id) is None:
                self.write_json(
                    QUOTA_COUNTER_FILENAME,
                    _default_quota_data(default_budget_usd=default_budget_usd),
                )
        except Exception as exc:
            # Örneğin 0 kotalı bir Service Account bağlandığında ilk JSON yazımında storageQuotaExceeded verirse
            # uygulamanın çökmesini önle, hatayı kaydet ve yerel moda güvenle düş!
            if self.is_drive_connected:
                err_msg = str(exc)
                if "storageQuotaExceeded" in err_msg:
                    err_msg = (
                        "Service Account depolama kotası 0 byte (`403 storageQuotaExceeded`)! "
                        "20 TB kişisel Drive kotanızı kullanmak için lütfen sol menüden `client_secret.json` "
                        "yükleyip '🔗 Google Hesabıyla Drive'ı Bağla (OAuth 2.0)' yöntemini kullanın."
                    )
                self.connection_error = err_msg
                self.service = None
                self.mode = "local"
                self.auth_method = "local"
                self.local_root.mkdir(parents=True, exist_ok=True)
                self.root_id = str(self.local_root)
                self._system_folder_id = None
                self.ensure_system_files(default_budget_usd=default_budget_usd)
            else:
                raise

    def get_system_folder_id(self) -> str:
        if not self._system_folder_id:
            self._system_folder_id = self.get_or_create_folder(
                SYSTEM_FOLDER_NAME, self.root_id
            )
        return self._system_folder_id

    def preload_century_folders_cache(self) -> Dict[str, str]:
        """Drive ana klasöründeki mevcut tüm asır klasörlerinin ID'lerini TEK BİR API isteğiyle
        bellekteki `_folder_cache` sözlüğüne yükler (her kitapta klasör arama isteğini sıfırlar).
        """
        if not self.is_drive_connected:
            return {}
        top_folders = self.list_files(self.root_id, folders_only=True)
        mapping: Dict[str, str] = {}
        with self._cache_lock:
            for item in top_folders:
                fname = item["name"]
                fid = item["id"]
                self._folder_cache[(self.root_id, fname)] = fid
                mapping[fname] = fid
                if fname == SYSTEM_FOLDER_NAME:
                    self._system_folder_id = fid
        return mapping

    def _create_drive_folder_direct(self, safe_name: str, parent_id: str) -> str:
        """Klasörün henüz var olmadığı kesin bilindiğinde `list` sorgusu atmadan doğrudan oluşturur."""
        self._ensure_fresh_credentials()
        svc = self._get_thread_service()
        metadata = {
            "name": safe_name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        }
        created = self._execute_with_retry(
            lambda: svc.files()
            .create(body=metadata, fields="id, name", supportsAllDrives=True)
            .execute()
        )
        fid = created["id"]
        with self._cache_lock:
            self._folder_cache[(parent_id, safe_name)] = fid
        return fid

    def _execute_with_retry(self, fn: Callable[[], Any], max_attempts: int = 4) -> Any:
        """Paralel yüklemede anlık Drive hız sınırı (429/500/503) olursa üstel geri çekilmeyle tekrar dener."""
        last_exc: Optional[Exception] = None
        for attempt in range(max_attempts):
            try:
                return fn()
            except Exception as exc:
                last_exc = exc
                msg = str(exc)
                if "storageQuotaExceeded" in msg or "invalid_grant" in msg:
                    raise
                if attempt + 1 >= max_attempts:
                    raise
                time.sleep(0.35 * (2 ** attempt))
        if last_exc:
            raise last_exc
        return None

    def get_or_create_folder(
        self, folder_name: str, parent_id: Optional[str] = None
    ) -> str:
        """Belirtilen üst klasör içinde klasörü önce önbellekten (`_folder_cache`) bulur;
        yoksa Drive'dan sorgular veya oluşturup önbelleğe kaydeder.
        """
        target_parent = parent_id or self.root_id
        safe_name = sanitize_filename(folder_name)
        cache_key = (target_parent, safe_name)

        if self.is_drive_connected:
            with self._cache_lock:
                cached_id = self._folder_cache.get(cache_key)
            if cached_id:
                return cached_id

            self._ensure_fresh_credentials()
            svc = self._get_thread_service()
            escaped_name = _escape_drive_query(safe_name)
            escaped_parent = _escape_drive_query(target_parent)
            query = (
                f"name = '{escaped_name}' and '{escaped_parent}' in parents "
                "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
            )
            response = self._execute_with_retry(
                lambda: svc.files()
                .list(
                    q=query,
                    spaces="drive",
                    fields="files(id, name)",
                    pageSize=5,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            files = response.get("files", [])
            if files:
                fid = files[0]["id"]
                with self._cache_lock:
                    self._folder_cache[cache_key] = fid
                return fid

            metadata = {
                "name": safe_name,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [target_parent],
            }
            created = self._execute_with_retry(
                lambda: svc.files()
                .create(body=metadata, fields="id, name", supportsAllDrives=True)
                .execute()
            )
            fid = created["id"]
            with self._cache_lock:
                self._folder_cache[cache_key] = fid
            return fid

        folder_path = Path(target_parent) / safe_name
        folder_path.mkdir(parents=True, exist_ok=True)
        return str(folder_path)

    def find_file(
        self, filename: str, folder_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Belirtilen klasörde tam isimle dosya veya klasör arar."""
        target_parent = folder_id or self.root_id
        safe_name = sanitize_filename(filename)

        if self.is_drive_connected:
            self._ensure_fresh_credentials()
            svc = self._get_thread_service()
            escaped_name = _escape_drive_query(safe_name)
            escaped_parent = _escape_drive_query(target_parent)
            query = (
                f"name = '{escaped_name}' and '{escaped_parent}' in parents "
                "and trashed = false"
            )
            response = self._execute_with_retry(
                lambda: svc.files()
                .list(
                    q=query,
                    spaces="drive",
                    fields="files(id, name, mimeType, size, modifiedTime, webViewLink)",
                    pageSize=5,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            files = response.get("files", [])
            if not files:
                return None
            f = files[0]
            return {
                "id": f["id"],
                "name": f["name"],
                "mimeType": f.get("mimeType", ""),
                "is_folder": f.get("mimeType") == "application/vnd.google-apps.folder",
                "size": int(f.get("size", 0) or 0),
                "modifiedTime": f.get("modifiedTime", ""),
                "webViewLink": f.get("webViewLink", ""),
            }

        target_path = Path(target_parent) / safe_name
        if not target_path.exists():
            return None
        stat = target_path.stat()
        return {
            "id": str(target_path),
            "name": target_path.name,
            "mimeType": (
                "application/vnd.google-apps.folder"
                if target_path.is_dir()
                else "text/plain"
            ),
            "is_folder": target_path.is_dir(),
            "size": 0 if target_path.is_dir() else stat.st_size,
            "modifiedTime": datetime.fromtimestamp(
                stat.st_mtime, tz=timezone.utc
            ).isoformat(),
            "webViewLink": "",
        }

    def upload_bytes_file(
        self,
        filename: str,
        raw_bytes: bytes,
        folder_id: Optional[str] = None,
        mime_type: str = "text/markdown",
        skip_existence_check: bool = False,
        known_existing_file_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Bayt dizisini hedef klasöre yükler. `skip_existence_check=True` veya `known_existing_file_id`
        verildiğinde ekstra `find_file` sorgusu atmadan tek HTTP isteğiyle doğrudan oluşturur/günceller.
        """
        target_parent = folder_id or self.root_id
        safe_name = sanitize_filename(filename)

        if self.is_drive_connected:
            self._ensure_fresh_credentials()
            svc = self._get_thread_service()
            existing_id: Optional[str] = known_existing_file_id
            if not existing_id and not skip_existence_check:
                found = self.find_file(safe_name, target_parent)
                if found and not found.get("is_folder"):
                    existing_id = found["id"]
            try:
                if existing_id:
                    updated = self._execute_with_retry(
                        lambda: svc.files()
                        .update(
                            fileId=existing_id,
                            media_body=MediaIoBaseUpload(
                                io.BytesIO(raw_bytes), mimetype=mime_type, resumable=False
                            ),
                            fields="id, name, mimeType, size, modifiedTime, webViewLink",
                            supportsAllDrives=True,
                        )
                        .execute()
                    )
                    return {
                        "id": updated["id"],
                        "name": updated["name"],
                        "mimeType": updated.get("mimeType", mime_type),
                        "size": int(updated.get("size", len(raw_bytes)) or len(raw_bytes)),
                        "modifiedTime": updated.get("modifiedTime", ""),
                        "webViewLink": updated.get("webViewLink", ""),
                    }

                metadata = {
                    "name": safe_name,
                    "parents": [target_parent],
                    "mimeType": mime_type,
                }
                created = self._execute_with_retry(
                    lambda: svc.files()
                    .create(
                        body=metadata,
                        media_body=MediaIoBaseUpload(
                            io.BytesIO(raw_bytes), mimetype=mime_type, resumable=False
                        ),
                        fields="id, name, mimeType, size, modifiedTime, webViewLink",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
                return {
                    "id": created["id"],
                    "name": created["name"],
                    "mimeType": created.get("mimeType", mime_type),
                    "size": int(created.get("size", len(raw_bytes)) or len(raw_bytes)),
                    "modifiedTime": created.get("modifiedTime", ""),
                    "webViewLink": created.get("webViewLink", ""),
                }
            except Exception as exc:
                if "storageQuotaExceeded" in str(exc):
                    raise RuntimeError(
                        "Google Drive `storageQuotaExceeded` (403) hatası: Service Account'ların kişisel "
                        "hesaplarda depolama kotası 0 byte'tır. Lütfen sol menüden `client_secret.json` "
                        "yükleyip '🔗 Google Hesabıyla Drive'ı Bağla (OAuth 2.0)' ile kurucu üyenin 20 TB "
                        "kotasını etkinleştirin."
                    ) from exc
                raise

        parent_path = Path(target_parent)
        parent_path.mkdir(parents=True, exist_ok=True)
        file_path = parent_path / safe_name
        file_path.write_bytes(raw_bytes)
        stat = file_path.stat()
        return {
            "id": str(file_path),
            "name": file_path.name,
            "mimeType": mime_type,
            "size": stat.st_size,
            "modifiedTime": datetime.fromtimestamp(
                stat.st_mtime, tz=timezone.utc
            ).isoformat(),
            "webViewLink": "",
        }

    def upload_text_file(
        self,
        filename: str,
        content: str,
        folder_id: Optional[str] = None,
        mime_type: str = "text/markdown",
        skip_existence_check: bool = False,
    ) -> Dict[str, Any]:
        """Metin dosyasını hedef klasöre yükler (aynı isimli dosya varsa günceller)."""
        return self.upload_bytes_file(
            filename=filename,
            raw_bytes=content.encode("utf-8"),
            folder_id=folder_id,
            mime_type=mime_type,
            skip_existence_check=skip_existence_check,
        )

    def read_text_file(self, file_id: str) -> str:
        """Verilen ID (veya yerel yol) üzerinden UTF-8 metin dosyasını okur."""
        # Eğer dosya yerel diskte zaten mevcut bir yol ise ağa gitmeden 0 ms'de doğrudan oku
        if file_id and os.path.isfile(file_id):
            return Path(file_id).read_text(encoding="utf-8", errors="replace")

        if self.is_drive_connected:
            self._ensure_fresh_credentials()
            svc = self._get_thread_service()
            request = svc.files().get_media(
                fileId=file_id, supportsAllDrives=True
            )
            buffer = io.BytesIO()
            downloader = MediaIoBaseDownload(buffer, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()
            return buffer.getvalue().decode("utf-8", errors="replace")

        path = Path(file_id)
        if not path.exists():
            raise FileNotFoundError(f"Dosya bulunamadı: {file_id}")
        return path.read_text(encoding="utf-8", errors="replace")

    def _resolve_json_location(
        self, filename: str, folder_id: Optional[str] = None
    ) -> tuple[str, str]:
        normalized = filename.replace("\\", "/").strip("/")
        if "/" in normalized and folder_id is None:
            parts = normalized.split("/")
            current_parent = self.root_id
            for folder_part in parts[:-1]:
                current_parent = self.get_or_create_folder(folder_part, current_parent)
            return current_parent, parts[-1]

        target_folder = folder_id or self.get_system_folder_id()
        return target_folder, normalized

    def read_json(
        self, filename: str, folder_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """JSON dosyasını okur. Varsayılan olarak `sistem_verisi/` klasörünü kullanır."""
        target_folder, target_name = self._resolve_json_location(filename, folder_id)
        file_info = self.find_file(target_name, target_folder)
        if not file_info:
            if target_name == ARCHIVE_INDEX_FILENAME:
                return _default_archive_index()
            if target_name == QUOTA_COUNTER_FILENAME:
                return _default_quota_data()
            return {}

        try:
            raw = self.read_text_file(file_info["id"])
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            if target_name == ARCHIVE_INDEX_FILENAME:
                return _default_archive_index()
            if target_name == QUOTA_COUNTER_FILENAME:
                return _default_quota_data()
            return {}

    def write_json(
        self, filename: str, data: Dict[str, Any], folder_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """JSON verisini hedef klasöre (varsayılan `sistem_verisi/`) yazar."""
        target_folder, target_name = self._resolve_json_location(filename, folder_id)
        serialized = json.dumps(data, ensure_ascii=False, indent=2)
        return self.upload_text_file(
            filename=target_name,
            content=serialized,
            folder_id=target_folder,
            mime_type="application/json",
        )

    def list_files(
        self,
        folder_id: Optional[str] = None,
        folders_only: bool = False,
        files_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """Belirtilen klasörün içeriğini listeler."""
        target_parent = folder_id or self.root_id
        results: List[Dict[str, Any]] = []

        if self.is_drive_connected:
            self._ensure_fresh_credentials()
            svc = self._get_thread_service()
            escaped_parent = _escape_drive_query(target_parent)
            query = f"'{escaped_parent}' in parents and trashed = false"
            if folders_only:
                query += " and mimeType = 'application/vnd.google-apps.folder'"
            elif files_only:
                query += " and mimeType != 'application/vnd.google-apps.folder'"

            page_token: Optional[str] = None
            while True:
                response = self._execute_with_retry(
                    lambda: svc.files()
                    .list(
                        q=query,
                        spaces="drive",
                        fields=(
                            "nextPageToken, "
                            "files(id, name, mimeType, size, modifiedTime, webViewLink)"
                        ),
                        pageSize=1000,
                        orderBy="folder,name",
                        pageToken=page_token,
                        supportsAllDrives=True,
                        includeItemsFromAllDrives=True,
                    )
                    .execute()
                )
                for f in response.get("files", []):
                    is_dir = f.get("mimeType") == "application/vnd.google-apps.folder"
                    results.append(
                        {
                            "id": f["id"],
                            "name": f["name"],
                            "mimeType": f.get("mimeType", ""),
                            "is_folder": is_dir,
                            "size": int(f.get("size", 0) or 0),
                            "modifiedTime": f.get("modifiedTime", ""),
                            "webViewLink": f.get("webViewLink", ""),
                        }
                    )
                page_token = response.get("nextPageToken")
                if not page_token:
                    break
            return results

        parent_path = Path(target_parent)
        if not parent_path.exists() or not parent_path.is_dir():
            return []

        entries = sorted(
            parent_path.iterdir(),
            key=lambda p: (not p.is_dir(), p.name.lower()),
        )
        for entry in entries:
            is_dir = entry.is_dir()
            if folders_only and not is_dir:
                continue
            if files_only and is_dir:
                continue
            stat = entry.stat()
            mime = (
                "application/vnd.google-apps.folder"
                if is_dir
                else (
                    "application/json"
                    if entry.suffix.lower() == ".json"
                    else "text/markdown"
                )
            )
            results.append(
                {
                    "id": str(entry),
                    "name": entry.name,
                    "mimeType": mime,
                    "is_folder": is_dir,
                    "size": 0 if is_dir else stat.st_size,
                    "modifiedTime": datetime.fromtimestamp(
                        stat.st_mtime, tz=timezone.utc
                    ).isoformat(),
                    "webViewLink": "",
                }
            )
        return results

    def clear_folder_cache(self) -> None:
        """Klasör/ID önbelleğini temizler (taşıma/silme sonrası taze sorgu için)."""
        with self._cache_lock:
            self._folder_cache.clear()

    def move_item(self, item_id: str, new_parent_id: str) -> Dict[str, Any]:
        """Dosya veya klasörü yeni bir üst klasöre taşır."""
        if self.is_drive_connected:
            self._ensure_fresh_credentials()
            svc = self._get_thread_service()
            old_parents = self._execute_with_retry(
                lambda: svc.files()
                .get(
                    fileId=item_id,
                    fields="id, name, parents",
                    supportsAllDrives=True,
                )
                .execute()
            ).get("parents") or []
            moved = self._execute_with_retry(
                lambda: svc.files()
                .update(
                    fileId=item_id,
                    addParents=new_parent_id,
                    removeParents=",".join(str(p) for p in old_parents),
                    fields="id, name, parents",
                    supportsAllDrives=True,
                )
                .execute()
            )
            return {"id": moved.get("id", item_id), "name": moved.get("name", "")}

        source = Path(item_id)
        target_dir = Path(new_parent_id)
        if not source.exists():
            raise FileNotFoundError(f"Taşınacak öğe bulunamadı: {source}")
        target_dir.mkdir(parents=True, exist_ok=True)
        destination = target_dir / source.name
        if destination.exists():
            if source.is_dir() and destination.is_dir():
                # Hedef klasör varsa içeriğini birleştir, kaynağı sonra sil.
                for child in list(source.iterdir()):
                    child_target = destination / child.name
                    if child_target.exists():
                        if child.is_dir() and child_target.is_dir():
                            for sub in list(child.iterdir()):
                                shutil.move(str(sub), str(child_target / sub.name))
                            child.rmdir()
                        else:
                            continue
                    else:
                        shutil.move(str(child), str(child_target))
                source.rmdir()
            else:
                raise FileExistsError(f"Hedefte aynı adlı öğe var: {destination}")
        else:
            shutil.move(str(source), str(destination))
        return {"id": str(destination), "name": destination.name}

    def rename_item(self, item_id: str, new_name: str) -> Dict[str, Any]:
        """Dosya/klasörü yeniden adlandırır (yerel modda yol da taşınır)."""
        safe_name = sanitize_filename(new_name)
        if self.is_drive_connected:
            self._ensure_fresh_credentials()
            svc = self._get_thread_service()
            updated = self._execute_with_retry(
                lambda: svc.files()
                .update(
                    fileId=item_id,
                    body={"name": safe_name},
                    fields="id, name",
                    supportsAllDrives=True,
                )
                .execute()
            )
            return {"id": updated.get("id", item_id), "name": updated.get("name", safe_name)}

        source = Path(item_id)
        if not source.exists():
            raise FileNotFoundError(f"Yeniden adlandırılacak öğe bulunamadı: {source}")
        destination = source.with_name(safe_name)
        source.rename(destination)
        return {"id": str(destination), "name": destination.name}

    def delete_item(self, item_id: str) -> bool:
        """Dosya/klasörü siler. Drive modunda `trashed=True` ile geri dönüşüme taşır."""
        if self.is_drive_connected:
            self._ensure_fresh_credentials()
            svc = self._get_thread_service()
            self._execute_with_retry(
                lambda: svc.files()
                .update(
                    fileId=item_id,
                    body={"trashed": True},
                    fields="id, trashed",
                    supportsAllDrives=True,
                )
                .execute()
            )
            return True

        target = Path(item_id)
        if not target.exists():
            return False
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        else:
            target.unlink(missing_ok=True)
        return True

    def delete_folder_if_empty(self, folder_id: str) -> bool:
        """Klasör tamamen boşsa siler; içinde öğe varsa dokunmaz."""
        try:
            children = self.list_files(folder_id)
        except Exception:
            return False
        if children:
            return False
        return self.delete_item(folder_id)

    def _get_sync_ledger_path(self) -> Path:
        sys_dir = self.local_root / SYSTEM_FOLDER_NAME
        sys_dir.mkdir(parents=True, exist_ok=True)
        return sys_dir / DRIVE_SYNC_LEDGER_FILENAME

    def _load_sync_ledger(self) -> Dict[str, Any]:
        ledger_path = self._get_sync_ledger_path()
        default_ledger: Dict[str, Any] = {
            "drive_root_id": self.root_id,
            "folders": {},
            "files": {},
        }
        if not ledger_path.exists():
            return default_ledger
        try:
            data = json.loads(ledger_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("drive_root_id") != self.root_id:
                return default_ledger
            if not isinstance(data.get("folders"), dict):
                data["folders"] = {}
            if not isinstance(data.get("files"), dict):
                data["files"] = {}
            return data
        except Exception:
            return default_ledger

    def _save_sync_ledger(self, ledger: Dict[str, Any]) -> None:
        ledger["drive_root_id"] = self.root_id
        ledger["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._get_sync_ledger_path().write_text(
            json.dumps(ledger, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get_unsynced_local_stats(self) -> Dict[str, int]:
        """Yerel `Ortak_Ilmi_Kutuphane/` klasöründe Drive'a henüz yüklenmemiş dosya ve kitap sayısını hızlıca hesaplar."""
        if not self.local_root.exists():
            return {"pending_files": 0, "synced_files": 0, "total_local_files": 0, "pending_books": 0}

        ledger = self._load_sync_ledger()
        synced_map: Dict[str, Any] = ledger.get("files", {})
        pending_files = 0
        synced_files = 0
        pending_book_items: set[str] = set()

        for root_str, dirs, files in os.walk(self.local_root):
            rel_dir = os.path.relpath(root_str, self.local_root).replace("\\", "/")
            if rel_dir == ".":
                dirs[:] = [d for d in dirs if d != SYSTEM_FOLDER_NAME]
                continue
            parts = rel_dir.split("/")
            if parts[0] == SYSTEM_FOLDER_NAME:
                continue
            for fn in files:
                fpath = os.path.join(root_str, fn)
                try:
                    st_info = os.stat(fpath)
                except OSError:
                    continue
                rel_file = f"{rel_dir}/{fn}"
                rec = synced_map.get(rel_file)
                if (
                    isinstance(rec, dict)
                    and rec.get("size") == st_info.st_size
                    and rec.get("mtime_ns") == st_info.st_mtime_ns
                    and rec.get("drive_id")
                ):
                    synced_files += 1
                else:
                    pending_files += 1
                    if len(parts) == 1 and fn.lower().endswith(".md"):
                        pending_book_items.add(rel_file)
                    elif len(parts) >= 3:
                        pending_book_items.add(f"{parts[0]}/{parts[1]}/{parts[2]}")
                    elif len(parts) == 2:
                        pending_book_items.add(f"{parts[0]}/{parts[1]}")

        return {
            "pending_files": pending_files,
            "synced_files": synced_files,
            "total_local_files": pending_files + synced_files,
            "pending_books": len(pending_book_items),
        }

    def sync_local_library_to_drive(
        self,
        max_workers: int = 8,
        progress_callback: Optional[Callable[[int, int, str], None]] = None,
    ) -> Dict[str, Any]:
        """Yerel `Ortak_Ilmi_Kutuphane/` arşivini Google Drive'a 8 paralel iş parçacığıyla
        (`ThreadPoolExecutor(max_workers=8)`) ve klasör ID önbelleğiyle yüksek hızda senkronize eder.

        Mimari:
        1. Drive'daki asır klasörlerinin ID'lerini TEK BİR sorguyla önbelleğe (`_folder_cache`) alır.
        2. Mevcut asır klasörlerinin altındaki kitap klasörlerini topluca (`pageSize=1000`) önbelleğe alır;
           her kitap için ayrı ayrı klasör arama isteği atmaz!
        3. Eksik kitap ve `LLM_Bolumleri` klasörlerini paralel oluşturur.
        4. Değişmemiş/önceden yüklenmiş dosyaları yerel senkron kaydından (`drive_senkron_kaydi.json`)
           0 ms'de atlar; yalnızca yeni/güncellenmiş dosyaları 8 paralel kanaldan yükler.
        5. Yükleme bittiğinde `arsiv_indeksi.json` dosyasını Drive ID'leriyle birleştirip TEK SEFERDE günceller.
        """
        if not self.is_drive_connected:
            raise RuntimeError(
                "Google Drive bağlı değil. Lütfen önce sol menüden OAuth 2.0 ile Google Drive bağlantısını etkinleştirin."
            )

        t_start = time.perf_counter()
        self.local_root.mkdir(parents=True, exist_ok=True)
        workers = max(1, int(max_workers or 8))

        ledger = self._load_sync_ledger()
        folder_rel_to_id: Dict[str, str] = dict(ledger.get("folders", {}))
        synced_files_map: Dict[str, Dict[str, Any]] = dict(ledger.get("files", {}))

        # Önceki oturumdan bilinen klasör ID'lerini bellekteki `_folder_cache` sözlüğüne yükle
        with self._cache_lock:
            for rel_folder, fid in folder_rel_to_id.items():
                if "/" not in rel_folder and fid:
                    self._folder_cache[(self.root_id, rel_folder)] = fid
                elif "/" in rel_folder and fid:
                    parent_rel, child_name = rel_folder.rsplit("/", 1)
                    parent_fid = folder_rel_to_id.get(parent_rel)
                    if parent_fid:
                        self._folder_cache[(parent_fid, child_name)] = fid

        # 1. Yerel `Ortak_Ilmi_Kutuphane/` dizinini tara ve yalnızca yeni/değişmiş dosyaları seç
        pending_uploads: List[Dict[str, Any]] = []
        skipped_count = 0
        total_local_files = 0
        needed_centuries: set[str] = set()
        needed_rel_folders: set[str] = set()

        for root_str, dirs, files in os.walk(self.local_root):
            rel_dir = os.path.relpath(root_str, self.local_root).replace("\\", "/")
            if rel_dir == ".":
                dirs[:] = sorted(d for d in dirs if d != SYSTEM_FOLDER_NAME)
                continue
            parts = rel_dir.split("/")
            if parts[0] == SYSTEM_FOLDER_NAME:
                continue

            for fn in sorted(files):
                local_fpath = Path(root_str) / fn
                try:
                    st_info = local_fpath.stat()
                except OSError:
                    continue
                total_local_files += 1
                rel_file = f"{rel_dir}/{fn}"
                rec = synced_files_map.get(rel_file)
                if (
                    isinstance(rec, dict)
                    and rec.get("size") == st_info.st_size
                    and rec.get("mtime_ns") == st_info.st_mtime_ns
                    and rec.get("drive_id")
                ):
                    skipped_count += 1
                    continue

                needed_centuries.add(parts[0])
                # Üstten alta tüm ara klasör yollarını kaydet (asır, kitap, LLM_Bolumleri vb.)
                acc = parts[0]
                needed_rel_folders.add(acc)
                for sub_p in parts[1:]:
                    acc = f"{acc}/{sub_p}"
                    needed_rel_folders.add(acc)

                mime = (
                    "application/json"
                    if fn.lower().endswith(".json")
                    else "text/markdown"
                )
                pending_uploads.append(
                    {
                        "local_path": local_fpath,
                        "rel_file": rel_file,
                        "rel_dir": rel_dir,
                        "filename": fn,
                        "size": st_info.st_size,
                        "mtime_ns": st_info.st_mtime_ns,
                        "mime_type": mime,
                    }
                )

        # 2. Drive'daki mevcut asır klasörlerini TEK BİR sorguyla önbelleğe çek!
        existing_centuries_map = self.preload_century_folders_cache()
        for c_name, c_id in existing_centuries_map.items():
            folder_rel_to_id[c_name] = c_id

        newly_created_folder_ids: set[str] = set()
        prelisted_folder_ids: set[str] = set()
        existing_file_id_cache: Dict[Tuple[str, str], str] = {}
        created_folders_count = 0

        # Eksik asır klasörlerini oluştur; mevcut asır klasörlerinin içindeki tüm `.md` dosyaları ve alt klasörleri TEK SEFERDE önbelleğe al!
        for c_name in sorted(needed_centuries):
            if c_name in existing_centuries_map:
                c_id = existing_centuries_map[c_name]
                folder_rel_to_id[c_name] = c_id
                existing_children = self.list_files(c_id)
                prelisted_folder_ids.add(c_id)
                with self._cache_lock:
                    for item in existing_children:
                        item_name = item["name"]
                        item_id = item["id"]
                        if item.get("is_folder"):
                            self._folder_cache[(c_id, item_name)] = item_id
                            folder_rel_to_id[f"{c_name}/{item_name}"] = item_id
                        else:
                            existing_file_id_cache[(c_id, item_name)] = item_id
            else:
                safe_c = sanitize_filename(c_name)
                c_id = self._create_drive_folder_direct(safe_c, self.root_id)
                folder_rel_to_id[c_name] = c_id
                newly_created_folder_ids.add(c_id)
                prelisted_folder_ids.add(c_id)
                created_folders_count += 1

        # 3. Eksik alt klasörleri (seviye 2: kitap klasörleri, seviye 3+: LLM_Bolumleri) derinlik sırasıyla paralel oluştur
        folders_by_depth: Dict[int, List[str]] = {}
        for rel_f in needed_rel_folders:
            depth = rel_f.count("/") + 1
            if depth >= 2:
                folders_by_depth.setdefault(depth, []).append(rel_f)

        folder_lock = threading.Lock()
        for depth in sorted(folders_by_depth.keys()):
            missing_at_depth = [
                rf for rf in sorted(folders_by_depth[depth]) if rf not in folder_rel_to_id
            ]
            if not missing_at_depth:
                continue

            def _ensure_subfolder_worker(rel_folder_path: str) -> Tuple[str, str, bool]:
                parent_rel, raw_leaf = rel_folder_path.rsplit("/", 1)
                with folder_lock:
                    parent_id = folder_rel_to_id[parent_rel]
                    parent_is_brand_new = parent_id in newly_created_folder_ids
                safe_leaf = sanitize_filename(raw_leaf)
                if parent_is_brand_new:
                    fid = self._create_drive_folder_direct(safe_leaf, parent_id)
                    return rel_folder_path, fid, True
                with self._cache_lock:
                    pre_cached = self._folder_cache.get((parent_id, safe_leaf))
                if pre_cached:
                    return rel_folder_path, pre_cached, False
                fid = self.get_or_create_folder(safe_leaf, parent_id)
                return rel_folder_path, fid, False

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as f_pool:
                f_futures = [
                    f_pool.submit(_ensure_subfolder_worker, rf)
                    for rf in missing_at_depth
                ]
                for fut in concurrent.futures.as_completed(f_futures):
                    rf_done, fid_done, is_new = fut.result()
                    with folder_lock:
                        folder_rel_to_id[rf_done] = fid_done
                        if is_new:
                            newly_created_folder_ids.add(fid_done)
                            created_folders_count += 1

        # 4. Dosyaları 8 paralel iş parçacığıyla (`ThreadPoolExecutor(max_workers=8)`) Drive'a yükle!
        total_to_upload = len(pending_uploads)
        uploaded_count = 0
        errors: List[str] = []
        counter_lock = threading.Lock()

        if total_to_upload > 0:
            def _upload_file_worker(item: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
                parent_fid = folder_rel_to_id[item["rel_dir"]]
                safe_fn = sanitize_filename(item["filename"])
                known_fid = existing_file_id_cache.get((parent_fid, safe_fn))
                skip_check = (
                    (parent_fid in newly_created_folder_ids)
                    or (parent_fid in prelisted_folder_ids and known_fid is None)
                )
                raw_bytes = item["local_path"].read_bytes()
                res = self.upload_bytes_file(
                    filename=item["filename"],
                    raw_bytes=raw_bytes,
                    folder_id=parent_fid,
                    mime_type=item["mime_type"],
                    skip_existence_check=skip_check,
                    known_existing_file_id=known_fid,
                )
                return item, res

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(_upload_file_worker, item): item
                    for item in pending_uploads
                }
                for fut in concurrent.futures.as_completed(future_map):
                    src_item = future_map[fut]
                    try:
                        done_item, up_res = fut.result()
                        with counter_lock:
                            uploaded_count += 1
                            cur_done = uploaded_count
                            synced_files_map[done_item["rel_file"]] = {
                                "size": done_item["size"],
                                "mtime_ns": done_item["mtime_ns"],
                                "drive_id": up_res["id"],
                            }
                        if progress_callback and (
                            total_to_upload <= 25
                            or cur_done == 1
                            or cur_done % 5 == 0
                            or cur_done == total_to_upload
                        ):
                            progress_callback(
                                cur_done,
                                total_to_upload,
                                done_item["rel_file"],
                            )
                    except Exception as exc:
                        with counter_lock:
                            errors.append(f"{src_item['rel_file']}: {exc}")

        # 5. Senkron kaydını kaydet ve `arsiv_indeksi.json` dosyasını Drive ID'leriyle TEK SEFERDE güncelle!
        ledger["folders"] = folder_rel_to_id
        ledger["files"] = synced_files_map
        self._save_sync_ledger(ledger)

        index_synced = False
        local_index_path = self.local_root / SYSTEM_FOLDER_NAME / ARCHIVE_INDEX_FILENAME
        if local_index_path.exists():
            try:
                local_idx = json.loads(local_index_path.read_text(encoding="utf-8"))
                drive_idx = self.read_json(ARCHIVE_INDEX_FILENAME)

                # Yerel indeksteki 4 katmanlı (`Asır/Müellif/Kitap/المجلد 01.md`) ve eski yolları gerçek Drive ID'leriyle eşleştir
                def _book_unique_key(bk: Dict[str, Any]) -> str:
                    c_d = bk.get("asir_klasoru", "")
                    m_d = bk.get("muellif_klasoru", "")
                    b_d = bk.get("kitap_klasoru", "")
                    if m_d and b_d:
                        return f"{c_d}/{m_d}/{b_d}"
                    vols = bk.get("ciltler", [])
                    first_fn = ""
                    if vols:
                        first_fn = vols[0].get("dosya_adi") or vols[0].get("tam_dosya_adi") or ""
                    return f"{c_d}/{b_d or first_fn or bk.get('kitap_adi', '')}"

                merged_books_by_key: Dict[str, Dict[str, Any]] = {}
                for d_book in drive_idx.get("kitaplar", []):
                    merged_books_by_key[_book_unique_key(d_book)] = d_book

                for l_book in local_idx.get("kitaplar", []):
                    c_dir = l_book.get("asir_klasoru", "")
                    m_dir = l_book.get("muellif_klasoru", "")
                    b_dir = l_book.get("kitap_klasoru", "")
                    drive_book = copy.deepcopy(l_book)
                    if c_dir in folder_rel_to_id:
                        drive_book["asir_klasoru_id"] = folder_rel_to_id[c_dir]
                    if m_dir and f"{c_dir}/{m_dir}" in folder_rel_to_id:
                        drive_book["muellif_klasoru_id"] = folder_rel_to_id[f"{c_dir}/{m_dir}"]
                    if m_dir and b_dir and f"{c_dir}/{m_dir}/{b_dir}" in folder_rel_to_id:
                        drive_book["kitap_klasoru_id"] = folder_rel_to_id[f"{c_dir}/{m_dir}/{b_dir}"]
                    elif b_dir and f"{c_dir}/{b_dir}" in folder_rel_to_id:
                        drive_book["kitap_klasoru_id"] = folder_rel_to_id[f"{c_dir}/{b_dir}"]

                    for vol in drive_book.get("ciltler", []):
                        md_name = vol.get("dosya_adi") or vol.get("tam_dosya_adi") or ""
                        four_layer_rel = (
                            f"{c_dir}/{m_dir}/{b_dir}/{md_name}"
                            if (c_dir and m_dir and b_dir and md_name)
                            else ""
                        )
                        nested_rel = f"{c_dir}/{b_dir}/{md_name}" if (b_dir and md_name) else ""
                        direct_rel = f"{c_dir}/{md_name}" if md_name else ""
                        for cand_rel in (four_layer_rel, nested_rel, direct_rel):
                            if cand_rel and cand_rel in synced_files_map:
                                drv_fid = synced_files_map[cand_rel]["drive_id"]
                                vol["dosya_id"] = drv_fid
                                vol["tam_dosya_id"] = drv_fid
                                vol["goreli_yol"] = cand_rel
                                break

                    merged_books_by_key[_book_unique_key(drive_book)] = drive_book

                final_books = list(merged_books_by_key.values())
                final_books.sort(
                    key=lambda b: (
                        int(b.get("hicri_asir", 99) or 99)
                        if int(b.get("hicri_asir", 0) or 0) > 0
                        else 999,
                        str(b.get("kitap_adi_turkce") or b.get("kitap_adi", "")).lower(),
                    )
                )
                merged_payload = {
                    "surum": "1.0",
                    "guncelleme_tarihi": datetime.now(timezone.utc).isoformat(),
                    "kitaplar": final_books,
                }
                self.write_json(ARCHIVE_INDEX_FILENAME, merged_payload)
                index_synced = True
            except Exception as exc:
                errors.append(f"{ARCHIVE_INDEX_FILENAME}: {exc}")

        elapsed = max(0.001, time.perf_counter() - t_start)
        return {
            "ok": len(errors) == 0,
            "uploaded_files": uploaded_count,
            "skipped_files": skipped_count,
            "total_local_files": total_local_files,
            "pending_before_sync": total_to_upload,
            "created_folders": created_folders_count,
            "cached_folders_total": len(folder_rel_to_id),
            "index_synced": index_synced,
            "max_workers": workers,
            "elapsed_sec": round(elapsed, 2),
            "files_per_sec": round(uploaded_count / elapsed, 1) if uploaded_count else 0.0,
            "errors": errors,
        }

    def get_last_sync_timestamp(self) -> str:
        """Son Drive senkronizasyonu veya indeks güncelleme zamanını ISO formatında döndürür."""
        ledger_path = self.local_root / SYSTEM_FOLDER_NAME / DRIVE_SYNC_LEDGER_FILENAME
        if ledger_path.exists():
            try:
                data = json.loads(ledger_path.read_text(encoding="utf-8"))
                if data.get("updated_at"):
                    return str(data["updated_at"])
            except Exception:
                pass
        return ""

    def get_storage_summary(self) -> Dict[str, Any]:
        """Arayüzde göstermek için depo bağlantı ve kota durumunu döndürür."""
        return {
            "mode": self.mode,
            "auth_method": self.auth_method,
            "auth_source": self.auth_source,
            "is_drive_connected": self.is_drive_connected,
            "root_id": self.root_id,
            "root_folder_name": self.drive_root_folder_name,
            "drive_user_email": self.drive_user_email,
            "drive_user_name": self.drive_user_name,
            "drive_quota_limit_human": format_bytes_human(self.drive_quota_limit_bytes),
            "drive_quota_usage_human": format_bytes_human(self.drive_quota_usage_bytes),
            "local_root": str(self.local_root),
            "connection_error": self.connection_error,
        }


def load_storage_manager_from_env(
    service_account_dict: Optional[Dict[str, Any]] = None,
    drive_root_folder_id: Optional[str] = None,
    default_budget_usd: float = 40.0,
    oauth_token_dict: Optional[Dict[str, Any]] = None,
    oauth_token_file: Optional[Union[str, Path]] = None,
    settings_file: Union[str, Path] = DEFAULT_SETTINGS_FILE,
) -> StorageManager:
    """Kalıcı `ayarlar.json` + yerel `token.json` (veya bulutta `st.secrets`) üzerinden
    sayfa yenilendiğinde (`F5`) veya uygulama yeniden başlatıldığında Google Drive
    bağlantısını hiç kod/ID sormadan doğrudan hazır getirir.
    """
    saved_settings = load_persistent_settings(
        settings_path=settings_file, default_budget_usd=default_budget_usd
    )
    explicit_root = extract_drive_folder_id(drive_root_folder_id)
    root_id = (
        explicit_root
        or extract_drive_folder_id(saved_settings.get("drive_root_folder_id"))
        or resolve_cloud_drive_folder_id()
    )
    effective_budget = float(
        saved_settings.get("aylik_butce_usd", default_budget_usd)
    )

    token_path = Path(
        oauth_token_file
        or os.getenv("GOOGLE_OAUTH_TOKEN_FILE", DEFAULT_OAUTH_TOKEN_FILE)
    )
    oauth_source: Optional[Union[Dict[str, Any], str, Path]] = None
    auth_source = "local"
    save_path: Optional[Path] = None

    if oauth_token_dict is not None:
        oauth_source = oauth_token_dict
        auth_source = "session"
        save_path = token_path if token_path.exists() else None
    elif token_path.exists():
        oauth_source = token_path
        auth_source = "local_file"
        save_path = token_path
    else:
        cloud_token, cloud_src = resolve_cloud_oauth_token()
        if cloud_token is not None:
            oauth_source = cloud_token
            auth_source = cloud_src or "st_secrets"
            save_path = None

    sa_source: Optional[Union[Dict[str, Any], str, Path]] = service_account_dict
    if oauth_source is None and sa_source is None:
        env_sa_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json")
        if env_sa_path and Path(env_sa_path).exists():
            sa_source = Path(env_sa_path)
            auth_source = "service_account"

    return StorageManager(
        service_account_info=sa_source,
        root_folder_id=root_id or None,
        local_root=os.getenv("LOCAL_LIBRARY_ROOT", DEFAULT_LOCAL_ROOT),
        default_budget_usd=effective_budget,
        oauth_token_info=oauth_source,
        oauth_token_save_path=save_path,
        auth_source=auth_source,
    )
