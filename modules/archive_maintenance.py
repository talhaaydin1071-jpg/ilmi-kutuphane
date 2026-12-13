"""Drive arşivindeki bölünmüş müellif ve cilt klasörlerini tespit edip birleştiren bakım aracı.

Bu modül hiçbir zaman kullanıcı onayı olmadan taşıma/silme yapmaz:
1. `scan()` yalnızca okuma yapar ve birleştirme planı üretir.
2. `apply(plan)` onaylanan planı uygular; yalnızca boş kalan klasörleri siler.
3. `rebuild_archive_index()` gerçek klasör ağacından `arsiv_indeks.json` dosyasını yeniden üretir.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from modules.arabic_utils import (
    author_folders_match,
    book_titles_match,
    clean_book_title,
    extract_death_year,
    extract_volume_number,
    normalize_arabic_key,
    normalize_author_name,
    select_short_author_base,
    standard_volume_filename,
    strip_author_death_suffix,
)
from modules.gdrive_manager import (
    ARCHIVE_INDEX_FILENAME,
    SYSTEM_FOLDER_NAME,
    StorageManager,
    sanitize_filename,
)

UNKNOWN_CENTURY_FOLDER = "00_Asri_Belirsiz_Eserler"
IGNORED_ROOT_FOLDERS = {SYSTEM_FOLDER_NAME}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _death_suffix(year: int, calendar: str) -> str:
    return f"(ت {int(year)} {'هـ' if calendar == 'hicri' else 'م'})"


def _remap_child_id(value: Any, old_parent_id: str, new_parent_id: str) -> str:
    """Yerel modda üst klasör yolu değişince alt öğe ID'sini de günceller."""
    text = str(value or "")
    if not text or not old_parent_id or old_parent_id == new_parent_id:
        return text
    if text == old_parent_id:
        return new_parent_id
    for separator in ("/", "\\"):
        prefix = old_parent_id + separator
        if text.startswith(prefix):
            return new_parent_id + text[len(old_parent_id) :]
    return text


def _standard_author_folder_name(names: List[str]) -> Tuple[str, str]:
    """Müellif klasörleri arasından kısa meşhur adlı standart adı üretir.

    Dönüş: `(hedef_ad, gerekçe)`. Vefat yılı bulunursa yıl, adaylardan alınır;
    ad ise uzun nesep zinciri yerine en kısa meşhur çekirdekten seçilir.
    """
    cleaned_names = [str(n or "").strip() for n in names if str(n or "").strip()]
    if not cleaned_names:
        return "", "bos"

    bases = [
        strip_author_death_suffix(name) or name for name in cleaned_names
    ]
    short_base = select_short_author_base(bases)
    if not short_base:
        short_base = min(bases, key=len)

    hicri_years: List[Tuple[int, str]] = []
    miladi_years: List[Tuple[int, str]] = []
    for name, base in zip(cleaned_names, bases):
        parsed = extract_death_year(name)
        if not parsed:
            continue
        year, calendar = parsed
        if calendar == "hicri":
            hicri_years.append((year, base))
        else:
            miladi_years.append((year, base))

    def _pick_year(candidates: List[Tuple[int, str]]) -> int:
        counts = Counter(year for year, _ in candidates)
        most_common = counts.most_common()
        if len(most_common) == 1:
            return most_common[0][0]
        best_count = most_common[0][1]
        tied = {year for year, count in most_common if count == best_count}
        if len(tied) == 1:
            return next(iter(tied))
        # Eşitlikte en dolu (en uzun) adın taşıdığı yılı tercih et.
        tied_candidates = [
            (len(base), year) for year, base in candidates if year in tied
        ]
        return max(tied_candidates)[1]

    if hicri_years:
        year = _pick_year(hicri_years)
        return sanitize_filename(
            f"{short_base} {_death_suffix(year, 'hicri')}", 150
        ), "kisa_mesur_ad"
    if miladi_years:
        year = _pick_year(miladi_years)
        return sanitize_filename(
            f"{short_base} {_death_suffix(year, 'miladi')}", 150
        ), "kisa_mesur_ad"

    # Yıl yoksa en kısa (meşhur) adı koru.
    return sanitize_filename(short_base, 150), "yil_yok"


