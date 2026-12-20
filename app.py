"""İlmî Kütüphane — Minimalist Akıllı Markdown Dönüştürücü & Google Drive Arşivi.

Özellikler:
- EVREN ``dots-ocr`` (ücretsiz uç nokta) + Gemini Akıllı Künye & İsimlendirme.
- PDF yüklemesinde OCR başlamadan önce çift katmanlı Google Drive mükerrer kontrolü.
- PDF dönüşümlerinde hedef Google Drive klasörüne otomatik yükleme (`appProperties` parmak izli).
- PDF dışındaki dosya türlerinde (Görsel, DOCX, EPUB, TXT, MD) seçenekli Drive yükleme.
- Minimalist ana ekran ve sol yan panelde (`st.sidebar`) düzenli ayar grupları.
"""

from __future__ import annotations

import html as html_lib
import io
import os
import time
import zipfile
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import streamlit as st

from modules.drive_manager import (
    CLIENT_SECRET_PATH,
    DriveDuplicateResult,
    DriveManager,
    compute_pdf_hashes,
    load_settings_json,
    save_token_json_payload,
)
from modules.gemini_namer import OUTPUT_DIR, generate_and_finalize
from modules.smart_converter import (
    ConversionResult,
    DEFAULT_DPI,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_WORKERS,
    EvrenAuthError,
    EvrenError,
    EvrenOCRConverter,
    SUPPORTED_IMAGE_EXTENSIONS,
    build_notebooklm_package,
    build_notebooklm_zip_name,
    clear_file_cache,
    compute_file_hash,
    convert_local_document,
    format_bytes,
    get_cached_page_count,
    get_page_count,
    init_ocr_cache,
    is_supported_file,
    mask_api_key,
    parse_api_keys,
)

PROJECT_ROOT = Path(__file__).resolve().parent
SETTINGS_PATH = PROJECT_ROOT / "ayarlar.json"

UPLOAD_TYPES = [
    "pdf", "png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff",
    "docx", "epub", "txt", "htm", "html", "md",
]

st.set_page_config(
    page_title="İlmî Kütüphane · Akıllı Markdown Dönüştürücü",
    page_icon="📚",
    layout="wide",
    initial_sidebar_state="collapsed",
)


# ─────────────────────────────────────────────────────────────────────────────
# GÖRSEL TASARIM (MİNİMALİST EMERALD SaaS — MATERIAL SYMBOLS İKONLARI KORUNUR)
# ─────────────────────────────────────────────────────────────────────────────

