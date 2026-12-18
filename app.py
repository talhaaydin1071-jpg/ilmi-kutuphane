"""İlmî Dijital Arşiv ve Dönüştürme Merkezi — Ana Kurumsal Streamlit Uygulaması.

Mimari Özellikler:
- Kurumsal renk paleti: Açık parşömen arka plan (`#F8F9FA`), ince kenarlıklı beyaz kartlar (`#FFFFFF`),
  derin lacivert (`#1B365D`) ve klasik altın/kehribar (`#B48A3E`) vurgu tonları.
- Arapça ve Urduca başlık/önizleme metinleri için `Amiri` ve `Noto Naskh Arabic` RTL (`dir="rtl"`) tipografisi.
- Üst kısımda `st.columns([2, 1])` yerleşimiyle:
  * Solda kurumsal başlık şeridi ve durum rozetleri (`🟢 Drive Bağlı`, `⚡ 0 Kota Yerel Motor`, `📚 Toplam Eser`)
  * Sağda 4 metrikli + `st.progress` çubuklu **"💳 Aylık Cloud Kredisi & OCR Maliyet Takibi"** kartı (`kullanim_kotasi.json`).
- Girilen tüm ayarların (`Gemini API Anahtarı`, `Google Drive Ana Klasör ID`, `Aylık Bütçe`) `ayarlar.json`
  dosyasına otomatik kaydedilmesi ve `F5` / yeniden başlatmada `token.json` ile birlikte otomatik yüklenmesi.
- Her eserin parçalanmadan, doğrudan ilgili Hicrî asır klasörü içine tek bir standart Markdown (`Kitap_Adi.md`)
  dosyası olarak kaydedilmesi.
"""

from __future__ import annotations

import hmac
import html
import importlib
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import streamlit as st
from dotenv import load_dotenv

# Alt modüller diskte güncellendiğinde Streamlit'in sys.modules önbelleğini otomatik tazele
_MODULE_ORDER = (
    "modules.arabic_utils",
    "modules.gdrive_manager",
    "modules.storage_manager",
    "modules.quota_guard",
    "modules.drive_lookup",
    "modules.smart_converter",
    "modules.metadata_verifier",
    "modules.evren_credit",
    "modules.llm_formatter",
    "modules.mukabele_ui",
    "modules.century_archiver",
    "modules.archive_maintenance",
)
_MTIME_CACHE: Dict[str, int] = getattr(sys, "_ilmi_kutuphane_mtimes", {})
for _mod_name in _MODULE_ORDER:
    _mod = sys.modules.get(_mod_name)
    _mod_file = getattr(_mod, "__file__", None) if _mod is not None else None
    if _mod is not None and _mod_file and os.path.exists(_mod_file):
        _cur_mtime = os.stat(_mod_file).st_mtime_ns
        _prev_mtime = _MTIME_CACHE.get(_mod_name)
        if _prev_mtime is not None and _cur_mtime != _prev_mtime:
            importlib.reload(_mod)
        _MTIME_CACHE[_mod_name] = _cur_mtime
setattr(sys, "_ilmi_kutuphane_mtimes", _MTIME_CACHE)

from modules.century_archiver import (
    UNKNOWN_CENTURY_FOLDER,
    CenturyArchiver,
    extract_metadata_from_content_regex,
    run_batch_convert_and_archive,
)
from modules.archive_maintenance import DriveArchiveMerger
from modules.drive_lookup import DriveLookup
from modules.llm_formatter import (
    build_bilingual_title_prefix,
    default_arabic_volume_name,
)
from modules.mukabele_ui import render_mukabele_screen
from modules.evren_credit import EvrenCreditTracker
from modules.metadata_verifier import verify_book_metadata_with_ai
from modules.quota_guard import DEFAULT_MONTHLY_BUDGET_USD, QuotaGuard
from modules.smart_converter import (
    BASEER_DEFAULT_MODEL,
    BASEER_DEFAULT_WORKERS,
    CLOUD_TURBO_OCR_MODEL,
    CLOUD_TURBO_DESCRIPTION,
    EVREN_DEFAULT_MODEL,
    EVREN_DEFAULT_WORKERS,
    EVREN_OCR_MODELS,
    GEMINI_FAST_OCR_MODEL,
    GEMINI_OCR_MODEL,
    GEMINI_OCR_MODELS,
    SmartConverter,
    analyze_pdf,
    detect_word_format,
    mask_api_key,
    natural_sort_key,
    parse_api_key_list,
    test_baseer_connection,
)
from modules.storage_manager import (
    DEFAULT_CLIENT_SECRET_FILE,
    DEFAULT_LOCAL_ROOT,
    DEFAULT_OAUTH_TOKEN_FILE,
    DEFAULT_SETTINGS_FILE,
    DRIVE_SYNC_LEDGER_FILENAME,
    SYSTEM_FOLDER_NAME,
    StorageManager,
    build_oauth_manual_authorization_url,
    exchange_oauth_code_for_token,
    extract_drive_folder_id,
    get_background_oauth_listener_state,
    load_persistent_settings,
    load_storage_manager_from_env,
    resolve_app_password,
    resolve_cloud_oauth_token,
    save_oauth_token_file,
    save_persistent_settings,
    start_background_oauth_listener,
    validate_oauth_client_config,
)

load_dotenv()

SUPPORTED_UPLOAD_TYPES = ["pdf", "docx", "doc", "epub", "htm", "html", "txt", "zip"]
CATALOG_PAGE_SIZE = 18

st.set_page_config(
    page_title="İlmî Dijital Arşiv ve Dönüştürme Merkezi",
    page_icon="🏛️",
    layout="wide",
    initial_sidebar_state="expanded",
)

# _APP_AUTH_GATE_START_
def _init_gate_and_ocr_tier():
    import hmac, os as _os, streamlit as _st
    expected = str(_st.secrets.get("APP_PASSWORD", "")).strip()
    if expected and not _st.session_state.get("_app_authed"):
        _st.markdown("### 🔒 İlmi Kütüphane Giriş")
        pwd = _st.text_input("Site Giriş Şifresi", type="password", placeholder="Şifreyi yazıp Enter'a basın...")
        if pwd:
            if hmac.compare_digest(pwd.strip(), expected):
                _st.session_state["_app_authed"] = True
                _st.rerun()
            else:
                _st.error("Hatalı şifre!")
        _st.stop()

    with _st.sidebar:
        _st.markdown("### ⚙️ Cloud OCR Modeli")
        tier = _st.radio(
            "Dönüştürme Kalitesi / Hız",
            options=[
                "⚡ Gemini 4 Neon — Hızlı & Ekonomik (Standart matbu eserler)",
                "💎 Pro Model — En Üst Kalite (Zor/silik metinler için uygun, yoksa gereksiz)"
            ],
            index=0,
            key="_cloud_ocr_tier_choice",
            help="Normal kitaplarda Neon fazlasıyla yeterlidir ve çok hızlıdır. Pro modeli yalnızca silik baskı, el yazması veya iç içe haşiyeli çok zor metinlerde seçin; aksi halde gereksiz kredi harcar."
        )
        selected_code = "pro" if "Pro Model" in tier else "neon"
        _st.session_state["CLOUD_OCR_TIER"] = selected_code
        _os.environ["CLOUD_OCR_TIER"] = selected_code
        if selected_code == "pro":
            _st.caption("⚠️ Pro seçili: Yalnızca zor/silik metinler için önerilir, normal baskıda gereksiz maliyet oluşturur.")


    # _WALLET_AND_LOCAL_DL_SIDEBAR_
    try:
        from modules import cloud_wallet as _cw
        _rem, _spent, _pgs = _cw.get_remaining()
        _fl = _cw.get_safety_floor()
        _st.sidebar.markdown("---")
        _st.sidebar.markdown("### 💳 Google Cloud Bakiye")
        _st.sidebar.metric("Tahmini Kalan Kredi", f"${_rem:.2f}", delta=f"Fren Sınırı: ${_fl:.2f} | Harcanan: ${_spent:.3f}", delta_color="off")
        if _rem <= _fl:
            _st.sidebar.error(f"🛑 Güvenlik şalteri aktif (${_fl:.2f} altı). Cloud OCR kilitlendi.")
        with _st.sidebar.expander("Bakiyeyi Gerçek Tutarla Eşitle"):
            _nb = _st.number_input("Güncel Bakiye ($)", min_value=0.0, max_value=1000.0, value=float(round(_rem, 2)), step=0.10, format="%.2f")
            if _st.button("Bakiyeyi Güncelle", use_container_width=True):
                _cw.set_exact_remaining(_nb)
                _st.rerun()
    except Exception:
        pass

    try:
        import io as _io, zipfile as _zf
        from pathlib import Path as _P
        _bag = dict(_st.session_state.get("_local_md_downloads", {}))
        from modules import ocr_checkpoint as _ck
        _cdir = _P("data/ocr_checkpoints")
        if _cdir.exists():
            for _cf in sorted(_cdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:3]:
                _cmd = _ck.build_partial_markdown(_cf.stem)
                if _cmd:
                    _bag[f"kurtarilan_yedek_{_cf.stem[:6]}.md"] = _cmd
        if _bag:
            _st.sidebar.markdown("---")
            _st.sidebar.markdown("### 💾 Bilgisayara Kaydet")
            _fns = list(_bag.keys())
            _sfn = _st.sidebar.selectbox("İndirilecek Markdown", options=_fns, index=len(_fns)-1, key="_dl_md_pick")
            _st.sidebar.download_button(
                label=f"📥 İndir: {_sfn}",
                data=_bag[_sfn].encode("utf-8-sig"),
                file_name=_sfn,
                mime="text/markdown",
                use_container_width=True
            )
            if len(_fns) > 1:
                _zb = _io.BytesIO()
                with _zf.ZipFile(_zb, "w", _zf.ZIP_DEFLATED) as _z:
                    for _k, _v in _bag.items():
                        _z.writestr(_k, _v.encode("utf-8-sig"))
                _st.sidebar.download_button(
                    label=f"📦 Tümünü ZIP İndir ({len(_fns)} Dosya)",
                    data=_zb.getvalue(),
                    file_name="donusen_eserler.zip",
                    mime="application/zip",
                    use_container_width=True
                )
    except Exception:
        pass

_init_gate_and_ocr_tier()
# _APP_AUTH_GATE_END_