def _book_target_name(names: List[str]) -> str:
    """Kitap klasörleri arasından cilt eki taşımayan en kısa saf adı seçer."""
    cleaned: List[Tuple[int, str]] = []
    for name in names:
        title = clean_book_title(name)
        if not title:
            continue
        # Ad zaten saf başlıksa ve kısaysa daha yüksek puan.
        is_clean = normalize_arabic_key(name) == normalize_arabic_key(title)
        cleaned.append((0 if is_clean else 1, title))
    if not cleaned:
        return clean_book_title(names[0]) if names else ""
    cleaned.sort(key=lambda item: (item[0], len(item[1]), item[1]))
    return sanitize_filename(cleaned[0][1], 150)


def _group_by_pairwise_match(
    items: List[Dict[str, Any]],
    matcher: Any,
) -> List[List[Dict[str, Any]]]:
    """Birbiriyle eşleşen öğeleri geçişli (union-find) gruplara ayırır."""
    parent = list(range(len(items)))

    def find(idx: int) -> int:
        while parent[idx] != idx:
            parent[idx] = parent[parent[idx]]
            idx = parent[idx]
        return idx

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if matcher(items[i].get("name", ""), items[j].get("name", "")):
                union(i, j)

    groups: Dict[int, List[Dict[str, Any]]] = {}
    for idx, item in enumerate(items):
        groups.setdefault(find(idx), []).append(item)
    return list(groups.values())