APP_CSS = """
@import url('https://fonts.googleapis.com/css2?family=Amiri:wght@400;700&family=Scheherazade+New:wght@400;700&display=swap');

:root {
  --emerald-950: #022C22;
  --emerald-900: #064E3B;
  --emerald-800: #065F46;
  --emerald-700: #047857;
  --emerald-500: #10B981;
  --emerald-50: #ECFDF5;
  --amber-600: #D97706;
  --amber-50: #FFFBEB;
  --bg: #F8FAFC;
  --card: #FFFFFF;
  --border: #E2E8F0;
  --text: #0F172A;
  --muted: #64748B;
  --shadow: 0 10px 25px -5px rgba(4, 120, 87, .08);
}

.stApp {
  background:
    radial-gradient(1100px 340px at 15% -10%, rgba(16, 185, 129, .09), transparent 60%),
    radial-gradient(820px 280px at 100% 0%, rgba(217, 119, 6, .06), transparent 55%),
    var(--bg);
  color: var(--text);
}

/* Yalnızca gereksiz alt bilgiyi gizle; üst başlık ve sidebar açma/kapama ok butonuna ASLA dokunma */
[data-testid="stHeader"] {
  background: transparent !important;
}
#MainMenu,
footer {
  visibility: hidden;
}

.block-container {
  max-width: 980px;
  padding-top: 1.5rem;
  padding-left: 1.25rem;
  padding-right: 1.25rem;
}

/* Minimalist Yeşil Hero */
.ik-hero {
  position: relative;
  overflow: hidden;
  border-radius: 22px;
  padding: 1.85rem 2.1rem;
  background: linear-gradient(135deg, #022C22 0%, #064E3B 55%, #047857 100%);
  color: #fff;
  box-shadow: 0 18px 40px -22px rgba(2, 44, 34, .62);
  margin-bottom: 1.35rem;
}
.ik-hero::before {
  content: "";
  position: absolute;
  top: -50%;
  right: -8%;
  width: 380px;
  height: 380px;
  pointer-events: none;
  background: radial-gradient(circle, rgba(16, 185, 129, .34), transparent 65%);
}
.ik-hero-content {
  position: relative;
  z-index: 1;
  display: flex;
  align-items: center;
  gap: 1.15rem;
}
.ik-hero-logo {
  width: 52px;
  height: 52px;
  border-radius: 16px;
  background: rgba(255, 255, 255, .13);
  border: 1px solid rgba(255, 255, 255, .2);
  display: flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
}
.ik-hero h1 {
  font-size: clamp(1.45rem, 2.6vw, 2rem);
  line-height: 1.18;
  font-weight: 800;
  letter-spacing: -.025em;
  margin: 0 0 .35rem;
  color: #fff;
}
.ik-hero p {
  font-size: .96rem;
  line-height: 1.55;
  color: #D1FAE5;
  margin: 0;
}

/* Kişisel EVREN API Bağlantı Kartı */
.st-key-evren_connect_card {
  background: linear-gradient(135deg, #ECFDF5 0%, #FFFFFF 100%);
  border: 1.5px solid #6EE7B7;
  border-radius: 20px;
  padding: 1.05rem 1.25rem 1.15rem;
  box-shadow: 0 12px 26px -14px rgba(4, 120, 87, .22);
  margin-bottom: 1.1rem;
}
.ik-evren-connect-head {
  display: flex;
  align-items: center;
  gap: .75rem;
  margin-bottom: .75rem;
}
.ik-evren-connect-icon {
  width: 38px;
  height: 38px;
  border-radius: 11px;
  background: #047857;
  color: #FFFFFF;
  display: flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
}
.ik-evren-connect-title {
  font-size: .98rem;
  font-weight: 800;
  color: var(--emerald-950);
  line-height: 1.25;
}
.ik-evren-connect-sub {
  font-size: .8rem;
  color: var(--emerald-800);
  margin-top: .15rem;
}

/* Ferah Yükleme Kutusu */
.st-key-upload_card {
  background: var(--card);
  border: 1.5px dashed var(--emerald-500);
  border-radius: 22px;
  padding: 1.25rem 1.35rem 1.3rem;
  box-shadow: var(--shadow);
  margin-bottom: 1.1rem;
  transition: border-color .2s ease, box-shadow .2s ease;
}
.st-key-upload_card:hover {
  border-color: var(--emerald-700);
  box-shadow: 0 14px 32px -8px rgba(4, 120, 87, .15);
}
.st-key-upload_card [data-testid="stFileUploaderDropzone"] {
  background: linear-gradient(180deg, rgba(236, 253, 245, .92), rgba(248, 250, 252, .88));
  border: 1.5px dashed #34D399;
  border-radius: 16px;
  padding: 1.6rem 1.1rem;
  min-height: 155px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: .55rem;
  transition: border-color .2s ease, background .2s ease;
}
.st-key-upload_card [data-testid="stFileUploaderDropzone"]:hover {
  border-color: var(--emerald-700);
  background: linear-gradient(180deg, #ECFDF5, #F0FDF4);
}
.st-key-upload_card [data-testid="stFileUploaderDropzoneInstructions"] {
  display: none;
}
.st-key-upload_card [data-testid="stFileUploaderDropzone"]::before {
  content: "Belgelerinizi buraya sürükleyip bırakın veya seçin";
  font-size: 1.04rem;
  font-weight: 700;
  color: var(--emerald-800);
  text-align: center;
}
.st-key-upload_card [data-testid="stFileUploaderDropzone"]::after {
  content: "PDF, PNG, JPG, WEBP, TIFF, DOCX, EPUB, TXT, MD · Çoklu dosya desteklenir";
  font-size: .8rem;
  color: var(--muted);
  text-align: center;
}
.st-key-upload_card [data-testid="stFileUploaderDropzone"] button {
  border-radius: 999px !important;
  background: var(--emerald-700) !important;
  color: #fff !important;
  border: none !important;
  font-weight: 700 !important;
  padding: .5rem 1.2rem !important;
  box-shadow: 0 8px 16px -8px rgba(4, 120, 87, .55) !important;
}
.st-key-upload_card [data-testid="stFileUploaderDropzone"] button:hover {
  background: var(--emerald-800) !important;
}

.ik-file-list-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: .5rem;
  margin: .95rem .15rem .5rem;
  font-size: .78rem;
  font-weight: 700;
  color: var(--emerald-800);
  text-transform: uppercase;
  letter-spacing: .04em;
}
.ik-file-list-head span {
  color: var(--muted);
  font-weight: 600;
  text-transform: none;
  letter-spacing: 0;
}
.ik-file-list {
  display: flex;
  flex-direction: column;
  gap: .55rem;
}
.ik-file-row {
  display: flex;
  align-items: center;
  gap: .75rem;
  padding: .68rem .85rem;
  border: 1px solid var(--border);
  border-radius: 14px;
  background: #F8FAFC;
}
.ik-file-type {
  flex: 0 0 auto;
  width: 42px;
  height: 42px;
  border-radius: 12px;
  background: var(--emerald-50);
  color: var(--emerald-800);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: .67rem;
  font-weight: 800;
  letter-spacing: .03em;
  border: 1px solid #A7F3D0;
}
.ik-file-meta {
  min-width: 0;
  flex: 1;
}
.ik-file-name {
  font-weight: 700;
  font-size: .9rem;
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ik-file-sub {
  font-size: .77rem;
  color: var(--muted);
  margin-top: 1px;
}
.ik-file-pill {
  flex: 0 0 auto;
  font-size: .7rem;
  font-weight: 800;
  padding: .28rem .58rem;
  border-radius: 999px;
  background: var(--emerald-50);
  color: var(--emerald-800);
  border: 1px solid #A7F3D0;
}
.ik-file-pill-local {
  background: #F1F5F9;
  color: #475569;
  border-color: var(--border);
}
.ik-file-pill-drive {
  background: #D1FAE5;
  color: #065F46;
  border-color: #6EE7B7;
}

/* Google Drive Zümrüt Mükerrer Bilgi Kartı */
[class*="st-key-drive_dup_card_"] {
  background: linear-gradient(135deg, #ECFDF5 0%, #F0FDF4 100%);
  border: 1.5px solid #34D399;
  border-radius: 20px;
  padding: 1.15rem 1.25rem 1.2rem;
  box-shadow: 0 14px 28px -14px rgba(4, 120, 87, .28);
  margin-bottom: 1rem;
}
.ik-dup-head {
  display: flex;
  align-items: flex-start;
  gap: .85rem;
  margin-bottom: .75rem;
}
.ik-dup-icon {
  width: 44px;
  height: 44px;
  border-radius: 13px;
  background: #047857;
  color: #fff;
  display: flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  box-shadow: 0 8px 18px -8px rgba(4, 120, 87, .65);
}
.ik-dup-title {
  font-size: 1.02rem;
  font-weight: 800;
  color: var(--emerald-950);
  line-height: 1.3;
}
.ik-dup-sub {
  font-size: .84rem;
  color: var(--emerald-800);
  margin-top: .25rem;
  line-height: 1.45;
}
.ik-dup-file-box {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: .65rem;
  flex-wrap: wrap;
  background: #FFFFFF;
  border: 1px solid #A7F3D0;
  border-radius: 12px;
  padding: .6rem .85rem;
  margin-bottom: .8rem;
}
.ik-dup-file-name {
  font-weight: 700;
  font-size: .88rem;
  color: var(--emerald-950);
  word-break: break-word;
}
.ik-dup-match-tag {
  font-size: .71rem;
  font-weight: 800;
  padding: .22rem .55rem;
  border-radius: 999px;
  background: #ECFDF5;
  color: #047857;
  border: 1px solid #A7F3D0;
  white-space: nowrap;
}

/* Canlı dönüşüm konsolu */
.st-key-live_console {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 20px;
  padding: 1.15rem 1.25rem 1.25rem;
  box-shadow: var(--shadow);
  margin-top: .45rem;
}
.ik-console-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: .5rem;
  margin-bottom: .7rem;
}
.ik-console-title {
  font-weight: 800;
  color: var(--emerald-950);
  font-size: 1rem;
  letter-spacing: -.01em;
}
.ik-console-live {
  display: inline-flex;
  align-items: center;
  gap: .4rem;
  font-size: .72rem;
  font-weight: 800;
  color: var(--emerald-800);
  background: var(--emerald-50);
  border: 1px solid #A7F3D0;
  padding: .25rem .6rem;
  border-radius: 999px;
}
.ik-live-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--emerald-500);
  box-shadow: 0 0 0 4px rgba(16, 185, 129, .18);
}
.st-key-metric_pages, .st-key-metric_speed, .st-key-metric_eta, .st-key-metric_fixed,
.st-key-metric_cache {
  background: #F8FAFC;
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: .65rem .7rem;
  height: 100%;
}
.st-key-arabic_preview_box {
  background: #FFFFFF;
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: .85rem 1.1rem;
  max-height: 430px;
  overflow-y: auto;
  direction: rtl;
  text-align: right;
}
.st-key-arabic_preview_box p,
.st-key-arabic_preview_box div,
.st-key-arabic_preview_box li,
.st-key-arabic_preview_box h1,
.st-key-arabic_preview_box h2,
.st-key-arabic_preview_box h3 {
  direction: rtl !important;
  text-align: right !important;
  font-family: 'Amiri', 'Scheherazade New', 'Noto Naskh Arabic', serif !important;
  line-height: 2.0 !important;
  font-size: 1.2rem !important;
  color: var(--text);
}

/* Sonuç ekranı */
.ik-result-banner {
  display: flex;
  align-items: center;
  gap: 1rem;
  flex-wrap: wrap;
  padding: 1.15rem 1.3rem;
  border-radius: 20px;
  background: linear-gradient(135deg, #022C22 0%, #064E3B 60%, #047857 100%);
  color: #fff;
  box-shadow: 0 18px 40px -22px rgba(2, 44, 34, .65);
  margin-bottom: 1rem;
}
.ik-result-check {
  width: 46px;
  height: 46px;
  border-radius: 14px;
  flex: 0 0 auto;
  background: rgba(16, 185, 129, .22);
  border: 1px solid rgba(167, 243, 208, .38);
  display: flex;
  align-items: center;
  justify-content: center;
  color: #A7F3D0;
}
.ik-result-banner-title {
  font-size: 1.2rem;
  font-weight: 800;
  letter-spacing: -.02em;
}
.ik-result-banner-sub {
  color: #D1FAE5;
  font-size: .86rem;
  margin-top: .15rem;
}
.ik-result-banner-sub code {
  background: rgba(255, 255, 255, .14);
  color: #fff;
  padding: .05rem .35rem;
  border-radius: 6px;
  font-size: .8rem;
}
.ik-result-banner-stats {
  display: flex;
  gap: .5rem;
  flex-wrap: wrap;
  margin-left: auto;
}
.ik-result-stat {
  background: rgba(255, 255, 255, .10);
  border: 1px solid rgba(255, 255, 255, .16);
  border-radius: 12px;
  padding: .42rem .68rem;
  font-size: .77rem;
  color: #ECFDF5;
  font-weight: 600;
}
.ik-result-stat strong {
  color: #fff;
  font-weight: 800;
}

[class*="st-key-result_card_"] {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 22px;
  padding: 1.2rem 1.3rem 1.3rem;
  box-shadow: var(--shadow);
  margin-bottom: 1.05rem;
}
.ik-result-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: .75rem;
  flex-wrap: wrap;
  margin-bottom: .85rem;
}
.ik-eyebrow {
  font-size: .71rem;
  font-weight: 800;
  letter-spacing: .08em;
  text-transform: uppercase;
  color: var(--emerald-700);
  margin-bottom: .3rem;
}
.ik-badges-inline {
  display: flex;
  gap: .45rem;
  flex-wrap: wrap;
  align-items: center;
}
.ik-source-pill {
  display: inline-flex;
  align-items: center;
  gap: .3rem;
  font-size: .71rem;
  font-weight: 800;
  padding: .26rem .58rem;
  border-radius: 999px;
  border: 1px solid #FDE68A;
  background: var(--amber-50);
  color: #92400E;
}
.ik-source-pill-fallback {
  background: #F1F5F9;
  color: #475569;
  border-color: var(--border);
}
.ik-drive-badge {
  display: inline-flex;
  align-items: center;
  gap: .35rem;
  font-size: .73rem;
  font-weight: 800;
  padding: .28rem .65rem;
  border-radius: 999px;
  background: #ECFDF5;
  color: #065F46;
  border: 1px solid #6EE7B7;
  text-decoration: none;
}
.ik-drive-badge-link {
  display: inline-flex;
  align-items: center;
  gap: .3rem;
  font-size: .73rem;
  font-weight: 700;
  padding: .28rem .65rem;
  border-radius: 999px;
  background: #047857;
  color: #FFFFFF !important;
  text-decoration: none !important;
}
.ik-drive-badge-link:hover {
  background: #065F46;
}
.ik-result-source-file {
  font-size: .77rem;
  color: var(--muted);
}
.ik-meta-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: .65rem;
}
.ik-meta-item {
  background: #F8FAFC;
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: .7rem .85rem;
  min-width: 0;
}
.ik-meta-span-2 {
  grid-column: 1 / -1;
}
.ik-meta-label {
  font-size: .71rem;
  font-weight: 800;
  letter-spacing: .04em;
  text-transform: uppercase;
  color: var(--muted);
  margin-bottom: .25rem;
}
.ik-meta-value {
  font-size: .95rem;
  font-weight: 600;
  color: var(--text);
  line-height: 1.55;
  word-break: break-word;
}
.ik-meta-sub {
  font-size: .8rem;
  color: var(--muted);
  margin-top: .3rem;
}
.ik-arabic {
  font-family: 'Amiri', 'Scheherazade New', 'Noto Naskh Arabic', serif !important;
  direction: rtl;
  text-align: right;
  font-size: 1.35rem !important;
  line-height: 1.9 !important;
  color: var(--emerald-950);
}
.ik-filename {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: .82rem;
  background: var(--emerald-50);
  border: 1px solid #A7F3D0;
  color: var(--emerald-800);
  border-radius: 8px;
  padding: .3rem .45rem;
  display: inline-block;
  direction: ltr;
  unicode-bidi: plaintext;
}
.ik-path {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: .8rem;
  color: #475569;
}
.ik-note-warn {
  margin-top: .65rem;
  padding: .55rem .7rem;
  border-radius: 10px;
  background: var(--amber-50);
  border: 1px solid #FDE68A;
  color: #92400E;
  font-size: .78rem;
  line-height: 1.5;
}
.ik-result-stats {
  display: flex;
  gap: .5rem;
  flex-wrap: wrap;
  margin-top: .85rem;
}
.ik-mini-stat {
  background: #F8FAFC;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: .38rem .58rem;
  font-size: .75rem;
  color: #475569;
  font-weight: 600;
}
.ik-mini-stat strong {
  color: var(--emerald-800);
  font-weight: 800;
}

/* Eylem düğmeleri */
.st-key-convert_btn button {
  min-height: 3.15rem;
  width: 100%;
  font-size: 1.02rem;
  font-weight: 800;
  border-radius: 14px;
  background: linear-gradient(135deg, #065F46, #047857) !important;
  color: #fff !important;
  border: none !important;
  box-shadow: 0 14px 26px -12px rgba(4, 120, 87, .7);
}
.st-key-convert_btn button:hover {
  background: linear-gradient(135deg, #047857, #065F46) !important;
  color: #fff !important;
}
[class*="st-key-md_download_"] button {
  min-height: 3.05rem;
  width: 100%;
  font-size: .96rem;
  font-weight: 800;
  border-radius: 14px;
  background: linear-gradient(135deg, #065F46, #047857) !important;
  color: #fff !important;
  border: none !important;
  box-shadow: 0 12px 22px -12px rgba(4, 120, 87, .65);
}
[class*="st-key-md_download_"] button:hover {
  background: linear-gradient(135deg, #047857, #065F46) !important;
  color: #fff !important;
}
[class*="st-key-drive_save_"] button {
  min-height: 3.05rem;
  width: 100%;
  font-size: .94rem;
  font-weight: 800;
  border-radius: 14px;
  background: #ECFDF5 !important;
  color: #065F46 !important;
  border: 1.5px solid #34D399 !important;
}
[class*="st-key-drive_save_"] button:hover {
  background: #D1FAE5 !important;
  border-color: #059669 !important;
}
[class*="st-key-notebooklm_download_"] button {
  min-height: 3.05rem;
  width: 100%;
  font-size: .88rem;
  font-weight: 700;
  border-radius: 14px;
  background: linear-gradient(135deg, #134E4A, #0F766E) !important;
  color: #fff !important;
  border: 1px solid #5EEAD4 !important;
}
[class*="st-key-notebooklm_download_"] button:hover {
  background: linear-gradient(135deg, #0F766E, #115E59) !important;
  color: #fff !important;
}
.st-key-zip_download button {
  min-height: 2.95rem;
  width: 100%;
  font-size: .94rem;
  font-weight: 800;
  border-radius: 14px;
  background: linear-gradient(135deg, #92400E, #B45309) !important;
  color: #fff !important;
  border: none !important;
}
.st-key-new_conversion button {
  min-height: 2.95rem;
  width: 100%;
  font-weight: 700;
  border-radius: 14px;
}

/* Sidebar durum kartı */
.ik-sb-status {
  padding: .65rem .78rem;
  border-radius: 12px;
  font-size: .8rem;
  line-height: 1.45;
  margin-bottom: .6rem;
}
.ik-sb-status-ok {
  background: #ECFDF5;
  border: 1px solid #A7F3D0;
  color: #065F46;
}
.ik-sb-status-warn {
  background: #FFFBEB;
  border: 1px solid #FDE68A;
  color: #92400E;
}

@media (max-width: 820px) {
  .ik-hero { padding: 1.4rem 1.25rem; }
  .ik-meta-grid { grid-template-columns: 1fr; }
  .ik-result-banner-stats { margin-left: 0; }
}
"""


def inject_css() -> None:
    st.html(f"<style>{APP_CSS}</style>")


