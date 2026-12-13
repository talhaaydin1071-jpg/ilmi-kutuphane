"""EVREN kredi, okunan sayfa ve token sayacı.

EVREN OCR çağrılarında okunan her sayfa ve dönen token sayısı burada kalıcı olarak
takip edilir. Kullanıcı başlangıç bakiyesini girer; kart, kalan bakiyeyi ve
ilerleme çubuğunu canlı olarak gösterir.

Varsayılan maliyet modeli:
- Sayfa başına 1 kredi
- İsteğe bağlı olarak 1.000 token başına ek kredi

Böylece EVREN paneli kredi bazlı da token bazlı da kullanılabilir.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Union

DEFAULT_EVREN_CREDIT_FILE = "evren_kredi_durumu.json"


class EvrenCreditTracker:
    """EVREN başlangıç bakiyesi, okunan sayfa ve token sayaçlarını iş parçacığı güvenli tutar."""

    def __init__(self, state_file: Optional[Union[str, Path]] = None) -> None:
        self.state_file = (
            Path(state_file)
            if state_file is not None
            else Path.cwd() / DEFAULT_EVREN_CREDIT_FILE
        )
        self._lock = threading.Lock()
        self._state = self._load()

    def _default_state(self) -> Dict[str, Any]:
        return {
            "baslangic_kredi": 0.0,
            "harcanan_kredi": 0.0,
            "okunan_sayfa": 0,
            "kullanilan_input_token": 0,
            "kullanilan_output_token": 0,
            "sayfa_basi_kredi": 1.0,
            "bin_token_kredi": 0.0,
            "son_guncelleme": datetime.now(timezone.utc).isoformat(),
        }

    def _load(self) -> Dict[str, Any]:
        state = self._default_state()
        if not self.state_file.exists():
            return state
        try:
            parsed = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                for key, default in state.items():
                    value = parsed.get(key, default)
                    if isinstance(default, float):
                        try:
                            state[key] = float(value)
                        except (TypeError, ValueError):
                            state[key] = default
                    elif isinstance(default, int):
                        try:
                            state[key] = int(value)
                        except (TypeError, ValueError):
                            state[key] = default
                    else:
                        state[key] = value if value is not None else default
        except Exception:
            pass
        return state

    def _write_locked(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, self.state_file)

    def get_state(self) -> Dict[str, Any]:
        """Hesaplanmış kalan bakiye, yüzdeler ve sayaçlarla birlikte anlık durumu döndürür."""
        with self._lock:
            state = dict(self._state)
        start = max(0.0, float(state.get("baslangic_kredi", 0.0) or 0.0))
        spent = max(0.0, float(state.get("harcanan_kredi", 0.0) or 0.0))
        remaining = max(0.0, round(start - spent, 6))
        remaining_pct = (remaining / start * 100.0) if start > 0 else 0.0
        return {
            **state,
            "baslangic_bakiye": start,
            "kalan_bakiye": remaining,
            "kalan_kredi": remaining,
            "kalan_yuzde": min(100.0, max(0.0, remaining_pct)),
            "toplam_token": int(state.get("kullanilan_input_token", 0) or 0)
            + int(state.get("kullanilan_output_token", 0) or 0),
        }

    def set_starting_credit(self, value: float) -> Dict[str, Any]:
        """Başlangıç bakiyesini kaydeder; sayaçları koruyarak kalan bakiyeyi yeniden hesaplar."""
        with self._lock:
            self._state["baslangic_kredi"] = max(0.0, round(float(value), 6))
            self._state["son_guncelleme"] = datetime.now(timezone.utc).isoformat()
            self._write_locked()
        return self.get_state()

    def set_rates(self, sayfa_basi_kredi: float, bin_token_kredi: float = 0.0) -> Dict[str, Any]:
        """Sayfa ve token başına kredi oranlarını günceller (sonraki okumalara uygulanır)."""
        with self._lock:
            self._state["sayfa_basi_kredi"] = max(0.0, round(float(sayfa_basi_kredi), 6))
            self._state["bin_token_kredi"] = max(0.0, round(float(bin_token_kredi), 6))
            self._state["son_guncelleme"] = datetime.now(timezone.utc).isoformat()
            self._write_locked()
        return self.get_state()

    def record_usage(
        self,
        pages: int = 0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> Dict[str, Any]:
        """Bir EVREN okumasını kaydeder; sayfa ve token maliyetini kalandan düşer."""
        page_n = max(0, int(pages or 0))
        in_tok = max(0, int(prompt_tokens or 0))
        out_tok = max(0, int(completion_tokens or 0))
        with self._lock:
            page_cost = float(self._state.get("sayfa_basi_kredi", 1.0) or 0.0)
            token_cost = float(self._state.get("bin_token_kredi", 0.0) or 0.0)
            cost = (page_n * page_cost) + ((in_tok + out_tok) / 1000.0) * token_cost
            self._state["harcanan_kredi"] = round(
                max(0.0, float(self._state.get("harcanan_kredi", 0.0) or 0.0) + cost),
                6,
            )
            self._state["okunan_sayfa"] = int(self._state.get("okunan_sayfa", 0) or 0) + page_n
            self._state["kullanilan_input_token"] = (
                int(self._state.get("kullanilan_input_token", 0) or 0) + in_tok
            )
            self._state["kullanilan_output_token"] = (
                int(self._state.get("kullanilan_output_token", 0) or 0) + out_tok
            )
            self._state["son_guncelleme"] = datetime.now(timezone.utc).isoformat()
            self._write_locked()
        return self.get_state()

    def reset_usage(self, keep_starting_credit: bool = True) -> Dict[str, Any]:
        """Okunan sayfa ve token sayaçlarını sıfırlar; başlangıç bakiyesi korunabilir."""
        with self._lock:
            self._state["harcanan_kredi"] = 0.0
            self._state["okunan_sayfa"] = 0
            self._state["kullanilan_input_token"] = 0
            self._state["kullanilan_output_token"] = 0
            if not keep_starting_credit:
                self._state["baslangic_kredi"] = 0.0
            self._state["son_guncelleme"] = datetime.now(timezone.utc).isoformat()
            self._write_locked()
        return self.get_state()