class DriveArchiveMerger:
    """Drive/yerel arşiv ağacında mükerrer müellif ve dağınık ciltleri birleştirir."""

    def __init__(self, storage: StorageManager) -> None:
        self.storage = storage
        self._children_cache: Dict[str, List[Dict[str, Any]]] = {}

    def _list_children(self, folder_id: str, folders_only: bool = False) -> List[Dict[str, Any]]:
        cache_key = f"{folder_id}:{'d' if folders_only else 'a'}"
        if cache_key in self._children_cache:
            return self._children_cache[cache_key]
        try:
            items = self.storage.list_files(folder_id, folders_only=folders_only)
        except Exception:
            items = []
        self._children_cache[cache_key] = items
        return items

    def _invalidate(self, *folder_ids: str) -> None:
        """Taşıma/yeniden adlandırma sonrası ilgili klasör önbelleğini temizler."""
        targets = {str(fid) for fid in folder_ids if fid}
        for key in list(self._children_cache):
            folder_id = key.rsplit(":", 1)[0]
            if folder_id in targets:
                self._children_cache.pop(key, None)

    def _list_folders(self, folder_id: str) -> List[Dict[str, Any]]:
        return [
            item
            for item in self._list_children(folder_id, folders_only=True)
            if item.get("is_folder")
        ]

    def _iter_book_files(self, folder_id: str) -> List[Dict[str, Any]]:
        return [
            item
            for item in self._list_children(folder_id)
            if not item.get("is_folder")
        ]

    # ─────────────────────────────────────────────────────────────────────
    # TARAMA / PLAN
    # ─────────────────────────────────────────────────────────────────────
    def scan(self) -> Dict[str, Any]:
        """Hiçbir değişiklik yapmadan birleştirme planı üretir."""
        self._children_cache.clear()
        root_id = self.storage.root_id
        century_folders = [
            f
            for f in self._list_folders(root_id)
            if str(f.get("name") or "") not in IGNORED_ROOT_FOLDERS
        ]

        plan: Dict[str, Any] = {
            "generated_at": _now_iso(),
            "storage_mode": "drive" if self.storage.is_drive_connected else "local",
            "centuries": [],
            "author_groups": [],
            "book_groups": [],
            "total_author_folders": 0,
            "total_book_folders": 0,
            "total_files": 0,
        }

        for century in century_folders:
            century_id = str(century.get("id") or "")
            century_name = str(century.get("name") or "")
            author_folders = self._list_folders(century_id)
            plan["total_author_folders"] += len(author_folders)

            author_groups = _group_by_pairwise_match(
                author_folders,
                lambda a, b: author_folders_match(a, b)[0],
            )

            for group in author_groups:
                target_name, name_reason = _standard_author_folder_name(
                    [str(f.get("name") or "") for f in group]
                )
                # Mevcut standart hedefi koru; yoksa en kısa adı hedef seç.
                target_folder = next(
                    (f for f in group if str(f.get("name") or "") == target_name),
                    None,
                )
                if target_folder is None:
                    target_folder = min(group, key=lambda f: len(str(f.get("name") or "")))
                    target_name, name_reason = _standard_author_folder_name(
                        [str(target_folder.get("name") or "")] + [
                            str(f.get("name") or "") for f in group
                        ]
                    )

                target_id = str(target_folder.get("id") or "")
                duplicates = [
                    f for f in group if str(f.get("id") or "") != target_id
                ]

                # Hedef müellif altındaki kitap klasörlerini ve diğer müellif
                # klasörlerindeki kitapları birlikte grupla.
                folders_detail: List[Dict[str, Any]] = []
                all_books: List[Dict[str, Any]] = []
                for folder in group:
                    folder_id = str(folder.get("id") or "")
                    folder_name = str(folder.get("name") or "")
                    books = self._list_folders(folder_id)
                    plan["total_book_folders"] += len(books)
                    folders_detail.append(
                        {"id": folder_id, "name": folder_name, "book_count": len(books)}
                    )
                    for book in books:
                        all_books.append(
                            {
                                "id": str(book.get("id") or ""),
                                "name": str(book.get("name") or ""),
                                "parent_author_id": folder_id,
                                "parent_author_name": folder_name,
                            }
                        )

                book_groups_raw = _group_by_pairwise_match(
                    all_books,
                    lambda a, b: book_titles_match(a, b)[0],
                )
                book_group_plans: List[Dict[str, Any]] = []
                for book_group in book_groups_raw:
                    book_plan = self._build_book_plan(
                        century_name,
                        target_id,
                        target_name,
                        book_group,
                        plan,
                    )
                    if book_plan:
                        book_group_plans.append(book_plan)
                        plan["book_groups"].append(book_plan)

                author_needs_action = bool(duplicates) or any(
                    str(f.get("name") or "") != target_name for f in group
                )
                if not author_needs_action and not book_group_plans:
                    continue

                group_plan = {
                    "century_name": century_name,
                    "century_id": century_id,
                    "target_id": target_id,
                    "target_name": str(target_folder.get("name") or ""),
                    "new_target_name": target_name,
                    "name_reason": name_reason,
                    "duplicates": [
                        {"id": str(f.get("id") or ""), "name": str(f.get("name") or "")}
                        for f in duplicates
                    ],
                    "folders": folders_detail,
                    "book_groups": book_group_plans,
                    "rename_target": str(target_folder.get("name") or "") != target_name,
                    "action_count": len(duplicates) + sum(
                        1 for b in book_group_plans if b.get("requires_action")
                    ),
                }
                plan["author_groups"].append(group_plan)

        plan["total_files"] = sum(
            len(book.get("files", [])) for book in plan["book_groups"]
        )
        plan["requires_action"] = bool(plan["author_groups"])
        return plan

    def _build_book_plan(
        self,
        century_name: str,
        target_author_id: str,
        target_author_name: str,
        book_group: List[Dict[str, Any]],
        plan: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        names = [str(b.get("name") or "") for b in book_group]
        target_book_name = _book_target_name(names)
        if not target_book_name:
            return None

        # Mümkünse hedef müellif klasörü altındaki mevcut kitap klasörünü hedef seç.
        target_book = next(
            (
                b
                for b in book_group
                if b.get("parent_author_id") == target_author_id
                and normalize_arabic_key(clean_book_title(b.get("name", "")))
                == normalize_arabic_key(target_book_name)
            ),
            None,
        )
        if target_book is None:
            target_book = next(
                (b for b in book_group if b.get("parent_author_id") == target_author_id),
                None,
            )
        if target_book is None:
            target_book = min(book_group, key=lambda b: len(str(b.get("name") or "")))

        target_book_id = str(target_book.get("id") or "")
        target_book_display = str(target_book.get("name") or target_book_name)

        files: List[Dict[str, Any]] = []
        for book in book_group:
            book_id = str(book.get("id") or "")
            for item in self._iter_book_files(book_id):
                name = str(item.get("name") or "")
                files.append(
                    {
                        "id": str(item.get("id") or ""),
                        "name": name,
                        "book_id": book_id,
                        "book_name": str(book.get("name") or ""),
                        "cilt_no": extract_volume_number(name),
                        "is_folder": bool(item.get("is_folder")),
                    }
                )
        plan["total_files"] += len(files)

        if not files and len(book_group) <= 1:
            return None

        needs_move = (
            len(book_group) > 1
            or any(
                str(b.get("parent_author_id") or "") != target_author_id
                for b in book_group
            )
        )
        md_files = [f for f in files if str(f["name"]).lower().endswith(".md")]
        ordered = sorted(
            md_files,
            key=lambda f: (
                f.get("cilt_no") is None,
                int(f.get("cilt_no") or 10**6),
                str(f.get("name") or ""),
            ),
        )
        standardized_names = [
            standard_volume_filename(index + 1, target_book_name)
            for index in range(len(ordered))
        ]
        needs_renumber = [str(f.get("name") or "") for f in ordered] != standardized_names
        requires_action = bool(needs_move or needs_renumber)
        if not requires_action:
            return None

        return {
            "century_name": century_name,
            "target_author_id": target_author_id,
            "target_author_name": target_author_name,
            "target_book_id": target_book_id,
            "target_book_name": target_book_display,
            "new_target_book_name": target_book_name,
            "folders": [
                {
                    "id": str(b.get("id") or ""),
                    "name": str(b.get("name") or ""),
                    "parent_author_id": str(b.get("parent_author_id") or ""),
                    "parent_author_name": str(b.get("parent_author_name") or ""),
                    "file_count": sum(
                        1 for f in files if f.get("book_id") == str(b.get("id") or "")
                    ),
                }
                for b in book_group
            ],
            "files": files,
            "planned_volume_count": len(md_files),
            "renumbering": [
                {"old_name": ordered[i].get("name"), "new_name": standardized_names[i]}
                for i in range(len(ordered))
                if str(ordered[i].get("name") or "") != standardized_names[i]
            ],
            "needs_move": needs_move,
            "needs_renumber": needs_renumber,
            "requires_action": requires_action,
        }

    # ─────────────────────────────────────────────────────────────────────
    # UYGULAMA
    # ─────────────────────────────────────────────────────────────────────
    def apply(self, plan: Dict[str, Any]) -> Dict[str, Any]:
        """Onaylanan planı uygular; yalnızca boş kalan klasörleri siler."""
        applied = {
            "renamed_author_folders": [],
            "merged_author_folders": [],
            "merged_book_folders": [],
            "renamed_files": [],
            "deleted_empty_folders": [],
            "skipped": [],
            "errors": [],
        }

        # 1. Müellif hedeflerini standart ada çevir (yalnızca gerekiyorsa).
        for group in plan.get("author_groups", []):
            target_id = str(group.get("target_id") or "")
            new_name = str(group.get("new_target_name") or "").strip()
            old_name = str(group.get("target_name") or "")
            if group.get("rename_target") and new_name and new_name != old_name:
                try:
                    renamed = self.storage.rename_item(target_id, new_name)
                    new_id = str(renamed.get("id") or target_id)
                    applied["renamed_author_folders"].append(
                        {"old": old_name, "new": new_name}
                    )
                    group["target_name"] = new_name
                    # Yerel modda ID mutlak yoldur; yeniden adlandırmayla değişir.
                    group["target_id"] = new_id
                    for book_group in group.get("book_groups", []):
                        for key in ("target_author_id", "target_book_id"):
                            book_group[key] = _remap_child_id(
                                book_group.get(key), target_id, new_id
                            )
                        for folder in book_group.get("folders", []):
                            folder["id"] = _remap_child_id(
                                folder.get("id"), target_id, new_id
                            )
                            folder["parent_author_id"] = _remap_child_id(
                                folder.get("parent_author_id"), target_id, new_id
                            )
                        for file_entry in book_group.get("files", []):
                            file_entry["id"] = _remap_child_id(
                                file_entry.get("id"), target_id, new_id
                            )
                            file_entry["book_id"] = _remap_child_id(
                                file_entry.get("book_id"), target_id, new_id
                            )
                    self._invalidate(target_id)
                except Exception as exc:
                    applied["errors"].append(
                        f"Müellif klasörü yeniden adlandırılamadı: {old_name}: {exc}"
                    )
            self.storage.clear_folder_cache()

        # 2. Müellif klasörlerini birleştir + kitap dosyalarını hedef klasöre topla.
        for group in plan.get("author_groups", []):
            target_author_id = str(group.get("target_id") or "")
            target_author_name = str(group.get("target_name") or "")
            century_name = str(group.get("century_name") or "")

            for duplicate in group.get("duplicates", []):
                dup_id = str(duplicate.get("id") or "")
                dup_name = str(duplicate.get("name") or "")
                if not dup_id:
                    continue
                try:
                    child_books = self._list_folders(dup_id)
                    for child in child_books:
                        child_id = str(child.get("id") or "")
                        child_name = str(child.get("name") or "")
                        # Bu kitap bir birleştirme grubunun parçası mı?
                        in_book_group = any(
                            any(
                                str(f.get("id") or "") == child_id
                                for f in book_group.get("folders", [])
                            )
                            for book_group in group.get("book_groups", [])
                        )
                        if not in_book_group:
                            try:
                                moved = self.storage.move_item(child_id, target_author_id)
                                child_id = moved.get("id", child_id)
                            except Exception:
                                # Ada çakışması varsa benzersiz bir adla taşı.
                                unique_name = sanitize_filename(
                                    f"{child_name} [{child_id[-6:]}]", max_length=150
                                )
                                renamed = self.storage.rename_item(child_id, unique_name)
                                child_id = renamed.get("id", child_id)
                                self.storage.move_item(child_id, target_author_id)
                            self._invalidate(dup_id, target_author_id)
                            self.storage.clear_folder_cache()
                    self._invalidate(dup_id)
                    remaining = self._list_children(dup_id)
                    if not remaining:
                        self.storage.delete_item(dup_id)
                        applied["deleted_empty_folders"].append(dup_name)
                    else:
                        applied["skipped"].append(
                            f"Boş olmadığı için silinmedi: {dup_name}"
                        )
                    applied["merged_author_folders"].append(
                        {
                            "from": dup_name,
                            "into": target_author_name,
                            "century": century_name,
                        }
                    )
                except Exception as exc:
                    applied["errors"].append(
                        f"Müellif klasörü birleştirilemedi: {dup_name}: {exc}"
                    )

        # 3. Kitap gruplarını birleştir ve ciltleri sıralı yeniden adlandır.
        for book_group in plan.get("book_groups", []):
            try:
                self._apply_book_group(book_group, applied)
            except Exception as exc:
                applied["errors"].append(
                    f"Kitap birleştirilemedi: {book_group.get('target_book_name')}: {exc}"
                )

        # 4. Kitap birleştirmelerinden sonra boş kalan mükerrer müellif klasörlerini temizle.
        for group in plan.get("author_groups", []):
            for duplicate in group.get("duplicates", []):
                dup_id = str(duplicate.get("id") or "")
                dup_name = str(duplicate.get("name") or "")
                if not dup_id:
                    continue
                self._invalidate(dup_id)
                try:
                    remaining = self._list_children(dup_id)
                except Exception:
                    continue
                if remaining:
                    continue
                try:
                    self.storage.delete_item(dup_id)
                    if dup_name not in applied["deleted_empty_folders"]:
                        applied["deleted_empty_folders"].append(dup_name)
                    # İlk turda "boş değil" diye atlanan kaydı temizle.
                    applied["skipped"] = [
                        msg
                        for msg in applied["skipped"]
                        if dup_name not in str(msg)
                    ]
                except Exception as exc:
                    applied["errors"].append(
                        f"Boş müellif klasörü silinemedi: {dup_name}: {exc}"
                    )

        self._children_cache.clear()
        self.storage.clear_folder_cache()
        return applied

    def _apply_book_group(
        self, book_group: Dict[str, Any], applied: Dict[str, Any]
    ) -> None:
        target_author_id = str(book_group.get("target_author_id") or "")
        target_book_name = str(
            book_group.get("new_target_book_name")
            or book_group.get("target_book_name")
            or ""
        )
        target_book_id = str(book_group.get("target_book_id") or "")

        author_folders = self._list_folders(target_author_id)
        target_folder_entry = next(
            (f for f in author_folders if str(f.get("id") or "") == target_book_id),
            None,
        )
        if target_folder_entry is None:
            existing_target = next(
                (
                    f
                    for f in author_folders
                    if normalize_arabic_key(clean_book_title(str(f.get("name") or "")))
                    == normalize_arabic_key(target_book_name)
                ),
                None,
            )
            if existing_target:
                target_book_id = str(existing_target.get("id") or "")
            else:
                target_book_id = self.storage.get_or_create_folder(
                    target_book_name, target_author_id
                )
            self._invalidate(target_author_id)
        else:
            current_name = str(target_folder_entry.get("name") or "")
            if normalize_arabic_key(current_name) != normalize_arabic_key(
                target_book_name
            ):
                conflict = any(
                    str(f.get("id") or "") != target_book_id
                    and normalize_arabic_key(str(f.get("name") or ""))
                    == normalize_arabic_key(target_book_name)
                    for f in author_folders
                )
                if not conflict:
                    try:
                        self.storage.rename_item(target_book_id, target_book_name)
                        self._invalidate(target_author_id)
                        applied["renamed_book_folders"] = applied.get(
                            "renamed_book_folders", []
                        ) + [{"old": current_name, "new": target_book_name}]
                    except Exception as exc:
                        applied["errors"].append(
                            f"Kitap klasörü yeniden adlandırılamadı: {current_name}: {exc}"
                        )

        source_folders = [
            f
            for f in book_group.get("folders", [])
            if str(f.get("id") or "") and str(f.get("id") or "") != target_book_id
        ]

        temp_counter = 0

        def _temp_name(original: str, item_id: str) -> str:
            nonlocal temp_counter
            temp_counter += 1
            stem = sanitize_filename(str(original or "dosya"), max_length=110)
            return f"__birlestirme_tmp_{temp_counter:05d}_{item_id[-5:]}__{stem}"

        # 3a. Hedef klasördeki mevcut dosyaları geçici adlara al.
        for item in self._list_children(target_book_id):
            if not item.get("is_folder"):
                try:
                    renamed = self.storage.rename_item(
                        str(item["id"]), _temp_name(str(item.get("name") or ""), str(item["id"]))
                    )
                    item["id"] = renamed.get("id", item["id"])
                    item["name"] = renamed.get("name", item.get("name"))
                except Exception:
                    pass
        self._invalidate(target_book_id)
        self.storage.clear_folder_cache()

        # 3b. Kaynak kitap klasörlerindeki tüm öğeleri hedefe taşı.
        for folder in source_folders:
            source_id = str(folder.get("id") or "")
            for item in self._list_children(source_id):
                if item.get("is_folder"):
                    try:
                        renamed = self.storage.rename_item(
                            str(item["id"]),
                            _temp_name(str(item.get("name") or ""), str(item["id"])),
                        )
                        item["id"] = renamed.get("id", item["id"])
                        item["name"] = renamed.get("name", item.get("name"))
                    except Exception:
                        pass
                try:
                    moved = self.storage.move_item(str(item["id"]), target_book_id)
                    item["id"] = moved.get("id", item["id"])
                except Exception as exc:
                    applied["errors"].append(
                        f"Dosya taşınamadı: {item.get('name')}: {exc}"
                    )
            self._invalidate(source_id, target_book_id)
            self.storage.clear_folder_cache()
            remaining = self._list_children(source_id)
            if not remaining:
                self.storage.delete_item(source_id)
                applied["deleted_empty_folders"].append(str(folder.get("name") or ""))
            else:
                applied["skipped"].append(
                    f"Boş olmadığı için silinmedi: {folder.get('name')}"
                )
            applied["merged_book_folders"].append(
                {
                    "from": str(folder.get("name") or ""),
                    "into": target_book_name,
                    "author": str(book_group.get("target_author_name") or ""),
                }
            )

        # 3c. Hedef klasördeki cilt dosyalarını sıralı standart adlara çevir.
        self._invalidate(target_book_id)
        files = [
            item
            for item in self._list_children(target_book_id)
            if not item.get("is_folder")
            and str(item.get("name") or "").lower().endswith(".md")
        ]
        parsed: List[Tuple[Optional[int], str, Dict[str, Any]]] = []
        for item in files:
            original_name = str(item.get("name") or "")
            # Geçici önekteki asıl adı koru; cilt numarası oradan da okunabilir.
            logical_name = re.sub(
                r"^__birlestirme_(?:tmp|final)_\d+_[^_]*__", "", original_name
            )
            parsed.append(
                (
                    extract_volume_number(logical_name),
                    logical_name,
                    item,
                )
            )
        parsed.sort(
            key=lambda row: (
                row[0] is None,
                int(row[0] or 10**6),
                row[1],
            )
        )

        # Çakışmayı önlemek için önce tüm dosyaları ikinci bir geçici ada al.
        finalized: List[Tuple[Optional[int], str, Dict[str, Any]]] = []
        for index, (vol_no, logical_name, item) in enumerate(parsed, start=1):
            temp_name = (
                f"__birlestirme_final_{index:05d}_{str(item.get('id'))[-5:]}__"
                f"{sanitize_filename(logical_name, max_length=110)}"
            )
            try:
                renamed = self.storage.rename_item(str(item["id"]), temp_name)
                finalized.append(
                    (
                        vol_no,
                        logical_name,
                        {**item, "id": renamed.get("id", item["id"])},
                    )
                )
            except Exception as exc:
                applied["errors"].append(
                    f"Dosya geçici ada alınamadı: {logical_name}: {exc}"
                )

        for index, (_, logical_name, item) in enumerate(finalized, start=1):
            final_name = standard_volume_filename(index, target_book_name)
            try:
                self.storage.rename_item(str(item["id"]), final_name)
                applied["renamed_files"].append(
                    {"old": logical_name, "new": final_name}
                )
            except Exception as exc:
                applied["errors"].append(
                    f"Dosya yeniden adlandırılamadı: {logical_name}: {exc}"
                )
        self._invalidate(target_book_id)
        self.storage.clear_folder_cache()

    # ─────────────────────────────────────────────────────────────────────
    # İNDEKS YENİDEN İNŞA
    # ─────────────────────────────────────────────────────────────────────
    def rebuild_archive_index(self, old_index: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Gerçek klasör ağacından `arsiv_indeks.json` dosyasını yeniden üretir."""
        self._children_cache.clear()
        self.storage.clear_folder_cache()
        old_index = old_index if old_index is not None else self.storage.read_json(
            ARCHIVE_INDEX_FILENAME
        )
        old_books = old_index.get("kitaplar", []) if isinstance(old_index, dict) else []
        volumes_by_id: Dict[str, Dict[str, Any]] = {}
        for book in old_books:
            for vol in book.get("ciltler", []) or []:
                for key in ("dosya_id", "tam_dosya_id"):
                    fid = str(vol.get(key) or "")
                    if fid:
                        volumes_by_id[fid] = vol

        def _find_old_book(
            century_name: str, author_name: str, book_name: str
        ) -> Optional[Dict[str, Any]]:
            target_author = normalize_author_name(author_name)
            target_book = normalize_arabic_key(clean_book_title(book_name))
            best: Optional[Dict[str, Any]] = None
            best_score = 0.0
            for old in old_books:
                if str(old.get("asir_klasoru") or "") != century_name:
                    continue
                old_author = normalize_author_name(str(old.get("muellif_klasoru") or ""))
                author_matches = bool(
                    old_author and target_author and old_author == target_author
                )
                old_book = normalize_arabic_key(
                    clean_book_title(str(old.get("kitap_klasoru") or ""))
                )
                if not old_book:
                    continue
                if old_book == target_book and author_matches:
                    return old
                score = book_titles_match(old_book, target_book)[1]
                if not author_matches:
                    # Müellif farklı yazımla taşınmış olabilir; kitap adı çok
                    # yüksek benzerlikteyse eski künye bilgilerini koru.
                    score = score * 0.9
                if score > best_score:
                    best_score = score
                    best = old
            return best if best_score >= 88.0 else None

        new_books: List[Dict[str, Any]] = []
        century_folders = [
            f
            for f in self._list_folders(self.storage.root_id)
            if str(f.get("name") or "") not in IGNORED_ROOT_FOLDERS
        ]
        for century in century_folders:
            century_id = str(century.get("id") or "")
            century_name = str(century.get("name") or "")
            hicri_from_name = re.match(r"^(\d{1,2})_", century_name)
            for author in self._list_folders(century_id):
                author_id = str(author.get("id") or "")
                author_name = str(author.get("name") or "")
                author_death = extract_death_year(author_name)
                for book in self._list_folders(author_id):
                    book_id = str(book.get("id") or "")
                    book_name = str(book.get("name") or "")
                    clean_title = clean_book_title(book_name) or book_name
                    old_book = _find_old_book(century_name, author_name, book_name)

                    volume_entries: List[Dict[str, Any]] = []
                    files = [
                        item
                        for item in self._list_children(book_id)
                        if not item.get("is_folder")
                        and str(item.get("name") or "").lower().endswith(".md")
                    ]
                    parsed: List[Tuple[Optional[int], str, Dict[str, Any]]] = []
                    for item in files:
                        file_name = str(item.get("name") or "")
                        parsed.append(
                            (extract_volume_number(file_name), file_name, item)
                        )
                    parsed.sort(
                        key=lambda row: (
                            row[0] is None,
                            int(row[0] or 10**6),
                            row[1],
                        )
                    )
                    for index, (vol_no, file_name, item) in enumerate(parsed, start=1):
                        fid = str(item.get("id") or "")
                        old_vol = volumes_by_id.get(fid)
                        if not old_vol and old_book:
                            old_vol = next(
                                (
                                    v
                                    for v in old_book.get("ciltler", []) or []
                                    if str(v.get("dosya_adi") or "") == file_name
                                ),
                                None,
                            )
                        rel_path = f"{century_name}/{author_name}/{book_name}/{file_name}"
                        volume_entries.append(
                            {
                                "cilt_no": int(vol_no or index),
                                "cilt_adi_arapca": str(
                                    (old_vol or {}).get("cilt_adi_arapca")
                                    or (f"المجلد {int(vol_no or index):02d}")
                                ),
                                "sha256": str((old_vol or {}).get("sha256") or ""),
                                "kaynak_dosya_adi": str(
                                    (old_vol or {}).get("kaynak_dosya_adi") or ""
                                ),
                                "donusturme_yontemi": str(
                                    (old_vol or {}).get("donusturme_yontemi") or ""
                                ),
                                "sayfa_sayisi": int(
                                    (old_vol or {}).get("sayfa_sayisi", 0) or 0
                                ),
                                "sayfa_araligi": str(
                                    (old_vol or {}).get("sayfa_araligi") or ""
                                ),
                                "dosya_adi": file_name,
                                "dosya_id": fid,
                                "tam_dosya_adi": file_name,
                                "tam_dosya_id": fid,
                                "goreli_yol": rel_path,
                                "kayit_tarihi": str(
                                    (old_vol or {}).get("kayit_tarihi") or ""
                                ),
                            }
                        )
                    if not volume_entries and old_book:
                        volume_entries = list(old_book.get("ciltler", []) or [])

                    hicri_asir = 0
                    if author_death and author_death[1] == "hicri":
                        hicri_asir = ((author_death[0] - 1) // 100) + 1
                    elif hicri_from_name:
                        hicri_asir = int(hicri_from_name.group(1))

                    record = {
                        "kitap_adi_arapca": clean_title,
                        "ana_kitap_adi_ar": clean_title,
                        "kitap_adi_turkce": str(
                            (old_book or {}).get("kitap_adi_turkce") or clean_title
                        ),
                        "kitap_adi": str(
                            (old_book or {}).get("kitap_adi")
                            or f"{clean_title} - {clean_title}"
                        ),
                        "muellif": str(
                            (old_book or {}).get("muellif")
                            or strip_author_death_suffix(author_name)
                            or author_name
                        ),
                        "vefat_hicri": str(
                            (old_book or {}).get("vefat_hicri")
                            or (author_death[0] if author_death else "")
                        ),
                        "vefat_miladi": str(
                            (old_book or {}).get("vefat_miladi") or ""
                        ),
                        "hicri_asir": int(
                            (old_book or {}).get("hicri_asir") or hicri_asir
                        ),
                        "miladi_yy": int((old_book or {}).get("miladi_yy") or 0),
                        "asir_klasoru": century_name,
                        "asir_klasoru_id": century_id,
                        "muellif_klasoru": author_name,
                        "muellif_klasoru_id": author_id,
                        "kitap_klasoru": book_name,
                        "kitap_klasoru_id": book_id,
                        "olusturma_tarihi": str(
                            (old_book or {}).get("olusturma_tarihi") or ""
                        ),
                        "son_guncelleme": str(
                            (old_book or {}).get("son_guncelleme") or ""
                        ),
                        "ciltler": volume_entries,
                    }
                    new_books.append(record)

        # Arşiv indeksini yalnızca gerçekten var olan kitap klasörleri için tut.
        new_index = {
            "surum": str(old_index.get("surum") or "1.0"),
            "guncelleme_tarihi": _now_iso(),
            "kitaplar": new_books,
        }
        self.storage.write_json(ARCHIVE_INDEX_FILENAME, new_index)
        return {
            "book_count": len(new_books),
            "volume_count": sum(len(b.get("ciltler", [])) for b in new_books),
            "index": new_index,
        }