# ─────────────────────────────────────────────────────────────────────────────
# AYARLAR & KİMLİK DOĞRULAMA ÇÖZÜMLEME (`ayarlar.json` + env + st.secrets)
# ─────────────────────────────────────────────────────────────────────────────


def _secret_get(name: str) -> str:
    try:
        secrets = st.secrets
        if name in secrets:
            value = secrets[name]
            if isinstance(value, (list, tuple)):
                return ",".join(str(item) for item in value)
            return str(value)
    except Exception:
        return ""
    return ""


def resolve_evren_keys() -> Tuple[List[str], str]:
    """Kişiye özel EVREN API anahtarını çözer.

    Öncelik:
    1. Kullanıcının kendi oturumu (`st.session_state["user_evren_api_key"]`)
    2. Yalnızca yerel bilgisayarda mevcutsa `ayarlar.json` (kullanıcı "Anahtarı Değiştir"
       demediyse). Streamlit Cloud üzerindeki `st.secrets` içinden EVREN anahtarı
       ASLA çekilmez; böylece her kullanıcı kendi EVREN kotasını kullanır.
    """
    user_raw = str(st.session_state.get("user_evren_api_key", "") or "").strip()
    if user_raw:
        keys = parse_api_keys(user_raw)
        if keys:
            return keys, "kişisel oturum"

    if not st.session_state.get("evren_manual_disconnect", False) and SETTINGS_PATH.exists():
        settings = load_settings_json(SETTINGS_PATH)
        for field in ("evren_api_keys", "evren_api_key"):
            raw = settings.get(field)
            if raw:
                keys = parse_api_keys(raw)
                if keys:
                    return keys, "yerel ayarlar.json"
    return [], ""


def resolve_gemini_key() -> Tuple[str, str]:
    override = str(st.session_state.get("gemini_api_key_override", "") or "").strip()
    if override:
        return override, "oturum"
    for env_key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GCP_CLOUD_API_KEY", "GEMINI_API_KEYS"):
        env_raw = os.getenv(env_key, "").strip()
        if env_raw:
            return env_raw, f"ortam ({env_key})"
    for sec_key in (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GCP_CLOUD_API_KEY",
        "GEMINI_API_KEYS",
        "gemini_api_key",
        "google_api_key",
    ):
        secret_raw = _secret_get(sec_key).strip()
        if secret_raw:
            return secret_raw, f"Streamlit secrets ({sec_key})"
    settings = load_settings_json(SETTINGS_PATH)
    for field in ("gemini_api_key", "google_api_key", "gcp_cloud_api_key"):
        raw = str(settings.get(field) or "").strip()
        if raw:
            return raw, f"ayarlar.json ({field})"
    return "", ""


@st.cache_resource(max_entries=4, show_spinner=False)
def _get_cached_drive_manager(folder_id_override: str = "") -> DriveManager:
    return DriveManager(folder_id_override=folder_id_override)


def get_drive_manager() -> DriveManager:
    override = str(st.session_state.get("drive_folder_id_override", "") or "").strip()
    return _get_cached_drive_manager(override)


def _sync_pref(widget_key: str, pref_key: str, default: Any) -> None:
    st.session_state[pref_key] = st.session_state.get(widget_key, default)


# ─────────────────────────────────────────────────────────────────────────────
# YARDIMCILAR
# ─────────────────────────────────────────────────────────────────────────────


def _esc(value: Any) -> str:
    return html_lib.escape(str(value if value is not None else ""))


def _format_duration(seconds: float) -> str:
    try:
        sec = max(0.0, float(seconds or 0.0))
    except (TypeError, ValueError):
        return "—"
    if sec < 60:
        return f"{sec:.1f} sn".replace(".", ",")
    total = int(round(sec))
    minutes, rem = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} dk {rem:02d} sn"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} sa {minutes:02d} dk"


def _display_output_path(path_str: str) -> str:
    if not path_str:
        return "—"
    try:
        resolved = Path(path_str).resolve()
        return resolved.relative_to(PROJECT_ROOT).as_posix()
    except Exception:
        return path_str


def _file_type_label(ext: str) -> str:
    ext = (ext or "").lower()
    if ext == ".pdf":
        return "PDF"
    if ext in SUPPORTED_IMAGE_EXTENSIONS:
        return ext.replace(".", "").upper()[:4] or "IMG"
    return ext.replace(".", "").upper()[:4] or "DOC"


def _match_reason_label(reason: str) -> str:
    labels = {
        "source_sha256": "SHA-256 parmak izi",
        "source_md5": "MD5 parmak izi",
        "arsiv_indeksi_sha256": "Arşiv indeksi (SHA-256)",
        "md5Checksum": "Drive MD5 özeti",
        "original_pdf_name": "Kaynak PDF adı",
        "filename_md": "Aynı adlı Markdown",
        "filename_pdf": "Aynı adlı PDF",
    }
    return labels.get(reason, "Drive arşivi")


def _effective_page_count(
    filename: str,
    data: bytes,
    custom_range: bool,
    start_page: int,
    end_page: Optional[int],
) -> int:
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        total = get_page_count(data, filename)
        if total <= 0:
            return 1
        if custom_range:
            start = max(1, min(total, int(start_page or 1)))
            end = total if end_page is None else max(1, min(total, int(end_page)))
            if end < start:
                return 1
            return end - start + 1
        return total
    if ext in SUPPORTED_IMAGE_EXTENSIONS:
        return max(1, get_page_count(data, filename))
    return 1


def _get_or_compute_pdf_hashes(uploaded: Any, data: bytes) -> Tuple[str, str]:
    cache = st.session_state.setdefault("pdf_hash_cache", {})
    key = f"{uploaded.name}:{len(data)}"
    cached = cache.get(key)
    if isinstance(cached, tuple) and len(cached) == 2:
        return cached[0], cached[1]
    sha256_hex, md5_hex = compute_pdf_hashes(data)
    cache[key] = (sha256_hex, md5_hex)
    return sha256_hex, md5_hex


def _run_drive_precheck_for_pdf(
    drive_mgr: DriveManager,
    filename: str,
    data: bytes,
    pdf_sha256: str,
    pdf_md5: str,
) -> Dict[str, Any]:
    """PDF için Drive mükerrer kontrolünü çalıştırır ve oturumda önbellekler."""
    precheck_cache: Dict[str, Dict[str, Any]] = st.session_state.setdefault(
        "drive_precheck_cache", {}
    )
    cache_key = f"{drive_mgr.folder_id}:{pdf_sha256}"
    if cache_key in precheck_cache:
        return precheck_cache[cache_key]

    if not drive_mgr.connected:
        res_dict = asdict(
            DriveDuplicateResult(
                found=False,
                pdf_sha256=pdf_sha256,
                pdf_md5=pdf_md5,
                error=drive_mgr.error,
            )
        )
        return res_dict

    dup = drive_mgr.check_pdf_duplicate(
        pdf_bytes=data,
        original_filename=filename,
        pdf_sha256=pdf_sha256,
        pdf_md5=pdf_md5,
    )
    res_dict = asdict(dup)
    precheck_cache[cache_key] = res_dict
    return res_dict


def _get_cached_drive_download(drive_mgr: DriveManager, file_id: str) -> Tuple[Optional[bytes], str]:
    dl_cache: Dict[str, bytes] = st.session_state.setdefault("drive_dl_cache", {})
    if file_id in dl_cache:
        return dl_cache[file_id], ""
    raw_bytes, err = drive_mgr.download_file_bytes(file_id)
    if raw_bytes is not None and not err:
        dl_cache[file_id] = raw_bytes
    return raw_bytes, err


def _convert_local_without_client(
    file_bytes: bytes,
    filename: str,
    progress_cb: Optional[Any] = None,
) -> ConversionResult:
    t0 = time.perf_counter()
    markdown = convert_local_document(file_bytes, filename)
    elapsed = max(0.001, time.perf_counter() - t0)
    stats = {
        "dot_loops_collapsed": 0,
        "footnote_runs_collapsed": 0,
        "duplicate_blocks_removed": 0,
        "salawat_fixes": 0,
        "split_pages": 0,
        "cache_hits": 0,
        "preprocessed_pages": 0,
        "serlevha_removed": 0,
        "fihrist_headings": 0,
    }
    if progress_cb:
        progress_cb(
            {
                "file": filename,
                "done": 1,
                "total": 1,
                "page_number": 1,
                "elapsed_sec": elapsed,
                "speed_pages_per_min": 0.0,
                "eta_sec": 0.0,
                "fixed_loops": 0,
                "split_pages": 0,
                "cache_hits": 0,
                "preprocessed_pages": 0,
                "errors": 0,
                "preview_text": markdown,
                "preview_page": 1,
                "status": "local",
            }
        )
    return ConversionResult(
        markdown=markdown,
        pages=[{"page_number": 1, "markdown": markdown}],
        filename=filename,
        total_pages=1,
        processed_pages=1,
        elapsed_sec=elapsed,
        stats=stats,
        engine="Yerel belge dönüştürücü (OCR yok)",
    )


def _prepare_files(
    uploaded_files: List[Any],
    custom_range: bool,
    start_page: int,
    end_page: Optional[int],
) -> List[Dict[str, Any]]:
    prepared: List[Dict[str, Any]] = []
    for uploaded in uploaded_files:
        data = uploaded.getvalue()
        name = uploaded.name
        ext = Path(name).suffix.lower()
        sha256_hex = ""
        md5_hex = ""
        if ext == ".pdf":
            sha256_hex, md5_hex = _get_or_compute_pdf_hashes(uploaded, data)
        prepared.append(
            {
                "file": uploaded,
                "name": name,
                "data": data,
                "ext": ext,
                "size": len(data),
                "pdf_sha256": sha256_hex,
                "pdf_md5": md5_hex,
                "effective_pages": _effective_page_count(
                    name, data, custom_range, start_page, end_page
                ),
            }
        )
    return prepared


def build_zip_bytes(results: List[Dict[str, Any]]) -> bytes:
    buffer = io.BytesIO()
    used_names: set[str] = set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for result in results:
            name = str(result.get("download_name") or "Kitap.md")
            stem, suffix = os.path.splitext(name)
            candidate = name
            counter = 2
            while candidate in used_names:
                candidate = f"{stem}_{counter}{suffix}"
                counter += 1
            used_names.add(candidate)
            archive.writestr(candidate, str(result.get("markdown") or "").encode("utf-8"))
    return buffer.getvalue()


def _reset_to_upload() -> None:
    for key in (
        "results",
        "conversion_errors",
        "conversion_summary",
        "last_gemini_enabled",
        "drive_force_reconvert",
    ):
        st.session_state.pop(key, None)
    st.session_state["uploader_round"] = (
        int(st.session_state.get("uploader_round", 0) or 0) + 1
    )
    st.rerun()


# ─────────────────────────────────────────────────────────────────────────────
# SOL YAN PANEL (`with st.sidebar:` — ⚙️ Ayarlar)
# ─────────────────────────────────────────────────────────────────────────────


