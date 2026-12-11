"""Yan Yana Mukabele ve OCR Kontrol Editörü (mukabele_ui).

Orijinal sayfa görseli (veya RTL biçimlendirilmiş kaynak metin) ile
düzenlenebilir Markdown metnini dağınık uyarı kutuları olmadan kurumsal,
ferah bir yan yana karşılaştırma ekranında sunar.
"""

from __future__ import annotations

import html
import re
from typing import Any, Dict, List, Optional, Tuple

import streamlit as st

from modules.llm_formatter import build_bilingual_title_prefix, default_arabic_volume_name
from modules.smart_converter import (
    find_suspicious_items,
    list_dual_diff_markers,
    render_pdf_page_png,
    resolve_dual_diff_marker,
)


@st.cache_data(show_spinner=False, max_entries=64)
def _cached_render_page(pdf_bytes: bytes, page_index_0: int, dpi: int) -> bytes:
    """Aynı PDF sayfasını tekrar işlemekten kaçınan önbellekli PNG üretici."""
    return render_pdf_page_png(pdf_bytes, page_index=page_index_0, dpi=dpi)


def _markdown_to_rtl_preview_html(md_text: str) -> str:
    """Markdown metnini tek bir `dir="rtl"` `Amiri / Noto Naskh Arabic` kapsayıcısında güvenle gösterir."""
    lines_out: List[str] = []
    for raw_line in (md_text or "").splitlines():
        s = raw_line.strip()
        if not s:
            lines_out.append("<div style='height:0.55rem;'></div>")
            continue
        esc = html.escape(s)
        # `[?]` ve `[⚠️ŞÜPHELİ: ...]` etiketlerini kehribar vurguyla belirginleştir
        esc = re.sub(
            r"(\[\s*⚠️?\s*ŞÜPHELİ\s*:[^\]]*\]|\[\?\](?!\())",
            r"<mark style='background:#FEF3C7;color:#92400E;padding:1px 6px;border-radius:4px;font-weight:600;'>\1</mark>",
            esc,
        )
        # `⟦EVREN: … | GEMINI: …⟧` çift motor ayrılıklarını lacivert vurguyla göster
        esc = re.sub(
            r"(⟦EVREN: .*?⟧)",
            r"<mark style='background:#E0E7FF;color:#1B365D;padding:1px 6px;border-radius:4px;font-weight:600;'>\1</mark>",
            esc,
        )
        if esc.startswith("### "):
            lines_out.append(
                f"<div style='font-size:1.12rem;font-weight:700;color:#1B365D;margin:0.55rem 0 0.25rem;'>{esc[4:]}</div>"
            )
        elif esc.startswith("## "):
            lines_out.append(
                f"<div style='font-size:1.22rem;font-weight:700;color:#1B365D;margin:0.65rem 0 0.3rem;'>{esc[3:]}</div>"
            )
        elif esc.startswith("# "):
            lines_out.append(
                f"<div style='font-size:1.34rem;font-weight:700;color:#1B365D;border-bottom:1px solid #E5D3B0;padding-bottom:0.2rem;margin:0.7rem 0 0.35rem;'>{esc[2:]}</div>"
            )
        elif esc == "---":
            lines_out.append("<hr style='border:none;border-top:1px solid #E2E8F0;margin:0.65rem 0;'>")
        else:
            lines_out.append(f"<div style='margin-bottom:0.35rem;'>{esc}</div>")
    inner = "".join(lines_out)
    return f"<div class='ilmi-rtl-preview' dir='rtl'>{inner}</div>"


def _editor_key(job: Dict[str, Any], page_idx: int) -> str:
    return f"mukabele_editor_{job.get('sha256', 'doc')}_{page_idx}"


def _live_page_text(job: Dict[str, Any], page_idx: int) -> str:
    pages = job.get("pages") or []
    if not (0 <= page_idx < len(pages)):
        return ""
    return st.session_state.get(_editor_key(job, page_idx), pages[page_idx].get("markdown", "") or "")


def _apply_dual_choice(
    job: Dict[str, Any], page_idx: int, marker_index: Optional[int], choice: str
) -> None:
    """Buton geri çağırması: seçilen `⟦EVREN | GEMINI⟧` işaretini (None ise sayfadaki tümünü) çözer."""
    pages = job.get("pages") or []
    if not (0 <= page_idx < len(pages)):
        return
    updated = resolve_dual_diff_marker(_live_page_text(job, page_idx), marker_index, choice)
    pages[page_idx]["markdown"] = updated
    st.session_state[_editor_key(job, page_idx)] = updated