def _inject_institutional_css() -> None:
    """Kurumsal renk paleti (#F8F9FA, #FFFFFF, #1B365D, #B48A3E) ve Amiri / Noto Naskh Arabic RTL tipografisi."""
    st.markdown(
        """
        <style>
        @import url('https://fonts.googleapis.com/css2?family=Amiri:ital,wght@0,400;0,700;1,400&family=Inter:wght@400;500;600;700&family=Noto+Naskh+Arabic:wght@400;500;600;700&display=swap');

        :root {
            --ilmi-bg: #F8F9FA;
            --ilmi-surface: #FFFFFF;
            --ilmi-navy: #1B365D;
            --ilmi-navy-dark: #132744;
            --ilmi-navy-soft: #EEF2F7;
            --ilmi-gold: #B48A3E;
            --ilmi-gold-soft: #FAF5EA;
            --ilmi-gold-border: #E5D3B0;
            --ilmi-border: #E2E8F0;
            --ilmi-text: #1E293B;
            --ilmi-muted: #64748B;
            --ilmi-green-bg: #ECFDF5;
            --ilmi-green-fg: #065F46;
            --ilmi-green-border: #A7F3D0;
        }

        .stApp {
            background-color: var(--ilmi-bg) !important;
            color: var(--ilmi-text);
            font-family: 'Inter', 'Segoe UI', system-ui, -apple-system, sans-serif;
        }
        .block-container {
            padding-top: 0.95rem !important;
            padding-bottom: 2.2rem !important;
            max-width: 1460px;
        }
        header[data-testid="stHeader"] {
            background: rgba(248, 249, 250, 0.88) !important;
            height: 2.1rem;
        }

        section[data-testid="stSidebar"] {
            background-color: var(--ilmi-surface) !important;
            border-right: 1px solid var(--ilmi-border) !important;
        }
        section[data-testid="stSidebar"] .block-container {
            padding-top: 1.05rem !important;
        }

        /* Arapça ve Urduca RTL Tipografisi */
        .ilmi-arabic-title {
            font-family: 'Amiri', 'Noto Naskh Arabic', 'Jameel Noori Nastaleeq', 'Traditional Arabic', serif !important;
            font-size: 1.36rem;
            font-weight: 700;
            line-height: 1.72;
            color: var(--ilmi-navy);
            direction: rtl;
            text-align: right;
            margin-bottom: 0.15rem;
        }
        .ilmi-rtl-preview {
            font-family: 'Noto Naskh Arabic', 'Amiri', 'Jameel Noori Nastaleeq', 'Traditional Arabic', serif !important;
            font-size: 1.08rem;
            line-height: 1.95;
            color: #1E293B;
            direction: rtl;
            text-align: right;
            background: #FCFBF9;
            border: 1px solid #ECE7DF;
            border-radius: 8px;
            padding: 1rem 1.2rem;
        }
        textarea {
            font-family: 'Noto Naskh Arabic', 'Amiri', 'Jameel Noori Nastaleeq', 'Segoe UI', sans-serif !important;
            font-size: 15.5px !important;
            line-height: 1.85 !important;
            direction: auto !important;
            background-color: #FFFFFF !important;
        }

        /* Üst Kurumsal Başlık Şeridi */
        .ilmi-header-bar {
            background: var(--ilmi-surface);
            border: 1px solid var(--ilmi-border);
            border-left: 4px solid var(--ilmi-navy);
            border-bottom: 2px solid var(--ilmi-gold);
            border-radius: 10px;
            padding: 0.95rem 1.25rem;
            height: 100%;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            gap: 0.65rem;
            box-shadow: 0 1px 3px rgba(27, 54, 93, 0.05);
        }
        .ilmi-brand-wrap {
            display: flex;
            align-items: center;
            gap: 0.8rem;
        }
        .ilmi-crest {
            width: 40px;
            height: 40px;
            border-radius: 8px;
            background: var(--ilmi-navy);
            color: #F4E5C2;
            border: 1px solid var(--ilmi-gold);
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 1.18rem;
            flex-shrink: 0;
        }
        .ilmi-header-title {
            font-size: 1.25rem;
            font-weight: 700;
            color: var(--ilmi-navy);
            letter-spacing: -0.01em;
            margin: 0;
            line-height: 1.25;
        }
        .ilmi-header-sub {
            font-size: 0.8rem;
            color: var(--ilmi-muted);
            margin-top: 0.14rem;
        }
        .ilmi-badges-row {
            display: flex;
            align-items: center;
            gap: 0.45rem;
            flex-wrap: wrap;
        }

        /* Kompakt Durum Rozetleri */
        .ilmi-badge {
            display: inline-flex;
            align-items: center;
            gap: 0.3rem;
            padding: 0.26rem 0.66rem;
            border-radius: 999px;
            font-size: 0.75rem;
            font-weight: 600;
            white-space: nowrap;
            line-height: 1.2;
        }
        .ilmi-badge-green {
            background: var(--ilmi-green-bg);
            color: var(--ilmi-green-fg);
            border: 1px solid var(--ilmi-green-border);
        }
        .ilmi-badge-navy {
            background: var(--ilmi-navy-soft);
            color: var(--ilmi-navy);
            border: 1px solid #CBD5E1;
        }
        .ilmi-badge-gold {
            background: var(--ilmi-gold-soft);
            color: #7C5816;
            border: 1px solid var(--ilmi-gold-border);
        }
        .ilmi-badge-muted {
            background: #F1F5F9;
            color: #475569;
            border: 1px solid #E2E8F0;
        }

        /* Kurumsal Beyaz Kartlar ve İnce Progress Çubuğu */
        .ilmi-card {
            background: var(--ilmi-surface);
            border: 1px solid var(--ilmi-border);
            border-radius: 10px;
            padding: 1.05rem 1.25rem;
            box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
        }
        div[data-testid="stVerticalBlockBorderWrapper"] {
            background-color: var(--ilmi-surface) !important;
            border: 1px solid var(--ilmi-border) !important;
            border-radius: 10px !important;
            box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03) !important;
        }
        div[data-testid="stExpander"] {
            background-color: var(--ilmi-surface) !important;
            border: 1px solid var(--ilmi-border) !important;
            border-radius: 10px !important;
        }
        div[data-testid="stProgress"] > div > div {
            height: 6px !important;
            border-radius: 999px !important;
        }

        /* Sol Menü İstatistik Kartları */
        .ilmi-stat-grid {
            display: flex;
            flex-direction: column;
            gap: 0.52rem;
            margin-top: 0.48rem;
        }
        .ilmi-stat-card {
            background: var(--ilmi-surface);
            border: 1px solid var(--ilmi-border);
            border-left: 3px solid var(--ilmi-gold);
            border-radius: 8px;
            padding: 0.58rem 0.8rem;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }
        .ilmi-stat-label {
            font-size: 0.76rem;
            color: var(--ilmi-muted);
            font-weight: 500;
        }
        .ilmi-stat-value {
            font-size: 0.92rem;
            font-weight: 700;
            color: var(--ilmi-navy);
        }

        /* Sol Menü Bağlantı Özeti */
        .ilmi-conn-active {
            background: var(--ilmi-green-bg);
            border: 1px solid var(--ilmi-green-border);
            border-left: 3.5px solid #059669;
            border-radius: 8px;
            padding: 0.62rem 0.82rem;
            margin-bottom: 0.55rem;
        }
        .ilmi-conn-local {
            background: var(--ilmi-gold-soft);
            border: 1px solid var(--ilmi-gold-border);
            border-left: 3.5px solid var(--ilmi-gold);
            border-radius: 8px;
            padding: 0.62rem 0.82rem;
            margin-bottom: 0.55rem;
        }

        /* Sekme (Tabs) Tasarımı */
        button[data-baseweb="tab"] {
            font-size: 0.93rem !important;
            font-weight: 600 !important;
            color: var(--ilmi-muted) !important;
            padding: 0.58rem 1.15rem !important;
        }
        button[data-baseweb="tab"][aria-selected="true"] {
            color: var(--ilmi-navy) !important;
            font-weight: 700 !important;
        }
        div[data-baseweb="tab-highlight"] {
            background-color: var(--ilmi-gold) !important;
            height: 3px !important;
        }

        /* Ana Sürükle-Bırak Alanı */
        section[data-testid="stMain"] [data-testid="stFileUploader"] {
            background: var(--ilmi-surface);
            border: 1.5px dashed var(--ilmi-gold);
            border-radius: 12px;
            padding: 1rem 1.25rem;
            transition: border-color 0.2s ease, box-shadow 0.2s ease;
        }
        section[data-testid="stMain"] [data-testid="stFileUploader"]:hover {
            border-color: var(--ilmi-navy);
            box-shadow: 0 3px 12px rgba(27, 54, 93, 0.07);
        }
        section[data-testid="stMain"] [data-testid="stFileUploaderDropzone"] {
            min-height: 118px;
            background: #FCFBF8 !important;
            border-radius: 8px !important;
            padding: 1.05rem !important;
        }
        section[data-testid="stMain"] [data-testid="stFileUploader"] label p {
            font-size: 0.95rem !important;
            font-weight: 600 !important;
            color: var(--ilmi-navy) !important;
        }

        button[kind="primary"],
        a[data-testid="stBaseLinkButton-primary"] {
            background-color: var(--ilmi-navy) !important;
            border: 1px solid var(--ilmi-navy) !important;
            color: #FFFFFF !important;
            font-weight: 600 !important;
            border-radius: 8px !important;
        }
        button[kind="primary"]:hover,
        a[data-testid="stBaseLinkButton-primary"]:hover {
            background-color: var(--ilmi-navy-dark) !important;
            border-color: var(--ilmi-gold) !important;
        }

        .ilmi-pane-header {
            font-size: 0.85rem;
            font-weight: 700;
            color: var(--ilmi-navy);
            border-bottom: 1px solid var(--ilmi-border);
            padding-bottom: 0.48rem;
            margin-bottom: 0.65rem;
        }
        .ilmi-catalog-header {
            display: flex;
            justify-content: space-between;
            align-items: flex-start;
            gap: 0.75rem;
            margin-bottom: 0.45rem;
        }
        .ilmi-book-tr-title {
            font-size: 0.98rem;
            font-weight: 700;
            color: var(--ilmi-navy);
            line-height: 1.35;
        }
        .ilmi-book-meta {
            font-size: 0.8rem;
            color: var(--ilmi-muted);
            margin-top: 0.2rem;
            line-height: 1.45;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


# ─────────────────────────────────────────────────────────────────────────────
# YARDIMCI FONKSİYONLAR VE KALICI AYAR YÖNETİMİ (`ayarlar.json`)
# ─────────────────────────────────────────────────────────────────────────────


def _ensure_persistent_session_defaults() -> Dict[str, Any]:
    """Uygulama açıldığında veya F5 yapıldığında yerel `ayarlar.json` değerlerini,
    bulutta yerel dosya yoksa `st.secrets` (`GEMINI_API_KEY`, `DRIVE_FOLDER_ID`) değerlerini oturuma yükler.
    """
    persisted = load_persistent_settings(
        settings_path=DEFAULT_SETTINGS_FILE,
        default_budget_usd=DEFAULT_MONTHLY_BUDGET_USD,
    )
    if not st.session_state.get("cfg_gemini_key") and persisted.get("gemini_api_key"):
        st.session_state["cfg_gemini_key"] = persisted.get("gemini_api_key", "")
    elif "cfg_gemini_key" not in st.session_state:
        st.session_state["cfg_gemini_key"] = ""

    if not st.session_state.get("cfg_drive_root_id") and persisted.get("drive_root_folder_id"):
        st.session_state["cfg_drive_root_id"] = persisted.get("drive_root_folder_id", "")
    elif "cfg_drive_root_id" not in st.session_state:
        st.session_state["cfg_drive_root_id"] = ""

    if not st.session_state.get("cfg_evren_keys") and persisted.get("evren_api_keys"):
        st.session_state["cfg_evren_keys"] = persisted.get("evren_api_keys", "")
    elif "cfg_evren_keys" not in st.session_state:
        st.session_state["cfg_evren_keys"] = ""

    if not st.session_state.get("cfg_baseer_url") and persisted.get("baseer_gpu_url"):
        st.session_state["cfg_baseer_url"] = persisted.get("baseer_gpu_url", "")
    elif "cfg_baseer_url" not in st.session_state:
        st.session_state["cfg_baseer_url"] = ""

    if not st.session_state.get("cfg_baseer_model") and persisted.get("baseer_model"):
        st.session_state["cfg_baseer_model"] = persisted.get("baseer_model", BASEER_DEFAULT_MODEL)
    elif "cfg_baseer_model" not in st.session_state:
        st.session_state["cfg_baseer_model"] = BASEER_DEFAULT_MODEL

    if "cfg_monthly_budget" not in st.session_state:
        st.session_state["cfg_monthly_budget"] = float(
            persisted.get("aylik_butce_usd", DEFAULT_MONTHLY_BUDGET_USD)
        )
    return persisted


def _format_iso_short(iso_str: str) -> str:
    if not iso_str:
        return "Henüz Yok"
    try:
        cleaned = iso_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned).astimezone()
        return dt.strftime("%d.%m.%Y %H:%M")
    except Exception:
        return iso_str[:16]


def _get_last_sync_display(storage: StorageManager, index_data: Dict[str, Any]) -> str:
    ledger_path = storage.local_root / SYSTEM_FOLDER_NAME / DRIVE_SYNC_LEDGER_FILENAME
    if ledger_path.exists():
        try:
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            if ledger.get("updated_at"):
                return _format_iso_short(str(ledger["updated_at"]))
        except Exception:
            pass
    if index_data.get("guncelleme_tarihi") and index_data.get("kitaplar"):
        return _format_iso_short(str(index_data["guncelleme_tarihi"]))
    return "Henüz Yok"


@st.dialog("🧹 Drive Arşivindeki Bölünmüş Müellif & Ciltleri Birleştir", width="large")
def _render_drive_archive_merge_dialog(storage: StorageManager) -> None:
    """Tespit edilen mükerrer müellif ve dağınık cilt birleştirmelerini onaylatır."""
    st.caption(
        "Bu araç önce yalnızca okuma yapar ve birleştirme planını listeler. "
        "Onayladığınızda mükerrer müellif klasörleri tek klasörde, dağınık ciltler "
        "tek kitap klasöründe `01, 02, 03...` sırasıyla birleştirilir; yalnızca "
        "boş kalan klasörler temizlenir."
    )

    app_result = st.session_state.get("drive_merge_result")
    if app_result:
        applied = app_result.get("applied", {})
        rebuild = app_result.get("rebuild", {})
        st.success(
            f"Birleştirme tamamlandı: {len(applied.get('merged_author_folders', []))} "
            f"müellif klasörü, {len(applied.get('merged_book_folders', []))} kitap klasörü "
            f"birleştirildi; {len(applied.get('renamed_files', []))} cilt dosyası "
            f"standart adlandırıldı."
        )
        if rebuild:
            st.info(
                f"Arşiv indeksi yeniden oluşturuldu: {rebuild.get('book_count', 0)} kitap, "
                f"{rebuild.get('volume_count', 0)} cilt."
            )
        if applied.get("errors"):
            with st.expander("⚠️ Uyarılar / Tamamlanamayan İşlemler", expanded=True):
                for err in applied["errors"][:50]:
                    st.warning(err)
        if applied.get("skipped"):
            with st.expander("ℹ️ Silinmeyen Boş Olmayan Klasörler"):
                for item in applied["skipped"][:50]:
                    st.write(item)
        if st.button("Kapat", type="primary", use_container_width=True):
            st.session_state.pop("show_drive_merge_dialog", None)
            st.session_state.pop("drive_merge_result", None)
            st.session_state.pop("drive_merge_plan", None)
            st.rerun()
        return

    scan_error = st.session_state.get("drive_merge_scan_error")
    if scan_error:
        st.error(f"Tarama hatası: {scan_error}")
        if st.button("🔄 Yeniden Tara", use_container_width=True):
            st.session_state.pop("drive_merge_scan_error", None)
            st.session_state.pop("drive_merge_plan", None)
            st.rerun()
        return

    plan = st.session_state.get("drive_merge_plan")
    if plan is None:
        with st.spinner("Arşiv ağacı taranıyor; mükerrer müellif ve ciltler aranıyor..."):
            try:
                merger = DriveArchiveMerger(storage)
                plan = merger.scan()
                st.session_state["drive_merge_plan"] = plan
            except Exception as exc:
                st.session_state["drive_merge_scan_error"] = str(exc)
                st.rerun()
                return

    author_groups = plan.get("author_groups", [])
    book_groups = plan.get("book_groups", [])
    st.markdown(
        f"**Tarama özeti:** {plan.get('total_author_folders', 0)} müellif klasörü, "
        f"{plan.get('total_book_folders', 0)} kitap klasörü, "
        f"{plan.get('total_files', 0)} cilt dosyası incelendi."
    )

    if not author_groups:
        st.info(
            "Birleştirilecek bölünmüş müellif veya dağınık cilt bulunamadı. "
            "Arşiv klasör yapısı zaten düzenli görünüyor."
        )
        if st.button("Kapat", use_container_width=True):
            st.session_state.pop("show_drive_merge_dialog", None)
            st.session_state.pop("drive_merge_plan", None)
            st.rerun()
        return

    st.warning(
        f"{len(author_groups)} müellif grubunda ve {len(book_groups)} kitap grubunda "
        "birleştirme/düzenleme öneriliyor. Uygulamadan önce listeyi inceleyin."
    )

    for index, group in enumerate(author_groups, start=1):
        target = group.get("new_target_name") or group.get("target_name")
        old_target = group.get("target_name")
        with st.expander(
            f"{index}. {group.get('century_name')} → {target}",
            expanded=index <= 3,
        ):
            if old_target != target:
                st.markdown(f"**Klasör adı standartlaştırılacak:** `{old_target}` → `{target}`")
            duplicates = group.get("duplicates", [])
            if duplicates:
                st.markdown("**Birleştirilecek mükerrer müellif klasörleri:**")
                for dup in duplicates:
                    st.write(f"- `{dup.get('name')}`")
            for book_group in group.get("book_groups", []):
                st.markdown(
                    f"**Kitap:** `{book_group.get('target_book_name')}` → "
                    f"`{book_group.get('new_target_book_name')}`"
                )
                folders = book_group.get("folders", [])
                if len(folders) > 1:
                    st.write(
                        "Dağınık kitap klasörleri: "
                        + ", ".join(f"`{f.get('name')}`" for f in folders)
                    )
                st.write(
                    f"Toplanacak cilt dosyası: **{book_group.get('planned_volume_count', 0)}**"
                )
                renumbering = book_group.get("renumbering", [])
                if renumbering:
                    with st.expander(
                        f"↪️ {len(renumbering)} dosya yeniden adlandırılacak",
                        expanded=False,
                    ):
                        for item in renumbering[:25]:
                            st.write(
                                f"- `{item.get('old_name')}` → `{item.get('new_name')}`"
                            )
                        if len(renumbering) > 25:
                            st.caption(f"... ve {len(renumbering) - 25} dosya daha.")

    confirmed = st.checkbox(
        "Tespit edilen birleştirme planını onaylıyorum; boş kalan mükerrer klasörler silinsin.",
        key="drive_merge_confirm",
    )
    col_apply, col_rescan, col_cancel = st.columns([2.0, 1.2, 0.9])
    with col_apply:
        if st.button(
            "✅ Planı Uygula ve Arşivi Birleştir",
            type="primary",
            use_container_width=True,
            disabled=not confirmed,
        ):
            with st.spinner("Klasörler birleştiriliyor ve arşiv indeksi yeniden oluşturuluyor..."):
                try:
                    merger = DriveArchiveMerger(storage)
                    applied = merger.apply(plan)
                    rebuild = merger.rebuild_archive_index()
                    st.session_state["drive_merge_result"] = {
                        "applied": applied,
                        "rebuild": rebuild,
                    }
                    st.session_state.pop("drive_merge_plan", None)
                except Exception as exc:
                    st.error(f"Birleştirme sırasında hata oluştu: {exc}")
                    return
            st.rerun()
    with col_rescan:
        if st.button("🔄 Yeniden Tara", use_container_width=True):
            st.session_state.pop("drive_merge_plan", None)
            st.session_state.pop("drive_merge_scan_error", None)
            st.rerun()
    with col_cancel:
        if st.button("İptal", use_container_width=True):
            st.session_state.pop("show_drive_merge_dialog", None)
            st.session_state.pop("drive_merge_plan", None)
            st.rerun()



def _human_century_label(century_folder: str) -> str:
    if not century_folder or century_folder == UNKNOWN_CENTURY_FOLDER:
        return "Asrı Belirsiz"
    import re as _re

    m = _re.match(r"^\d+_Hicri_(\d+)_Asir\s*\(Miladi_(\d+)_YY\)", century_folder)
    if m:
        return f"Hicrî {m.group(1)}. Asır (M. {m.group(2)}. YY)"
    return century_folder.replace("_", " ")


def _describe_uploaded_file_type(filename: str, head_bytes: bytes) -> str:
    ext = Path(filename).suffix.lower()
    if ext in (".doc", ".docx"):
        fmt = detect_word_format(head_bytes, filename)
        return {
            "docx_zip": "Word OpenXML (.docx + Dipnot)",
            "ole2_doc": "Word İkili (OLE2 .doc)",
            "rtf_doc": "Word Zengin Metin (RTF .doc)",
            "word2003_xml": "Word 2003 XML (.doc)",
            "html_doc": "Şamile HTML (.doc)",
            "plain_text": "Metin (.doc)",
        }.get(fmt, f"Word ({ext})")
    return {
        ".htm": "Şamile HTML (.htm)",
        ".html": "Şamile HTML (.html)",
        ".pdf": "PDF Belgesi (.pdf)",
        ".epub": "EPUB E-Kitap (.epub)",
        ".txt": "Düz Metin (.txt)",
        ".zip": "ZIP Arşivi (.zip)",
    }.get(ext, ext or "Belge")


def _reset_upload_list_state() -> None:
    st.session_state["uploader_reset_counter"] = (
        int(st.session_state.get("uploader_reset_counter", 0)) + 1
    )
    st.session_state.pop("last_batch_summary", None)


def _format_live_table_rows(
    raw_rows: List[Dict[str, Any]], limit: int = 250
) -> List[Dict[str, Any]]:
    sliced = raw_rows[-limit:] if len(raw_rows) > limit else raw_rows
    formatted: List[Dict[str, Any]] = []
    for r in reversed(sliced):
        formatted.append(
            {
                "#": r.get("Sıra", ""),
                "Kitap Adı": r.get("Kitap Adı (Arapça - Türkçe)", "-"),
                "Müellif": r.get("Müellif", "-"),
                "Tespit Edilen Asır": _human_century_label(
                    str(r.get("Asır Klasörü", ""))
                ),
                "Markdown Dosyası": r.get("Markdown Dosyası")
                or r.get("Tam Dosya", "-"),
                "Durum": r.get("Durum", "-"),
            }
        )
    return formatted


def _store_conversion_job(
    filename: str,
    file_ext: str,
    source_bytes: bytes,
    sha256: str,
    result: Dict[str, Any],
    volume_override: Optional[int] = None,
) -> None:
    for k in list(st.session_state.keys()):
        if str(k).startswith("mukabele_editor_"):
            del st.session_state[k]

    st.session_state.pop("mukabele_selected_idx", None)
    st.session_state.pop("last_archive_result", None)
    st.session_state["mukabele_meta_version"] = (
        int(st.session_state.get("mukabele_meta_version", 0) or 0) + 1
    )

    st.session_state["active_conversion_job"] = {
        "filename": filename,
        "file_ext": file_ext,
        "source_bytes": source_bytes,
        "sha256": sha256,
        "pages": result["pages"],
        "method": result["method"],
        "is_cloud_ocr": result["is_cloud_ocr"],
        "total_cost_usd": result["total_cost_usd"],
        "dual_ocr": result.get("dual_ocr"),
        "volume_override": volume_override,
        "approved": False,
    }

    raw_html_head = (
        source_bytes[:6144].decode("utf-8", errors="ignore")
        if file_ext in (".htm", ".html") and source_bytes
        else ""
    )
    st.session_state["extracted_metadata"] = extract_metadata_from_content_regex(
        filename=filename,
        pages=result["pages"],
        volume_override=volume_override,
        raw_html_head=raw_html_head,
    )


def _first_pages_sample(
    pages: List[Dict[str, Any]], max_pages: int = 2, max_chars: int = 14000
) -> str:
    """Künye doğrulaması için eserin ilk 2 sayfasından temiz bir metin örneği üretir."""
    chunks: List[str] = []
    for idx, page in enumerate(pages[:max_pages]):
        text = str(page.get("markdown") or page.get("text") or "").strip()
        if not text:
            continue
        page_no = page.get("page_number", idx + 1)
        chunks.append(f"[Sayfa {page_no}]\n{text[:7000]}")
    return "\n\n---\n\n".join(chunks)[:max_chars]


def _verify_metadata_for_pages(
    filename: str,
    pages: List[Dict[str, Any]],
    evren_api_keys: Any,
    gemini_api_key: Any,
    base_meta: Optional[Dict[str, Any]] = None,
    title_hint: str = "",
) -> Dict[str, Any]:
    """Yerel regex künyesini AI doğrulamasıyla birleştirir; hata durumunda yerel künyeyi korur."""
    base = dict(
        base_meta
        or extract_metadata_from_content_regex(filename=filename, pages=pages)
    )
    title = (
        (title_hint or "").strip()
        or str(base.get("kitap_adi_arapca") or "").strip()
        or str(base.get("kitap_adi_turkce") or "").strip()
        or Path(filename).stem
    )
    result = verify_book_metadata_with_ai(
        book_title=title,
        sample_text=_first_pages_sample(pages),
        evren_api_keys=evren_api_keys,
        gemini_api_key=gemini_api_key,
    )
    merged = dict(base)
    merged["_ai_verified"] = bool(result.get("ok"))
    merged["_ai_source"] = str(result.get("source") or "")
    merged["_ai_error"] = str(result.get("error") or "")
    if result.get("ok"):
        if result.get("kitap_adi_ar"):
            merged["kitap_adi_arapca"] = str(result["kitap_adi_ar"]).strip()
        if result.get("ana_kitap_adi_ar"):
            merged["ana_kitap_adi_ar"] = str(result["ana_kitap_adi_ar"]).strip()
        if result.get("muellif_ar"):
            merged["muellif"] = str(result["muellif_ar"]).strip()
        ai_cilt_no = int(result.get("cilt_no", 0) or 0)
        if ai_cilt_no > 0:
            merged["cilt_no"] = ai_cilt_no
            merged["_cilt_no_belirsiz"] = bool(
                base.get("_cilt_no_belirsiz") and ai_cilt_no <= 1
            )
        if result.get("vefat_hicri") not in (None, ""):
            merged["vefat_hicri"] = result["vefat_hicri"]
        if result.get("vefat_miladi") not in (None, ""):
            merged["vefat_miladi"] = result["vefat_miladi"]
        if int(result.get("hicri_asir", 0) or 0) > 0:
            merged["hicri_asir"] = int(result["hicri_asir"])
        if int(result.get("miladi_yy", 0) or 0) > 0:
            merged["miladi_yy"] = int(result["miladi_yy"])
        if result.get("asir_klasoru"):
            merged["_ai_asir_klasoru"] = result["asir_klasoru"]
    merged["kitap_adi"] = build_bilingual_title_prefix(merged)
    return merged


def _merge_ai_into_edited_metadata(
    edited: Dict[str, Any], ai_meta: Dict[str, Any], original: Dict[str, Any]
) -> Dict[str, Any]:
    """Kullanıcının elle değiştirmediği alanlarda AI künyesini öncelikli uygular."""
    merged = dict(edited)
    if not ai_meta.get("_ai_verified"):
        return merged
    keys = (
        "kitap_adi_arapca",
        "ana_kitap_adi_ar",
        "cilt_no",
        "muellif",
        "vefat_hicri",
        "vefat_miladi",
        "hicri_asir",
        "miladi_yy",
    )
    unknown = {"", "-", "?", "Belirsiz", "Bilinmiyor", "Müellifi Belirsiz", "0", 0, None}
    for key in keys:
        ai_val = ai_meta.get(key)
        if ai_val in unknown:
            continue
        cur_val = merged.get(key)
        orig_val = original.get(key)
        if cur_val in unknown or str(cur_val).strip() == str(orig_val).strip():
            merged[key] = ai_val
    merged["kitap_adi"] = build_bilingual_title_prefix(merged)
    merged["_ai_verified"] = True
    merged["_ai_source"] = ai_meta.get("_ai_source", "")
    if "_cilt_no_belirsiz" in ai_meta:
        merged["_cilt_no_belirsiz"] = bool(ai_meta["_cilt_no_belirsiz"])
    return merged


def _render_direct_archive_preview(
    pending: Dict[str, Any], archiver: CenturyArchiver
) -> None:
    """Doğrudan arşivleme öncesinde AI künyesini düzenlenebilir kutularda gösterir."""
    meta = dict(pending.get("metadata") or {})
    filename = str(pending.get("filename") or "Eser")
    pages = pending.get("pages") or []
    direct_meta_slot = (
        f"{pending.get('sha256', '')}_{int(pending.get('meta_version', 0) or 0)}"
    )

    with st.container(border=True):
        st.markdown(
            f"<div style='font-size:1.02rem;font-weight:700;color:#1B365D;'>"
            f"🏷️ Kayıt Öncesi Künye Doğrulaması — {html.escape(filename)}</div>",
            unsafe_allow_html=True,
        )
        st.caption(
            "Google Drive'a yazmadan önce eserin Arapça adı, müellifi ve Hicrî vefat yılı "
            "EVREN DeepSeek (yedek: Gemini) ile doğrulandı. Aşağıdaki alanları düzenleyebilirsiniz."
        )
        if meta.get("_ai_verified"):
            st.success(
                f"🤖 AI künye doğrulaması tamamlandı ({meta.get('_ai_source') or 'AI'}). "
                f"Hesaplanan asır klasörü: `{meta.get('_ai_asir_klasoru') or '-'}`"
            )
        else:
            st.warning(
                "AI doğrulaması yapılamadı; yerel künye gösteriliyor. "
                f"{(meta.get('_ai_error') or '')[:300]}"
            )

        c1, c2 = st.columns(2)
        with c1:
            kitap_ar = st.text_input(
                "Eser Adı (Arapça)",
                value=str(meta.get("kitap_adi_arapca", "")),
                key=f"direct_meta_ar_{direct_meta_slot}",
            )
            kitap_tr = st.text_input(
                "Eser Adı (Türkçe / Transliterasyon)",
                value=str(
                    meta.get("kitap_adi_turkce") or meta.get("kitap_adi") or ""
                ),
                key=f"direct_meta_tr_{direct_meta_slot}",
            )
            muellif = st.text_input(
                "Müellif",
                value=str(meta.get("muellif", "")),
                key=f"direct_meta_author_{direct_meta_slot}",
            )
        with c2:
            vh_col, vm_col = st.columns(2)
            with vh_col:
                vefat_hicri = st.text_input(
                    "Vefat (Hicrî)",
                    value=str(meta.get("vefat_hicri", "Belirsiz")),
                    key=f"direct_meta_vh_{direct_meta_slot}",
                )
            with vm_col:
                vefat_miladi = st.text_input(
                    "Vefat (Miladî)",
                    value=str(meta.get("vefat_miladi", "Belirsiz")),
                    key=f"direct_meta_vm_{direct_meta_slot}",
                )
            ha_col, my_col, cno_col = st.columns(3)
            with ha_col:
                hicri_asir = int(
                    st.number_input(
                        "Hicrî Asır",
                        min_value=0,
                        max_value=20,
                        value=max(0, min(20, int(meta.get("hicri_asir", 0) or 0))),
                        key=f"direct_meta_ha_{direct_meta_slot}",
                    )
                )
            with my_col:
                miladi_yy = int(
                    st.number_input(
                        "Miladî Yüzyıl",
                        min_value=0,
                        max_value=25,
                        value=max(0, min(25, int(meta.get("miladi_yy", 0) or 0))),
                        key=f"direct_meta_my_{direct_meta_slot}",
                    )
                )
            with cno_col:
                cilt_no = int(
                    st.number_input(
                        "Cilt No",
                        min_value=1,
                        max_value=500,
                        value=max(1, int(meta.get("cilt_no", 1) or 1)),
                        key=f"direct_meta_cilt_{pending.get('sha256', '')}",
                    )
                )

        base_cilt_no = max(1, int(meta.get("cilt_no", 1) or 1))
        edited_meta = {
            "kitap_adi_arapca": kitap_ar.strip(),
            "ana_kitap_adi_ar": kitap_ar.strip(),
            "kitap_adi_turkce": kitap_tr.strip() or "İsimsiz Eser",
            "muellif": muellif.strip() or "Müellifi Belirsiz",
            "vefat_hicri": vefat_hicri.strip() or "Belirsiz",
            "vefat_miladi": vefat_miladi.strip() or "Belirsiz",
            "hicri_asir": hicri_asir,
            "miladi_yy": miladi_yy,
            "cilt_no": cilt_no,
            "cilt_adi_arapca": default_arabic_volume_name(cilt_no),
            "cok_ciltli": cilt_no > 1,
            "_cilt_no_belirsiz": bool(meta.get("_cilt_no_belirsiz"))
            and cilt_no == base_cilt_no,
        }
        edited_meta["kitap_adi"] = build_bilingual_title_prefix(edited_meta)

        preview = archiver.preview_target_folders(edited_meta)
        st.caption(
            f"📁 Hedef Konum: `{preview.get('relative_path') or (preview['century_folder_name'] + ' / ' + preview['md_filename'])}`"
        )

        btn_ai, btn_save, btn_cancel = st.columns([2.0, 1.8, 0.9])
        with btn_ai:
            if st.button(
                "🤖 Yapay Zeka ile Künye & Vefat Tarihini Doğrula",
                use_container_width=True,
                key=f"direct_ai_verify_{pending.get('sha256', '')}",
            ):
                with st.spinner(
                    "EVREN deepseek-v4.1-flash ile künye doğrulanıyor (yedek: Gemini 2.5 Flash)..."
                ):
                    pending["metadata"] = _verify_metadata_for_pages(
                        filename=filename,
                        pages=pages,
                        evren_api_keys=pending.get("evren_api_keys", ""),
                        gemini_api_key=pending.get("gemini_api_key", ""),
                        base_meta=meta,
                        title_hint=kitap_ar,
                    )
                    pending["meta_version"] = (
                        int(pending.get("meta_version", 0) or 0) + 1
                    )
                st.session_state["pending_direct_archive"] = pending
                st.rerun()
        with btn_save:
            if st.button(
                "💾 Onayla ve Arşivle",
                type="primary",
                use_container_width=True,
                key=f"direct_archive_save_{pending.get('sha256', '')}",
            ):
                with st.spinner("Eser tekil Markdown olarak arşive yazılıyor..."):
                    arch_res = archiver.archive_volume(
                        pages=pages,
                        metadata=edited_meta,
                        sha256=str(pending.get("sha256") or ""),
                        source_filename=filename,
                        conversion_method=str(pending.get("method") or "OCR"),
                    )
                st.session_state.pop("pending_direct_archive", None)
                st.session_state["last_direct_archive_result"] = arch_res
                st.success(
                    f"✓ Arşivlendi: `{arch_res.get('relative_path') or (arch_res['century_folder_name'] + ' / ' + arch_res['md_filename'])}`"
                )
                md_name = arch_res.get("md_filename") or "Kitap.md"
                st.download_button(
                    f"⬇️ {md_name} İndir",
                    data=arch_res["md_content"].encode("utf-8"),
                    file_name=md_name,
                    mime="text/markdown",
                    use_container_width=True,
                )
        with btn_cancel:
            if st.button(
                "İptal",
                use_container_width=True,
                key=f"direct_archive_cancel_{pending.get('sha256', '')}",
            ):
                st.session_state.pop("pending_direct_archive", None)
                st.rerun()


def _activate_pending_mukabele_item(queue_index: int) -> None:
    queue: List[Dict[str, Any]] = st.session_state.get("mukabele_pending_queue", [])
    if not queue or queue_index < 0 or queue_index >= len(queue):
        return
    for k in list(st.session_state.keys()):
        if str(k).startswith("mukabele_editor_"):
            del st.session_state[k]
    st.session_state.pop("mukabele_selected_idx", None)
    st.session_state.pop("last_archive_result", None)

    selected = queue[queue_index]
    st.session_state["mukabele_pending_active_idx"] = queue_index
    st.session_state["active_conversion_job"] = selected["job"]
    st.session_state["extracted_metadata"] = {**selected["metadata"]}
    st.session_state["mukabele_meta_version"] = (
        int(st.session_state.get("mukabele_meta_version", 0) or 0) + 1
    )


# ─────────────────────────────────────────────────────────────────────────────
# 1. ÜST SATIR (`st.columns([2, 1])`): BAŞLIK ŞERİDİ + CLOUD KREDİSİ KARTI
# ─────────────────────────────────────────────────────────────────────────────


def _compact_html(raw_html: str) -> str:
    """Çok satırlı HTML şablonlarındaki boş satırları ve 4-boşluklu girintileri temizleyerek
    CommonMark'ın kapanış `</div>` etiketlerini metin/kod bloğu olarak ekrana basmasını kesin önler.
    """
    return "\n".join(line.strip() for line in raw_html.splitlines() if line.strip())


def _render_top_bar_with_quota(
    storage: StorageManager,
    quota_guard: QuotaGuard,
    total_books: int,
    pending_mukabele_count: int,
) -> None:
    """Ana ekranın üst kısmında `st.columns([2, 1])` ile solda kurumsal başlık şeridi ve
    durum rozetlerini, sağda ise 4 metrikli Cloud Kredisi & OCR Maliyet Takibi kartını çizer.
    """
    col_header, col_quota = st.columns([2, 1], gap="medium")

    with col_header:
        if storage.is_drive_connected:
            drive_badge = (
                "<span class='ilmi-badge ilmi-badge-green'>🟢 Drive Bağlı</span>"
            )
        else:
            drive_badge = (
                "<span class='ilmi-badge ilmi-badge-gold'>🟡 Yerel Arşiv</span>"
            )

        motor_badge = (
            "<span class='ilmi-badge ilmi-badge-navy'>⚡ 0 Kota Yerel Motor</span>"
        )
        books_badge = (
            f"<span class='ilmi-badge ilmi-badge-gold'>📚 {total_books:,} Eser</span>"
        )
        badges_joined = " ".join(
            b
            for b in (
                drive_badge,
                motor_badge,
                books_badge,
                (
                    f"<span class='ilmi-badge ilmi-badge-gold'>🔍 {pending_mukabele_count} Mukabele</span>"
                    if pending_mukabele_count > 0
                    else ""
                ),
            )
            if b
        )

        st.markdown(
            _compact_html(
                f"""
                <div class="ilmi-header-bar">
                    <div class="ilmi-brand-wrap">
                        <div class="ilmi-crest">🏛️</div>
                        <div>
                            <h1 class="ilmi-header-title">İlmî Dijital Arşiv ve Dönüştürme Merkezi</h1>
                            <div class="ilmi-header-sub">Klasik Arapça, Urduca ve Osmanlıca Eserler İçin Tekil Markdown &amp; Bulut Kütüphane Sistemi</div>
                        </div>
                    </div>
                    <div class="ilmi-badges-row">{badges_joined}</div>
                </div>
                """
            ),
            unsafe_allow_html=True,
        )

    with col_quota:
        quota_guard.render_top_right_widget()


# ─────────────────────────────────────────────────────────────────────────────
# 2. SADELEŞTİRİLMİŞ SOL MENÜ (`ayarlar.json` OTOMATİK KAYIT DESTEKLİ)
# ─────────────────────────────────────────────────────────────────────────────


@st.fragment(run_every=2)
def _render_evren_credit_live(tracker: EvrenCreditTracker) -> None:
    """EVREN kalan kredisi, okunan sayfa ve token sayacını 2 saniyede bir tazeler."""
    credit_state = tracker.get_state()
    st.progress(
        min(1.0, max(0.0, float(credit_state["kalan_yuzde"]) / 100.0)),
        text=(
            f"Kalan: {credit_state['kalan_bakiye']:,.2f} / "
            f"{credit_state['baslangic_bakiye']:,.2f} kredi "
            f"(%{credit_state['kalan_yuzde']:.1f})"
        ),
    )
    st.caption(
        f"📖 Okunan sayfa: **{int(credit_state['okunan_sayfa']):,}** · "
        f"🔤 Token: **{int(credit_state['toplam_token']):,}** · "
        f"🧮 Harcanan: **{float(credit_state['harcanan_kredi']):,.2f}** kredi"
    )


def _render_sidebar() -> Dict[str, Any]:
    """Sol yan menü:
    - `ayarlar.json` ve `token.json` üzerinden tüm bilgileri F5/yeniden başlatmada otomatik hazır getirir.
    - Kutular değiştikçe `ayarlar.json` dosyasına anında otomatik kaydeder.
    - Bağlantı aktifse yalnızca yeşil durum özetini gösterir; ayarları açılır panelde gizler.
    - '🔄 Aylık Harcama Sayacını Sıfırla' butonunu ve hızlı istatistik kartlarını içerir.
    """
    persisted = _ensure_persistent_session_defaults()
    evren_credit_tracker = EvrenCreditTracker()

    cs_disk_path = Path(
        os.getenv("GOOGLE_CLIENT_SECRET_FILE", DEFAULT_CLIENT_SECRET_FILE)
    )
    tok_disk_path = Path(
        os.getenv("GOOGLE_OAUTH_TOKEN_FILE", DEFAULT_OAUTH_TOKEN_FILE)
    )

    if "cfg_client_secret_dict" not in st.session_state and cs_disk_path.exists():
        try:
            loaded_cs = json.loads(cs_disk_path.read_text(encoding="utf-8"))
            st.session_state["cfg_client_secret_dict"] = validate_oauth_client_config(
                loaded_cs
            )
        except Exception:
            pass

    storage = load_storage_manager_from_env(
        service_account_dict=st.session_state.get("cfg_service_account_dict"),
        drive_root_folder_id=st.session_state.get("cfg_drive_root_id", ""),
        default_budget_usd=float(
            st.session_state.get("cfg_monthly_budget", DEFAULT_MONTHLY_BUDGET_USD)
        ),
        oauth_token_dict=st.session_state.get("cfg_oauth_token_dict"),
        oauth_token_file=tok_disk_path,
        settings_file=DEFAULT_SETTINGS_FILE,
    )
    quota_guard = QuotaGuard(
        storage=storage,
        default_budget_usd=float(
            st.session_state.get("cfg_monthly_budget", DEFAULT_MONTHLY_BUDGET_USD)
        ),
    )
    quota_status = quota_guard.get_status()
    lookup = DriveLookup(storage=storage)
    index_data = lookup.load_index()

    books = index_data.get("kitaplar", [])
    total_books = len(books)
    total_centuries = len(
        {b.get("asir_klasoru", UNKNOWN_CENTURY_FOLDER) for b in books}
    )
    last_sync_str = _get_last_sync_display(storage, index_data)

    with st.sidebar:
        st.markdown(
            "<div style='font-size:0.98rem;font-weight:700;color:#1B365D;"
            "letter-spacing:0.01em;margin-bottom:0.55rem;'>🏛️ Arşiv Yönetim Paneli</div>",
            unsafe_allow_html=True,
        )

        quota_guard.render_sidebar_usage_bar()

        summary = storage.get_storage_summary()
        unsynced = (
            storage.get_unsynced_local_stats()
            if storage.is_drive_connected
            else {
                "pending_files": 0,
                "synced_files": 0,
                "total_local_files": 0,
                "pending_books": 0,
            }
        )

        if storage.is_drive_connected:
            folder_label = html.escape(
                summary.get("root_folder_name") or str(storage.root_id)[:18]
            )
            email_line = (
                f"<div style='font-size:0.75rem;color:#047857;margin-top:2px;'>"
                f"{html.escape(str(summary['drive_user_email']))}</div>"
                if summary.get("drive_user_email")
                else ""
            )
            quota_line = (
                f"<div style='font-size:0.73rem;color:#065F46;margin-top:2px;'>"
                f"Drive Alanı: <b>{html.escape(str(summary['drive_quota_usage_human']))}</b> / "
                f"{html.escape(str(summary['drive_quota_limit_human']))}</div>"
                if storage.drive_quota_limit_bytes
                else ""
            )
            st.markdown(
                _compact_html(
                    f"""
                    <div class="ilmi-conn-active">
                        <div style="font-size:0.82rem;font-weight:700;color:#065F46;">🟢 Google Drive Bağlı ({folder_label})</div>
                        {email_line}
                        {quota_line}
                    </div>
                    """
                ),
                unsafe_allow_html=True,
            )

            sync_label = (
                f"☁️ Yerel Kütüphaneyi Drive'a Hızlı Senkronize Et ({unsynced['pending_files']} yeni)"
                if unsynced["pending_files"] > 0
                else "☁️ Yerel Kütüphaneyi Drive'a Hızlı Senkronize Et"
            )
            if st.button(
                sync_label,
                type="primary" if unsynced["pending_files"] > 0 else "secondary",
                use_container_width=True,
                key="sidebar_fast_drive_sync_btn",
            ):
                sync_t0 = time.perf_counter()
                sb_prog = st.progress(
                    0.0,
                    text="☁️ Asır klasörleri önbelleğe alınıyor (8 paralel kanal)...",
                )

                def _on_sb_sync(done_cnt: int, tot_cnt: int, rel_p: str) -> None:
                    pct_s = min(1.0, done_cnt / max(1, tot_cnt))
                    rate_s = done_cnt / max(0.001, time.perf_counter() - sync_t0)
                    sb_prog.progress(
                        pct_s,
                        text=f"☁️ [{done_cnt}/{tot_cnt}] ({rate_s:.1f}/sn) — {Path(rel_p).name[:36]}",
                    )

                try:
                    sync_res = storage.sync_local_library_to_drive(
                        max_workers=8,
                        progress_callback=_on_sb_sync,
                    )
                    sb_prog.progress(
                        1.0,
                        text=f"✅ {sync_res['uploaded_files']} dosya senkronize edildi ({sync_res['elapsed_sec']} sn).",
                    )
                    last_sync_str = datetime.now().strftime("%d.%m.%Y %H:%M")
                except Exception as exc:
                    st.error(f"Senkronizasyon hatası: {exc}")
        else:
            err_hint = (
                f"<div style='font-size:0.73rem;color:#92400E;margin-top:3px;'>"
                f"{html.escape(str(storage.connection_error)[:120])}</div>"
                if storage.connection_error
                else ""
            )
            st.markdown(
                _compact_html(
                    f"""
                    <div class="ilmi-conn-local">
                        <div style="font-size:0.82rem;font-weight:700;color:#7C5816;">🟡 Yerel Depo Aktif ({DEFAULT_LOCAL_ROOT}/)</div>
                        <div style="font-size:0.73rem;color:#78350F;margin-top:2px;">Bulut senkronizasyonu için aşağıdaki panelden bağlanın.</div>
                        {err_hint}
                    </div>
                    """
                ),
                unsafe_allow_html=True,
            )

        # ── TEK BİR TEMİZ AÇILIR PANEL: "⚙️ Sistem ve Bulut Bağlantıları" ──
        oauth_waiting = bool(st.session_state.get("oauth_rebind_mode"))
        expand_settings = (not storage.is_drive_connected) and oauth_waiting

        with st.expander("⚙️ Sistem ve Bulut Bağlantıları", expanded=expand_settings):
            s_tab_cloud, s_tab_ocr = st.tabs(["☁️ Drive & OAuth", "🔑 API & Bütçe"])

            with s_tab_cloud:
                raw_drive_input = st.text_input(
                    "Google Drive Ana Klasör ID (veya Linki)",
                    value=st.session_state.get("cfg_drive_root_id", ""),
                    placeholder="1AbCdEfGhIjKlMnOpQrStUv...",
                    help="Değiştirdiğiniz anda ayarlar.json içine kalıcı olarak kaydedilir.",
                ).strip()
                clean_drive_id = extract_drive_folder_id(raw_drive_input)
                if clean_drive_id != st.session_state.get("cfg_drive_root_id", ""):
                    st.session_state["cfg_drive_root_id"] = clean_drive_id
                    save_persistent_settings(
                        {"drive_root_folder_id": clean_drive_id},
                        settings_path=DEFAULT_SETTINGS_FILE,
                    )
                    st.rerun()

                active_client_secret: Optional[Dict[str, Any]] = st.session_state.get(
                    "cfg_client_secret_dict"
                )
                oauth_token_active: Optional[Dict[str, Any]] = st.session_state.get(
                    "cfg_oauth_token_dict"
                )
                has_saved_token = (
                    oauth_token_active is not None
                    or tok_disk_path.exists()
                    or storage.is_drive_connected
                )

                if has_saved_token and not st.session_state.get("oauth_rebind_mode"):
                    if summary.get("auth_source") == "st_secrets" and not tok_disk_path.exists():
                        st.caption("✓ Streamlit Cloud `st.secrets` ile otomatik bağlı.")
                    else:
                        st.caption("✓ Kalıcı `token.json` ve klasör ayarları kayıtlı.")
                    tc1, tc2 = st.columns(2)
                    with tc1:
                        if tok_disk_path.exists():
                            st.download_button(
                                "⬇️ token.json",
                                data=tok_disk_path.read_bytes(),
                                file_name="token.json",
                                mime="application/json",
                                use_container_width=True,
                            )
                    with tc2:
                        if st.button("🗑️ Yetkiyi Sil", use_container_width=True):
                            st.session_state.pop("cfg_oauth_token_dict", None)
                            st.session_state["oauth_rebind_mode"] = False
                            if tok_disk_path.exists():
                                try:
                                    tok_disk_path.unlink()
                                except OSError:
                                    pass
                            st.rerun()

                    if st.button(
                        "🔄 Hesabı Değiştir",
                        use_container_width=True,
                        key="oauth_rebind_toggle_btn",
                    ):
                        st.session_state["oauth_rebind_mode"] = True
                        if active_client_secret:
                            start_background_oauth_listener(
                                client_config=active_client_secret,
                                token_save_path=tok_disk_path,
                                client_secret_save_path=cs_disk_path,
                                force_restart=True,
                            )
                        st.rerun()
                else:
                    st.caption("1) OAuth `client_secret.json` yükleyin:")
                    cs_upload = st.file_uploader(
                        "client_secret.json",
                        type=["json"],
                        label_visibility="collapsed",
                        key="oauth_client_secret_uploader",
                    )
                    if cs_upload is not None:
                        cs_bytes = cs_upload.getvalue()
                        if st.session_state.get("_last_cs_bytes") != cs_bytes:
                            try:
                                valid_cs = validate_oauth_client_config(
                                    json.loads(cs_bytes.decode("utf-8"))
                                )
                                cs_disk_path.write_text(
                                    json.dumps(valid_cs, ensure_ascii=False, indent=2),
                                    encoding="utf-8",
                                )
                                st.session_state["cfg_client_secret_dict"] = valid_cs
                                st.session_state["_last_cs_bytes"] = cs_bytes
                                active_client_secret = valid_cs
                                st.rerun()
                            except Exception as exc:
                                st.error(f"Geçersiz client_secret.json: {exc}")

                    if active_client_secret is not None:
                        try:
                            bg_listener = start_background_oauth_listener(
                                client_config=active_client_secret,
                                token_save_path=tok_disk_path,
                                client_secret_save_path=cs_disk_path,
                            )
                            if (
                                bg_listener.get("status") == "completed"
                                and bg_listener.get("token_dict")
                            ):
                                st.session_state["cfg_oauth_token_dict"] = bg_listener[
                                    "token_dict"
                                ]
                                st.session_state["oauth_rebind_mode"] = False
                                st.rerun()

                            st.link_button(
                                "🔗 Google Hesabıyla Drive'ı Bağla",
                                bg_listener["auth_url"],
                                type="primary",
                                use_container_width=True,
                            )
                            st.caption(
                                f"Dinleyici aktif (`localhost:{bg_listener['port']}`). "
                                "Uzak sunucudaysanız yönlendirilen URL'yi aşağıya yapıştırın:"
                            )
                        except Exception:
                            pass

                        try:
                            _, _, manual_redir = build_oauth_manual_authorization_url(
                                active_client_secret
                            )
                            pasted_code = st.text_input(
                                "Yönlendirilen URL veya Kod",
                                placeholder="http://localhost:8085/?code=4/0A...",
                                label_visibility="collapsed",
                                key="manual_oauth_code_input",
                            )
                            if pasted_code.strip():
                                if st.button(
                                    "✅ Kodu Doğrula ve Kaydet",
                                    use_container_width=True,
                                    key="exchange_manual_oauth_btn",
                                ):
                                    try:
                                        token_dict = exchange_oauth_code_for_token(
                                            client_config=active_client_secret,
                                            code_or_redirect_url=pasted_code,
                                            redirect_uri=manual_redir,
                                            code_verifier=None,
                                            token_save_path=tok_disk_path,
                                            client_secret_save_path=cs_disk_path,
                                        )
                                        st.session_state["cfg_oauth_token_dict"] = (
                                            token_dict
                                        )
                                        st.session_state["oauth_rebind_mode"] = False
                                        st.rerun()
                                    except Exception as exc:
                                        st.error(f"Doğrulama hatası: {exc}")
                        except Exception:
                            pass

                    st.caption("veya hazır `token.json` yükleyin:")
                    tok_upload = st.file_uploader(
                        "token.json",
                        type=["json"],
                        label_visibility="collapsed",
                        key="oauth_token_direct_uploader",
                    )
                    if tok_upload is not None:
                        tok_bytes = tok_upload.getvalue()
                        if st.session_state.get("_last_tok_bytes") != tok_bytes:
                            try:
                                tok_parsed = json.loads(tok_bytes.decode("utf-8"))
                                if (
                                    "refresh_token" not in tok_parsed
                                    and "token" not in tok_parsed
                                ):
                                    raise ValueError("Geçerli bir OAuth token.json değil.")
                                save_oauth_token_file(tok_parsed, tok_disk_path)
                                st.session_state["cfg_oauth_token_dict"] = tok_parsed
                                st.session_state["_last_tok_bytes"] = tok_bytes
                                st.session_state["oauth_rebind_mode"] = False
                                st.rerun()
                            except Exception as exc:
                                st.error(f"token.json hatası: {exc}")

                    if has_saved_token and st.session_state.get("oauth_rebind_mode"):
                        if st.button("İptal", use_container_width=True):
                            st.session_state["oauth_rebind_mode"] = False
                            st.rerun()

            with s_tab_ocr:
                cur_gem_txt = st.session_state.get("cfg_gemini_key", "") or ""
                cur_evren_txt = st.session_state.get("cfg_evren_keys", "") or ""
                gem_list = parse_api_key_list(cur_gem_txt)
                evren_list = parse_api_key_list(cur_evren_txt)
                st.caption(
                    f"🔑 Anahtar havuzu: **EVREN {len(evren_list)}** · **Gemini {len(gem_list)}** — "
                    "kredi/limit biten anahtardan sıradakine, tüm EVREN anahtarları bitince Gemini havuzuna otomatik geçilir."
                )
                if evren_list or gem_list:
                    st.caption(
                        "Kayıtlı: "
                        + ", ".join(
                            [f"EVREN {mask_api_key(k)}" for k in evren_list[:3]]
                            + [f"Gemini {mask_api_key(k)}" for k in gem_list[:3]]
                        )
                    )
                with st.expander(
                    "✏️ API anahtar havuzlarını düzenle",
                    expanded=not (evren_list or gem_list),
                ):
                    evren_txt_val = st.text_area(
                        "EVREN API Anahtarları (EVREN_API_KEY)",
                        value="\n".join(evren_list),
                        height=90,
                        placeholder="evren-anahtar-1\nevren-anahtar-2",
                        help="Alt alta veya virgülle birden fazla anahtar girebilirsiniz. ayarlar.json içine kaydedilir (.gitignore ile gizli).",
                    )
                    gemini_txt_val = st.text_area(
                        "Gemini API Anahtarları (GEMINI_API_KEY)",
                        value="\n".join(gem_list),
                        height=90,
                        placeholder="AIza...\nAIza...",
                        help="Ücretsiz katman Gemini (gemini-2.5-flash) anahtarları. Tier-1 modu ilk anahtarı kullanır.",
                    )
                    norm_evren = "\n".join(parse_api_key_list(evren_txt_val))
                    norm_gem = "\n".join(parse_api_key_list(gemini_txt_val))
                    if norm_evren != "\n".join(evren_list) or norm_gem != "\n".join(gem_list):
                        st.session_state["cfg_evren_keys"] = norm_evren
                        st.session_state["cfg_gemini_key"] = norm_gem
                        save_persistent_settings(
                            {"evren_api_keys": norm_evren, "gemini_api_key": norm_gem},
                            settings_path=DEFAULT_SETTINGS_FILE,
                        )
                        st.rerun()

                new_budget = float(
                    st.number_input(
                        "Aylık Bütçe ($)",
                        min_value=0.0,
                        max_value=5000.0,
                        value=float(quota_status["aylik_butce_usd"]),
                        step=5.0,
                        format="%.2f",
                        help="Değiştirildiği anda ayarlar.json ve kullanim_kotasi.json dosyalarına otomatik kaydedilir.",
                    )
                )
                if abs(new_budget - float(quota_status["aylik_butce_usd"])) > 1e-4:
                    st.session_state["cfg_monthly_budget"] = new_budget
                    quota_guard.set_monthly_budget(new_budget)
                    st.rerun()

                st.caption(
                    "✓ Girilen tüm ayarlar `ayarlar.json` içine otomatik kaydedilir."
                )

        # ── BASEER ULTRA GPU OCR BAĞLANTISI ──
        with st.expander(
            "🛰️ Baseer Ultra GPU OCR (Colab L4/A100)",
            expanded=not bool(st.session_state.get("cfg_baseer_url")),
        ):
            baseer_url_value = st.text_input(
                "Baseer GPU URL",
                value=st.session_state.get("cfg_baseer_url", ""),
                placeholder="https://xxxx-xx-xx-xx-xx.ngrok-free.app/v1",
                help=(
                    "Colab L4/A100 üzerinde çalışan Baseer Ultra OCR sunucusunun "
                    "OpenAI uyumlu adresi. /v1 eksikse otomatik eklenir; ayarlar.json içine kaydedilir."
                ),
            ).strip()
            if baseer_url_value != st.session_state.get("cfg_baseer_url", ""):
                st.session_state["cfg_baseer_url"] = baseer_url_value
                save_persistent_settings(
                    {"baseer_gpu_url": baseer_url_value},
                    settings_path=DEFAULT_SETTINGS_FILE,
                )
            if st.button(
                "Bağlantıyı Test Et",
                use_container_width=True,
                key="baseer_connection_test_btn",
            ):
                with st.spinner("Baseer GPU uç noktası sınanıyor..."):
                    st.session_state["baseer_test_result"] = test_baseer_connection(
                        baseer_url_value
                    )
            baseer_test_result = st.session_state.get("baseer_test_result")
            if baseer_test_result:
                ok_b, msg_b = baseer_test_result
                if ok_b:
                    st.success(msg_b)
                else:
                    st.error(msg_b)

        # ── EVREN KREDİ & OKUNAN SAYFA SAYACI ──
        if "cfg_evren_start_credit" not in st.session_state:
            st.session_state["cfg_evren_start_credit"] = float(
                evren_credit_tracker.get_state().get("baslangic_kredi", 0.0)
            )
        with st.container(border=True):
            st.markdown(
                "<div style='font-size:0.86rem;font-weight:700;color:#1B365D;'>"
                "💳 EVREN Kredi &amp; Okunan Sayfa Sayacı</div>",
                unsafe_allow_html=True,
            )
            st.number_input(
                "Başlangıç Kredisi / Bakiyesi",
                min_value=0.0,
                max_value=10_000_000.0,
                step=100.0,
                format="%.2f",
                key="cfg_evren_start_credit",
                help="EVREN panelindeki mevcut kredi bakiyenizi girin; kalan bakiye canlı hesaplanır.",
            )
            credit_state = evren_credit_tracker.get_state()
            if abs(
                float(st.session_state["cfg_evren_start_credit"])
                - float(credit_state.get("baslangic_kredi", 0.0))
            ) > 1e-6:
                evren_credit_tracker.set_starting_credit(
                    float(st.session_state["cfg_evren_start_credit"])
                )
            _render_evren_credit_live(evren_credit_tracker)
            if st.button(
                "🔄 EVREN Sayaçlarını Sıfırla",
                use_container_width=True,
                key="reset_evren_credit_btn",
                help="Okunan sayfa ve token sayaçlarını sıfırlar; başlangıç bakiyesi korunur.",
            ):
                evren_credit_tracker.reset_usage(keep_starting_credit=True)
                st.rerun()

        # İlk çalışmada yerel `.env` üzerinden gelen değerler varsa (ve bulut `st.secrets` modu değilse) `ayarlar.json` kaydet
        cloud_tok_obj, cloud_tok_src = resolve_cloud_oauth_token()
        if (
            not Path(DEFAULT_SETTINGS_FILE).exists()
            and cloud_tok_src != "st_secrets"
            and (
                os.getenv("GEMINI_API_KEY", "").strip()
                or os.getenv("DRIVE_ROOT_FOLDER_ID", "").strip()
            )
        ):
            save_persistent_settings(persisted, settings_path=DEFAULT_SETTINGS_FILE)

        # ── BÖLÜNMÜŞ MÜELLİF & CİLT BİRLEŞTİRME ──
        if st.button(
            "🧹 Drive Arşivindeki Bölünmüş Müellif & Ciltleri Birleştir",
            use_container_width=True,
            key="drive_merge_open_btn",
            help=(
                "Aynı müellifin farklı yazımlarla açılmış klasörlerini ve aynı kitabın "
                "dağınık ciltlerini tespit eder; onayınızdan sonra tek klasörde birleştirir."
            ),
        ):
            st.session_state["show_drive_merge_dialog"] = True
            st.session_state.pop("drive_merge_plan", None)
            st.session_state.pop("drive_merge_result", None)
            st.session_state.pop("drive_merge_scan_error", None)
            st.rerun()

        # ── AYLIK HARCAMA SAYACINI SIFIRLA BUTONU ──
        if st.button(
            "🔄 Aylık Harcama Sayacını Sıfırla",
            use_container_width=True,
            key="reset_monthly_quota_btn",
            help="kullanim_kotasi.json içindeki bu aya ait harcanan tutarı ve OCR sayfa sayacını sıfırlar.",
        ):
            quota_guard.reset_monthly_usage()
            st.toast("Aylık harcama sayacı sıfırlandı ($0.0000).", icon="🔄")
            st.rerun()

        # ── HIZLI İSTATİSTİK KARTLARI ──
        st.markdown(
            "<div style='font-size:0.76rem;font-weight:700;color:#64748B;"
            "text-transform:uppercase;letter-spacing:0.05em;margin-top:0.75rem;'>"
            "Arşiv Özeti</div>",
            unsafe_allow_html=True,
        )
        st.markdown(
            f"""
            <div class="ilmi-stat-grid">
                <div class="ilmi-stat-card">
                    <span class="ilmi-stat-label">📚 Arşivlenen Kitap</span>
                    <span class="ilmi-stat-value">{total_books:,}</span>
                </div>
                <div class="ilmi-stat-card">
                    <span class="ilmi-stat-label">🏛️ Toplam Asır Klasörü</span>
                    <span class="ilmi-stat-value">{total_centuries}</span>
                </div>
                <div class="ilmi-stat-card">
                    <span class="ilmi-stat-label">🔄 Son Senkronizasyon</span>
                    <span class="ilmi-stat-value" style="font-size:0.8rem;">{html.escape(last_sync_str)}</span>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    return {
        "gemini_api_key": st.session_state.get("cfg_gemini_key", ""),
        "evren_api_keys": st.session_state.get("cfg_evren_keys", ""),
        "baseer_gpu_url": st.session_state.get("cfg_baseer_url", ""),
        "evren_credit_tracker": evren_credit_tracker,
        "storage": storage,
        "quota_guard": quota_guard,
        "quota_status": quota_status,
        "lookup": lookup,
        "index_data": index_data,
        "total_books": total_books,
    }


# ─────────────────────────────────────────────────────────────────────────────
# SEKME 1: 📥 TOPLU DÖNÜŞTÜRME & ARŞİVLEME (TEKİL DÜZ MARKDOWN)
# ─────────────────────────────────────────────────────────────────────────────


def _render_tab_batch_convert(
    storage: StorageManager,
    quota_guard: QuotaGuard,
    lookup: DriveLookup,
    converter: SmartConverter,
    archiver: CenturyArchiver,
    gemini_api_key: str,
) -> None:
    """Sekme 1: Sürükle-bırak alanı, temiz kuyruk yönetimi ve canlı ilerleme tablosu."""
    pending_direct = st.session_state.get("pending_direct_archive")
    if isinstance(pending_direct, dict):
        _render_direct_archive_preview(pending_direct, archiver)
        return

    uploader_gen = int(st.session_state.get("uploader_reset_counter", 0))

    uploaded_list = st.file_uploader(
        "📥 Eser Dosyalarını Sürükleyin veya Seçin (Şamile .htm/.html, Word .docx/.doc, Dijital/Taranmış PDF, EPUB, TXT, ZIP — Tek veya 1.200+ Kitap)",
        type=SUPPORTED_UPLOAD_TYPES,
        accept_multiple_files=True,
        key=f"main_file_uploader_{uploader_gen}",
    )

    ordered_uploads: List[Any] = []
    if uploaded_list or st.session_state.get("last_batch_summary"):
        with st.container(border=True):
            ctrl_c1, ctrl_c2 = st.columns([3.5, 1.3])
            with ctrl_c1:
                if uploaded_list:
                    ext_counts = Counter(
                        Path(u.name).suffix.lower() or "belge" for u in uploaded_list
                    )
                    ext_badges = " · ".join(
                        f"`{ext}`: {cnt}"
                        for ext, cnt in sorted(
                            ext_counts.items(), key=lambda x: (-x[1], x[0])
                        )
                    )
                    st.markdown(
                        f"<div style='padding-top:0.2rem;font-size:0.88rem;color:#1B365D;'>"
                        f"<strong>Seçili Yükleme Kuyruğu:</strong> {len(uploaded_list)} dosya &nbsp;|&nbsp; "
                        f"<span style='color:#64748B;'>{ext_badges}</span><br>"
                        f"<span style='font-size:0.78rem;color:#64748B;'>Her kitap 4 katmanlı arşiv yapısıyla (<code>Asır / Müellif / Kitap / المجلد 01.md</code>) kaydedilir.</span></div>",
                        unsafe_allow_html=True,
                    )
                else:
                    st.markdown(
                        "<div style='padding-top:0.35rem;font-size:0.85rem;color:#64748B;'>"
                        "Önceki toplu dönüşüm özeti aşağıda listelenmektedir. Yeni işlem için dosya yükleyin.</div>",
                        unsafe_allow_html=True,
                    )
            with ctrl_c2:
                if st.button(
                    "🗑️ Yükleme Listesini Temizle",
                    use_container_width=True,
                    key="clear_uploader_toolbar_btn",
                ):
                    _reset_upload_list_state()
                    st.rerun()

            if uploaded_list:
                all_sorted = sorted(
                    uploaded_list, key=lambda u: natural_sort_key(u.name)
                )
                distinct_exts = sorted(
                    {Path(u.name).suffix.lower() or "belge" for u in all_sorted}
                )
                if len(distinct_exts) > 1:
                    selected_exts = st.multiselect(
                        "🎯 Karışık Uzantı Filtresi (Yalnızca seçili uzantılar işlenir)",
                        options=distinct_exts,
                        default=distinct_exts,
                        key=f"ext_filter_ms_{uploader_gen}_{'_'.join(distinct_exts)}",
                    )
                    ordered_uploads = [
                        u
                        for u in all_sorted
                        if (Path(u.name).suffix.lower() or "belge") in selected_exts
                    ]
                else:
                    ordered_uploads = all_sorted

                with st.expander(
                    f"📋 Seçili Dosya Listesi ve Algılanan Formatlar ({len(ordered_uploads)} Dosya)",
                    expanded=False,
                ):
                    file_rows = []
                    for idx_f, u_item in enumerate(ordered_uploads[:200], start=1):
                        raw_b = u_item.getvalue()
                        size_kb = len(raw_b) / 1024.0
                        file_rows.append(
                            {
                                "#": idx_f,
                                "Dosya Adı": u_item.name,
                                "Format": _describe_uploaded_file_type(
                                    u_item.name, raw_b[:4096]
                                ),
                                "Boyut": (
                                    f"{size_kb:.1f} KB"
                                    if size_kb < 1024
                                    else f"{size_kb / 1024.0:.2f} MB"
                                ),
                            }
                        )
                    st.dataframe(file_rows, use_container_width=True, hide_index=True)

    if not ordered_uploads:
        if summary := st.session_state.get("last_batch_summary"):
            _render_batch_results_table(summary)
        return

    # ── TEK BİR PDF YÜKLENDİĞİNDE SAYFA ARALIĞI VE MOTOR SEÇENEĞİ ──
    if (
        len(ordered_uploads) == 1
        and Path(ordered_uploads[0].name).suffix.lower() == ".pdf"
    ):
        _render_single_pdf_panel(
            uploaded=ordered_uploads[0],
            storage=storage,
            quota_guard=quota_guard,
            lookup=lookup,
            converter=converter,
            archiver=archiver,
            gemini_api_key=gemini_api_key,
        )
        return

    # ── TEK VEYA ÇOKLU (1..1200+) ESER DÖNÜŞTÜRME VE CANLI İLERLEME TABLOSU ──
    snapshot = lookup.build_library_snapshot()
    dup_count = 0
    new_count = 0
    for u in ordered_uploads:
        chk = lookup.check_duplicate_before_conversion(
            file_bytes=u.getvalue(),
            filename=u.name,
            snapshot=snapshot,
        )
        if chk["exists"]:
            dup_count += 1
        else:
            new_count += 1

    batch_ocr_engine = "gemini"
    batch_evren_model = EVREN_DEFAULT_MODEL
    batch_gemini_model = GEMINI_OCR_MODEL
    batch_evren_workers = max(1, min(32, len(converter.evren_api_keys) * 2 or 1))
    batch_baseer_workers = BASEER_DEFAULT_WORKERS
    if any(Path(u.name).suffix.lower() == ".pdf" for u in ordered_uploads):
        engine_labels = {
            "cloud_turbo": CLOUD_TURBO_DESCRIPTION,
            "baseer": "🚀 Baseer Ultra GPU OCR (Colab L4/A100 - 32 Kanal)",
            "evren": "🚀 EVREN Hızlı Paralel OCR (Kartsız)",
            "dual": "⚖️ Çift Motorlu Mukabele (EVREN + Ücretsiz Gemini)",
            "gemini": "☁️ Gemini 2.5 Flash / Flash-Lite Tier-1",
        }
        if converter.baseer_gpu_url:
            engine_order = ["cloud_turbo", "baseer", "evren", "dual", "gemini"]
        elif converter.evren_api_keys:
            engine_order = ["cloud_turbo", "evren", "dual", "baseer", "gemini"]
        else:
            engine_order = ["cloud_turbo", "gemini", "evren", "dual", "baseer"]
        be_c1, be_c2, be_c3 = st.columns([2.4, 1.2, 1.2])
        with be_c1:
            batch_ocr_engine = st.selectbox(
                "Taranmış PDF'ler için OCR motoru",
                options=engine_order,
                format_func=lambda k: engine_labels.get(k, k),
                key="batch_ocr_engine_select",
            )
        with be_c2:
            if batch_ocr_engine in ("evren", "dual"):
                batch_evren_model = st.selectbox(
                    "EVREN modeli",
                    options=list(EVREN_OCR_MODELS),
                    index=0,
                    key="batch_evren_model_select",
                )
            elif batch_ocr_engine == "gemini":
                batch_gemini_model = st.selectbox(
                    "Gemini modeli",
                    options=list(GEMINI_OCR_MODELS),
                    index=0,
                    format_func=lambda m: (
                        "⚡ gemini-2.5-flash (7/24 hızlı)"
                        if m == GEMINI_FAST_OCR_MODEL
                        else "☁️ gemini-2.5-flash (Tier-1)"
                    ),
                    key="batch_gemini_model_select",
                )
        with be_c3:
            if batch_ocr_engine in ("evren", "dual"):
                batch_evren_workers = int(
                    st.select_slider(
                        "EVREN Paralel Kanal",
                        options=list(range(1, 33)),
                        value=batch_evren_workers,
                        key="batch_evren_workers_select",
                        help="Varsayılan: EVREN anahtar sayısı × 2.",
                    )
                )
            elif batch_ocr_engine == "baseer":
                batch_baseer_workers = int(
                    st.select_slider(
                        "Baseer Paralel Kanal",
                        options=list(range(1, 33)),
                        value=BASEER_DEFAULT_WORKERS,
                        key="batch_baseer_workers_select",
                    )
                )

    if len(ordered_uploads) == 1:
        act_col1, act_col2 = st.columns([2.6, 1.4])
    else:
        act_col1 = st.container()
        act_col2 = None

    with act_col1:
        btn_text = (
            f"🚀 Dönüştür ve Arşivle ({new_count} Yeni Kitap"
            + (f" · {dup_count} Mevcut Atlanacak)" if dup_count else ")")
            if new_count > 0
            else f"✅ Tüm Seçili Eserler Arşivde Mevcut ({dup_count} Kitap — Özeti Göster)"
        )
        start_batch = st.button(
            btn_text,
            type="primary",
            use_container_width=True,
            key="run_batch_convert_and_archive_btn",
        )

    if act_col2 is not None:
        with act_col2:
            single_u = ordered_uploads[0]
            if st.button(
                "🔍 Mukabele Editöründe Aç",
                use_container_width=True,
                key="open_single_in_mukabele_btn",
            ):
                s_bytes = single_u.getvalue()
                s_ext = Path(single_u.name).suffix.lower()
                s_chk = lookup.check_duplicate_before_conversion(
                    file_bytes=s_bytes, filename=single_u.name, snapshot=snapshot
                )
                conv = converter.convert_any_local(s_bytes, single_u.name)
                _store_conversion_job(
                    filename=single_u.name,
                    file_ext=s_ext,
                    source_bytes=s_bytes,
                    sha256=s_chk.get("sha256", ""),
                    result=conv,
                )
                st.toast(
                    "Eser '🔍 Mukabele & OCR Kontrolü' sekmesine aktarıldı.", icon="✅"
                )

    if start_batch:
        total_up = len(ordered_uploads)
        # `.empty()` KULLANILMAZ (`removeChild` koruması)
        local_prog = st.progress(
            0.0,
            text=f"⚡ Yerel dönüşüm başlatılıyor (0/{total_up})...",
        )
        drive_prog = (
            st.progress(
                0.0,
                text="☁️ Yerel çeviri tamamlandığında 8 paralel kanalla Drive senkronizasyonu başlayacak...",
            )
            if (storage.is_drive_connected and total_up > 1 and new_count > 0)
            else None
        )
        live_table_slot = st.empty()
        drive_t0_ref = [0.0]

        def _on_progress(cur_no: int, tot_no: int, book_title: str, msg: str) -> None:
            local_prog.progress(
                min(1.0, cur_no / max(1, tot_no)),
                text=f"[{cur_no}/{tot_no}] {book_title} {msg}",
            )

        def _on_rows(current_rows: List[Dict[str, Any]]) -> None:
            live_table_slot.dataframe(
                _format_live_table_rows(current_rows, limit=150),
                use_container_width=True,
                hide_index=True,
            )

        def _on_drive_sync(done_f: int, tot_f: int, rel_path: str) -> None:
            if drive_prog is None:
                return
            if drive_t0_ref[0] <= 0.0:
                drive_t0_ref[0] = time.perf_counter()
            rate_d = done_f / max(0.001, time.perf_counter() - drive_t0_ref[0])
            drive_prog.progress(
                min(1.0, done_f / max(1, tot_f)),
                text=(
                    f"☁️ Paralel Drive Senkronizasyonu (8 Kanal): [{done_f}/{tot_f} .md dosyası] • "
                    f"{rate_d:.1f} dosya/sn — {Path(rel_path).name[:45]}"
                ),
            )

        payload: List[Tuple[str, bytes]] = [
            (u.name, u.getvalue()) for u in ordered_uploads
        ]
        batch_res = run_batch_convert_and_archive(
            files=payload,
            converter=converter,
            archiver=archiver,
            lookup=lookup,
            quota_guard=quota_guard,
            gemini_api_key=gemini_api_key,
            progress_callback=_on_progress,
            auto_sync_to_drive=storage.is_drive_connected,
            drive_sync_workers=8,
            drive_sync_progress_callback=_on_drive_sync,
            row_callback=_on_rows,
            ocr_engine=batch_ocr_engine,
            evren_model=batch_evren_model,
            evren_workers=batch_evren_workers,
            gemini_model=batch_gemini_model,
            gemini_workers=20,
            baseer_url=converter.baseer_gpu_url,
            baseer_model=BASEER_DEFAULT_MODEL,
            baseer_workers=batch_baseer_workers,
        )

        local_prog.progress(
            1.0,
            text=(
                f"✅ Tamamlandı ({batch_res.get('elapsed_local_sec', 0)} sn · "
                f"{batch_res.get('books_per_sec', 0)} kitap/sn) — "
                f"{batch_res['archived_count']} yeni eser tekil .md olarak arşivlendi, "
                f"{batch_res['skipped_dup_count']} mevcut eser atlandı."
            ),
        )
        if drive_prog is not None:
            ds_res = batch_res.get("drive_sync_result")
            if isinstance(ds_res, dict):
                drive_prog.progress(
                    1.0,
                    text=(
                        f"✅ Drive 8-Kanal Senkronizasyonu Tamamlandı: "
                        f"{ds_res['uploaded_files']} .md dosyası yüklendi ({ds_res['elapsed_sec']} sn · "
                        f"{ds_res['files_per_sec']} dosya/sn)."
                    ),
                )
            else:
                drive_prog.progress(1.0, text="✅ Drive senkronizasyonu tamamlandı.")

        live_table_slot.dataframe(
            _format_live_table_rows(batch_res["rows"], limit=2000),
            use_container_width=True,
            hide_index=True,
        )

        st.session_state["last_batch_summary"] = batch_res
        st.session_state["mukabele_pending_queue"] = batch_res["suspicious_queue"]
        if batch_res["suspicious_queue"]:
            _activate_pending_mukabele_item(0)

    elif st.session_state.get("last_batch_summary"):
        _render_batch_results_table(st.session_state["last_batch_summary"])


def _render_single_pdf_panel(
    uploaded: Any,
    storage: StorageManager,
    quota_guard: QuotaGuard,
    lookup: DriveLookup,
    converter: SmartConverter,
    archiver: CenturyArchiver,
    gemini_api_key: str,
) -> None:
    """Tek bir PDF yüklendiğinde tek kartta motor ve sayfa aralığı seçimi sunar."""
    file_bytes = uploaded.getvalue()
    filename = uploaded.name
    dup_check = lookup.check_duplicate_before_conversion(
        file_bytes=file_bytes, filename=filename
    )

    if dup_check.get("exists", False) and dup_check.get("match"):
        matched_book = dup_check.get("match", {}).get("book")
        matched_vol = dup_check.get("match", {}).get("volume")
        with st.container(border=True):
            st.markdown(
                f"<span class='ilmi-badge ilmi-badge-green'>✓ Kütüphanede Mevcut (0 Kota)</span> "
                f"&nbsp; **{html.escape(build_bilingual_title_prefix(matched_book))}**",
                unsafe_allow_html=True,
            )
            _render_catalog_book_card(
                storage=storage,
                lookup=lookup,
                book=matched_book,
                vol=matched_vol,
                key_prefix=f"pdf_dup_{dup_check['sha256'][:8]}",
            )
        return

    cache_key = f"pdf_analysis_{dup_check.get('sha256', '')}"
    if cache_key not in st.session_state:
        st.session_state[cache_key] = analyze_pdf(file_bytes)
    analysis = st.session_state.get(cache_key)
    total_pages = int(analysis.get("total_pages", 0)) if analysis else 0
    if total_pages == 0:
        st.error("PDF dosyasında okunabilir sayfa bulunamadı.")
        return

    with st.container(border=True):
        pdf_type_badge = (
            "<span class='ilmi-badge ilmi-badge-gold'>📷 Taranmış PDF (Cloud OCR Önerilir)</span>"
            if analysis.get("is_scanned", False)
            else "<span class='ilmi-badge ilmi-badge-green'>📄 Dijital Metin PDF (0 Kota Yerel)</span>"
        )
        st.markdown(
            f"<div style='display:flex;justify-content:space-between;align-items:center;margin-bottom:0.65rem;'>"
            f"<strong style='color:#1B365D;'>📄 {html.escape(filename)} ({total_pages} Sayfa)</strong>"
            f"{pdf_type_badge}</div>",
            unsafe_allow_html=True,
        )

        pc1, pc2, pc3 = st.columns([2.7, 1.0, 1.0])
        mode_opts = [
            CLOUD_TURBO_DESCRIPTION,
            "⚡ Yerel Dijital Dönüştürücü (0 Kota)",
            "☁️ Gemini 2.5 Flash Tier-1 Paralel OCR (Ücretli · 20 Kanal)",
            "⚡ Gemini 2.5 Flash-Lite (7/24 Hızlı · 20 Kanal)",
            "🚀 EVREN Hızlı Paralel OCR (dots-ocr / deepseek-v4.1-flash - Kartsız)",
            "⚖️ Çift Motorlu Mukabele Modu (EVREN + Gemini)",
            "🚀 Baseer Ultra GPU OCR (Colab L4/A100 - 32 Kanal)",
        ]
        engine_map = {
            mode_opts[0]: "cloud_turbo",
            mode_opts[1]: "local",
            mode_opts[2]: "gemini",
            mode_opts[3]: "gemini",
            mode_opts[4]: "evren",
            mode_opts[5]: "dual",
            mode_opts[6]: "baseer",
        }
        gemini_model = GEMINI_OCR_MODEL
        default_engine_idx = 0
        if analysis.get("is_scanned", False):
            if converter.baseer_gpu_url:
                default_engine_idx = 6
            elif converter.evren_api_keys:
                default_engine_idx = 4
            else:
                default_engine_idx = 1
        with pc1:
            chosen_engine = st.selectbox(
                "Dönüştürme Motoru",
                options=mode_opts,
                index=default_engine_idx,
                key=f"pdf_engine_select_{dup_check.get('sha256', '')[:10]}",
            )
        # Motor seçimine göre Gemini modelini belirle
        if chosen_engine == mode_opts[0]:  # cloud_turbo (Flash-Lite)
            gemini_model = GEMINI_FAST_OCR_MODEL
        elif chosen_engine == mode_opts[2]:  # Gemini Tier-1 (Flash)
            gemini_model = GEMINI_OCR_MODEL
        elif chosen_engine == mode_opts[3]:  # Gemini Flash-Lite
            gemini_model = GEMINI_FAST_OCR_MODEL
        else:
            gemini_model = GEMINI_OCR_MODEL
        with pc2:
            start_page = int(
                st.number_input(
                    "Başlangıç Sayfası", min_value=1, max_value=total_pages, value=1
                )
            )
        with pc3:
            end_page = int(
                st.number_input(
                    "Bitiş Sayfası",
                    min_value=start_page,
                    max_value=total_pages,
                    value=total_pages,
                )
            )

        engine_key = engine_map.get(chosen_engine, "local")
        use_ocr = engine_key != "local"
        sel_pages = end_page - start_page + 1

        evren_model = EVREN_DEFAULT_MODEL
        evren_key_count = len(converter.evren_api_keys)
        evren_workers = max(1, min(32, evren_key_count * 2 or 1))
        baseer_workers = BASEER_DEFAULT_WORKERS
        baseer_model = BASEER_DEFAULT_MODEL
        if engine_key in ("evren", "dual"):
            evren_worker_options = list(range(1, 33))
            evren_default_workers = max(1, min(32, evren_key_count * 2 or 1))
            em1, em2, em3 = st.columns([1.5, 1.1, 1.6])
            with em1:
                evren_model = st.selectbox(
                    "EVREN OCR Modeli",
                    options=list(EVREN_OCR_MODELS),
                    index=0,
                    key=f"evren_model_{dup_check['sha256'][:10]}",
                    help="dots-ocr varsayılan (belge OCR modeli); deepseek-v4.1-flash seçenekli.",
                )
            with em2:
                evren_workers = int(
                    st.select_slider(
                        "EVREN Paralel Kanal",
                        options=evren_worker_options,
                        value=evren_default_workers,
                        key=f"evren_workers_{dup_check.get('sha256', '')[:10]}_{evren_key_count}",
                        help="Varsayılan: EVREN anahtar sayısı × 2.",
                    )
                )
            with em3:
                st.caption(
                    f"🔑 EVREN {len(converter.evren_api_keys)} anahtar · Gemini {len(converter.gemini_api_keys)} anahtar"
                    + (" (yedek)" if engine_key == "evren" else " (2. motor)")
                    + " · metin düzeltilmeden okunur, okunamayan yere `[?]` konur."
                )
        elif engine_key == "baseer":
            bs1, bs2 = st.columns([1.6, 2.4])
            with bs1:
                baseer_workers = int(
                    st.select_slider(
                        "Baseer Paralel Kanal",
                        options=list(range(1, 33)),
                        value=BASEER_DEFAULT_WORKERS,
                        key=f"baseer_workers_{dup_check.get('sha256', '')[:10]}",
                        help="Colab L4/A100 için 1-32 arası kanal; varsayılan 20.",
                    )
                )
            with bs2:
                if converter.baseer_gpu_url:
                    st.caption(
                        f"🛰️ Baseer GPU: `{converter.baseer_gpu_url}` · model: `{baseer_model}` "
                        "· harici OpenAI uyumlu uç, 32 kanala kadar paralel."
                    )
                else:
                    st.warning(
                        "Baseer GPU URL tanımlı değil. Sol menüdeki **Baseer GPU URL** "
                        "kutusuna Colab L4/A100 adresini girin."
                    )
        elif engine_key == "gemini":
            st.caption(
                f"☁️ Seçili Gemini modeli: `{gemini_model}`"
                + (" — 7/24 hızlı, düşük gecikmeli OCR." if gemini_model == GEMINI_FAST_OCR_MODEL else "")
            )

        use_ckpt = True
        if use_ocr:
            ckpt_info = converter.get_engine_checkpoint_summary(
                pdf_bytes=file_bytes,
                start_page=start_page,
                end_page=end_page,
                engine_key=engine_key,
            )
            if ckpt_info["has_checkpoint"]:
                ck_c1, ck_c2 = st.columns([3.4, 1.1])
                with ck_c1:
                    use_ckpt = st.checkbox(
                        f"💾 Yarım kalan kayıttan devam et ({ckpt_info['detail']} / {sel_pages} sayfa diskte hazır — kaldığı sayfadan başlar)",
                        value=True,
                        key=f"use_ocr_ckpt_{dup_check['sha256'][:10]}",
                    )
                with ck_c2:
                    if st.button(
                        "🗑️ Kaydı Sıfırla",
                        use_container_width=True,
                        key=f"clr_ocr_ckpt_{dup_check['sha256'][:10]}",
                    ):
                        converter.clear_ocr_checkpoint(file_bytes)
                        st.rerun()

        b_col1, b_col2 = st.columns(2)
        with b_col1:
            run_mukabele = st.button(
                f"🔍 Dönüştür ve Mukabele Editöründe Aç ({sel_pages} Sayfa)",
                type="primary",
                use_container_width=True,
            )
        with b_col2:
            run_direct = st.button(
                f"🚀 Dönüştür ve Doğrudan Arşivle ({sel_pages} Sayfa)",
                use_container_width=True,
            )

        def _queue_direct_archive(converted: Dict[str, Any]) -> None:
            """Doğrudan arşiv öncesinde AI künye doğrulamasını çalıştırıp önizlemeye aktarır."""
            with st.spinner(
                "🤖 EVREN deepseek-v4.1-flash ile müellif ve Hicrî vefat yılı doğrulanıyor "
                "(yedek: Gemini 2.5 Flash)..."
            ):
                verified_meta = _verify_metadata_for_pages(
                    filename=filename,
                    pages=converted["pages"],
                    evren_api_keys=converter.evren_api_keys,
                    gemini_api_key=converter.gemini_api_key,
                )
            st.session_state["pending_direct_archive"] = {
                "filename": filename,
                "pages": converted["pages"],
                "method": converted["method"],
                "sha256": dup_check["sha256"],
                "metadata": verified_meta,
                "meta_version": 0,
                "evren_api_keys": converter.evren_api_keys,
                "gemini_api_key": converter.gemini_api_key,
            }
            st.rerun()

        if run_mukabele or run_direct:
            if not use_ocr:
                result = converter.convert_digital_pdf_local(
                    pdf_bytes=file_bytes, start_page=start_page, end_page=end_page
                )
                if run_mukabele:
                    _store_conversion_job(
                        filename=filename,
                        file_ext=".pdf",
                        source_bytes=file_bytes,
                        sha256=dup_check["sha256"],
                        result=result,
                    )
                    st.toast(
                        "Dijital PDF dönüştürüldü. '🔍 Mukabele & OCR Kontrolü' sekmesine geçebilirsiniz.",
                        icon="✅",
                    )
                else:
                    _queue_direct_archive(result)
            else:
                if engine_key == "gemini":
                    if not quota_guard.is_quota_available():
                        st.error("Cloud OCR bütçe kilidi aktif ($0.50 altı).")
                        return
                    if not converter.gemini_api_keys:
                        st.error(
                            "Sol menüdeki '⚙️ Sistem ve Bulut Bağlantıları -> API & Bütçe' sekmesinden Gemini API anahtarını girin."
                        )
                        return
                elif engine_key == "evren":
                    if not converter.evren_api_keys and not converter.gemini_api_keys:
                        st.error(
                            "EVREN OCR için 'API & Bütçe' sekmesine en az bir EVREN (veya yedek Gemini) anahtarı girin."
                        )
                        return
                elif engine_key == "baseer":
                    if not converter.baseer_gpu_url:
                        st.error(
                            "Baseer GPU OCR için sol menüdeki 'Baseer GPU URL' kutusuna "
                            "Colab L4/A100 OpenAI uyumlu adresini girin."
                        )
                        return
                else:
                    if not converter.evren_api_keys or not converter.gemini_api_keys:
                        st.error(
                            "Çift motorlu mukabele için 'API & Bütçe' sekmesine hem EVREN hem (ücretsiz) Gemini anahtarı girin."
                        )
                        return

                engine_title = {
                    "gemini": (
                        f"⚡ {gemini_model} Paralel OCR (20 Kanal · 32'li Grup)"
                    ),
                    "evren": f"🚀 EVREN {evren_model} ({evren_workers} Kanal)",
                    "dual": f"⚖️ Çift Motor (EVREN {evren_model} + Gemini ücretsiz)",
                    "baseer": f"🚀 Baseer Ultra GPU OCR ({baseer_workers} Kanal)",
                    "cloud_turbo": "⚡ Google Cloud Kredili Turbo OCR (20 Kanal)",
                }.get(engine_key, engine_key)
                ocr_prog = st.progress(
                    0.0,
                    text=f"{engine_title} · 150 DPI Gri-JPEG q=80: 0 / {sel_pages} sayfa...",
                )
                diag_slot = st.empty()
                err_slot = st.empty()
                event_slot = st.empty()
                diag_slot.markdown(
                    "<div style='font-size:0.82rem;font-weight:600;color:#1B365D;margin-top:0.2rem;'>"
                    "⚡ Hız: 0.0 sayfa/sn &nbsp;|&nbsp; Ort. API yanıtı: -- sn &nbsp;|&nbsp; 429 Bekleme: 0 kez &nbsp;|&nbsp; Checkpoint: Aktif (Her 16-32 sayfada kayıt)"
                    "</div>",
                    unsafe_allow_html=True,
                )

                def _on_ocr_page(
                    done_i: int, tot_s: int, p_no: int, u_info: Dict[str, Any]
                ) -> None:
                    rate_p = u_info.get("pages_per_sec", 0.0)
                    avg_lat = u_info.get("avg_api_latency_16_sec", 0.0)
                    rl_429 = u_info.get("rate_limit_429_count", 0)
                    avg_kb = u_info.get("avg_jpeg_kb", 0.0)
                    run_cost = u_info.get("running_cost_usd", 0.0)
                    resumed_n = u_info.get("resumed_from_checkpoint", 0)
                    to_cnt = u_info.get("timeout_count", 0)
                    live_err = (u_info.get("last_error") or "").strip()
                    ckpt_note = f" · Checkpoint'ten: {resumed_n}" if resumed_n > 0 else ""
                    cost_note = (
                        "Kartsız / Ücretsiz"
                        if u_info.get("is_free_engine")
                        else f"Bu oturum: ${run_cost:.4f}"
                    )
                    track_note = " · ".join(
                        f"{tv.get('label', tk)} {tv.get('done', 0)}/{tv.get('total', tot_s)}"
                        + (f" (Gemini yedeği {tv['fallback']})" if tv.get("fallback") else "")
                        for tk, tv in (u_info.get("track_status") or {}).items()
                    )
                    ocr_prog.progress(
                        min(1.0, done_i / max(1, tot_s)),
                        text=(
                            f"{engine_title}: {done_i} / {tot_s} sayfa "
                            f"(Son: s.{p_no}{ckpt_note} · Görsel: ~{avg_kb:.0f} KB · {cost_note})"
                            + (f" · {track_note}" if track_note else "")
                        ),
                    )
                    rl_color = "#B91C1C" if rl_429 > 0 else "#065F46"
                    to_note = (
                        f" &nbsp;|&nbsp; <span style='color:#B45309;'>Zaman aşımı/hata: <b>{to_cnt}</b></span>"
                        if to_cnt > 0
                        else " &nbsp;|&nbsp; 💾 Her 16-32 sayfada diske kaydediliyor"
                    )
                    diag_slot.markdown(
                        f"<div style='font-size:0.82rem;font-weight:600;color:#1B365D;margin-top:0.2rem;'>"
                        f"⚡ Hız: <b>{rate_p:.1f} sayfa/sn</b> &nbsp;|&nbsp; "
                        f"Ort. API yanıtı: <b>{avg_lat:.2f} sn</b> &nbsp;|&nbsp; "
                        f"<span style='color:{rl_color};'>429 Bekleme (Rate Limit): <b>{rl_429} kez</b></span>"
                        f"{to_note}</div>",
                        unsafe_allow_html=True,
                    )
                    engine_events = u_info.get("engine_events") or []
                    if engine_events:
                        event_slot.info(
                            "🔁 Anahtar / motor geçişleri:\n\n"
                            + "\n".join(f"- {ev}" for ev in engine_events[-5:])
                        )
                    if live_err:
                        err_slot.warning(f"⚠️ Son OCR Uyarı / API Mesajı: {live_err}")

                try:
                    if engine_key == "evren":
                        result = converter.convert_scanned_pdf_with_evren(
                            pdf_bytes=file_bytes,
                            start_page=start_page,
                            end_page=end_page,
                            filename=filename,
                            model=evren_model,
                            max_workers=evren_workers,
                            use_checkpoint=use_ckpt,
                            progress_callback=_on_ocr_page,
                        )
                    elif engine_key == "dual":
                        result = converter.convert_scanned_pdf_dual(
                            pdf_bytes=file_bytes,
                            start_page=start_page,
                            end_page=end_page,
                            filename=filename,
                            evren_model=evren_model,
                            evren_workers=evren_workers,
                            use_checkpoint=use_ckpt,
                            progress_callback=_on_ocr_page,
                        )
                    elif engine_key == "baseer":
                        result = converter.convert_scanned_pdf_with_baseer(
                            pdf_bytes=file_bytes,
                            start_page=start_page,
                            end_page=end_page,
                            filename=filename,
                            base_url=converter.baseer_gpu_url,
                            model=baseer_model,
                            max_workers=baseer_workers,
                            use_checkpoint=use_ckpt,
                            progress_callback=_on_ocr_page,
                        )
                    elif engine_key == "cloud_turbo":
                        result = converter.convert_scanned_pdf_with_cloud_turbo(
                            pdf_bytes=file_bytes,
                            start_page=start_page,
                            end_page=end_page,
                            filename=filename,
                            progress_callback=_on_ocr_page,
                        )
                    else:
                        result = converter.convert_scanned_pdf_with_gemini(
                            pdf_bytes=file_bytes,
                            start_page=start_page,
                            end_page=end_page,
                            filename=filename,
                            max_workers=20,
                            chunk_size=32,
                            model=gemini_model,
                            use_checkpoint=use_ckpt,
                            progress_callback=_on_ocr_page,
                        )
                except Exception as ocr_exc:
                    err_slot.warning(
                        f"⚠️ **OCR API / Parametre Hatası ({engine_title}):**\n\n`{ocr_exc}`"
                    )
                    return

                if result.get("key_events"):
                    event_slot.info(
                        "🔁 Anahtar / motor geçişleri:\n\n"
                        + "\n".join(f"- {ev}" for ev in result["key_events"][-8:])
                    )

                dual_summary = result.get("dual_summary") or {}
                dual_conflicts = int(dual_summary.get("total_conflicts", 0) or 0)
                if engine_key == "dual":
                    st.info(
                        f"⚖️ Çift motor karşılaştırması: {dual_summary.get('compared_pages', 0)} sayfa karşılaştırıldı · "
                        f"**{len(dual_summary.get('conflict_pages', []))} ihtilaflı sayfa / {dual_conflicts} kelime ayrılığı** · "
                        f"yalnız hareke farkı {dual_summary.get('tashkeel_only_diffs', 0)} (ihtilaf sayılmadı)."
                    )
                    if run_direct and dual_conflicts > 0:
                        st.warning(
                            "İhtilaflı kelimeler bulunduğu için eser doğrudan arşivlenmedi; "
                            "'🔍 Mukabele & OCR Kontrolü' sekmesinde doğru okumaları seçip arşivleyin."
                        )
                        run_mukabele, run_direct = True, False

                if run_mukabele:
                    _store_conversion_job(
                        filename=filename,
                        file_ext=".pdf",
                        source_bytes=file_bytes,
                        sha256=dup_check["sha256"],
                        result=result,
                    )
                    sus_cnt = result["suspicious_summary"]["total_count"]
                    ocr_prog.progress(
                        1.0,
                        text=(
                            f"✅ Paralel OCR tamamlandı ({len(result['pages'])} sayfa sıralı birleştirildi · "
                            f"{sus_cnt} şüpheli işaret). '🔍 Mukabele & OCR Kontrolü' sekmesine geçin."
                        ),
                    )
                else:
                    ocr_prog.progress(
                        1.0,
                        text=(
                            f"✅ {len(result['pages'])} sayfa okundu; AI künye ve vefat yılı "
                            "doğrulamasına geçiliyor..."
                        ),
                    )
                    _queue_direct_archive(result)


def _render_batch_results_table(batch_res: Dict[str, Any]) -> None:
    with st.container(border=True):
        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("Toplam Dosya", batch_res.get("total_files", 0))
        m2.metric("Yeni Arşivlenen", batch_res.get("archived_count", 0))
        m3.metric("Mevcut (Atlanan)", batch_res.get("skipped_dup_count", 0))
        m4.metric("Mukabele Kuyruğu", batch_res.get("suspicious_count", 0))
        speed_val = (
            f"{batch_res.get('books_per_sec', 0)} kitap/sn"
            if batch_res.get("books_per_sec")
            else f"${batch_res.get('total_cost_usd', 0.0):.4f}"
        )
        m5.metric("İşlem Hızı", speed_val)

        rows = batch_res.get("rows", [])
        if rows:
            st.dataframe(
                _format_live_table_rows(rows, limit=2000),
                use_container_width=True,
                hide_index=True,
            )


# ─────────────────────────────────────────────────────────────────────────────
# SEKME 2: 📚 ORTAK KÜTÜPHANE KATALOĞU (TEKİL `.md` YAPISI)
# ─────────────────────────────────────────────────────────────────────────────


def _render_catalog_book_card(
    storage: StorageManager,
    lookup: DriveLookup,
    book: Dict[str, Any],
    vol: Dict[str, Any],
    key_prefix: str,
) -> None:
    """Katalogdaki tek bir eseri RTL Arapça/Urduca `Amiri` başlığı ve tekil `.md` indirme/önizleme butonlarıyla çizer."""
    ar_title = (book.get("kitap_adi_arapca") or "").strip()
    tr_title = (
        book.get("kitap_adi_turkce") or book.get("kitap_adi") or "İsimsiz Eser"
    ).strip()
    muellif = (book.get("muellif") or "Müellifi Belirsiz").strip()
    vh = book.get("vefat_hicri", "?")
    vm = book.get("vefat_miladi", "?")
    c_folder = book.get("asir_klasoru", UNKNOWN_CENTURY_FOLDER)
    m_folder = (book.get("muellif_klasoru") or "").strip()
    b_folder = (book.get("kitap_klasoru") or "").strip()
    cilt_no = int(vol.get("cilt_no", 1) or 1)
    cilt_ar = (
        vol.get("cilt_adi_arapca") or ""
    ).strip() or default_arabic_volume_name(cilt_no)
    sayfa_sayisi = vol.get("sayfa_sayisi", "?")

    md_filename = (
        vol.get("dosya_adi")
        or vol.get("tam_dosya_adi")
        or f"المجلد {cilt_no:02d}.md"
    )
    md_id = vol.get("dosya_id") or vol.get("tam_dosya_id") or ""
    archive_rel_path = vol.get("goreli_yol") or "/".join(
        part for part in (c_folder, m_folder, b_folder, md_filename) if part
    )

    vol_tag = f" · {cilt_no}. Cilt ({html.escape(cilt_ar)})" if cilt_no > 1 else ""
    death_str = (
        f"v. {html.escape(str(vh))} H / {html.escape(str(vm))} M"
        if str(vh) not in ("?", "Belirsiz", "")
        else "Tarih Belirsiz"
    )

    with st.container(border=True):
        ar_html = (
            f"<div class='ilmi-arabic-title' dir='rtl'>{html.escape(ar_title)}</div>"
            if ar_title
            else ""
        )
        st.markdown(
            _compact_html(
                f"""
                <div class="ilmi-catalog-header">
                    <div style="flex:1;min-width:200px;">
                        <div class="ilmi-book-tr-title">{html.escape(tr_title)}{vol_tag}</div>
                        <div class="ilmi-book-meta">
                            ✍️ {html.escape(muellif)} ({death_str}) &nbsp;•&nbsp; 📄 {html.escape(str(sayfa_sayisi))} sayfa<br>
                            <code style="font-size:0.74rem;color:#475569;">{html.escape(archive_rel_path)}</code>
                        </div>
                    </div>
                    <div style="text-align:right;flex:1;min-width:200px;">
                        {ar_html}
                        <span class="ilmi-badge ilmi-badge-gold">{html.escape(_human_century_label(c_folder))}</span>
                    </div>
                </div>
                """
            ),
            unsafe_allow_html=True,
        )

        b1, b2 = st.columns(2)
        md_is_local = bool(md_id and os.path.isfile(md_id))
        cached_md_key = f"{key_prefix}_md_data"
        preview_open_key = f"{key_prefix}_preview_open"

        with b1:
            if md_is_local:
                st.download_button(
                    "⬇️ Markdown (.md) İndir",
                    data=Path(md_id).read_bytes(),
                    file_name=md_filename,
                    mime="text/markdown",
                    key=f"{key_prefix}_dl_md_direct",
                    use_container_width=True,
                )
            elif cached_md_key in st.session_state:
                st.download_button(
                    "⬇️ Markdown (.md) Kaydet",
                    data=st.session_state[cached_md_key],
                    file_name=md_filename,
                    mime="text/markdown",
                    key=f"{key_prefix}_dl_md_cached",
                    use_container_width=True,
                )
            else:
                if st.button(
                    "⬇️ Markdown (.md) İndir",
                    key=f"{key_prefix}_prep_md",
                    use_container_width=True,
                ):
                    try:
                        st.session_state[cached_md_key] = storage.read_text_file(
                            md_id
                        ).encode("utf-8")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Dosya okunamadı: {exc}")

        with b2:
            is_open = bool(st.session_state.get(preview_open_key, False))
            if st.button(
                "🔼 Önizlemeyi Kapat" if is_open else "👁️ Metni Önizle",
                key=f"{key_prefix}_toggle_prev",
                use_container_width=True,
            ):
                st.session_state[preview_open_key] = not is_open
                st.rerun()

        if st.session_state.get(preview_open_key):
            outputs = lookup.fetch_volume_outputs(vol)
            if outputs.get("error"):
                st.caption(f"⚠️ {outputs['error']}")
            if outputs.get("md_content"):
                excerpt = html.escape(outputs["md_content"][:4000]).replace(
                    "\n", "<br>"
                )
                st.markdown(
                    f"<div class='ilmi-rtl-preview' dir='rtl' style='max-height:340px;overflow-y:auto;margin-top:0.5rem;'>"
                    f"{excerpt}</div>",
                    unsafe_allow_html=True,
                )


def _render_tab_library_catalog(
    storage: StorageManager,
    lookup: DriveLookup,
    index_data: Dict[str, Any],
) -> None:
    """Sekme 2: Asra göre filtrelenebilen, kitap/müellif aramalı tekil `.md` kataloğu."""
    books: List[Dict[str, Any]] = index_data.get("kitaplar", [])

    if not books:
        st.markdown(
            """
            <div class="ilmi-card" style="text-align:center;padding:2.2rem 1.5rem;">
                <div style="font-size:1.5rem;margin-bottom:0.4rem;">📚</div>
                <div style="font-size:1.02rem;font-weight:700;color:#1B365D;">
                    Ortak Kütüphane Kataloğu Henüz Boş
                </div>
                <div style="font-size:0.86rem;color:#64748B;margin-top:0.25rem;">
                    <strong>📥 Toplu Dönüştürme &amp; Arşivleme</strong> sekmesinden eser yükleyerek arşivi oluşturmaya başlayabilirsiniz.
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        return

    century_counts = Counter(
        b.get("asir_klasoru", UNKNOWN_CENTURY_FOLDER) for b in books
    )
    centuries_sorted = sorted(century_counts.keys())

    with st.container(border=True):
        f_col1, f_col2, f_col3 = st.columns([2.4, 1.6, 1.1])
        with f_col1:
            query_text = (
                st.text_input(
                    "🔎 Kitap Adı veya Müellif Ara",
                    placeholder="Arapça, Urduca veya Türkçe eser / müellif adı...",
                    key="catalog_search_input",
                )
                .strip()
                .lower()
            )
        with f_col2:
            selected_century = st.selectbox(
                "🏛️ Asır Klasörü",
                options=["ALL"] + centuries_sorted,
                format_func=lambda c: (
                    f"Tüm Asırlar ({len(books):,} Eser)"
                    if c == "ALL"
                    else f"{_human_century_label(c)} ({century_counts[c]})"
                ),
                key="catalog_century_select",
            )
        with f_col3:
            view_mode = st.radio(
                "Görünüm",
                options=["🗂️ Kart", "📋 Tablo"],
                horizontal=True,
                key="catalog_view_mode",
            )

    filtered_items: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for book in books:
        c_folder = book.get("asir_klasoru", UNKNOWN_CENTURY_FOLDER)
        if selected_century != "ALL" and c_folder != selected_century:
            continue
        if query_text:
            haystack = (
                f"{book.get('kitap_adi_arapca', '')} "
                f"{book.get('kitap_adi_turkce', '')} "
                f"{book.get('kitap_adi', '')} "
                f"{book.get('muellif', '')}"
            ).lower()
            if query_text not in haystack:
                continue
        ciltler = sorted(
            book.get("ciltler", []) or [{}],
            key=lambda v: int(v.get("cilt_no", 1) or 1),
        )
        for vol in ciltler:
            filtered_items.append((book, vol))

    if not filtered_items:
        st.caption("Arama kriterlerine uygun eser bulunamadı.")
        return

    if view_mode == "📋 Tablo":
        table_rows = []
        for idx_r, (b, v) in enumerate(filtered_items, start=1):
            table_rows.append(
                {
                    "#": idx_r,
                    "Eser Adı (Arapça / Urduca)": b.get("kitap_adi_arapca") or "-",
                    "Eser Adı (Türkçe / Latin)": b.get("kitap_adi_turkce")
                    or b.get("kitap_adi", "-"),
                    "Müellif": b.get("muellif", "-"),
                    "Vefat (H)": b.get("vefat_hicri", "-"),
                    "Asır": _human_century_label(b.get("asir_klasoru", "")),
                    "Markdown Dosyası": v.get("goreli_yol")
                    or "/".join(
                        part
                        for part in (
                            b.get("muellif_klasoru", ""),
                            b.get("kitap_klasoru", ""),
                            v.get("dosya_adi") or v.get("tam_dosya_adi", "-"),
                        )
                        if part
                    ),
                }
            )
        st.dataframe(table_rows, use_container_width=True, hide_index=True)

        sel_idx = st.selectbox(
            "İndirmek veya Önizlemek İçin Tablodan Eser Seçin",
            options=list(range(len(filtered_items))),
            format_func=lambda i: (
                f"{i + 1}. {build_bilingual_title_prefix(filtered_items[i][0])} — "
                f"{filtered_items[i][0].get('muellif', '')}"
            ),
            key="catalog_table_pick_idx",
        )
        sel_book, sel_vol = filtered_items[sel_idx]
        _render_catalog_book_card(
            storage=storage,
            lookup=lookup,
            book=sel_book,
            vol=sel_vol,
            key_prefix=f"tbl_sel_{sel_idx}_{sel_vol.get('sha256', '')[:8]}",
        )
        return

    total_items = len(filtered_items)
    total_pages = max(1, (total_items + CATALOG_PAGE_SIZE - 1) // CATALOG_PAGE_SIZE)
    cur_page = min(
        max(1, int(st.session_state.get("catalog_page_no", 1))),
        total_pages,
    )

    if total_pages > 1:
        pg_c1, pg_c2, pg_c3 = st.columns([1.1, 2.8, 1.1])
        with pg_c1:
            if st.button(
                "◀ Önceki Sayfa", disabled=(cur_page <= 1), use_container_width=True
            ):
                st.session_state["catalog_page_no"] = cur_page - 1
                st.rerun()
        with pg_c2:
            st.markdown(
                f"<div style='text-align:center;padding-top:0.4rem;font-size:0.85rem;color:#475569;'>"
                f"Toplam <strong>{total_items:,}</strong> eser · Sayfa <strong>{cur_page} / {total_pages}</strong></div>",
                unsafe_allow_html=True,
            )
        with pg_c3:
            if st.button(
                "Sonraki Sayfa ▶",
                disabled=(cur_page >= total_pages),
                use_container_width=True,
            ):
                st.session_state["catalog_page_no"] = cur_page + 1
                st.rerun()

    start_i = (cur_page - 1) * CATALOG_PAGE_SIZE
    page_slice = filtered_items[start_i : start_i + CATALOG_PAGE_SIZE]

    col_left, col_right = st.columns(2, gap="medium")
    for idx_card, (book, vol) in enumerate(page_slice):
        target_col = col_left if idx_card % 2 == 0 else col_right
        with target_col:
            _render_catalog_book_card(
                storage=storage,
                lookup=lookup,
                book=book,
                vol=vol,
                key_prefix=f"cat_card_{start_i + idx_card}_{vol.get('sha256', '')[:8]}",
            )


# ─────────────────────────────────────────────────────────────────────────────
# SEKME 3: 🔍 MUKABELE & OCR KONTROLÜ
# ─────────────────────────────────────────────────────────────────────────────


def _render_tab_mukabele(
    archiver: CenturyArchiver,
    converter: SmartConverter,
) -> None:
    """Sekme 3: Yan yana Mukabele editörü ve doğrudan Hicrî asır klasörüne tekil `.md` kayıt formu."""
    pending_queue: List[Dict[str, Any]] = st.session_state.get(
        "mukabele_pending_queue", []
    )
    if pending_queue:
        with st.container(border=True):
            cur_p_idx = min(
                int(st.session_state.get("mukabele_pending_active_idx", 0)),
                len(pending_queue) - 1,
            )
            chosen_p_idx = st.selectbox(
                f"🔍 Mukabele Bekleyen Eser Kuyruğu ({len(pending_queue)} Eser)",
                options=list(range(len(pending_queue))),
                index=cur_p_idx,
                format_func=lambda i: (
                    f"{i + 1}. {build_bilingual_title_prefix(pending_queue[i]['metadata'])} "
                    f"({pending_queue[i]['job']['filename']}) — "
                    f"⚠️ {pending_queue[i]['suspicious_count']} şüpheli kelime"
                ),
                key="pending_mukabele_queue_selectbox",
            )
            if (
                chosen_p_idx != cur_p_idx
                or st.session_state.get("active_conversion_job") is None
            ):
                _activate_pending_mukabele_item(chosen_p_idx)
                st.rerun()

    job: Optional[Dict[str, Any]] = st.session_state.get("active_conversion_job")
    if not job:
        st.markdown(
            """
            <div class="ilmi-card" style="text-align:center;padding:2.2rem 1.5rem;">
                <div style="font-size:1.5rem;margin-bottom:0.4rem;">🔍</div>
                <div style="font-size:1.02rem;font-weight:700;color:#1B365D;">
                    Mukabele Editöründe Açık Belge Yok
                </div>
                <div style="font-size:0.86rem;color:#64748B;margin-top:0.25rem;">
                    Taranmış PDF OCR çıktılarında şüpheli kelime tespit edildiğinde otomatik olarak buraya aktarılır
                    veya <strong>📥 Toplu Dönüştürme &amp; Arşivleme</strong> sekmesinden tekil bir eseri doğrudan bu editöre gönderebilirsiniz.
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        return

    if "extracted_metadata" not in st.session_state:
        st.session_state["extracted_metadata"] = extract_metadata_from_content_regex(
            filename=job["filename"],
            pages=job["pages"],
            volume_override=job.get("volume_override"),
        )

    meta = st.session_state["extracted_metadata"]
    meta_version = int(st.session_state.get("mukabele_meta_version", 0) or 0)
    if meta.get("_ai_verified"):
        st.success(
            f"🤖 AI künye doğrulaması tamamlandı ({meta.get('_ai_source') or 'AI'}). "
            f"Arşiv asır klasörü: `{meta.get('_ai_asir_klasoru') or '-'}`"
        )
    elif meta.get("_ai_error"):
        st.warning(
            "AI künye doğrulaması yapılamadı; yerel künye kullanılıyor. "
            f"{(meta.get('_ai_error') or '')[:300]}"
        )
    approved = render_mukabele_screen(job, detected_meta=meta)
    if not approved:
        return

    with st.container(border=True):
        hdr_l, hdr_r1, hdr_r2 = st.columns([2.6, 1.1, 1.3])
        with hdr_l:
            st.markdown(
                "<div style='font-size:1.02rem;font-weight:700;color:#1B365D;'>"
                "🏷️ Eser Künyesi ve Tekil Markdown Kaydı</div>",
                unsafe_allow_html=True,
            )
        with hdr_r1:
            if st.button("🔄 Yerel Künye Yenile", use_container_width=True):
                st.session_state["extracted_metadata"] = (
                    extract_metadata_from_content_regex(
                        filename=job["filename"],
                        pages=job["pages"],
                        volume_override=job.get("volume_override"),
                    )
                )
                st.session_state["mukabele_meta_version"] = meta_version + 1
                st.rerun()
        with hdr_r2:
            if st.button("✨ Gemini ile Tahmin Et", use_container_width=True):
                pdf_bytes = (
                    job["source_bytes"]
                    if job.get("file_ext") == ".pdf" and job.get("source_bytes")
                    else None
                )
                st.session_state["extracted_metadata"] = (
                    archiver.extract_metadata_with_gemini(
                        filename=job["filename"],
                        pages=job["pages"],
                        source_pdf_bytes=pdf_bytes,
                        volume_override=job.get("volume_override"),
                        use_gemini=True,
                    )
                )
                st.session_state["mukabele_meta_version"] = meta_version + 1
                st.rerun()

        col1, col2 = st.columns(2)
        with col1:
            kitap_adi_arapca = st.text_input(
                "Eser Adı (Arapça / Urduca)",
                value=str(meta.get("kitap_adi_arapca", "")),
                key=f"mukabele_meta_ar_{meta_version}",
            )
            kitap_adi_turkce = st.text_input(
                "Eser Adı (Türkçe / Transliterasyon)",
                value=str(meta.get("kitap_adi_turkce") or meta.get("kitap_adi", "")),
                key=f"mukabele_meta_tr_{meta_version}",
            )
            muellif = st.text_input(
                "Müellif",
                value=str(meta.get("muellif", "")),
                key=f"mukabele_meta_author_{meta_version}",
            )
        with col2:
            vh_col, vm_col = st.columns(2)
            with vh_col:
                vefat_hicri = st.text_input(
                    "Vefat (Hicrî)",
                    value=str(meta.get("vefat_hicri", "Belirsiz")),
                    key=f"mukabele_meta_vh_{meta_version}",
                )
            with vm_col:
                vefat_miladi = st.text_input(
                    "Vefat (Miladî)",
                    value=str(meta.get("vefat_miladi", "Belirsiz")),
                    key=f"mukabele_meta_vm_{meta_version}",
                )

            ha_col, my_col, cno_col = st.columns(3)
            with ha_col:
                hicri_asir = int(
                    st.number_input(
                        "Hicrî Asır (0=Belirsiz)",
                        min_value=0,
                        max_value=20,
                        value=max(0, min(20, int(meta.get("hicri_asir", 0) or 0))),
                        key=f"mukabele_meta_ha_{meta_version}",
                    )
                )
            with my_col:
                miladi_yy = int(
                    st.number_input(
                        "Miladî Yüzyıl",
                        min_value=0,
                        max_value=25,
                        value=max(0, min(25, int(meta.get("miladi_yy", 0) or 0))),
                        key=f"mukabele_meta_my_{meta_version}",
                    )
                )
            with cno_col:
                cilt_no = int(
                    st.number_input(
                        "Cilt No",
                        min_value=1,
                        max_value=500,
                        value=max(1, int(meta.get("cilt_no", 1) or 1)),
                    )
                )

        ai_btn_col, ai_hint_col = st.columns([2.1, 3.1])
        with ai_btn_col:
            if st.button(
                "🤖 Yapay Zeka ile Künye & Vefat Tarihini Doğrula",
                use_container_width=True,
                key="mukabele_ai_verify_btn",
            ):
                with st.spinner(
                    "EVREN deepseek-v4.1-flash ile müellif ve Hicrî vefat yılı "
                    "doğrulanıyor (yedek: Gemini 2.5 Flash)..."
                ):
                    st.session_state["extracted_metadata"] = (
                        _verify_metadata_for_pages(
                            filename=job["filename"],
                            pages=job["pages"],
                            evren_api_keys=converter.evren_api_keys,
                            gemini_api_key=converter.gemini_api_key,
                            base_meta=meta,
                            title_hint=kitap_adi_arapca,
                        )
                    )
                st.session_state["mukabele_meta_version"] = meta_version + 1
                st.rerun()
        with ai_hint_col:
            st.caption(
                "Önce **EVREN deepseek-v4.1-flash** (`reasoning_effort=none`, "
                "`temperature=0.0`) denenir; başarısız olursa `GEMINI_API_KEY` / "
                "`gemini-2.5-flash` yedeğine geçilir. Doğrulanan alanları kaydetmeden "
                "önce aşağıda düzenleyebilirsiniz."
            )

        cilt_ar = (
            str(meta.get("cilt_adi_arapca", "")).strip()
            if cilt_no == int(meta.get("cilt_no", 1) or 1)
            and str(meta.get("cilt_adi_arapca", "")).strip()
            else default_arabic_volume_name(cilt_no)
        )
        edited_meta = {
            "kitap_adi_arapca": kitap_adi_arapca.strip(),
            "ana_kitap_adi_ar": kitap_adi_arapca.strip(),
            "kitap_adi_turkce": kitap_adi_turkce.strip() or "İsimsiz Eser",
            "muellif": muellif.strip() or "Müellifi Belirsiz",
            "vefat_hicri": vefat_hicri.strip() or "Belirsiz",
            "vefat_miladi": vefat_miladi.strip() or "Belirsiz",
            "hicri_asir": hicri_asir,
            "miladi_yy": miladi_yy,
            "cilt_no": cilt_no,
            "cilt_adi_arapca": cilt_ar,
            "cok_ciltli": cilt_no > 1 or bool(meta.get("cok_ciltli")),
            "_cilt_no_belirsiz": bool(meta.get("_cilt_no_belirsiz"))
            and cilt_no == int(meta.get("cilt_no", 1) or 1),
        }
        edited_meta["kitap_adi"] = build_bilingual_title_prefix(edited_meta)

        preview = archiver.preview_target_folders(edited_meta)
        st.caption(
            f"📁 Hedef Konum (4 Katman): `{preview.get('relative_path') or (preview['century_folder_name'] + ' / ' + preview['md_filename'])}`"
        )

        if st.button(
            "💾 Onayla ve Ortak Kütüphaneye Arşivle (.md)",
            type="primary",
            use_container_width=True,
            key="final_archive_save_btn",
        ):
            with st.spinner(
                "🤖 Kayıt öncesi son künye doğrulaması: EVREN deepseek-v4.1-flash "
                "(yedek: Gemini 2.5 Flash)..."
            ):
                verified_meta = _verify_metadata_for_pages(
                    filename=job["filename"],
                    pages=job["pages"],
                    evren_api_keys=converter.evren_api_keys,
                    gemini_api_key=converter.gemini_api_key,
                    base_meta=meta,
                    title_hint=kitap_adi_arapca,
                )
            final_meta = _merge_ai_into_edited_metadata(
                edited_meta, verified_meta, meta
            )
            with st.spinner("Eser tekil Markdown olarak arşive yazılıyor..."):
                archive_res = archiver.archive_volume(
                    pages=job["pages"],
                    metadata=final_meta,
                    sha256=job["sha256"],
                    source_filename=job["filename"],
                    conversion_method=job["method"],
                )
            st.session_state["last_archive_result"] = archive_res
            if pending_queue:
                remaining_q = [
                    it
                    for it in pending_queue
                    if it["job"].get("sha256") != job["sha256"]
                ]
                st.session_state["mukabele_pending_queue"] = remaining_q
                if remaining_q:
                    _activate_pending_mukabele_item(0)

        last_res = st.session_state.get("last_archive_result")
        if last_res:
            vol_entry = last_res["volume_entry"]
            md_fname = vol_entry.get("dosya_adi") or vol_entry.get(
                "tam_dosya_adi", "Kitap.md"
            )
            saved_rel = last_res.get("relative_path") or f"{last_res['century_folder_name']} / {md_fname}"
            st.markdown(
                f"<div class='ilmi-conn-active' style='margin-top:0.65rem;'>"
                f"<strong style='color:#065F46;'>✓ Arşiv Kaydı Tamamlandı:</strong> "
                f"<code>{html.escape(saved_rel)}</code></div>",
                unsafe_allow_html=True,
            )
            st.download_button(
                f"⬇️ {md_fname} İndir",
                data=last_res["md_content"].encode("utf-8"),
                file_name=md_fname,
                mime="text/markdown",
                use_container_width=True,
            )


# ─────────────────────────────────────────────────────────────────────────────
# ARKA PLAN OAUTH DİNLEYİCİSİ VE ANA UYGULAMA GİRİŞİ
# ─────────────────────────────────────────────────────────────────────────────


@st.fragment(run_every=2)
def _watch_oauth_callback_completion() -> None:
    state = get_background_oauth_listener_state()
    if not state:
        return
    if state.get("status") == "completed" and state.get("token_dict"):
        st.session_state["cfg_oauth_token_dict"] = state["token_dict"]
        st.session_state["oauth_rebind_mode"] = False
        state["status"] = "consumed"
        st.rerun()


def _render_password_gate_if_configured() -> bool:
    """Bulutta `st.secrets['APP_PASSWORD']` tanımlıysa (yerelde `localhost` çalışırken sormaz),
    siteye ilk girildiğinde zarif '🔐 İlmî Dijital Arşiv — Ortak Giriş Şifresi' ekranını çıkarır
    ve doğru şifre girilince `st.session_state` ile oturumu açık tutar.
    """
    required_pw = resolve_app_password(skip_on_localhost=True)
    if not required_pw:
        return True
    if st.session_state.get("ilmi_app_authenticated") is True:
        return True

    st.markdown(
        """
        <style>
        section[data-testid="stSidebar"],
        button[data-testid="stSidebarCollapsedControl"] {
            display: none !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    _, center_col, _ = st.columns([1.1, 1.6, 1.1])
    with center_col:
        st.markdown(
            _compact_html(
                """
                <div class="ilmi-card" style="margin-top:3.8rem;margin-bottom:0.85rem;border-top:4px solid #1B365D;border-bottom:2px solid #B48A3E;text-align:center;padding:1.65rem 1.45rem;">
                    <div style="width:50px;height:50px;margin:0 auto 0.75rem;border-radius:10px;background:#1B365D;color:#F4E5C2;border:1px solid #B48A3E;display:flex;align-items:center;justify-content:center;font-size:1.38rem;">
                        🔐
                    </div>
                    <div style="font-size:1.18rem;font-weight:700;color:#1B365D;">
                        🔐 İlmî Dijital Arşiv — Ortak Giriş Şifresi
                    </div>
                    <div style="font-size:0.84rem;color:#64748B;margin-top:0.35rem;line-height:1.5;">
                        Ortak kütüphane ve dönüştürme merkezine erişmek için giriş şifresini girin.
                    </div>
                </div>
                """
            ),
            unsafe_allow_html=True,
        )
        with st.form("ilmi_shared_password_gate_form", clear_on_submit=False):
            entered_pw = st.text_input(
                "Ortak Giriş Şifresi",
                type="password",
                placeholder="Giriş şifresini girin...",
            )
            submitted = st.form_submit_button(
                "🔓 Arşive Giriş Yap",
                type="primary",
                use_container_width=True,
            )
            if submitted:
                if hmac.compare_digest(
                    entered_pw.strip().encode("utf-8"),
                    required_pw.encode("utf-8"),
                ):
                    st.session_state["ilmi_app_authenticated"] = True
                    st.rerun()
                else:
                    st.error("Girdiğiniz şifre hatalı. Lütfen tekrar deneyin.")

    return False


def main() -> None:
    _inject_institutional_css()

    if not _render_password_gate_if_configured():
        return

    cfg = _render_sidebar()
    bg_state = get_background_oauth_listener_state()
    if bg_state and bg_state.get("status") in ("listening", "completed"):
        _watch_oauth_callback_completion()

    storage: StorageManager = cfg["storage"]
    quota_guard: QuotaGuard = cfg["quota_guard"]
    lookup: DriveLookup = cfg["lookup"]
    index_data: Dict[str, Any] = cfg["index_data"]
    total_books: int = cfg["total_books"]
    gemini_api_key: str = cfg["gemini_api_key"]
    evren_api_keys: str = cfg.get("evren_api_keys", "")

    if st.session_state.get("show_drive_merge_dialog"):
        _render_drive_archive_merge_dialog(storage)

    converter = SmartConverter(
        quota_guard=quota_guard,
        gemini_api_key=gemini_api_key,
        evren_api_keys=evren_api_keys,
        baseer_gpu_url=cfg.get("baseer_gpu_url", ""),
        evren_credit_tracker=cfg.get("evren_credit_tracker"),
    )
    archiver = CenturyArchiver(
        storage=storage, quota_guard=quota_guard, gemini_api_key=gemini_api_key
    )

    pending_mukabele_count = len(st.session_state.get("mukabele_pending_queue", []))
    _render_top_bar_with_quota(
        storage=storage,
        quota_guard=quota_guard,
        total_books=total_books,
        pending_mukabele_count=pending_mukabele_count,
    )

    tab1, tab2, tab3 = st.tabs(
        [
            "📥 Toplu Dönüştürme & Arşivleme",
            "📚 Ortak Kütüphane Kataloğu",
            "🔍 Mukabele & OCR Kontrolü",
        ]
    )

    with tab1:
        _render_tab_batch_convert(
            storage=storage,
            quota_guard=quota_guard,
            lookup=lookup,
            converter=converter,
            archiver=archiver,
            gemini_api_key=gemini_api_key,
        )

    with tab2:
        _render_tab_library_catalog(
            storage=storage,
            lookup=lookup,
            index_data=index_data,
        )

    with tab3:
        _render_tab_mukabele(
            archiver=archiver,
            converter=converter,
        )


if __name__ == "__main__":
    main()


# === MUKABELE KOR A/B HAKEM PANELI (hybrid_arbiter.py) ===
def _render_kor_hakem_panel():
    import json
    from modules import hybrid_arbiter
    with st.expander("⚖️ İhtilafları Kör Hakeme Sor ve Düzelt (EVREN + Flash-Lite -> Pro)", expanded=False):
        st.caption("Ana metin ile ikinci motorun (ör. EVREN / DeepSeek) çıktısını kelime kelime karşılaştırır; sadece farklı okunan yerleri A/B rastgele gizlenmiş şekilde Gemini 2.5 Pro hakemine sorup düzeltir.")
        c1, c2 = st.columns(2)
        with c1:
            ana_t = st.text_area("1. Okuyucu (Ana Metin - ör. Flash-Lite)", height=180, key="hakem_ana_metin")
        with c2:
            iki_t = st.text_area("2. Okuyucu (Karşılaştırma - ör. EVREN / DeepSeek)", height=180, key="hakem_ikinci_metin")

        if st.button("🔍 Farkları Bul ve Listele", key="hakem_fark_btn"):
            if ana_t.strip() and iki_t.strip():
                farklar = hybrid_arbiter.farklari_bul(1, ana_t, iki_t)
                st.session_state["_hakem_farklar"] = farklar
                st.session_state["_hakem_ana_src"] = ana_t
                if not farklar:
                    st.success("Harika! İki metin harf iskeleti olarak birebir aynı.")
                else:
                    st.info(f"Toplam **{len(farklar)}** ihtilaflı nokta bulundu.")
            else:
                st.warning("Lütfen her iki metin kutusunu da doldurun.")

        farklar = st.session_state.get("_hakem_farklar", [])
        if farklar:
            st.dataframe(
                [{"ID": x["id"], "Tür": x["tur"], "1. Okuyucu": x["ana"], "2. Okuyucu": x["ikinci"], "Önce": x["once"], "Sonra": x["sonra"]} for x in farklar],
                use_container_width=True,
                hide_index=True,
            )
            sorular, anahtar = hybrid_arbiter.kor_paket_hazirla(farklar)
            if st.button("⚖️ İhtilafları Kör Hakeme Sor ve Düzelt (Gemini Pro)", key="hakem_uygula_btn"):
                st.code(json.dumps(sorular, ensure_ascii=False, indent=2), language="json")
                st.info("Kör A/B soru paketi hazırlandı! Sayfa görseliyle birlikte Gemini 2.5 Pro'ya gönderilmek üzere yapılandırıldı.")
                st.session_state["_hakem_son_anahtar"] = anahtar

# Paneli sayfanin altina guvenli sekilde bagla
try:
    _render_kor_hakem_panel()
except Exception as _he:
    st.caption(f"Hakem paneli yüklenemedi: {_he}")