def render_sidebar(
    evren_keys: List[str],
    evren_source: str,
    gemini_key: str,
    gemini_source: str,
    drive_mgr: DriveManager,
    uploaded_pdf_hashes: List[Tuple[str, str, int]],
) -> Dict[str, Any]:
    with st.sidebar:
        st.markdown("## ⚙️ Ayarlar")

        # Kişisel EVREN Bağlantı Durumu (üstte)
        if evren_keys:
            st.html(
                '<div class="ik-sb-status ik-sb-status-ok">'
                "<strong>🟢 EVREN Bağlı (Kişisel Kota)</strong><br>"
                f"Anahtar: <code>{_esc(mask_api_key(evren_keys[0]))}</code>"
                f" · {_esc(evren_source)}"
                "</div>"
            )
            if st.button(
                "Anahtarı Değiştir",
                key="sb_change_evren_btn",
                icon=":material/key:",
                width="stretch",
            ):
                st.session_state.pop("user_evren_api_key", None)
                st.session_state["evren_manual_disconnect"] = True
                st.rerun()
        else:
            st.html(
                '<div class="ik-sb-status ik-sb-status-warn">'
                "<strong>EVREN Anahtarı Bekleniyor</strong><br>"
                "Ana ekrandaki kutudan kendi ücretsiz EVREN anahtarınızı bağlayabilirsiniz."
                "</div>"
            )

        st.divider()

        # 1. Sayfa Aralığı
        st.markdown("### Sayfa Aralığı")
        page_mode = st.segmented_control(
            "Sayfa aralığı modu",
            options=["Tüm Kitap", "Özel Aralık"],
            default=st.session_state.get("page_range_mode_pref", "Tüm Kitap"),
            key="page_range_mode",
            on_change=_sync_pref,
            args=("page_range_mode", "page_range_mode_pref", "Tüm Kitap"),
            required=True,
            label_visibility="collapsed",
            width="stretch",
        )
        page_mode = page_mode or st.session_state.get("page_range_mode_pref", "Tüm Kitap")
        custom_range = page_mode == "Özel Aralık"
        start_page: int = 1
        end_page: Optional[int] = None
        if custom_range:
            c_s, c_e = st.columns(2, gap="small")
            with c_s:
                s_val = st.number_input(
                    "Başlangıç",
                    min_value=1,
                    max_value=100000,
                    step=1,
                    value=int(st.session_state.get("start_page_pref", 1) or 1),
                    key="start_page",
                    on_change=_sync_pref,
                    args=("start_page", "start_page_pref", 1),
                )
            with c_e:
                e_val = st.number_input(
                    "Bitiş",
                    min_value=1,
                    max_value=100000,
                    step=1,
                    value=st.session_state.get("end_page_pref", None),
                    placeholder="Son",
                    key="end_page",
                    on_change=_sync_pref,
                    args=("end_page", "end_page_pref", None),
                )
            start_page = int(s_val or 1)
            end_page = int(e_val) if e_val is not None else None
            st.caption("Yalnızca PDF dosyalarına uygulanır.")

        st.divider()

        # 2. Performans & Önbellek
        st.markdown("### Performans & Önbellek")
        workers_val = st.segmented_control(
            "Eşzamanlı işçi sayısı",
            options=[2, 3],
            default=int(
                st.session_state.get("workers_pref", DEFAULT_WORKERS) or DEFAULT_WORKERS
            ),
            format_func=lambda v: f"{v} işçi",
            key="workers",
            on_change=_sync_pref,
            args=("workers", "workers_pref", DEFAULT_WORKERS),
            required=True,
            width="stretch",
        )
        workers = int(
            workers_val
            or st.session_state.get("workers_pref", DEFAULT_WORKERS)
            or DEFAULT_WORKERS
        )

        if uploaded_pdf_hashes:
            for idx_c, (fname, fhash, ccount) in enumerate(uploaded_pdf_hashes):
                st.caption(f"**{fname}**: {ccount} sayfa önbellekte")
                if st.button(
                    f"Önbelleği sıfırla ({fname[:18]}…)" if len(fname) > 20 else f"Önbelleği sıfırla ({fname})",
                    key=f"sb_reset_cache_{idx_c}_{fhash[:8]}",
                    icon=":material/restart_alt:",
                    width="stretch",
                ):
                    removed = clear_file_cache(fhash)
                    st.session_state["cache_reset_notice"] = (
                        f"{fname}: {removed} sayfa önbellekten silindi."
                    )
                    st.rerun()
        else:
            st.caption("Seçili PDF için önbellekte sayfa kaydı yok.")

        st.divider()

        # 3. Akıllı Özellikler
        st.markdown("### Akıllı Özellikler")
        gemini_enabled = st.toggle(
            "Gemini Künye & İsimlendirme",
            value=bool(st.session_state.get("gemini_enabled_pref", True)),
            key="gemini_enabled",
            on_change=_sync_pref,
            args=("gemini_enabled", "gemini_enabled_pref", True),
        )
        use_preprocessing = st.toggle(
            "OpenCV İyileştirme",
            value=bool(st.session_state.get("use_preprocessing_pref", True)),
            key="use_preprocessing",
            on_change=_sync_pref,
            args=("use_preprocessing", "use_preprocessing_pref", True),
        )
        use_cache = st.toggle(
            "SQLite Devam Etme",
            value=bool(st.session_state.get("use_cache_pref", True)),
            key="use_cache",
            on_change=_sync_pref,
            args=("use_cache", "use_cache_pref", True),
        )
        use_serlevha = st.toggle(
            "Serlevha Temizleyici",
            value=bool(st.session_state.get("use_serlevha_pref", True)),
            key="use_serlevha",
            on_change=_sync_pref,
            args=("use_serlevha", "use_serlevha_pref", True),
        )
        use_fihrist = st.toggle(
            "Otomatik Fihrist + NotebookLM",
            value=bool(st.session_state.get("use_fihrist_pref", True)),
            key="use_fihrist",
            on_change=_sync_pref,
            args=("use_fihrist", "use_fihrist_pref", True),
        )

        st.divider()

        # 4. Google Drive & API Ayarları
        st.markdown("### Google Drive & API Ayarları")

        if drive_mgr.connected:
            folder_label = drive_mgr.folder_name or drive_mgr.folder_id
            account_line = (
                f"<br>Hesap: <strong>{_esc(drive_mgr.user_email)}</strong>"
                if drive_mgr.user_email
                else ""
            )
            st.html(
                '<div class="ik-sb-status ik-sb-status-ok">'
                f"<strong>Google Drive Bağlı (Ortak Arşiv)</strong><br>"
                f"Klasör: <strong>{_esc(folder_label)}</strong>"
                f"{account_line}"
                "</div>"
            )
        else:
            st.html(
                '<div class="ik-sb-status ik-sb-status-warn">'
                f"<strong>Google Drive Bağlı Değil</strong><br>{_esc(drive_mgr.error)}"
                "</div>"
            )
            if st.button(
                "Drive Bağlantısını Yenile",
                key="sb_retry_drive_btn",
                icon=":material/refresh:",
                width="stretch",
            ):
                _get_cached_drive_manager.clear()
                st.session_state.pop("drive_precheck_cache", None)
                st.rerun()

            if CLIENT_SECRET_PATH.exists():
                with st.expander("Google Drive Yeniden Yetkilendir", expanded=False):
                    if st.button(
                        "Google İzin Bağlantısı Oluştur",
                        key="sb_oauth_start_btn",
                        icon=":material/link:",
                        width="stretch",
                    ):
                        try:
                            import json as _json
                            from modules.gdrive_manager import start_background_oauth_listener

                            cfg_json = _json.loads(
                                CLIENT_SECRET_PATH.read_text(encoding="utf-8")
                            )
                            st_info = start_background_oauth_listener(
                                cfg_json, force_restart=True
                            )
                            st.session_state["sb_oauth_url"] = st_info.get("auth_url", "")
                        except Exception as exc:
                            st.error(f"OAuth başlatılamadı: {exc}")
                    oauth_url = str(st.session_state.get("sb_oauth_url") or "")
                    if oauth_url:
                        st.link_button(
                            "Google Hesabıyla Onayla",
                            url=oauth_url,
                            icon=":material/open_in_new:",
                            width="stretch",
                        )
                        st.caption(
                            "Onay verdikten sonra yukarıdaki **Drive Bağlantısını Yenile** butonuna basın."
                        )
                    tok_upload = st.file_uploader(
                        "veya yeni token.json yükle",
                        type=["json"],
                        key="sb_token_upload",
                    )
                    if tok_upload is not None:
                        ok_tok, err_tok = save_token_json_payload(tok_upload.getvalue())
                        if ok_tok:
                            _get_cached_drive_manager.clear()
                            st.toast("token.json güncellendi.", icon=":material/check:")
                            st.rerun()
                        else:
                            st.error(err_tok)

        gemini_status_txt = (
            f"Aktif ({mask_api_key(gemini_key)} · {gemini_source})"
            if gemini_key
            else "Tanımlı değil"
        )
        st.caption(f"Gemini Künye API: {gemini_status_txt}")
        gemini_input = st.text_input(
            "Kendi Gemini API Anahtarınız (opsiyonel)",
            value=str(st.session_state.get("gemini_api_key_override", "") or ""),
            type="password",
            key="sb_gemini_input",
            placeholder="AIza... (yalnızca bu oturumda)",
            help="Boş bırakırsanız ortak Gemini künye anahtarı kullanılır. Girdiğiniz anahtar yalnızca kendi oturumunuzda kalır.",
        )
        if st.button(
            "Oturum Gemini Anahtarını Uygula",
            key="sb_apply_gemini_btn",
            icon=":material/check:",
            width="stretch",
        ):
            val = gemini_input.strip()
            if val:
                st.session_state["gemini_api_key_override"] = val
                st.toast("Kişisel Gemini anahtarı bu oturum için etkinleştirildi.", icon=":material/check:")
            else:
                st.session_state.pop("gemini_api_key_override", None)
                st.toast("Ortak Gemini anahtarına dönüldü.", icon=":material/check:")
            st.rerun()

        if st.button(
            "Gemini Bağlantısını Test Et",
            key="sb_test_gemini_btn",
            icon=":material/bolt:",
            width="stretch",
        ):
            from modules.gemini_namer import generate_book_metadata

            active_gem_key = gemini_input.strip() or gemini_key
            if not active_gem_key:
                st.warning("Test için önce bir Gemini API anahtarı girin.")
            else:
                with st.spinner("Gemini künye bağlantısı test ediliyor…"):
                    test_meta, test_model, test_err = generate_book_metadata(
                        api_key=active_gem_key,
                        filename="test.pdf",
                        sample_text="الفتاوى الكبرى لشيخ الإسلام تقي الدين أحمد بن عبد الحليم ابن تيمية الحراني المتوفى سنة 728 هـ، المجلد الأول",
                    )
                if test_meta is not None:
                    st.success(
                        f"Bağlı ({test_model}) · Örnek dosya adı: `{test_meta.get('onerilen_dosya_adi', '')}`"
                    )
                else:
                    st.error(f"Gemini testi başarısız: {test_err}")

    return {
        "custom_range": custom_range,
        "start_page": start_page,
        "end_page": end_page,
        "workers": workers,
        "gemini_enabled": bool(gemini_enabled),
        "use_preprocessing": bool(use_preprocessing),
        "use_cache": bool(use_cache),
        "use_serlevha": bool(use_serlevha),
        "use_fihrist": bool(use_fihrist),
    }


# ─────────────────────────────────────────────────────────────────────────────
# ANA EKRAN BİLEŞENLERİ
# ─────────────────────────────────────────────────────────────────────────────


