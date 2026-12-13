"""Aylık Cloud Kredisi & OCR Maliyet Takibi ve Otomatik Bütçe Koruyucu (QuotaGuard).

Özellikler:
- Yalnızca Gemini API / Cloud OCR çağrılarında harcanan giriş-çıkış token maliyetini gerçek zamanlı
  toplayarak yerel `kullanim_kotasi.json` dosyasına kalıcı olarak kaydeder.
- Aylık bütçe değerini (`$35.00` = `1.750 TL` varsayılan tavan) `ayarlar.json` ile senkronize tutar.
- Sağ üst köşede 4 metrikli (`Aylık Bütçe`, `Harcanan`, `Kalan Kredi`, `Tahmini Kalan OCR`) ve
  ince `st.progress` çubuklu "💳 Aylık Cloud Kredisi & OCR Maliyet Takibi" kartını çizer.
- Kenar çubuğunda "Aylık Kredi Kullanımı: X TL / 1.750 TL" ilerleme çubuğunu çizer.
- Aylık tavan (`1.750 TL`) dolduğunda `ensure_quota_available()` üzerinden TÜM API çağrılarını
  anında durdurur (`QuotaExceededError`).
- Yerel dönüşümlerin (Word / HTML / Dijital PDF) `$0.00` olduğunu ve kotadan düşmediğini açıkça gösterir.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Union

import streamlit as st

from modules.gdrive_manager import (
    DEFAULT_SETTINGS_FILE,
    DEFAULT_USAGE_QUOTA_FILE,
    QUOTA_COUNTER_FILENAME,
    StorageManager,
    load_persistent_settings,
    save_persistent_settings,
)

# Token birim fiyatları (USD / 1.000.000 token)
GEMINI_25_FLASH_INPUT_USD_PER_1M = 0.30
GEMINI_25_FLASH_OUTPUT_USD_PER_1M = 2.50

GEMINI_25_FLASH_LITE_INPUT_USD_PER_1M = 0.10
GEMINI_25_FLASH_LITE_OUTPUT_USD_PER_1M = 0.40

# Model adı -> (giriş USD/1M, çıkış USD/1M). Bilinmeyen modeller Flash-Lite sayılır.
MODEL_COSTS_USD_PER_1M = {
    "gemini-2.5-flash-lite": (
        GEMINI_25_FLASH_LITE_INPUT_USD_PER_1M,
        GEMINI_25_FLASH_LITE_OUTPUT_USD_PER_1M,
    ),
    "gemini-2.5-flash": (
        GEMINI_25_FLASH_INPUT_USD_PER_1M,
        GEMINI_25_FLASH_OUTPUT_USD_PER_1M,
    ),
    "gemini-flash-latest": (
        GEMINI_25_FLASH_INPUT_USD_PER_1M,
        GEMINI_25_FLASH_OUTPUT_USD_PER_1M,
    ),
    "gemini-2.5-pro": (1.25, 10.00),
}
DEFAULT_MODEL_COST_USD_PER_1M = MODEL_COSTS_USD_PER_1M["gemini-2.5-flash-lite"]

# 1 taranmış PDF sayfası (200 DPI görsel + standart metin çıktısı) ortalama birim maliyeti (~$0.0003 -> $35 ile ~116.000 sayfa)
DEFAULT_ESTIMATED_COST_PER_PAGE_USD = 0.0003

# API USD ile faturalandırır, bütçe TL ile gösterilir (35 USD * 50 TL = 1.750 TL)
USD_TO_TRY_RATE = 50.00

# KESİN AYLIK TAVAN: bu tutara ulaşılınca TÜM API çağrıları durdurulur.
DEFAULT_MONTHLY_BUDGET_USD = 35.00
MONTHLY_CEILING_USD = 35.00
MONTHLY_CEILING_TRY = MONTHLY_CEILING_USD * USD_TO_TRY_RATE  # 1.750 TL

LOCK_THRESHOLD_USD = 0.50

_QUOTA_FILE_LOCK = threading.Lock()


class QuotaExceededError(RuntimeError):
    """Aylık kredi tavanı (1.750 TL / 35 USD) dolduğunda tüm API çağrılarını kesen hata."""

    def __init__(self, status: Dict[str, Any]):
        self.status = status
        super().__init__(
            "KOTA SINIRINA ULAŞILDI! Aylık kredi kullanımı "
            f"{status.get('harcanan_try', 0.0):,.0f} TL / "
            f"{_format_tr_thousands(int(status.get('butce_try', MONTHLY_CEILING_TRY)))} TL "
            "tavanına ulaştı. Tüm API çağrıları güvenlik için durduruldu. Bir sonraki ayı "
            "bekleyin veya ⚙️ Ayarlar menüsünden limiti yükseltin."
        )


def _format_tr_thousands(value: int) -> str:
    """Tam sayıyı Türkçe binlik nokta ayırıcıyla biçimlendirir (`133333` -> `133.333`)."""
    return f"{max(0, int(value)):,}".replace(",", ".")


def _extract_token_counts(usage_metadata: Any) -> tuple[int, int, int]:
    """`response.usage_metadata` nesnesinden veya sözlükten token sayılarını okur."""
    if usage_metadata is None:
        return 0, 0, 0

    if isinstance(usage_metadata, dict):
        prompt_tokens = int(usage_metadata.get("prompt_token_count", 0) or 0)
        candidates_tokens = int(usage_metadata.get("candidates_token_count", 0) or 0)
        thoughts_tokens = int(usage_metadata.get("thoughts_token_count", 0) or 0)
        return prompt_tokens, candidates_tokens, thoughts_tokens

    prompt_tokens = int(getattr(usage_metadata, "prompt_token_count", 0) or 0)
    candidates_tokens = int(getattr(usage_metadata, "candidates_token_count", 0) or 0)
    thoughts_tokens = int(getattr(usage_metadata, "thoughts_token_count", 0) or 0)
    return prompt_tokens, candidates_tokens, thoughts_tokens


def get_model_costs(model_name: Optional[str] = None) -> tuple:
    """Model adına göre (giriş USD/1M, çıkış USD/1M) birim fiyatlarını döndürür."""
    if not model_name:
        return DEFAULT_MODEL_COST_USD_PER_1M
    key = str(model_name).strip().lower()
    if key in MODEL_COSTS_USD_PER_1M:
        return MODEL_COSTS_USD_PER_1M[key]
    for name, costs in MODEL_COSTS_USD_PER_1M.items():
        if name in key:
            return costs
    return DEFAULT_MODEL_COST_USD_PER_1M


def calculate_gemini_cost_usd(
    prompt_tokens: int,
    candidates_tokens: int,
    thoughts_tokens: int = 0,
    model_name: Optional[str] = None,
) -> float:
    """Giriş + çıkış (ve düşünce) token kullanımından gerçek USD maliyetini hesaplar."""
    input_rate, output_rate = get_model_costs(model_name)
    input_cost = (prompt_tokens / 1_000_000.0) * input_rate
    output_total = candidates_tokens + thoughts_tokens
    output_cost = (output_total / 1_000_000.0) * output_rate
    return round(input_cost + output_cost, 6)


def usd_to_try(amount_usd: float) -> float:
    """USD tutarını sabit kur üzerinden TL karşılığına çevirir."""
    try:
        return round(float(amount_usd) * USD_TO_TRY_RATE, 4)
    except (TypeError, ValueError):
        return 0.0


class QuotaGuard:
    """Yerel `kullanim_kotasi.json` ve `ayarlar.json` tabanlı canlı Cloud kredi ve maliyet takipçisi."""

    def __init__(
        self,
        storage: Optional[StorageManager] = None,
        default_budget_usd: float = DEFAULT_MONTHLY_BUDGET_USD,
        quota_file_path: Optional[Union[str, Path]] = None,
        settings_file_path: Optional[Union[str, Path]] = None,
    ) -> None:
        self.storage = storage
        self.default_budget_usd = float(default_budget_usd)

        # Özel test dizini verilmediyse proje kökündeki kalıcı `kullanim_kotasi.json` ve `ayarlar.json` kullanılır.
        # Eğer izole bir `storage.local_root` (örn. geçici test ortamı) verilmiş ve dosya yolu belirtilmemişse,
        # testlerin gerçek kullanıcı dosyasını kirletmemesi için varsayılan kök dışındaki geçici dizini algıla.
        project_cwd = Path.cwd().resolve()
        if quota_file_path is not None:
            self.quota_file_path = Path(quota_file_path)
        elif (
            storage is not None
            and storage.local_root.parent.resolve() != project_cwd
        ):
            self.quota_file_path = storage.local_root.parent / DEFAULT_USAGE_QUOTA_FILE
        else:
            self.quota_file_path = project_cwd / DEFAULT_USAGE_QUOTA_FILE

        if settings_file_path is not None:
            self.settings_file_path = Path(settings_file_path)
        elif (
            storage is not None
            and storage.local_root.parent.resolve() != project_cwd
        ):
            self.settings_file_path = storage.local_root.parent / DEFAULT_SETTINGS_FILE
        else:
            self.settings_file_path = project_cwd / DEFAULT_SETTINGS_FILE

    def _read_configured_budget(self) -> Optional[float]:
        if not self.settings_file_path.exists():
            return None
        cfg = load_persistent_settings(
            settings_path=self.settings_file_path,
            default_budget_usd=self.default_budget_usd,
        )
        if "aylik_butce_usd" in cfg and cfg["aylik_butce_usd"] is not None:
            return float(cfg["aylik_butce_usd"])
        return None

    def _write_quota_disk(self, data: Dict[str, Any]) -> None:
        self.quota_file_path.parent.mkdir(parents=True, exist_ok=True)
        with _QUOTA_FILE_LOCK:
            self.quota_file_path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

    def _load_and_rollover_month(self) -> Dict[str, Any]:
        current_month = datetime.now().strftime("%Y-%m")
        configured_budget = self._read_configured_budget()

        data: Dict[str, Any] = {}
        if self.quota_file_path.exists():
            try:
                with _QUOTA_FILE_LOCK:
                    parsed = json.loads(
                        self.quota_file_path.read_text(encoding="utf-8")
                    )
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = {}
        elif self.storage is not None and not self.storage.is_drive_connected:
            # Eski `sistem_verisi/kota_sayaci.json` varsa tek seferlik yeni `kullanim_kotasi.json`'a taşı
            try:
                legacy = self.storage.read_json(QUOTA_COUNTER_FILENAME)
                if isinstance(legacy, dict) and legacy.get("ay"):
                    data = legacy
            except Exception:
                data = {}

        if not data:
            budget_init = (
                configured_budget
                if configured_budget is not None
                else self.default_budget_usd
            )
            data = {
                "ay": current_month,
                "aylik_butce_usd": float(budget_init),
                "harcanan_usd": 0.0,
                "toplam_input_token": 0,
                "toplam_output_token": 0,
                "toplam_ocr_sayfa": 0,
                "son_guncelleme": datetime.now(timezone.utc).isoformat(),
                "islem_gecmisi": [],
                "gecmis_aylar": {},
            }
            self._write_quota_disk(data)
            return data

        dirty = False
        recorded_month = data.get("ay")
        if recorded_month and recorded_month != current_month:
            history_months = data.get("gecmis_aylar", {})
            history_months[recorded_month] = {
                "aylik_butce_usd": data.get("aylik_butce_usd", self.default_budget_usd),
                "harcanan_usd": data.get("harcanan_usd", 0.0),
                "toplam_input_token": data.get("toplam_input_token", 0),
                "toplam_output_token": data.get("toplam_output_token", 0),
                "toplam_ocr_sayfa": data.get("toplam_ocr_sayfa", 0),
            }
            data["gecmis_aylar"] = history_months
            data["ay"] = current_month
            data["harcanan_usd"] = 0.0
            data["toplam_input_token"] = 0
            data["toplam_output_token"] = 0
            data["toplam_ocr_sayfa"] = 0
            data["islem_gecmisi"] = []
            data["son_guncelleme"] = datetime.now(timezone.utc).isoformat()
            dirty = True

        if (
            configured_budget is not None
            and abs(float(data.get("aylik_butce_usd", -1)) - configured_budget) > 1e-6
        ):
            data["aylik_butce_usd"] = round(configured_budget, 2)
            dirty = True

        if dirty:
            self._write_quota_disk(data)

        return data

    def get_status(self) -> Dict[str, Any]:
        """Anlık bütçe, harcama, kalan kredi yüzdesi, tahmini kalan OCR sayfası ve kilit durumunu döndürür."""
        data = self._load_and_rollover_month()
        budget = max(0.0, float(data.get("aylik_butce_usd", self.default_budget_usd)))
        spent = max(0.0, float(data.get("harcanan_usd", 0.0)))
        remaining = max(0.0, round(budget - spent, 6))

        remaining_pct = (remaining / budget * 100.0) if budget > 0 else 0.0
        spent_pct = (spent / budget * 100.0) if budget > 0 else 100.0

        ocr_pages = int(data.get("toplam_ocr_sayfa", 0) or 0)
        if ocr_pages >= 5 and spent > 0:
            avg_cost_per_page = max(0.0001, spent / ocr_pages)
        else:
            avg_cost_per_page = DEFAULT_ESTIMATED_COST_PER_PAGE_USD

        estimated_pages = (
            int(round(remaining / avg_cost_per_page)) if remaining > 0 else 0
        )
        is_locked = remaining < LOCK_THRESHOLD_USD

        return {
            "ay": data.get("ay", datetime.now().strftime("%Y-%m")),
            "aylik_butce_usd": budget,
            "harcanan_usd": spent,
            "kalan_usd": remaining,
            # TL cinsinden gösterim (35 USD * 50 TL = 1.750 TL aylık tavan)
            "butce_try": round(budget * USD_TO_TRY_RATE, 2),
            "harcanan_try": round(spent * USD_TO_TRY_RATE, 2),
            "kalan_try": round(remaining * USD_TO_TRY_RATE, 2),
            "tavan_usd": MONTHLY_CEILING_USD,
            "tavan_try": MONTHLY_CEILING_TRY,
            "kur": USD_TO_TRY_RATE,
            "kalan_yuzde": min(100.0, max(0.0, remaining_pct)),
            "harcanan_yuzde": min(100.0, max(0.0, spent_pct)),
            "kalan_tahmini_sayfa": estimated_pages,
            "sayfa_basi_ortalama_usd": avg_cost_per_page,
            "toplam_input_token": int(data.get("toplam_input_token", 0) or 0),
            "toplam_output_token": int(data.get("toplam_output_token", 0) or 0),
            "toplam_ocr_sayfa": ocr_pages,
            "model_kullanimi": dict(data.get("model_kullanimi", {}) or {}),
            "kilitli": is_locked,
            "kilit_esigi_usd": LOCK_THRESHOLD_USD,
            "son_guncelleme": data.get("son_guncelleme", ""),
        }

    def is_quota_available(self) -> bool:
        """Kalan kredi $0.50 veya üzerindeyse True, altındaysa False döndürür."""
        return not self.get_status()["kilitli"]

    def ensure_quota_available(self) -> Dict[str, Any]:
        """KOTA KESİCİ: Aylık tavan (1.750 TL / 35 USD) dolduğunda `QuotaExceededError` fırlatır.

        Tüm API çağrı noktalarından çağrılır; kota müsaitse güncel durumu döndürür.
        """
        status = self.get_status()
        if status.get("kilitli"):
            raise QuotaExceededError(status)
        return status

    def estimate_pages_cost(self, page_count: int) -> float:
        """Verilen sayfa sayısı için tahmini USD maliyetini hesaplar."""
        status = self.get_status()
        return round(max(0, page_count) * status["sayfa_basi_ortalama_usd"], 4)

    def set_monthly_budget(self, new_budget_usd: float) -> Dict[str, Any]:
        """Aylık bütçeyi hem `ayarlar.json` hem `kullanim_kotasi.json` dosyasına kalıcı olarak kaydeder."""
        clean_budget = round(max(0.0, float(new_budget_usd)), 2)
        save_persistent_settings(
            {"aylik_butce_usd": clean_budget},
            settings_path=self.settings_file_path,
            default_budget_usd=self.default_budget_usd,
        )
        data = self._load_and_rollover_month()
        data["aylik_butce_usd"] = clean_budget
        data["son_guncelleme"] = datetime.now(timezone.utc).isoformat()
        self._write_quota_disk(data)
        return self.get_status()

    def reset_monthly_usage(self) -> Dict[str, Any]:
        """Sol menüdeki '🔄 Aylık Harcama Sayacını Sıfırla' butonu için harcanan tutarı ve sayaçları sıfırlar."""
        data = self._load_and_rollover_month()
        data["harcanan_usd"] = 0.0
        data["toplam_input_token"] = 0
        data["toplam_output_token"] = 0
        data["toplam_ocr_sayfa"] = 0
        data["islem_gecmisi"] = []
        data["son_guncelleme"] = datetime.now(timezone.utc).isoformat()
        self._write_quota_disk(data)
        return self.get_status()

    def record_usage(
        self,
        usage_metadata: Any,
        pages_processed: int = 1,
        operation: str = "cloud_ocr",
        note: str = "",
        model_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Gemini API yanıtındaki giriş-çıkış token maliyetini hesaplayıp `kullanim_kotasi.json` içine yazar."""
        prompt_tokens, candidates_tokens, thoughts_tokens = _extract_token_counts(
            usage_metadata
        )
        cost_usd = calculate_gemini_cost_usd(
            prompt_tokens, candidates_tokens, thoughts_tokens, model_name
        )

        data = self._load_and_rollover_month()
        data["harcanan_usd"] = round(
            float(data.get("harcanan_usd", 0.0)) + cost_usd, 6
        )
        data["toplam_input_token"] = (
            int(data.get("toplam_input_token", 0) or 0) + prompt_tokens
        )
        data["toplam_output_token"] = (
            int(data.get("toplam_output_token", 0) or 0)
            + candidates_tokens
            + thoughts_tokens
        )
        if operation == "cloud_ocr":
            data["toplam_ocr_sayfa"] = int(data.get("toplam_ocr_sayfa", 0) or 0) + max(
                0, int(pages_processed)
            )
        data["son_guncelleme"] = datetime.now(timezone.utc).isoformat()

        # Model bazlı kullanım kuyruğu (Gemini 2.5 Flash-Lite / Flash / Pro vb.)
        resolved_model = (model_name or GEMINI_OCR_MODEL).strip().lower()
        model_usage = dict(data.get("model_kullanimi", {}) or {})
        entry = dict(model_usage.get(resolved_model, {}) or {})
        entry["harcanan_usd"] = round(float(entry.get("harcanan_usd", 0.0) or 0.0) + cost_usd, 6)
        entry["input_token"] = int(entry.get("input_token", 0) or 0) + prompt_tokens
        entry["output_token"] = (
            int(entry.get("output_token", 0) or 0) + candidates_tokens + thoughts_tokens
        )
        entry["islem"] = int(entry.get("islem", 0) or 0) + 1
        if operation == "cloud_ocr":
            entry["sayfa"] = int(entry.get("sayfa", 0) or 0) + max(0, int(pages_processed))
        model_usage[resolved_model] = entry
        data["model_kullanimi"] = model_usage

        history = data.get("islem_gecmisi", [])
        history.append(
            {
                "zaman": data["son_guncelleme"],
                "islem": operation,
                "model": resolved_model,
                "sayfa": int(pages_processed),
                "prompt_tokens": prompt_tokens,
                "candidates_tokens": candidates_tokens,
                "thoughts_tokens": thoughts_tokens,
                "maliyet_usd": cost_usd,
                "maliyet_try": usd_to_try(cost_usd),
                "not": note,
            }
        )
        data["islem_gecmisi"] = history[-250:]
        self._write_quota_disk(data)

        return {
            "prompt_tokens": prompt_tokens,
            "candidates_tokens": candidates_tokens,
            "thoughts_tokens": thoughts_tokens,
            "cost_usd": cost_usd,
            "cost_try": usd_to_try(cost_usd),
            "model": resolved_model,
            "status": self.get_status(),
        }

    def render_top_right_widget(self, container: Optional[Any] = None) -> Dict[str, Any]:
        """Sağ üst köşede 4 metrikli ve `st.progress` çubuklu kompakt Cloud Kredisi kartını çizer."""
        status = self.get_status()
        target = container if container is not None else st

        remaining_pct = status["kalan_yuzde"]
        est_pages_str = f"~{_format_tr_thousands(status['kalan_tahmini_sayfa'])} sayfa"
        status_pill = (
            "<span style='background:#FEE2E2;color:#991B1B;border:1px solid #FCA5A5;"
            "padding:1px 7px;border-radius:999px;font-size:0.68rem;font-weight:700;'>🔒 Kilitli</span>"
            if status["kilitli"]
            else f"<span style='background:#EEF2F7;color:#1B365D;border:1px solid #CBD5E1;"
            f"padding:1px 7px;border-radius:999px;font-size:0.68rem;font-weight:600;'>{status['ay']}</span>"
        )

        with target.container(border=True):
            card_html = "\n".join(
                line.strip()
                for line in f"""
                <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.42rem;">
                    <span style="font-size:0.8rem;font-weight:700;color:#1B365D;">💳 Aylık Cloud Kredisi &amp; OCR Maliyet Takibi</span>
                    {status_pill}
                </div>
                <div style="display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:0.38rem;margin-bottom:0.42rem;">
                    <div style="background:#F8F9FA;border:1px solid #E2E8F0;border-radius:6px;padding:0.32rem 0.4rem;">
                        <div style="font-size:0.66rem;color:#64748B;font-weight:600;white-space:nowrap;">Aylık Bütçe</div>
                        <div style="font-size:0.84rem;font-weight:700;color:#1B365D;">${status['aylik_butce_usd']:.2f}</div>
                    </div>
                    <div style="background:#F8F9FA;border:1px solid #E2E8F0;border-radius:6px;padding:0.32rem 0.4rem;">
                        <div style="font-size:0.66rem;color:#64748B;font-weight:600;white-space:nowrap;">Harcanan</div>
                        <div style="font-size:0.84rem;font-weight:700;color:#92400E;">${status['harcanan_usd']:.4f}</div>
                    </div>
                    <div style="background:#F8F9FA;border:1px solid #E2E8F0;border-radius:6px;padding:0.32rem 0.4rem;">
                        <div style="font-size:0.66rem;color:#64748B;font-weight:600;white-space:nowrap;">Kalan Kredi</div>
                        <div style="font-size:0.82rem;font-weight:700;color:#065F46;white-space:nowrap;">${status['kalan_usd']:.2f} (%{remaining_pct:.1f})</div>
                    </div>
                    <div style="background:#F8F9FA;border:1px solid #E2E8F0;border-radius:6px;padding:0.32rem 0.4rem;">
                        <div style="font-size:0.66rem;color:#64748B;font-weight:600;white-space:nowrap;">Tahmini Kalan OCR</div>
                        <div style="font-size:0.8rem;font-weight:700;color:#1B365D;white-space:nowrap;">{est_pages_str}</div>
                    </div>
                </div>
                """.splitlines()
                if line.strip()
            )
            st.markdown(card_html, unsafe_allow_html=True)
            st.progress(min(1.0, max(0.0, remaining_pct / 100.0)))
            st.markdown(
                "<div style='font-size:0.72rem;font-weight:600;color:#065F46;margin-top:0.25rem;'>"
                "⚡ Yerel Dönüşümler (Word/HTML/Dijital PDF): $0.00 — Kotadan Düşmez"
                "</div>",
                unsafe_allow_html=True,
            )

        return status

    def render_sidebar_usage_bar(self, container: Optional[Any] = None) -> Dict[str, Any]:
        """Kenar çubuğunda `Aylık Kredi Kullanımı: X TL / 1.750 TL` ilerleme çubuğunu çizer.

        Aylık tavan (`1.750 TL` = `35.00 USD`) dolduğunda çubuk %100 olur ve
        API çağrılarını durduran `QuotaExceededError` kilidi bilgisi gösterilir.
        """
        status = self.get_status()
        target = container if container is not None else st

        spent_try = float(status.get("harcanan_try", 0.0) or 0.0)
        ceiling_try = float(status.get("tavan_try", MONTHLY_CEILING_TRY) or MONTHLY_CEILING_TRY)
        ratio = min(1.0, max(0.0, spent_try / ceiling_try)) if ceiling_try > 0 else 1.0

        target.markdown(
            "<div style='font-size:0.78rem;font-weight:700;color:#1B365D;margin-bottom:0.25rem;'>"
            f"💳 Aylık Kredi Kullanımı: <span style='color:#92400E;'>{spent_try:,.2f} TL</span>"
            f" / <span style='color:#1B365D;'>{ceiling_try:,.0f} TL</span>"
            "</div>",
            unsafe_allow_html=True,
        )
        target.progress(ratio)
        target.caption(
            f"Kur: 1 USD = {status.get('kur', USD_TO_TRY_RATE):,.2f} TL · "
            f"Kalan: {status.get('kalan_try', 0.0):,.2f} TL · "
            f"%{status.get('kalan_yuzde', 0.0):.1f} kaldı"
        )

        if status["kilitli"]:
            target.error(
                f"🔒 **Aylık Kota Tamamlandı!** {ceiling_try:,.0f} TL "
                f"({status['aylik_butce_usd']:,.2f} USD) tavanına ulaşıldı. "
                "Yeni API çağrıları güvenliğiniz için otomatik olarak **durduruldu**.",
                icon="🛑",
            )
        elif ratio >= 0.80:
            target.warning(
                f"⚠️ Aylık kredisinin%{ratio * 100.0:.1f}'i kullanıldı. "
                f"Kalan: {status.get('kalan_try', 0.0):,.2f} TL",
                icon="⚠️",
            )
        return status
