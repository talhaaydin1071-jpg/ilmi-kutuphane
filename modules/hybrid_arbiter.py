"""
EVREN (DeepSeek) + Gemini Flash-Lite Cift Okuma ve Kor A/B Pro Hakem Modulu
Arkadastan gelen hat_isaret.py, metin.py, kor_hazirla.py ve hat_uygula.py mimarisinin
Streamlit + PyMuPDF + Vertex AI ortamina tam uyarlanmis halidir.
"""
import json, random, re, difflib
from typing import List, Dict, Tuple, Callable, Optional

MARK = re.compile(r"[\u064b-\u065f\u0670\u0640]")

def norm1(w: str) -> str:
    """Harekesiz, hemze/elif-ya birlestirilmis saf harf iskeleti."""
    w = MARK.sub("", w)
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ٱ", "ا"), ("ى", "ي")):
        w = w.replace(a, b)
    return re.sub(r"[^ء-ي]", "", w)

def tokenle(metin: str) -> Tuple[List[str], List[str], List[int]]:
    """Ham parcalar (satir sonu korunur), normalize kelimeler ve ham indeks referansi."""
    ham = re.findall(r"\n|[^\s]+", metin or "")
    nz, ref = [], []
    for i, w in enumerate(ham):
        parcalar = ["صلي", "الله", "عليه", "وسلم"] if "ﷺ" in w else [norm1(w)]
        for p in parcalar:
            if p:
                nz.append(p)
                ref.append(i)
    return ham, nz, ref

def farklari_bul(sayfa_no: int, ana_metin: str, ikinci_metin: str) -> List[Dict]:
    """
    Ana okuyucu (Flash-Lite) ile ikinci okuyucu (EVREN/DeepSeek) arasindaki
    kelime/nokta/atlama farklarini cikarir.
    """
    ham_a, ow, oref = tokenle(ana_metin)
    ham_b, aw, aref = tokenle(ikinci_metin)
    isaretler = []

    for op, a1, a2, b1, b2 in difflib.SequenceMatcher(None, aw, ow, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        na, nb = a2 - a1, b2 - b1
        if op == "replace" and na <= 4 and nb <= 4:
            tur = "yanlis"
            brif_tipi = "kisa" if (na <= 2 and nb <= 2) else "tam"
        elif (op == "delete" or (op == "replace" and nb <= na / 3)) and na >= 1:
            tur = "atlama"
            brif_tipi = "tam"
        elif (op == "insert" or (op == "replace" and na <= nb / 3)) and nb >= 1:
            tur = "ekleme"
            if nb and all("ﷺ" in w or not norm1(w) for w in ham_a[oref[b1]:oref[b2 - 1] + 1]):
                continue
            brif_tipi = "tam"
        else:
            continue

        if nb:
            r1, r2 = oref[b1], oref[b2 - 1] + 1
        else:
            r1 = r2 = oref[b1] if b1 < len(oref) else len(ham_a)

        m_ana = " ".join(w for w in ham_a[r1:r2] if w != "\n")
        m_iki = " ".join(w for w in ham_b[aref[a1]:aref[a2 - 1] + 1] if w != "\n") if na else ""

        isaretler.append({
            "id": f"{sayfa_no}-{len(isaretler)}",
            "sayfa": sayfa_no,
            "tur": tur,
            "brif": brif_tipi,
            "r1": r1,
            "r2": r2,
            "ana": m_ana,
            "ikinci": m_iki,
            "once": " ".join(w for w in ham_a[max(0, r1 - 6):r1] if w != "\n"),
            "sonra": " ".join(w for w in ham_a[r2:r2 + 6] if w != "\n"),
        })
    return isaretler

def kor_paket_hazirla(isaretler: List[Dict], seed: int = 7) -> Tuple[List[Dict], Dict[str, Dict]]:
    """A ve B seceneklerini rastgele gizler; model hangi motorun ne okudugunu bilmez."""
    rng = random.Random(seed)
    sorular = []
    anahtar = {}
    for x in isaretler:
        ilk = rng.random() < 0.5
        sec_a, sec_b = (x["ana"], x["ikinci"]) if ilk else (x["ikinci"], x["ana"])
        sorular.append({
            "id": x["id"],
            "once": x["once"],
            "A": sec_a,
            "B": sec_b,
            "sonra": x["sonra"],
        })
        anahtar[x["id"]] = {
            "A": "ana" if ilk else "ikinci",
            "B": "ikinci" if ilk else "ana",
            "item": x,
        }
    return sorular, anahtar

KOR_HAKEM_PROMPT = """تُعرض عليك صورة صفحة مطبوعة ومواضع اختلف فيها قارئان (A و B) دون أي معلومة مسبقة أيهما أصوب.
لكل عنصر: حدد الموضع في الصورة بالاستعانة بالكلمات السابقة (once) واللاحقة (sonra)، وانظر حرفاً بحرف إلى المطبوع في الصفحة فقط (لا تصحح من عندك؛ اكتب المطبوع كما هو، وانتبه للنقاط المتشابهة: ب/ت/ث/ن/ي، ج/ح/خ، د/ذ، ر/ز، س/ش، ص/ض، ف/ق).
أخرج JSON Array فقط بنفس الترتيب، كل عنصر بالشكل:
{"id": "...", "karar": "A" أو "B" أو "diger", "baskida": "النص المطبوع بدقة إذا كان diger وإلا اتركه فارغاً"}"""

def kararlari_uygula(ana_metin: str, kararlar: List[Dict], anahtar: Dict[str, Dict]) -> Tuple[str, int]:
    """Hakem kararlarini sondan basa dogru (indeks kaydirmadan) ana metne yamar."""
    ham = re.findall(r"\n|[^\s]+", ana_metin or "")
    degisimler = []
    for k in kararlar:
        kid = str(k.get("id", ""))
        if kid not in anahtar:
            continue
        secim = k.get("karar", "")
        bilgi = anahtar[kid]
        x = bilgi["item"]
        if secim in ("A", "B"):
            kazanan = bilgi[secim]
            if kazanan == "ana":
                continue  # Zaten ana metinde dogru
            yeni_metin = x["ikinci"]
        elif secim in ("diger", "ikisi_de_degil") and (k.get("baskida") or "").strip():
            yeni_metin = k["baskida"].strip()
        else:
            continue
        degisimler.append((x["r1"], x["r2"], yeni_metin))

    for r1, r2, yeni in sorted(degisimler, key=lambda t: (-t[0], -t[1])):
        ham[r1:r2] = yeni.split()

    duzeltilmis = re.sub(r" ?\n ?", "\n", " ".join(ham))
    return duzeltilmis, len(degisimler)