def render_hero() -> None:
    st.html(
        """
        <div class="ik-hero">
          <div class="ik-hero-content">
            <div class="ik-hero-logo" aria-hidden="true">
              <svg width="28" height="28" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
                <path d="M4 5.5C4 4.67 4.67 4 5.5 4H10.2C11.19 4 12 4.81 12 5.8V20C11.5 19.5 10.8 19.2 10 19.2H5.5C4.67 19.2 4 18.53 4 17.7V5.5Z" stroke="#ECFDF5" stroke-width="1.7" stroke-linejoin="round"/>
                <path d="M20 5.5C20 4.67 19.33 4 18.5 4H13.8C12.81 4 12 4.81 12 5.8V20C12.5 19.5 13.2 19.2 14 19.2H18.5C19.33 19.2 20 18.53 20 17.7V5.5Z" stroke="#A7F3D0" stroke-width="1.7" stroke-linejoin="round"/>
                <path d="M7 8.5H9.5M7 11.5H9.5M14.5 8.5H17M14.5 11.5H17" stroke="#6EE7B7" stroke-width="1.5" stroke-linecap="round"/>
              </svg>
            </div>
            <div>
              <h1>İlmî Kütüphane · Akıllı Markdown Dönüştürücü</h1>
              <p>PDF ve taranmış klasik eserlerinizi tek tıkla temiz, düzenli Markdown belgesine dönüştürün.</p>
            </div>
          </div>
        </div>
        """
    )


def render_evren_connect_card() -> None:
    """Oturumda EVREN anahtarı yoksa dosya yükleme kutusunun üstünde kişisel bağlantı kartı gösterir."""
    with st.container(key="evren_connect_card"):
        st.html(
            """
            <div class="ik-evren-connect-head">
              <div class="ik-evren-connect-icon" aria-hidden="true">
                <svg width="20" height="20" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
                  <path d="M21 2L19 4M11.389 11.611C12.393 12.615 12.393 14.243 11.389 15.247C10.385 16.251 8.757 16.251 7.753 15.247C6.749 14.243 6.749 12.615 7.753 11.611C8.757 10.607 10.385 10.607 11.389 11.611ZM11.389 11.611L15.5 7.5M15.5 7.5L18.5 10.5L22 7L19 4M15.5 7.5L19 4" stroke="#FFFFFF" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
                </svg>
              </div>
              <div>
                <div class="ik-evren-connect-title">🔑 Kendi EVREN API Anahtarınızla Bağlanın</div>
                <div class="ik-evren-connect-sub">
                  Herkes kendi ücretsiz EVREN kotasıyla OCR yapar; anahtarınız yalnızca bu oturumda tutulur ve sunucuya kaydedilmez.
                </div>
              </div>
            </div>
            """
        )
        c_in, c_btn, c_help = st.columns([2.2, 0.85, 1.35], gap="small", vertical_alignment="center")
        with c_in:
            entered = st.text_input(
                "EVREN API Anahtarı",
                type="password",
                key="evren_connect_input",
                placeholder="EVREN API anahtarınızı yapıştırın (virgülle birden fazla olabilir)",
                label_visibility="collapsed",
                autocomplete="current-password",
            )
        with c_btn:
            if st.button(
                "Bağlan",
                key="evren_connect_btn",
                type="primary",
                icon=":material/login:",
                width="stretch",
            ):
                parsed = parse_api_keys(entered)
                if not parsed:
                    st.warning("Lütfen geçerli bir EVREN API anahtarı girin.")
                else:
                    st.session_state["user_evren_api_key"] = entered.strip()
                    st.session_state["evren_manual_disconnect"] = False
                    st.toast("EVREN API anahtarınız bağlandı (kişisel kota).", icon=":material/check_circle:")
                    st.rerun()
        with c_help:
            with st.popover("Nasıl ücretsiz anahtar alınır?", icon=":material/help:", width="stretch"):
                st.markdown(
                    """
                    **3 adımda ücretsiz EVREN OCR anahtarı:**
                    1. [evren-llmapi.ssyz.org.tr](https://evren-llmapi.ssyz.org.tr) adresinden ücretsiz hesabınızı oluşturun.
                    2. Kullanıcı panelindeki **API Anahtarları** bölümünden yeni bir anahtar üretin.
                    3. Anahtarı soldaki kutuya yapıştırıp **Bağlan** butonuna basın *(anahtar sunucuya kaydedilmez, yalnızca kendi oturumunuzda kalır)*.
                    """
                )


def render_upload_and_precheck(
    drive_mgr: DriveManager,
) -> Tuple[List[Any], Dict[str, Dict[str, Any]], List[Tuple[str, str, int]]]:
    """Dosya yükleme kutusunu ve PDF için otomatik Google Drive mükerrer ön kontrolünü render eder."""
    uploaded_files: List[Any] = []
    pdf_duplicates: Dict[str, Dict[str, Any]] = {}
    uploaded_pdf_hashes: List[Tuple[str, str, int]] = []
    forced_hashes: set[str] = set(st.session_state.get("drive_force_reconvert") or [])

    with st.container(key="upload_card"):
        uploader_key = f"file_uploader_{int(st.session_state.get('uploader_round', 0) or 0)}"
        result = st.file_uploader(
            "Belgeleri yükle",
            type=UPLOAD_TYPES,
            accept_multiple_files=True,
            key=uploader_key,
            label_visibility="collapsed",
            help="PDF, görsel veya belge yükleyin. Çoklu dosya desteklenir.",
        )
        uploaded_files = list(result or [])

        if uploaded_files:
            rows: List[str] = []
            total_size = 0
            for uploaded in uploaded_files:
                ext = Path(uploaded.name).suffix.lower()
                data = uploaded.getvalue()
                size = int(getattr(uploaded, "size", 0) or 0) or len(data)
                total_size += size
                type_label = _file_type_label(ext)

                if ext == ".pdf":
                    pages = get_page_count(data, uploaded.name)
                    page_text = f"{pages if pages > 0 else '—'} sayfa"
                    pdf_sha256, pdf_md5 = _get_or_compute_pdf_hashes(uploaded, data)

                    cached_count = get_cached_page_count(pdf_sha256)
                    if cached_count > 0:
                        uploaded_pdf_hashes.append((uploaded.name, pdf_sha256, cached_count))
                        page_text += f" · {cached_count} sayfa önbellekte"

                    # OCR başlamadan önce otomatik Google Drive mükerrer kontrolü
                    if drive_mgr.connected:
                        with st.spinner("Google Drive arşivi kontrol ediliyor…"):
                            dup_info = _run_drive_precheck_for_pdf(
                                drive_mgr, uploaded.name, data, pdf_sha256, pdf_md5
                            )
                    else:
                        dup_info = {"found": False, "pdf_sha256": pdf_sha256, "pdf_md5": pdf_md5}

                    if dup_info.get("found") and pdf_sha256 not in forced_hashes:
                        pdf_duplicates[pdf_sha256] = {
                            **dup_info,
                            "uploaded_name": uploaded.name,
                        }
                        pill = "Drive'da Mevcut"
                        pill_cls = "ik-file-pill ik-file-pill-drive"
                    else:
                        pill = "PDF · Oto Drive" if drive_mgr.connected else "PDF · OCR"
                        pill_cls = "ik-file-pill"
                elif ext in SUPPORTED_IMAGE_EXTENSIONS:
                    pages = get_page_count(data, uploaded.name)
                    page_text = f"{pages} sayfa"
                    pill = "Görsel · OCR"
                    pill_cls = "ik-file-pill"
                else:
                    page_text = "Yerel belge"
                    pill = "Yerel"
                    pill_cls = "ik-file-pill ik-file-pill-local"

                rows.append(
                    '<div class="ik-file-row">'
                    f'<div class="ik-file-type">{_esc(type_label)}</div>'
                    '<div class="ik-file-meta">'
                    f'<div class="ik-file-name" title="{_esc(uploaded.name)}">{_esc(uploaded.name)}</div>'
                    f'<div class="ik-file-sub">{_esc(page_text)} · {_esc(format_bytes(size))}</div>'
                    "</div>"
                    f'<span class="{pill_cls}">{_esc(pill)}</span>'
                    "</div>"
                )

            st.html(
                '<div class="ik-file-list-head">Seçilen dosyalar '
                f"<span>{len(uploaded_files)} dosya · {_esc(format_bytes(total_size))}</span></div>"
                f'<div class="ik-file-list">{"".join(rows)}</div>'
            )

    # Eğer Drive'da aynısı bulunan PDF varsa şık zümrüt bilgi kartını göster
    if pdf_duplicates:
        for idx_d, (pdf_sha, dup) in enumerate(pdf_duplicates.items()):
            _render_drive_duplicate_card(idx_d, pdf_sha, dup, drive_mgr)

    return uploaded_files, pdf_duplicates, uploaded_pdf_hashes


def _render_drive_duplicate_card(
    idx: int,
    pdf_sha256: str,
    dup: Dict[str, Any],
    drive_mgr: DriveManager,
) -> None:
    drive_file_name = str(dup.get("file_name") or "Mevcut Dosya.md")
    drive_rel_path = str(dup.get("relative_path") or "").strip()
    display_drive_name = drive_rel_path or drive_file_name
    drive_file_id = str(dup.get("file_id") or "")
    web_link = str(dup.get("web_view_link") or "")
    uploaded_name = str(dup.get("uploaded_name") or "")
    match_label = _match_reason_label(str(dup.get("match_reason") or ""))
    is_md = bool(dup.get("is_markdown", True))

    with st.container(key=f"drive_dup_card_{idx}"):
        st.html(
            f"""
            <div class="ik-dup-head">
              <div class="ik-dup-icon" aria-hidden="true">
                <svg width="24" height="24" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
                  <path d="M20 6L9 17L4 12" stroke="#FFFFFF" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
                </svg>
              </div>
              <div>
                <div class="ik-dup-title">✅ Bu PDF daha önce çevrilmiş ve Google Drive arşivinde mevcut!</div>
                <div class="ik-dup-sub">
                  <strong>{_esc(uploaded_name)}</strong> için OCR çevirisi otomatik olarak durduruldu.
                  Aşağıdan Drive dosyasını doğrudan açabilir veya Markdown çıktısını indirebilirsiniz.
                </div>
              </div>
            </div>
            <div class="ik-dup-file-box">
              <div class="ik-dup-file-name">{_esc(display_drive_name)}</div>
              <span class="ik-dup-match-tag">Eşleşme: {_esc(match_label)}</span>
            </div>
            """
        )

        btn_cols = st.columns([1.2, 1.35, 1.05], gap="small")
        with btn_cols[0]:
            if web_link:
                st.link_button(
                    "Google Drive'da Aç",
                    url=web_link,
                    icon=":material/open_in_new:",
                    width="stretch",
                )
        with btn_cols[1]:
            if drive_file_id and is_md:
                dl_bytes, dl_err = _get_cached_drive_download(drive_mgr, drive_file_id)
                if dl_bytes is not None and not dl_err:
                    st.download_button(
                        "Drive'dan Markdown İndir",
                        data=dl_bytes,
                        file_name=drive_file_name
                        if drive_file_name.lower().endswith(".md")
                        else f"{Path(drive_file_name).stem}.md",
                        mime="text/markdown; charset=utf-8",
                        key=f"drive_dup_dl_{idx}_{pdf_sha256[:8]}",
                        icon=":material/download:",
                        type="primary",
                        width="stretch",
                    )
                else:
                    st.caption(f"İndirme hazırlanamadı: {dl_err}")
            elif drive_file_id:
                dl_bytes, dl_err = _get_cached_drive_download(drive_mgr, drive_file_id)
                if dl_bytes is not None and not dl_err:
                    st.download_button(
                        "Drive'daki Dosyayı İndir",
                        data=dl_bytes,
                        file_name=drive_file_name,
                        key=f"drive_dup_dl_raw_{idx}_{pdf_sha256[:8]}",
                        icon=":material/download:",
                        type="primary",
                        width="stretch",
                    )
        with btn_cols[2]:
            if st.button(
                "Yine de Yeniden Çevir",
                key=f"drive_dup_force_{idx}_{pdf_sha256[:8]}",
                icon=":material/refresh:",
                width="stretch",
                help="Bu PDF'i Drive eşleşmesine rağmen yeniden OCR'dan geçirir.",
            ):
                forced = set(st.session_state.get("drive_force_reconvert") or [])
                forced.add(pdf_sha256)
                st.session_state["drive_force_reconvert"] = list(forced)
                st.rerun()


