"""Google Cloud Vertex AI / Gemini API Bağlantısı ve Quota Guard Entegrasyonu.

`GCP_CLOUD_API_KEY` (Streamlit Secrets / env: `AQ...` Vertex Express key)
ile `genai.Client(vertexai=True, api_key=...)` bağlantısını başlatır ve
`quota_guard.ensure_quota_available()` kontrolünü sağlar.

Requirements: `google-genai>=1.5.0`
"""

from __future__ import annotations

import os
from typing import Any, Optional

import streamlit as st

from modules.quota_guard import QuotaGuard


def get_gcp_api_key() -> Optional[str]:
    """Streamlit Secrets veya env'den `GCP_CLOUD_API_KEY` ('AQ...' Vertex Express key) okur."""
    # Önce Streamlit Secrets'ten dene
    secret_key = st.secrets.get("GCP_CLOUD_API_KEY", None) if hasattr(st, "secrets") else None
    if secret_key and str(secret_key).strip():
        return str(secret_key).strip()

    # Sonra ortam değişkeninden dene
    env_key = os.getenv("GCP_CLOUD_API_KEY", None)
    if env_key and str(env_key).strip():
        return str(env_key).strip()

    return None


def get_genai_client(apikey: Optional[str] = None) -> Any:
    """`genai.Client(vertexai=True, api_key=...)` bağlantısını oluşturur."""
    key = apikey or get_gcp_api_key()
    if not key:
        raise ValueError(
            "GCP Cloud API Anahtarı (GCP_CLOUD_API_KEY) bulunamadı. "
            "Lütfen Streamlit Secrets'ta `GCP_CLOUD_API_KEY` veya ortam değişkenini ayarlayın."
        )
    from google import genai

    return genai.Client(vertexai=True, api_key=key)


def check_quota(quota_guard: QuotaGuard) -> Dict[str, Any]:
    """`quota_guard.ensure_quota_available()` ile kota kontrolünü yapar."""
    return quota_guard.ensure_quota_available()


def init_cloud_connection(quota_guard: QuotaGuard) -> tuple[Any, Dict[str, Any]]:
    """Bütünleşik başlatma: GCP client + quota kontrolü."""
    client = get_genai_client()
    status = check_quota(quota_guard)
    return client, status


# Özet durum döndürür (UI veya logging için)
def get_cloud_status(quota_guard: QuotaGuard) -> Dict[str, Any]:
    """Cloud bağlantı ve quota durumunu özetler."""
    api_key = get_gcp_api_key()
    if not api_key:
        return {
            "connected": False,
            "key_available": False,
            "error": "GCP_CLOUD_API_KEY eksik",
        }
    try:
        from modules.quota_guard import QuotaGuard

        _ = quota_guard.ensure_quota_available()
        return {"connected": True, "key_available": True, "error": None}
    except Exception as exc:
        return {"connected": True, "key_available": True, "error": str(exc)}