def _apply_dual_choice_all_pages(job: Dict[str, Any], choice: str) -> None:
    for idx in range(len(job.get("pages") or [])):
        if list_dual_diff_markers(_live_page_text(job, idx)):
            _apply_dual_choice(job, idx, None, choice)


def _short_label(text: str, limit: int = 30) -> str:
    clean = " ".join((text or "").split())
    if not clean or clean == "∅":
        return "(boş / yok)"
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def render_mukabele_screen(
    job: Dict[str, Any],
    detected_meta: Optional[Dict[str, Any]] = None,
) -> bool:
    """Yan yana Mukabele & OCR kontrol ekranını çizer. Onaylandığında True döndürür."""
    pages: List[Dict[str, Any]] = job.get("pages", [])
    if not pages:
        st.caption("Mukabele edilecek dönüştürülmüş sayfa bulunmuyor.")
        return False

    suspicious = find_suspicious_items(pages)
    total_sus = suspicious["total_count"]
    sus_pages = suspicious["pages"]

    meta = detected_meta or {}
    ar_title = (meta.get("kitap_adi_arapca") or "").strip()
    tr_title = (meta.get("kitap_adi_turkce") or meta.get("kitap_adi") or "").strip()
    bilingual_title = build_bilingual_title_prefix(meta) if meta else ""
    cilt_no = int(meta.get("cilt_no", 1) or 1) if meta else 1
    cilt_ar = (
        (meta.get("cilt_adi_arapca") or "").strip() or default_arabic_volume_name(cilt_no)
    )
    muellif = (meta.get("muellif") or "").strip()
    file_ext = (job.get("file_ext") or "").lower()

    # ── 1. KURUMSAL ESER ÖZET ŞERİDİ ──
    if total_sus > 0:
        status_pill = (
            f"<span class='ilmi-badge ilmi-badge-gold'>"
            f"⚠️ {total_sus} Şüpheli Kelime ({suspicious['suspicious_page_count']} Sayfa)"
            f"</span>"
        )
    else:
        status_pill = (
            "<span class='ilmi-badge ilmi-badge-green'>✓ Şüpheli Kelime Yok</span>"
        )

    safe_fn = html.escape(str(job.get("filename", "Belge")))
    safe_method = html.escape(str(job.get("method", "Yerel Motor")))
    safe_tr = html.escape(
        tr_title if tr_title and tr_title != "İsimsiz Eser" else safe_fn
    )
    safe_ar = html.escape(ar_title)
    safe_muellif = html.escape(muellif) if muellif else "Müellif Belirtilmemiş"
    vol_suffix = f" • {cilt_no}. Cilt ({html.escape(cilt_ar)})" if cilt_no > 1 else ""

    ar_block = (
        f"<div class='ilmi-arabic-title' dir='rtl'>{safe_ar}</div>"
        if safe_ar
        else ""
    )

    summary_html = "\n".join(
        line.strip()
        for line in f"""
        <div class="ilmi-card" style="margin-bottom:0.85rem;padding:1rem 1.25rem;">
            <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:1rem;flex-wrap:wrap;">
                <div>
                    {ar_block}
                    <div style="font-size:1.05rem;font-weight:700;color:#1B365D;">{safe_tr}{vol_suffix}</div>
                    <div style="font-size:0.82rem;color:#64748B;margin-top:0.2rem;">✍️ {safe_muellif} &nbsp;•&nbsp; 📄 <code>{safe_fn}</code> &nbsp;•&nbsp; ⚙️ {safe_method}</div>
                </div>
                <div style="display:flex;align-items:center;gap:0.5rem;flex-wrap:wrap;">
                    <span class="ilmi-badge ilmi-badge-navy">📑 {len(pages)} Sayfa</span>
                    {status_pill}
                </div>
            </div>
        </div>
        """.splitlines()
        if line.strip()
    )
    st.markdown(summary_html, unsafe_allow_html=True)

    # ── 1b. ÇİFT MOTORLU MUKABELE FARK RAPORU (İHTİLAFLI SAYFALAR ÜSTTE) ──
    dual_data: Dict[str, Any] = job.get("dual_ocr") or {}
    dual_conflict_rows: List[Tuple[int, int, int]] = []
    if dual_data:
        for idx_d, pg_d in enumerate(pages):
            n_markers = len(list_dual_diff_markers(_live_page_text(job, idx_d)))
            if n_markers:
                dual_conflict_rows.append((idx_d, int(pg_d.get("page_number", idx_d + 1)), n_markers))
        open_markers = sum(r[2] for r in dual_conflict_rows)
        tashkeel_total = sum(int(v.get("tashkeel_only_diffs", 0) or 0) for v in dual_data.values())
        tatweel_punct_total = sum(
            int(v.get("tatweel_only_diffs", 0) or 0) + int(v.get("punctuation_only_diffs", 0) or 0)
            for v in dual_data.values()
        )
        fallback_pages = sum(
            1 for v in dual_data.values() if "yedeğ" in str(v.get("evren_engine", "")).lower()
        )
        with st.container(border=True):
            st.markdown(
                "<div class='ilmi-pane-header'>⚖️ Çift Motorlu Mukabele Fark Raporu (EVREN ⟷ GEMINI)</div>",
                unsafe_allow_html=True,
            )
            dm1, dm2, dm3, dm4 = st.columns(4)
            dm1.metric("İhtilaflı Sayfa", len(dual_conflict_rows))
            dm2.metric("Açık Kelime Ayrılığı", open_markers)
            dm3.metric("Yalnız Hareke Farkı", tashkeel_total, help="İhtilaf sayılmadı; yalnızca bilgi amaçlı.")
            dm4.metric("Keşîde / Noktalama", tatweel_punct_total, help="İhtilaf sayılmadı; yalnızca bilgi amaçlı.")
            if fallback_pages:
                st.caption(
                    f"ℹ️ {fallback_pages} sayfada EVREN anahtarları tükendiği için EVREN tarafı da Gemini ile okundu."
                )
            if dual_conflict_rows:
                bulk_c1, bulk_c2 = st.columns(2)
                with bulk_c1:
                    st.button(
                        "✅ Tüm kitapta EVREN okumasını kabul et",
                        key="dual_accept_all_evren",
                        use_container_width=True,
                        on_click=_apply_dual_choice_all_pages,
                        args=(job, "evren"),
                    )
                with bulk_c2:
                    st.button(
                        "✅ Tüm kitapta GEMINI okumasını kabul et",
                        key="dual_accept_all_gemini",
                        use_container_width=True,
                        on_click=_apply_dual_choice_all_pages,
                        args=(job, "gemini"),
                    )
                with st.expander(
                    f"📋 İhtilaflı Sayfalar ({len(dual_conflict_rows)} sayfa — en çok ayrışan üstte)",
                    expanded=True,
                ):
                    for idx_d, pno_d, cnt_d in sorted(dual_conflict_rows, key=lambda r: (-r[2], r[1]))[:80]:
                        preview_pairs = " · ".join(
                            f"{_short_label(m['evren'], 18)} ⟷ {_short_label(m['gemini'], 18)}"
                            for m in list_dual_diff_markers(_live_page_text(job, idx_d))[:3]
                        )
                        dc1, dc2 = st.columns([5.2, 1.1])
                        with dc1:
                            st.markdown(
                                f"**Sayfa {pno_d}** — {cnt_d} ayrılık: "
                                f"<span class='ilmi-arabic-inline' dir='rtl'>{html.escape(preview_pairs)}</span>",
                                unsafe_allow_html=True,
                            )
                        with dc2:
                            if st.button(
                                f"Sayfa {pno_d} →",
                                key=f"jump_dual_page_{idx_d}",
                                use_container_width=True,
                            ):
                                st.session_state["mukabele_selected_idx"] = idx_d
                                st.rerun()
                    if len(dual_conflict_rows) > 80:
                        st.caption(f"… ve {len(dual_conflict_rows) - 80} ihtilaflı sayfa daha (sayfa seçiciden ulaşılabilir).")
            else:
                st.success(
                    "✓ İki motor arasında (hareke, keşîde ve noktalama hariç) açık kelime ayrılığı kalmadı."
                )

    # ── 2. ŞÜPHELİ KELİME HIZLI GEÇİŞ PANELİ (SADE, KOMPAKT) ──
    if total_sus > 0:
        with st.expander(
            f"🔍 Tespit Edilen Şüpheli Kelimeler ({total_sus} kayıt — Hızlı Sayfa Geçişi)",
            expanded=False,
        ):
            for sp in sus_pages:
                p_idx = sp["page_index"]
                p_num = sp["page_number"]
                p_cnt = sp["count"]
                tags_preview = " · ".join(f"`{it['tag']}`" for it in sp["items"][:5])
                if len(sp["items"]) > 5:
                    tags_preview += f" *(+{len(sp['items']) - 5})*"

                r_c1, r_c2 = st.columns([5.2, 1.1])
                with r_c1:
                    st.markdown(
                        f"**Sayfa {p_num}** ({p_cnt} kayıt): {tags_preview}"
                    )
                with r_c2:
                    if st.button(
                        f"Sayfa {p_num} →",
                        key=f"jump_sus_page_{p_idx}",
                        use_container_width=True,
                    ):
                        st.session_state["mukabele_selected_idx"] = p_idx
                        st.rerun()

    # ── 3. SAYFA GEZİNTİ VE FİLTRE ÇUBUĞU ──
    if "mukabele_selected_idx" not in st.session_state:
        if dual_conflict_rows:
            st.session_state["mukabele_selected_idx"] = dual_conflict_rows[0][0]
        else:
            st.session_state["mukabele_selected_idx"] = (
                sus_pages[0]["page_index"] if sus_pages else 0
            )

    if st.session_state["mukabele_selected_idx"] >= len(pages):
        st.session_state["mukabele_selected_idx"] = 0

    with st.container(border=True):
        if sus_pages and file_ext == ".pdf":
            nav_prev, nav_select, nav_next, nav_filter, nav_zoom = st.columns(
                [0.9, 2.5, 0.9, 1.5, 1.2]
            )
        elif sus_pages:
            nav_prev, nav_select, nav_next, nav_filter = st.columns([1.0, 3.0, 1.0, 1.8])
            nav_zoom = None
        elif file_ext == ".pdf":
            nav_prev, nav_select, nav_next, nav_zoom = st.columns([1.0, 3.2, 1.0, 1.4])
            nav_filter = None
        else:
            nav_prev, nav_select, nav_next = st.columns([1.0, 4.0, 1.0])
            nav_filter = None
            nav_zoom = None

        only_sus = False
        if nav_filter is not None:
            with nav_filter:
                only_sus = st.checkbox(
                    f"Yalnızca Şüpheli ({len(sus_pages)})",
                    value=False,
                    key="mukabele_filter_sus",
                )

        visible_indices = (
            [sp["page_index"] for sp in sus_pages]
            if (only_sus and sus_pages)
            else list(range(len(pages)))
        )
        if st.session_state["mukabele_selected_idx"] not in visible_indices:
            st.session_state["mukabele_selected_idx"] = visible_indices[0]

        cur_pos = visible_indices.index(st.session_state["mukabele_selected_idx"])
        sus_counts_by_idx = {sp["page_index"]: sp["count"] for sp in sus_pages}

        with nav_prev:
            if st.button("◀ Önceki", use_container_width=True, disabled=(cur_pos <= 0)):
                st.session_state["mukabele_selected_idx"] = visible_indices[cur_pos - 1]
                st.rerun()

        with nav_select:
            def _format_page_opt(idx: int) -> str:
                p_num = pages[idx]["page_number"]
                cnt = sus_counts_by_idx.get(idx, 0)
                return (
                    f"Sayfa {p_num} / {len(pages)}  —  ⚠️ {cnt} şüpheli"
                    if cnt > 0
                    else f"Sayfa {p_num} / {len(pages)}  —  ✓ Temiz"
                )

            chosen_idx = st.selectbox(
                "Kontrol Edilen Sayfa",
                options=visible_indices,
                index=cur_pos,
                format_func=_format_page_opt,
                label_visibility="collapsed",
                key="mukabele_page_selectbox",
            )
            if chosen_idx != st.session_state["mukabele_selected_idx"]:
                st.session_state["mukabele_selected_idx"] = chosen_idx
                st.rerun()

        with nav_next:
            if st.button(
                "Sonraki ▶",
                use_container_width=True,
                disabled=(cur_pos >= len(visible_indices) - 1),
            ):
                st.session_state["mukabele_selected_idx"] = visible_indices[cur_pos + 1]
                st.rerun()

        preview_dpi = 250
        if nav_zoom is not None:
            with nav_zoom:
                preview_dpi = st.select_slider(
                    "DPI",
                    options=[150, 200, 250, 300],
                    value=250,
                    label_visibility="collapsed",
                    key="mukabele_preview_dpi",
                )

    active_idx = st.session_state["mukabele_selected_idx"]
    active_page = pages[active_idx]
    active_page_num = int(active_page["page_number"])

    active_sus = next((sp for sp in sus_pages if sp["page_index"] == active_idx), None)
    if active_sus:
        chips_html = " ".join(
            f"<code style='background:#FEF3C7;color:#92400E;padding:2px 7px;border-radius:4px;font-size:0.82rem;'>"
            f"{html.escape(it['tag'])}</code>"
            for it in active_sus["items"]
        )
        st.markdown(
            f"<div style='background:#FFFBEB;border:1px solid #FDE68A;border-left:3px solid #B48A3E;"
            f"border-radius:6px;padding:0.55rem 0.9rem;margin-bottom:0.75rem;font-size:0.86rem;color:#78350F;'>"
            f"<strong>Bu sayfadaki şüpheli ifadeler ({active_sus['count']}):</strong> &nbsp;{chips_html}"
            f"</div>",
            unsafe_allow_html=True,
        )

    # ── 4. YAN YANA KARŞILAŞTIRMALI EDİTÖR ──
    left_col, right_col = st.columns([1, 1], gap="medium")

    with left_col:
        with st.container(border=True):
            st.markdown(
                f"<div class='ilmi-pane-header'>🖼️ Orijinal Kaynak — Sayfa {active_page_num}</div>",
                unsafe_allow_html=True,
            )
            source_bytes: Optional[bytes] = job.get("source_bytes")

            if file_ext == ".pdf" and source_bytes:
                try:
                    img_bytes = _cached_render_page(
                        source_bytes, page_index_0=active_page_num - 1, dpi=preview_dpi
                    )
                    st.image(
                        img_bytes,
                        caption=f"Sayfa {active_page_num} ({preview_dpi} DPI)",
                        use_container_width=True,
                    )
                except Exception as exc:
                    st.error(f"PDF sayfası görüntülenemedi: {exc}")
            else:
                with st.container(height=600, border=False):
                    st.markdown(
                        _markdown_to_rtl_preview_html(active_page.get("markdown", "")),
                        unsafe_allow_html=True,
                    )

    with right_col:
        with st.container(border=True):
            st.markdown(
                f"<div class='ilmi-pane-header'>✍️ Mukabele Metin Editörü — Sayfa {active_page_num}</div>",
                unsafe_allow_html=True,
            )
            text_key = f"mukabele_editor_{job.get('sha256', 'doc')}_{active_idx}"

            if text_key not in st.session_state:
                st.session_state[text_key] = active_page.get("markdown", "")

            active_markers = (
                list_dual_diff_markers(st.session_state.get(text_key, "")) if dual_data else []
            )
            if active_markers:
                st.markdown(
                    f"<div style='font-size:0.84rem;font-weight:600;color:#1B365D;margin-bottom:0.35rem;'>"
                    f"⚖️ Bu sayfada {len(active_markers)} ayrılık — doğru okumayı tek tıkla seçin:</div>",
                    unsafe_allow_html=True,
                )
                with st.container(height=min(300, 52 * min(len(active_markers), 40) + 12), border=False):
                    for mk in active_markers[:40]:
                        mc0, mc1, mc2 = st.columns([0.35, 1.0, 1.0])
                        with mc0:
                            st.markdown(f"**{mk['index'] + 1}.**")
                        with mc1:
                            st.button(
                                f"EVREN: {_short_label(mk['evren'])}",
                                key=f"dual_pick_{active_idx}_{mk['index']}_evren",
                                use_container_width=True,
                                on_click=_apply_dual_choice,
                                args=(job, active_idx, mk["index"], "evren"),
                            )
                        with mc2:
                            st.button(
                                f"GEMINI: {_short_label(mk['gemini'])}",
                                key=f"dual_pick_{active_idx}_{mk['index']}_gemini",
                                use_container_width=True,
                                on_click=_apply_dual_choice,
                                args=(job, active_idx, mk["index"], "gemini"),
                            )
                if len(active_markers) > 40:
                    st.caption(f"… ilk 40 ayrılık gösteriliyor (toplam {len(active_markers)}).")
                pa1, pa2 = st.columns(2)
                with pa1:
                    st.button(
                        "Bu sayfada tümünü EVREN yap",
                        key=f"dual_page_all_evren_{active_idx}",
                        use_container_width=True,
                        on_click=_apply_dual_choice,
                        args=(job, active_idx, None, "evren"),
                    )
                with pa2:
                    st.button(
                        "Bu sayfada tümünü GEMINI yap",
                        key=f"dual_page_all_gemini_{active_idx}",
                        use_container_width=True,
                        on_click=_apply_dual_choice,
                        args=(job, active_idx, None, "gemini"),
                    )

            edited_text = st.text_area(
                "Markdown Metni",
                key=text_key,
                height=600,
                label_visibility="collapsed",
                help="Soldaki orijinal nüsha ile karşılaştırarak metni doğrudan düzenleyebilirsiniz.",
            )

            if edited_text != active_page.get("markdown", ""):
                active_page["markdown"] = edited_text

            with st.expander("👁️ Biçimlendirilmiş RTL Önizleme", expanded=False):
                st.markdown(
                    _markdown_to_rtl_preview_html(active_page.get("markdown", "")),
                    unsafe_allow_html=True,
                )

    # ── 4b. AKTİF SAYFANIN HAM MOTOR ÇIKTILARI (EVREN ⟷ GEMINI) ──
    raw_dual = dual_data.get(str(active_page_num)) if dual_data else None
    if raw_dual:
        with st.expander("🔎 Bu sayfanın ham motor çıktıları (EVREN ⟷ GEMINI)", expanded=False):
            sim_val = raw_dual.get("similarity")
            st.caption(
                (f"Kelime benzerliği: %{float(sim_val) * 100:.1f} · " if sim_val is not None else "")
                + f"Yalnız hareke farkı: {raw_dual.get('tashkeel_only_diffs', 0)} · "
                + f"Keşîde: {raw_dual.get('tatweel_only_diffs', 0)} · "
                + f"Noktalama: {raw_dual.get('punctuation_only_diffs', 0)}"
            )
            rc1, rc2 = st.columns(2)
            with rc1:
                st.caption(f"EVREN — {raw_dual.get('evren_engine') or 'EVREN'}")
                st.markdown(_markdown_to_rtl_preview_html(raw_dual.get("evren", "")), unsafe_allow_html=True)
            with rc2:
                st.caption(f"GEMINI — {raw_dual.get('gemini_engine') or 'gemini-2.5-flash'}")
                st.markdown(_markdown_to_rtl_preview_html(raw_dual.get("gemini", "")), unsafe_allow_html=True)

    remaining_dual_markers = (
        sum(len(list_dual_diff_markers(_live_page_text(job, i))) for i in range(len(pages)))
        if dual_data
        else 0
    )

    # ── 5. ONAY VE ARŞİVLEMEYE GEÇİŞ ──
    act_left, act_right = st.columns([2.4, 1.3])
    with act_left:
        if remaining_dual_markers > 0:
            st.caption(
                f"⚖️ Henüz çözülmemiş {remaining_dual_markers} adet `⟦EVREN | GEMINI⟧` ayrılığı var. "
                "Arşivlemeden önce tümünü seçin (yukarıdaki toplu butonları da kullanabilirsiniz)."
            )
        elif total_sus > 0:
            st.caption(
                f"Not: Metinde {total_sus} adet `[⚠️ŞÜPHELİ: ...]` etiketi bulunuyor. "
                "Dilerseniz düzelttikten sonra, dilerseniz mevcut haliyle onaylayıp arşivleyebilirsiniz."
            )
        else:
            st.caption("Tüm sayfalar temiz. Künye kontrolü ve arşiv kaydı için onaylayabilirsiniz.")
    with act_right:
        if st.button(
            "✅ Metni Onayla ve Künye Kaydına Geç",
            type="primary",
            use_container_width=True,
            key="mukabele_approve_btn",
            disabled=remaining_dual_markers > 0,
        ):
            job["approved"] = True

    if remaining_dual_markers > 0:
        job["approved"] = False

    return bool(job.get("approved", False))