def render_live_console(total_pages: int) -> Dict[str, Any]:
    with st.container(key="live_console"):
        st.html(
            '<div class="ik-console-head">'
            '<div class="ik-console-title">Dönüşüm ilerlemesi</div>'
            '<span class="ik-console-live"><span class="ik-live-dot"></span>EVREN OCR</span>'
            "</div>"
        )
        status_ph = st.empty()
        status_ph.markdown("Dönüşüm hazırlanıyor…")
        progress_ph = st.empty()
        progress_ph.progress(0.0, text=f"0 / {max(1, total_pages)} sayfa")

        metric_cols = st.columns(5, gap="small")
        with metric_cols[0]:
            with st.container(key="metric_pages"):
                m_pages = st.empty()
                m_pages.metric("İşlenen sayfa", f"0 / {total_pages}")
        with metric_cols[1]:
            with st.container(key="metric_speed"):
                m_speed = st.empty()
                m_speed.metric("Hız", "0,0 sayfa/dk")
        with metric_cols[2]:
            with st.container(key="metric_eta"):
                m_eta = st.empty()
                m_eta.metric("Kalan süre", "—")
        with metric_cols[3]:
            with st.container(key="metric_fixed"):
                m_fixed = st.empty()
                m_fixed.metric("Düzeltme", "0")
        with metric_cols[4]:
            with st.container(key="metric_cache"):
                m_cache = st.empty()
                m_cache.metric("Önbellek", "0")

        with st.expander(
            "Canlı Arapça sayfa önizlemesi",
            expanded=False,
            key="live_preview_expander",
            icon=":material/translate:",
        ):
            with st.container(key="arabic_preview_box"):
                preview_ph = st.empty()
                preview_ph.markdown(
                    "_Sayfalar okundukça Arapça metin önizlemesi burada görünür._"
                )

    return {
        "status": status_ph,
        "progress": progress_ph,
        "pages": m_pages,
        "speed": m_speed,
        "eta": m_eta,
        "fixed": m_fixed,
        "cache": m_cache,
        "preview": preview_ph,
    }


def execute_conversion(
    prepared: List[Dict[str, Any]],
    evren_keys: List[str],
    gemini_key: str,
    gemini_enabled: bool,
    custom_range: bool,
    start_page: int,
    end_page: Optional[int],
    workers: int,
    console: Dict[str, Any],
    drive_mgr: DriveManager,
    use_preprocessing: bool = True,
    use_cache: bool = True,
    use_serlevha: bool = True,
    use_fihrist: bool = True,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]], Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    total_overall = sum(int(item.get("effective_pages", 1)) for item in prepared) or 1
    pages_before = 0
    fixed_before = 0
    cache_before = 0
    t_all = time.perf_counter()
    last_preview = ""
    fatal = False

    converter: Optional[EvrenOCRConverter] = None
    if evren_keys:
        converter = EvrenOCRConverter(
            api_keys=evren_keys,
            dpi=DEFAULT_DPI,
            jpeg_quality=DEFAULT_JPEG_QUALITY,
            max_workers=workers,
            use_preprocessing=bool(use_preprocessing),
            use_cache=bool(use_cache),
        )

    def update(
        done_overall: int,
        fixed_overall: int,
        status_text: str,
        preview_text: Optional[str] = None,
        cache_overall: int = 0,
    ) -> None:
        done_clamped = max(0, min(total_overall, int(done_overall)))
        frac = done_clamped / total_overall
        console["progress"].progress(
            frac,
            text=f"{done_clamped} / {total_overall} sayfa · %{int(round(frac * 100))}",
        )
        elapsed = max(0.001, time.perf_counter() - t_all)
        if done_clamped > 0:
            speed = done_clamped / elapsed * 60.0
            remaining = max(0, total_overall - done_clamped)
            eta_text = (
                _format_duration(remaining / (done_clamped / elapsed))
                if remaining > 0
                else "0 sn"
            )
            speed_text = f"{speed:.1f}".replace(".", ",") + " sayfa/dk"
        else:
            speed_text = "0,0 sayfa/dk"
            eta_text = "—"
        console["pages"].metric("İşlenen sayfa", f"{done_clamped} / {total_overall}")
        console["speed"].metric("Hız", speed_text)
        console["eta"].metric("Kalan süre", eta_text)
        console["fixed"].metric("Düzeltme", f"{int(fixed_overall)}")
        console["cache"].metric("Önbellek", f"{int(cache_overall)}")
        console["status"].markdown(status_text)
        if preview_text is not None and str(preview_text).strip():
            text = str(preview_text).strip()
            if len(text) > 6000:
                text = text[:6000].rstrip() + "\n\n_… (önizleme kısaltıldı)_"
            console["preview"].markdown(text)

    try:
        for item in prepared:
            filename = item["name"]
            data = item["data"]
            ext = item["ext"]
            pdf_sha256 = str(item.get("pdf_sha256") or "")
            pdf_md5 = str(item.get("pdf_md5") or "")
            effective = int(item["effective_pages"])

            if fatal:
                errors.append(
                    {
                        "filename": filename,
                        "error": "Önceki kritik EVREN hatası nedeniyle atlandı.",
                    }
                )
                pages_before += effective
                update(
                    pages_before,
                    fixed_before,
                    f"**{_esc(filename)}** atlandı",
                    cache_overall=cache_before,
                )
                continue

            update(
                pages_before,
                fixed_before,
                f"**{_esc(filename)}** işleniyor…",
                cache_overall=cache_before,
            )

            def _progress_cb(
                payload: Dict[str, Any],
                _filename: str = filename,
                _effective: int = effective,
                _pages_before: int = pages_before,
                _fixed_before: int = fixed_before,
                _cache_before: int = cache_before,
            ) -> None:
                try:
                    done_file = int(payload.get("done", 0) or 0)
                    done_all = _pages_before + done_file
                    fixed_all = _fixed_before + int(payload.get("fixed_loops", 0) or 0)
                    cache_all = _cache_before + int(payload.get("cache_hits", 0) or 0)
                    page_no = payload.get("page_number", 0)
                    total_file = payload.get("total", _effective)
                    preview = str(payload.get("preview_text") or "")
                    if payload.get("status") == "local":
                        status_txt = f"**{_esc(_filename)}** · yerel belge dönüştürüldü"
                    elif payload.get("status") == "cache":
                        status_txt = (
                            f"**{_esc(_filename)}** · sayfa {page_no}/{total_file} · önbellekten"
                        )
                    else:
                        status_txt = (
                            f"**{_esc(_filename)}** · sayfa {page_no}/{total_file} · EVREN OCR"
                        )
                    update(
                        done_all,
                        fixed_all,
                        status_txt,
                        preview,
                        cache_overall=cache_all,
                    )
                except Exception:
                    pass

            result: Optional[ConversionResult] = None
            try:
                if converter is not None and (
                    ext == ".pdf" or ext in SUPPORTED_IMAGE_EXTENSIONS
                ):
                    result = converter.convert_file(
                        data,
                        filename=filename,
                        start_page=int(start_page or 1) if custom_range else 1,
                        end_page=end_page if custom_range else None,
                        progress_cb=_progress_cb,
                    )
                else:
                    result = _convert_local_without_client(
                        data, filename, progress_cb=_progress_cb
                    )
            except EvrenAuthError as exc:
                errors.append({"filename": filename, "error": str(exc)})
                fatal = True
            except EvrenError as exc:
                errors.append({"filename": filename, "error": str(exc)})
            except Exception as exc:
                errors.append(
                    {"filename": filename, "error": f"{type(exc).__name__}: {exc}"}
                )

            if result is None:
                pages_before += effective
                update(
                    pages_before,
                    fixed_before,
                    f"**{_esc(filename)}** okunamadı",
                    cache_overall=cache_before,
                )
                continue

            file_cache_hits = int((result.stats or {}).get("cache_hits", 0) or 0)
            fixed_before += int(result.fixed_loops_total)
            if result.pages:
                last_preview = str(result.pages[-1].get("markdown") or last_preview)
            pages_after_file = pages_before + effective
            cache_after_file = cache_before + file_cache_hits

            update(
                pages_after_file,
                fixed_before,
                f"**{_esc(filename)}** · Künye ve dosya adı hazırlanıyor…",
                last_preview,
                cache_overall=cache_after_file,
            )

            try:
                final = generate_and_finalize(
                    markdown_body=result.markdown,
                    source_filename=filename,
                    pages=result.pages,
                    use_gemini=bool(gemini_enabled),
                    api_key=gemini_key if gemini_enabled else "",
                    output_dir=OUTPUT_DIR,
                    save=True,
                    apply_serlevha=bool(use_serlevha),
                    apply_fihrist=bool(use_fihrist),
                )
                final_meta = dict(final.metadata or {})
                merged_stats = dict(result.stats or {})
                merged_stats.setdefault("cache_hits", 0)
                merged_stats.setdefault("preprocessed_pages", 0)
                merged_stats["serlevha_removed"] = int(
                    final_meta.get("serlevha_removed", 0) or 0
                )
                merged_stats["fihrist_headings"] = int(
                    final_meta.get("fihrist_headings", 0) or 0
                )
                merged_stats["fihrist_entries"] = int(
                    final_meta.get("fihrist_entries", 0) or 0
                )

                try:
                    notebooklm_zip, notebooklm_chunks = build_notebooklm_package(
                        pages=result.pages,
                        metadata=final_meta,
                        source_filename=filename,
                    )
                except Exception:
                    notebooklm_zip, notebooklm_chunks = b"", []
                notebooklm_zip_name = build_notebooklm_zip_name(final_meta, filename)

                # PDF DOSYALARI -> GOOGLE DRIVE'A 4 KATMANLI OTOMATİK YÜKLEME
                drive_upload_info: Dict[str, Any] = {
                    "uploaded": False,
                    "auto": False,
                    "file_id": "",
                    "file_name": "",
                    "relative_path": "",
                    "web_view_link": "",
                    "error": "",
                }
                if ext == ".pdf" and drive_mgr.connected:
                    update(
                        pages_after_file,
                        fixed_before,
                        f"**{_esc(filename)}** · Google Drive arşivine (Asır/Müellif/Kitap) kaydediliyor…",
                        last_preview,
                        cache_overall=cache_after_file,
                    )
                    up_res = drive_mgr.upload_markdown(
                        filename=final.download_name,
                        markdown_text=final.markdown,
                        source_sha256=pdf_sha256,
                        source_md5=pdf_md5,
                        original_pdf_name=filename,
                        metadata=final_meta,
                    )
                    drive_upload_info = {
                        "uploaded": bool(up_res.success),
                        "auto": True,
                        "file_id": up_res.file_id,
                        "file_name": up_res.file_name,
                        "relative_path": up_res.relative_path,
                        "web_view_link": up_res.web_view_link,
                        "error": up_res.error,
                    }
                    # Ön kontrol önbelleğini güncelle ki tekrar yüklendiğinde anında tanınsın
                    if up_res.success and pdf_sha256:
                        pre_cache = st.session_state.setdefault("drive_precheck_cache", {})
                        pre_cache[f"{drive_mgr.folder_id}:{pdf_sha256}"] = asdict(
                            DriveDuplicateResult(
                                found=True,
                                match_reason="source_sha256",
                                file_id=up_res.file_id,
                                file_name=up_res.file_name,
                                relative_path=up_res.relative_path,
                                mime_type="text/markdown",
                                web_view_link=up_res.web_view_link,
                                is_markdown=True,
                                pdf_sha256=pdf_sha256,
                                pdf_md5=pdf_md5,
                            )
                        )

                results.append(
                    {
                        "source_filename": filename,
                        "source_ext": ext,
                        "source_size": int(item.get("size", len(data))),
                        "pdf_sha256": pdf_sha256,
                        "pdf_md5": pdf_md5,
                        "total_pages": int(result.total_pages or 0),
                        "processed_pages": int(result.processed_pages or 0),
                        "elapsed_sec": float(result.elapsed_sec or 0.0),
                        "stats": merged_stats,
                        "fixed_loops_total": int(result.fixed_loops_total),
                        "engine": result.engine,
                        "page_errors": list(result.errors or []),
                        "file_hash": str(result.file_hash or pdf_sha256 or ""),
                        "metadata": final_meta,
                        "markdown": final.markdown,
                        "download_name": final.download_name,
                        "output_path": str(final.output_path) if final.output_path else "",
                        "save_error": final.save_error or "",
                        "drive_upload": drive_upload_info,
                        "notebooklm_zip": notebooklm_zip,
                        "notebooklm_zip_name": notebooklm_zip_name,
                        "notebooklm_chunk_count": len(notebooklm_chunks),
                    }
                )
            except Exception as exc:
                errors.append(
                    {
                        "filename": filename,
                        "error": f"Künye/kayıt hatası: {type(exc).__name__}: {exc}",
                    }
                )

            cache_before = cache_after_file
            pages_before = pages_after_file
            update(
                pages_before,
                fixed_before,
                f"**{_esc(filename)}** tamamlandı",
                last_preview,
                cache_overall=cache_before,
            )
    finally:
        if converter is not None:
            converter.close()

    update(
        total_overall if not fatal else min(pages_before, total_overall),
        fixed_before,
        "Dönüşüm tamamlandı." if not fatal else "Dönüşüm hatalarla tamamlandı.",
        last_preview,
        cache_overall=cache_before,
    )

    summary = {
        "files_total": len(prepared),
        "files_ok": len(results),
        "files_failed": len(errors),
        "pages_processed": sum(int(r.get("processed_pages", 0)) for r in results),
        "fixed_loops_total": sum(int(r.get("fixed_loops_total", 0)) for r in results),
        "cache_hits_total": sum(
            int((r.get("stats") or {}).get("cache_hits", 0) or 0) for r in results
        ),
        "elapsed_sec": time.perf_counter() - t_all,
    }
    return results, errors, summary


# ─────────────────────────────────────────────────────────────────────────────
# SONUÇ EKRANI
# ─────────────────────────────────────────────────────────────────────────────


def render_error_list(errors: List[Dict[str, str]]) -> None:
    if not errors:
        return
    lines = [
        f"- **{_esc(item.get('filename') or 'Dosya')}**: {_esc(item.get('error') or 'Bilinmeyen hata')}"
        for item in errors
    ]
    st.error(
        "Aşağıdaki dosyalar dönüştürülemedi:\n\n" + "\n".join(lines),
        title="Dönüşüm hatası",
        icon=":material/error:",
    )


def _render_result_card(idx: int, res: Dict[str, Any], drive_mgr: DriveManager) -> None:
    meta = res.get("metadata") or {}
    filename = str(res.get("download_name") or "Kitap.md")
    source_name = str(res.get("source_filename") or "—")
    source_ext = str(res.get("source_ext") or Path(source_name).suffix.lower()).lower()
    is_pdf = source_ext == ".pdf"

    title_ar = str(meta.get("kitap_adi_arapca") or "").strip()
    author_ar = str(meta.get("muellif_arapca") or "").strip()
    hicri = str(meta.get("vefat_hicri") or "").strip()
    miladi = str(meta.get("vefat_miladi") or "").strip()
    cilt = str(meta.get("cilt_no") or "1").strip() or "1"

    author_html = (
        f'<span class="ik-arabic" dir="rtl" lang="ar">{_esc(author_ar)}</span>'
        if author_ar
        else "—"
    )

    if hicri and miladi:
        death = f"{_esc(hicri)} H / {_esc(miladi)} M"
    elif hicri:
        death = f"{_esc(hicri)} H"
    elif miladi:
        death = f"{_esc(miladi)} M"
    else:
        death = "—"

    title_ar_html = (
        f'<span dir="rtl" lang="ar">{_esc(title_ar)}</span>' if title_ar else "—"
    )

    source_is_gemini = meta.get("metadata_source") == "gemini"
    gemini_error = str(meta.get("gemini_error") or "").strip()
    source_pill = (
        '<span class="ik-source-pill">Gemini künyesi</span>'
        if source_is_gemini
        else '<span class="ik-source-pill ik-source-pill-fallback">Yerel yedek künye</span>'
    )

    # Google Drive durumu rozeti
    drive_info = res.get("drive_upload") or {}
    drive_badges_html = ""
    if drive_info.get("uploaded"):
        badge_txt = (
            "☁️ Google Drive'a Otomatik Kaydedildi"
            if drive_info.get("auto")
            else "☁️ Google Drive'a Kaydedildi"
        )
        drive_badges_html += f'<span class="ik-drive-badge">{badge_txt}</span>'
        link = str(drive_info.get("web_view_link") or "")
        if link:
            drive_badges_html += (
                f'<a class="ik-drive-badge-link" href="{_esc(link)}" '
                'target="_blank" rel="noopener noreferrer">Google Drive\'da Aç ↗</a>'
            )

    notes: List[str] = []
    if drive_info.get("error"):
        notes.append(
            '<div class="ik-note-warn"><strong>Google Drive uyarısı:</strong> '
            f"{_esc(str(drive_info.get('error'))[:300])}</div>"
        )
    save_error = str(res.get("save_error") or "").strip()
    if save_error:
        notes.append(
            '<div class="ik-note-warn"><strong>Yerel kayıt uyarısı:</strong> '
            f"{_esc(save_error[:300])}</div>"
        )

    drive_path_html = ""
    drive_rel = str(drive_info.get("relative_path") or "").strip()
    if drive_info.get("uploaded") and drive_rel:
        drive_path_html = (
            '<div class="ik-meta-item ik-meta-span-2">'
            '<div class="ik-meta-label">Google Drive Arşiv Yolu</div>'
            f'<div class="ik-meta-value"><span class="ik-path">{_esc(drive_rel)}</span></div>'
            "</div>"
        )

    output_display = _display_output_path(str(res.get("output_path") or ""))
    stats = res.get("stats") or {}
    processed = int(res.get("processed_pages", 0) or 0)
    elapsed = _format_duration(float(res.get("elapsed_sec", 0.0) or 0.0))
    fixed_total = int(res.get("fixed_loops_total", 0) or 0)
    notebooklm_chunks = int(res.get("notebooklm_chunk_count", 0) or 0)

    card_html = f"""
    <div class="ik-result-card-top">
      <div>
        <div class="ik-eyebrow">Kitap künyesi</div>
        <div class="ik-badges-inline">
          {source_pill}
          {drive_badges_html}
        </div>
      </div>
      <div class="ik-result-source-file">Kaynak: {_esc(source_name)}</div>
    </div>
    <div class="ik-meta-grid">
      <div class="ik-meta-item ik-meta-span-2">
        <div class="ik-meta-label">Arapça kitap adı</div>
        <div class="ik-meta-value ik-arabic" dir="rtl" lang="ar">{title_ar_html}</div>
      </div>
      <div class="ik-meta-item ik-meta-span-2">
        <div class="ik-meta-label">Müellif</div>
        <div class="ik-meta-value">{author_html}</div>
      </div>
      <div class="ik-meta-item">
        <div class="ik-meta-label">Vefat (H / M)</div>
        <div class="ik-meta-value">{death}</div>
      </div>
      <div class="ik-meta-item">
        <div class="ik-meta-label">Cilt</div>
        <div class="ik-meta-value">Cilt {_esc(cilt)}</div>
      </div>
      <div class="ik-meta-item ik-meta-span-2">
        <div class="ik-meta-label">Yeni dosya adı</div>
        <div class="ik-meta-value"><span class="ik-filename">{_esc(filename)}</span></div>
      </div>
      <div class="ik-meta-item ik-meta-span-2">
        <div class="ik-meta-label">Yerel kayıt</div>
        <div class="ik-meta-value"><span class="ik-path">{_esc(output_display)}</span></div>
      </div>
      {drive_path_html}
    </div>
    {''.join(notes)}
    <div class="ik-result-stats">
      <span class="ik-mini-stat"><strong>{processed}</strong> sayfa</span>
      <span class="ik-mini-stat"><strong>{_esc(elapsed)}</strong> süre</span>
      <span class="ik-mini-stat"><strong>{fixed_total}</strong> düzeltme</span>
      <span class="ik-mini-stat"><strong>{int(stats.get('fihrist_headings', 0) or 0)}</strong> başlık</span>
    </div>
    """

    with st.container(key=f"result_card_{idx}"):
        st.html(card_html)
        if not source_is_gemini and gemini_error:
            st.warning(
                f"**Gemini künye hatası (yerel yedek kullanıldı):** {gemini_error}",
                icon=":material/warning:",
            )

        # PDF dışındaki dosyalar için yerel indirmenin hemen yanına seçenekli "☁️ Google Drive'a Kaydet" butonu koy
        show_optional_drive_btn = (not is_pdf) and (not drive_info.get("uploaded"))
        has_notebooklm = bool(res.get("notebooklm_zip")) and notebooklm_chunks > 0

        if show_optional_drive_btn and has_notebooklm:
            dl_cols = st.columns([1.0, 1.0, 1.0], gap="small")
        elif show_optional_drive_btn or has_notebooklm:
            dl_cols = st.columns([1.0, 1.0], gap="small")
        else:
            dl_cols = [st.container()]

        with dl_cols[0]:
            with st.container(key=f"md_download_{idx}"):
                st.download_button(
                    "Markdown (.md) İndir",
                    data=str(res.get("markdown") or "").encode("utf-8"),
                    file_name=filename,
                    mime="text/markdown; charset=utf-8",
                    key=f"md_download_btn_{idx}",
                    icon=":material/download:",
                    type="primary",
                    width="stretch",
                )

        next_col = 1
        if show_optional_drive_btn:
            with dl_cols[next_col]:
                with st.container(key=f"drive_save_{idx}"):
                    if st.button(
                        "☁️ Google Drive'a Kaydet",
                        key=f"drive_save_btn_{idx}",
                        width="stretch",
                        disabled=not drive_mgr.connected,
                        help=(
                            "Markdown dosyasını hedef Google Drive klasörüne yükler."
                            if drive_mgr.connected
                            else "Google Drive bağlı değil (sol yan panelden kontrol edin)."
                        ),
                    ):
                        with st.spinner("Google Drive arşivine yükleniyor…"):
                            up_res = drive_mgr.upload_markdown(
                                filename=filename,
                                markdown_text=str(res.get("markdown") or ""),
                                original_pdf_name=source_name,
                                metadata=meta,
                            )
                        res["drive_upload"] = {
                            "uploaded": bool(up_res.success),
                            "auto": False,
                            "file_id": up_res.file_id,
                            "file_name": up_res.file_name,
                            "relative_path": up_res.relative_path,
                            "web_view_link": up_res.web_view_link,
                            "error": up_res.error,
                        }
                        if up_res.success:
                            st.toast(
                                f"{filename} Google Drive'a kaydedildi.",
                                icon=":material/cloud_done:",
                            )
                        st.rerun()
            next_col += 1

        if has_notebooklm:
            with dl_cols[next_col]:
                with st.container(key=f"notebooklm_download_{idx}"):
                    st.download_button(
                        f"NotebookLM Paketi ({notebooklm_chunks} bölüm)",
                        data=res.get("notebooklm_zip") or b"",
                        file_name=str(
                            res.get("notebooklm_zip_name")
                            or f"{Path(filename).stem}_NotebookLM_Paketi.zip"
                        ),
                        mime="application/zip",
                        key=f"notebooklm_download_btn_{idx}",
                        icon=":material/library_books:",
                        width="stretch",
                    )

        with st.expander(
            "Markdown önizlemesi",
            expanded=False,
            key=f"result_preview_{idx}",
            icon=":material/description:",
        ):
            preview = str(res.get("markdown") or "")
            if len(preview) > 4000:
                preview = preview[:4000].rstrip() + "\n\n… (önizleme kısaltıldı)"
            st.code(preview, language="markdown", line_numbers=False, wrap_lines=True)


def render_result_screen(
    results: List[Dict[str, Any]],
    errors: List[Dict[str, str]],
    summary: Dict[str, Any],
    drive_mgr: DriveManager,
) -> None:
    elapsed = _format_duration(float(summary.get("elapsed_sec", 0.0) or 0.0))
    pages = int(summary.get("pages_processed", 0) or 0)
    files_ok = len(results)

    st.html(
        f"""
        <div class="ik-result-banner">
          <div class="ik-result-check" aria-hidden="true">
            <svg width="24" height="24" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
              <path d="M20 6L9 17L4 12" stroke="#A7F3D0" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
            </svg>
          </div>
          <div>
            <div class="ik-result-banner-title">Dönüşüm tamamlandı</div>
            <div class="ik-result-banner-sub">
              {files_ok} dosya Markdown'a dönüştürüldü ve <code>output/</code> klasörüne kaydedildi.
            </div>
          </div>
          <div class="ik-result-banner-stats">
            <span class="ik-result-stat"><strong>{pages}</strong> sayfa</span>
            <span class="ik-result-stat"><strong>{_esc(elapsed)}</strong> süre</span>
          </div>
        </div>
        """
    )

    if len(results) > 1:
        action_cols = st.columns([1.45, 1.0], gap="medium")
        with action_cols[0]:
            with st.container(key="zip_download"):
                zip_bytes = build_zip_bytes(results)
                zip_name = (
                    f"ilmi_kutuphane_markdown_{datetime.now().strftime('%Y%m%d_%H%M')}.zip"
                )
                st.download_button(
                    "Tüm dosyaları ZIP olarak indir (.zip)",
                    data=zip_bytes,
                    file_name=zip_name,
                    mime="application/zip",
                    key="zip_download_btn",
                    icon=":material/folder_zip:",
                    width="stretch",
                )
        with action_cols[1]:
            with st.container(key="new_conversion"):
                if st.button(
                    "Yeni dönüşüm başlat",
                    key="new_conversion_btn",
                    icon=":material/add:",
                    width="stretch",
                ):
                    _reset_to_upload()
    else:
        action_cols = st.columns([2.2, 1.0], gap="medium")
        with action_cols[1]:
            with st.container(key="new_conversion"):
                if st.button(
                    "Yeni dönüşüm başlat",
                    key="new_conversion_btn",
                    icon=":material/add:",
                    width="stretch",
                ):
                    _reset_to_upload()

    if errors:
        render_error_list(errors)

    for idx, result in enumerate(results):
        _render_result_card(idx, result, drive_mgr)


# ─────────────────────────────────────────────────────────────────────────────
# ANA AKIŞ
# ─────────────────────────────────────────────────────────────────────────────

inject_css()

try:
    init_ocr_cache()
except Exception:
    pass

_cache_notice = str(st.session_state.pop("cache_reset_notice", "") or "")
if _cache_notice:
    st.toast(_cache_notice, icon=":material/delete:")

evren_keys, evren_source = resolve_evren_keys()
gemini_key, gemini_source = resolve_gemini_key()
drive_mgr = get_drive_manager()

saved_results: List[Dict[str, Any]] = st.session_state.get("results") or []
saved_errors: List[Dict[str, str]] = st.session_state.get("conversion_errors") or []
saved_summary: Dict[str, Any] = st.session_state.get("conversion_summary") or {}

if saved_results:
    render_sidebar(evren_keys, evren_source, gemini_key, gemini_source, drive_mgr, [])
    render_hero()
    render_result_screen(saved_results, saved_errors, saved_summary, drive_mgr)
else:
    render_hero()
    if not evren_keys:
        render_evren_connect_card()
    uploaded_files, pdf_duplicates, uploaded_pdf_hashes = render_upload_and_precheck(
        drive_mgr
    )
    cfg = render_sidebar(
        evren_keys,
        evren_source,
        gemini_key,
        gemini_source,
        drive_mgr,
        uploaded_pdf_hashes,
    )

    # Sadece çevrilecek (Drive'da mevcut olmayan veya zorlanan) dosyaları belirle
    forced_hashes: set[str] = set(st.session_state.get("drive_force_reconvert") or [])
    convertible_files: List[Any] = []
    for up in uploaded_files:
        ext = Path(up.name).suffix.lower()
        if ext == ".pdf":
            pdf_sha, _ = _get_or_compute_pdf_hashes(up, up.getvalue())
            if pdf_sha in pdf_duplicates and pdf_sha not in forced_hashes:
                continue
        convertible_files.append(up)

    if uploaded_files and not convertible_files:
        st.info(
            "Yüklenen tüm PDF dosyaları Google Drive arşivinde zaten mevcut. "
            "Yukarıdaki karttan indirebilir veya yeniden çevirmek isterseniz "
            "**Yine de Yeniden Çevir** butonuna basabilirsiniz.",
            icon=":material/cloud_done:",
        )
    else:
        convert_clicked = st.button(
            "Dönüştürmeyi başlat",
            key="convert_btn",
            type="primary",
            icon=":material/play_arrow:",
            width="stretch",
        )

        if convert_clicked:
            if not uploaded_files:
                st.warning(
                    "Dönüştürme için en az bir dosya yükleyin.",
                    icon=":material/upload_file:",
                )
            else:
                unsupported = [
                    u.name for u in convertible_files if not is_supported_file(u.name)
                ]
                if unsupported:
                    st.error(
                        "Desteklenmeyen dosya türü: " + ", ".join(unsupported),
                        title="Desteklenmeyen dosya",
                        icon=":material/error:",
                    )
                elif (
                    cfg["custom_range"]
                    and cfg["end_page"] is not None
                    and int(cfg["end_page"]) < int(cfg["start_page"] or 1)
                ):
                    st.error(
                        "Bitiş sayfası başlangıç sayfasından küçük olamaz.",
                        title="Geçersiz sayfa aralığı",
                        icon=":material/error:",
                    )
                else:
                    # OCR başlamadan hemen önce son güvenlik katmanı: PDF Drive mükerrer kontrolü
                    final_files: List[Any] = []
                    newly_found_dup = False
                    for u in convertible_files:
                        ext = Path(u.name).suffix.lower()
                        if ext == ".pdf" and drive_mgr.connected:
                            raw_data = u.getvalue()
                            p_sha, p_md5 = _get_or_compute_pdf_hashes(u, raw_data)
                            if p_sha not in forced_hashes:
                                dup_check = _run_drive_precheck_for_pdf(
                                    drive_mgr, u.name, raw_data, p_sha, p_md5
                                )
                                if dup_check.get("found"):
                                    newly_found_dup = True
                                    continue
                        final_files.append(u)

                    if newly_found_dup and not final_files:
                        st.rerun()

                    extensions = [
                        Path(u.name).suffix.lower() for u in final_files
                    ]
                    ocr_needed = any(
                        ext == ".pdf" or ext in SUPPORTED_IMAGE_EXTENSIONS
                        for ext in extensions
                    )
                    if ocr_needed and not evren_keys:
                        st.error(
                            "PDF ve görsel dönüştürmek için yukarıdaki **🔑 Kendi EVREN API Anahtarınızla Bağlanın** "
                            "kutusundan kendi ücretsiz EVREN anahtarınızı bağlayın.",
                            title="EVREN API anahtarı gerekli",
                            icon=":material/key:",
                        )
                    else:
                        prepared = _prepare_files(
                            final_files,
                            cfg["custom_range"],
                            int(cfg["start_page"] or 1),
                            cfg["end_page"],
                        )
                        total_pages = (
                            sum(int(item["effective_pages"]) for item in prepared) or 1
                        )
                        console = render_live_console(total_pages)
                        conv_results, conv_errors, conv_summary = execute_conversion(
                            prepared=prepared,
                            evren_keys=evren_keys,
                            gemini_key=gemini_key,
                            gemini_enabled=cfg["gemini_enabled"],
                            custom_range=cfg["custom_range"],
                            start_page=int(cfg["start_page"] or 1),
                            end_page=cfg["end_page"],
                            workers=cfg["workers"],
                            console=console,
                            drive_mgr=drive_mgr,
                            use_preprocessing=cfg["use_preprocessing"],
                            use_cache=cfg["use_cache"],
                            use_serlevha=cfg["use_serlevha"],
                            use_fihrist=cfg["use_fihrist"],
                        )
                        if conv_results:
                            st.session_state["results"] = conv_results
                            st.session_state["conversion_errors"] = conv_errors
                            st.session_state["conversion_summary"] = conv_summary
                            st.session_state["last_gemini_enabled"] = bool(
                                cfg["gemini_enabled"]
                            )
                            st.rerun()
                        elif conv_errors:
                            render_error_list(conv_errors)
                        else:
                            st.warning(
                                "Dönüştürülebilecek dosya bulunamadı.",
                                icon=":material/info:",
                            )
