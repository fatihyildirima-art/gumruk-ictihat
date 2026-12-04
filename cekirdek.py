# -*- coding: utf-8 -*-
"""
Gümrük İçtihat Veritabanı — ortak çekirdek
  * Türkçe metin normalleştirme (aramada ı/i, ş/s, ğ/g ... duyarsız)
  * Karar metninden künye, kanun maddesi, konu etiketi, sonuç ayrıştırma
  * PDF / DOCX / TXT / HTML okuma
  * SQLite + FTS5 şeması ve kayıt fonksiyonları
Yalnızca Python standart kütüphanesi kullanır (PDF için pypdf/PyPDF2/pdfminer varsa onu kullanır).
"""
import base64
import html
import json
import os
import re
import sqlite3
import zipfile
from datetime import datetime

# ---------------------------------------------------------------------------
# 1. Türkçe normalleştirme — karakter sayısı korunur (konumlar birebir eşleşir)
# ---------------------------------------------------------------------------
_TR_MAP = {
    "İ": "i", "I": "i", "ı": "i", "Ş": "s", "ş": "s", "Ğ": "g", "ğ": "g",
    "Ü": "u", "ü": "u", "Ö": "o", "ö": "o", "Ç": "c", "ç": "c",
    "Â": "a", "â": "a", "Î": "i", "î": "i", "Û": "u", "û": "u",
    "’": "'", "‘": "'", "“": '"', "”": '"', " ": " ",
}


def norm(s: str) -> str:
    """Türkçe-duyarsız küçük harf; her karakter tek karaktere eşlenir."""
    if not s:
        return ""
    out = []
    for ch in s:
        m = _TR_MAP.get(ch)
        if m is None:
            low = ch.lower()
            m = low if len(low) == 1 else ch
        out.append(m)
    return "".join(out)


# ---------------------------------------------------------------------------
# 2. Belge okuma
# ---------------------------------------------------------------------------
class _HTMLText:
    _BLOCK = re.compile(r"<\s*(br|/p|p|/div|div|/tr|tr|/li|li|/h\d|h\d|/ul|/table)[^>]*>", re.I)

    @classmethod
    def convert(cls, h: str) -> str:
        h = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", h)
        h = cls._BLOCK.sub("\n", h)
        h = re.sub(r"<[^>]+>", "", h)
        t = html.unescape(h).replace(" ", " ").replace("\r", "")
        t = re.sub(r"[ \t]+", " ", t)
        t = re.sub(r" *\n *", "\n", t)
        t = re.sub(r"\n{3,}", "\n\n", t)
        return t.strip()


def html_to_text(h: str) -> str:
    return _HTMLText.convert(h)


def docx_to_text(path: str) -> str:
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf8", "ignore")
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    xml = re.sub(r"<w:br[^>]*/>", "\n", xml)
    return html.unescape(re.sub(r"<[^>]+>", "", xml)).strip()


def pdf_bytes_to_text(data: bytes) -> str:
    import io
    for modname in ("pypdf", "PyPDF2"):
        try:
            mod = __import__(modname)
            r = mod.PdfReader(io.BytesIO(data))
            return "\n".join((p.extract_text() or "") for p in r.pages).strip()
        except ImportError:
            continue
        except Exception:
            break
    try:
        from pdfminer.high_level import extract_text
        return extract_text(io.BytesIO(data)).strip()
    except Exception:
        pass
    raise RuntimeError("PDF okumak için 'pip install pypdf' kurun.")


def read_any(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        with open(path, "rb") as f:
            return pdf_bytes_to_text(f.read())
    if ext == ".docx":
        return docx_to_text(path)
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "cp1254", "iso-8859-9", "latin-1"):
        try:
            txt = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if ext in (".html", ".htm") or re.search(r"(?i)<html|<body|<br", txt[:2000]):
        return html_to_text(txt)
    return txt.strip()


def decode_doc_content(content_b64: str, mime: str = ""):
    """bedesten getDocContent → (metin, ham_bayt, tür)"""
    raw = base64.b64decode(content_b64)
    if raw[:4] == b"%PDF" or "pdf" in (mime or "").lower():
        return pdf_bytes_to_text(raw), raw, "pdf"
    txt = raw.decode("utf-8", "ignore")
    return html_to_text(txt), raw, "html"


# ---------------------------------------------------------------------------
# 3. Ayrıştırma kuralları
# ---------------------------------------------------------------------------
KANUN_ADLARI = {
    "4458": "Gümrük Kanunu", "1615": "Gümrük Kanunu (mülga)", "5607": "Kaçakçılıkla Mücadele K.",
    "4733": "Tütün ve Alkol Piyasası K.", "3065": "KDV Kanunu", "4760": "ÖTV Kanunu",
    "213": "Vergi Usul Kanunu", "6183": "AATUHK", "2577": "İYUK", "3577": "İthalatta Haksız Rekabetin Önlenmesi K.",
    "2976": "Dış Ticaretin Düzenlenmesi K.", "5326": "Kabahatler K.", "474": "Gümrük Tarife K.",
    "1567": "Türk Parasının Kıymetini Koruma K.", "488": "Damga Vergisi K.", "492": "Harçlar K.",
    "5520": "Kurumlar Vergisi K.", "193": "Gelir Vergisi K.", "3218": "Serbest Bölgeler K.",
    "5911": "Gümrük K. Değişiklik", "6111": "Yapılandırma K.", "7020": "Yapılandırma K.",
    "7143": "Yapılandırma K.", "7256": "Yapılandırma K.", "7440": "Yapılandırma K.", "2918": "Karayolları Trafik K.",
    "5015": "Petrol Piyasası K.", "3294": "SYDTF K.", "4059": "Hazine ve Dış Ticaret Teşkilat K.",
}
_ADI_TO_NO = [   # normalleştirilmiş metin üzerinde
    (r"(?<!sayili )gumruk\s+kanunu", "4458"),
    (r"(?<!sayili )kacakcilikla\s+mucadele\s+kanunu", "5607"),
    (r"(?<!sayili )katma\s+deger\s+vergisi\s+kanunu", "3065"),
    (r"(?<!sayili )ozel\s+tuketim\s+vergisi\s+kanunu", "4760"),
    (r"(?<!sayili )vergi\s+usul\s+kanunu", "213"),
    (r"(?<!sayili )idari\s+yargilama\s+usulu\s+kanunu", "2577"),
    (r"(?<!sayili )kabahatler\s+kanunu", "5326"),
]

_RE_SAYILI = re.compile(r"(\d{3,4})\s*sayılı", re.I)
_RE_MADDE = re.compile(r"madde", re.I)
_RE_TOK = re.compile(r"\d{1,3}(?:/[A-Za-zÇĞİÖŞÜ0-9]{1,3}(?:-[A-Za-zçğıöşü0-9]{1,2})?)?|[A-Za-zÇĞİÖŞÜçğıöşü']+|[^\sA-Za-z0-9ÇĞİÖŞÜçğıöşü']")
_ARA_TOK = {".", ",", "-", "ve", "ile", "inci", "ıncı", "uncu", "üncü", "nci", "ncı", "ncu", "ncü",
            "'inci", "'ıncı", "'uncu", "'üncü", "'nci", "'ncı", "'ncu", "'ncü"}


def _maddeler_pencere(win: str):
    """'... 234/1-b ve 241. maddeleri' → ['234', '241'] — doğrusal, geri izleme yok."""
    out = []
    for m in _RE_MADDE.finditer(win):
        onu = win[max(0, m.start() - 90): m.start()]
        toks = _RE_TOK.findall(onu)
        nums = []
        for t in reversed(toks):
            if t[0].isdigit():
                nums.append(t.split("/")[0])
            elif t.lower() in _ARA_TOK:
                continue
            else:
                break
        out.extend(reversed(nums))
    return out


_RE_KES = re.compile(r"(?<!\d)\.\s+[A-ZÇĞİÖŞÜ]|\n|y[öo]netmeli|tebli[ğg]|genelge|kararnamesi|cumhurba[şs]kan[ıi] karar|"
                     r"bakanlar kurulu karar|s[öo]zle[şs]me|anla[şs]ma|y[öo]nerge|esaslar", re.I)


def kanun_maddeleri(text: str, yil=None):
    """'4458/234', '4458/235', '3065/16' ... biçiminde liste döndürür."""
    found, anilan = set(), set()

    def pencere_isle(no, win):
        cut = _RE_KES.search(win)
        win = win[: cut.start() + 1] if cut else win
        nxt = _RE_SAYILI.search(win)          # başka bir 'sayılı'ya geçme
        if nxt:
            win = win[: nxt.start()]
        for n in _maddeler_pencere(win):
            found.add(f"{no}/{n}")

    for m in _RE_SAYILI.finditer(text):
        no = m.group(1)
        anilan.add(no)
        pencere_isle(no, text[m.end(): m.end() + 400])
    # 'Gümrük Kanunu'nun 234. maddesi' — numarasız atıflar (norm: uzunluk korunur)
    ntext = norm(text)
    for pat, no in _ADI_TO_NO:
        if no == "4458" and yil and yil < 2000:
            no = "1615"            # 4458 sayılı Kanun 2000'de yürürlüğe girdi
        for m in re.finditer(pat, ntext):
            win = text[m.end(): m.end() + 160]
            if re.match(r"[^.;\n]{0,15}?(?:ile|ve)\s", win[:20]):
                continue
            mm = _RE_MADDE.search(win)
            if mm and mm.start() < 40 and _maddeler_pencere(win[: mm.end()]):
                pencere_isle(no, win)
    for no in anilan:                          # maddesiz anılan bilinen kanunlar
        if no in KANUN_ADLARI and not any(f.startswith(no + "/") for f in found):
            found.add(no)

    def key(x):
        a, _, b = x.partition("/")
        d = re.match(r"\d+", b or "0")
        return (int(a), int(d.group()) if d else 0, b)
    return sorted(found, key=key)


# Konu kuralları — normalleştirilmiş metin üzerinde aranır (en az 'esik' isabet)
KONU_KURALLARI = [
    ("Ek Tahakkuk & Para Cezaları", 2, [
        r"ek tahakkuk", r"\b234\. madde", r"\b235\. madde", r"\b238\. madde", r"\b241\. madde",
        r"uc kat", r"iki kat", r"usulsuzluk ceza", r"gumruk vergileri.{0,40}para ceza", r"idari para ceza"]),
    ("GTİP / Tarife Sınıflandırması", 2, [
        r"tarife pozisyon", r"\bgtip\b", r"gumruk tarife cetvel", r"baglayici tarife bilgisi", r"\bbtb\b",
        r"kimyahane", r"laboratuvar.{0,30}tahlil", r"armonize sistem", r"izahname", r"\bfasil\b",
        r"\d{4}\.\d{2}\.\d{2}"]),
    ("Gümrük Kıymeti & Royalti", 2, [
        r"gumruk kiymet", r"royalti", r"lisans ucret", r"emsal kiymet", r"islem bedeli", r"\b27\. madde",
        r"\b24\. madde", r"iliskili kisi", r"transfer fiyat", r"kiymet anlasma", r"yurt ?disi gider", r"navlun"]),
    ("Menşe, EUR.1 ve A.TR", 2, [
        r"mense", r"eur\.?1", r"a\.tr", r"dolasim belgesi", r"tercihli tarife", r"sonradan kontrol",
        r"fatura beyani", r"serbest ticaret anlasma", r"gsp", r"form a\b"]),
    ("Ekonomik Etkili Rejimler", 1, [
        r"dahilde isleme", r"\bdir\b", r"antrepo", r"transit rejim", r"gecici ithalat", r"hariçte isleme",
        r"haricte isleme", r"gumruk kontrolu altinda isleme", r"izin belgesi.{0,40}(kapat|sure)"]),
    ("Ticaret Politikası Önlemleri", 1, [
        r"damping", r"ilave gumruk vergisi", r"ek mali yukumluluk", r"gozetim", r"korunma onlem",
        r"telafi edici", r"\b3577 sayili", r"\b2976 sayili", r"birim gumruk kiymet"]),
    ("İtiraz, Uzlaşma, Geri Verme", 1, [
        r"geri verme", r"\b211\. madde", r"\b212\. madde", r"\b242\. madde", r"\b244\. madde",
        r"gumruk uzlasma", r"uzlasma komisyon", r"itiraz.{0,60}(bolge mudurlu|gumruk)", r"\b197\. madde",
        r"zamanasimi"]),
    ("İthalde KDV / ÖTV & Kaçakçılık", 1, [
        r"ithalde.{0,30}katma deger vergisi", r"ithalde kdv", r"ozel tuketim vergisi.{0,80}ithal",
        r"ithal.{0,80}ozel tuketim vergisi", r"\b5607 sayili", r"kacakcilik", r"\b4733 sayili"]),
    ("Gümrük Müşavirliği / İdari", 1, [
        r"gumruk musavir", r"yetki belgesi", r"yetkilendirilmis yukumlu", r"\boks\b", r"gumruk muhafaza"]),
    ("Usul (Süre, Görev, Tebliğ)", 2, [
        r"dava acma suresi", r"sure asimi", r"tebligat", r"gorev yonunden", r"yetki yonunden",
        r"husumet", r"ehliyet yonunden"]),
]
_KONU_RX = [(e, esik, [re.compile(p) for p in pats]) for e, esik, pats in KONU_KURALLARI]

GUMRUK_IPUCU = re.compile(
    r"gumruk|4458 sayili|ithal|ihrac|beyanname|antrepo|dahilde isleme|mense|tarife pozisyon|gtip|damping|"
    r"serbest bolge|transit|kiymet")


def konu_etiketleri(ntext: str):
    tags = []
    for etiket, esik, rxs in _KONU_RX:
        hit = sum(1 for rx in rxs if rx.search(ntext))
        if hit >= esik:
            tags.append(etiket)
    return tags


def gumruk_skoru(ntext: str) -> int:
    return len(GUMRUK_IPUCU.findall(ntext))


# Sonuç sınıflandırma — 'KARAR SONUCU' / hüküm fıkrası üzerinden
_SONUC_KURALLARI = [
    ("Kısmen Bozma / Kısmen Onama", r"kismen bozulmasina|kismen onanmasina|bir kisminin bozulmasina|kismen kabul"),
    ("Düzelterek Onama", r"duzeltilerek onanmasina|duzelterek onanmasina|degistirilerek onanmasina"),
    ("Israr Kararının Bozulması", r"israr kararinin bozulmasina"),
    ("Israr Kararının Onanması", r"israr kararinin onanmasina|israrin yerinde"),
    ("Bozma", r"bozulmasina|bozmaya|kaldirilmasina.{0,80}(gonderilmesine|yeniden karar)"),
    ("Onama", r"onanmasina|temyiz isteminin reddine|istinaf basvurusunun reddine|temyiz isteminin reddi"),
    ("Karar Düzeltme Reddi", r"karar duzeltme isteminin reddine|kararin duzeltilmesi isteminin reddine"),
    ("İptal", r"iptaline|davanin kabulune"),
    ("Dava Reddi", r"davanin reddine"),
    ("İncelenmeksizin Ret / Usul", r"incelenmeksizin reddine|gorev yonunden reddine|sure asimi yonunden|"
                                    r"karar verilmesine yer olmadigina|konusuz kald"),
]


def _hukum_bolumu(ntext: str) -> str:
    for key in ("karar sonucu", "hukum :", "hukum:", "aciklanan nedenlerle", "bu nedenlerle", "gerekceyle"):
        i = ntext.rfind(key)
        if i != -1 and i > len(ntext) * 0.4:
            return ntext[i:]
    return ntext[-2500:]


BAGLAYICI_ETIKET = "Bağlayıcı Karar (İBK / Aykırılık Giderme)"


def aykirilik_giderme_mi(ntext: str) -> bool:
    """VDDK/İDDK'nın BİM kararları arasındaki aykırılığı gideren (RG'de yayımlanan, bağlayıcı) kararı mı?
    Yalnız HÜKÜM fıkrasına bakılır: '...aykırılığın ... yönünde giderilmesine, ... karar verildi'.
    Gerekçede atıf yapılan aykırılık kararları ve karşı oydaki 'giderilmesi gerektiği' sayılmaz."""
    basliklar = list(re.finditer(r"\n\s*[ivx]*\s*[-.]?\s*(?:karar )?sonuc\s*:", ntext))
    if basliklar:
        hukum = ntext[basliklar[-1].start():]
    else:
        i = max(ntext.rfind("karar sonucu"), ntext.rfind("aciklanan hukuksal nedenler"))
        hukum = ntext[i:] if i != -1 else ntext[-2500:]
    k = hukum.find("karsi oy")
    if k != -1:
        hukum = hukum[:k]
    for m in re.finditer(r"giderilmesine", hukum):
        onu = hukum[max(0, m.start() - 1500): m.start()]
        if ("aykiriligin" in onu or "uyusmazligin" in onu) and "karar verilmis" not in hukum[m.end(): m.end() + 40]:
            return True
    return False


def ibk_mi(ntext: str) -> bool:
    """Başlığı İBK olan karar mı? (İBK'ye atıf yapan daire/kurul kararları hariç)"""
    bas = ntext[:250]
    if re.search(r"\d{1,2}\s*\.\s*daire|dava daireleri kurulu|daire baskanligi", bas):
        return False
    return ("ictihatlari birlestirme kurulu" in bas or "ictihadi birlestirme karar" in bas
            or "ictihatlari birlestirme karar" in bas)


def sonuc_belirle(ntext: str) -> str:
    if ibk_mi(ntext):
        return "İçtihadı Birleştirme Kararı"
    if aykirilik_giderme_mi(ntext):
        return "Aykırılık Giderme (Bağlayıcı)"
    h = _hukum_bolumu(ntext)
    for ad, pat in _SONUC_KURALLARI:
        if re.search(pat, h):
            return ad
    return "Belirlenemedi"


def oy_durumu(ntext: str) -> str:
    t = ntext[-3000:]
    if "oycoklugu" in t:
        return "Oyçokluğu"
    if "oybirlig" in t:
        return "Oybirliği"
    return ""


def kesinlik(ntext: str) -> str:
    t = ntext[-3000:]
    if re.search(r"kesin olarak|kesin olmak uzere", t):
        return "Kesin"
    if re.search(r"temyiz yolu acik|karar duzeltme yolu acik|tebli[gğ]inden itibaren.{0,40}(temyiz|itiraz)", t):
        return "Kanun yolu açık"
    return "Belirtilmemiş"


_RE_ESAS = re.compile(r"Esas\s*No\s*[:：]\s*(\d{4})\s*/\s*(\d+)", re.I)
_RE_KARAR = re.compile(r"Karar\s*No\s*[:：]\s*(\d{4})\s*/\s*(\d+)", re.I)
_RE_BASLIK = re.compile(r"(\d{4})\s*/\s*(\d+)\s*E\.\s*,?\s*(\d{4})\s*/\s*(\d+)\s*K\.", re.I)
_RE_TARIH = re.compile(r"(\d{1,2})[./](\d{1,2})[./](\d{4})\s*tarihinde")
_DAIRE_SOZ = {
    "BIRINCI": "1. Daire", "IKINCI": "2. Daire", "UCUNCU": "3. Daire", "DORDUNCU": "4. Daire",
    "BESINCI": "5. Daire", "ALTINCI": "6. Daire", "YEDINCI": "7. Daire", "SEKIZINCI": "8. Daire",
    "DOKUZUNCU": "9. Daire", "ONUNCU": "10. Daire", "ONBIRINCI": "11. Daire", "ON BIRINCI": "11. Daire",
    "ONIKINCI": "12. Daire", "ON IKINCI": "12. Daire", "ONUCUNCU": "13. Daire", "ON UCUNCU": "13. Daire",
}


def kunye_cikar(text: str, ntext: str) -> dict:
    d = {}
    m = _RE_BASLIK.search(text[:600])
    if m:
        d["esas_no"] = f"{m.group(1)}/{m.group(2)}"
        d["karar_no"] = f"{m.group(3)}/{m.group(4)}"
    m = _RE_ESAS.search(text[:3000])
    if m and "esas_no" not in d:
        d["esas_no"] = f"{m.group(1)}/{m.group(2)}"
    m = _RE_KARAR.search(text[:3000])
    if m and "karar_no" not in d:
        d["karar_no"] = f"{m.group(1)}/{m.group(2)}"
    if "esas_no" not in d:
        m = re.search(r"\bE\s*\.?\s*(?:No|Sayısı)?\s*[:：]\s*(\d{4})\s*/\s*(\d+)", text[:3000])
        if m:
            d["esas_no"] = f"{m.group(1)}/{m.group(2)}"
    if "karar_no" not in d:
        m = re.search(r"\bK\s*\.?\s*(?:No|Sayısı)?\s*[:：]\s*(\d{4})\s*/\s*(\d+)", text[:3000])
        if m:
            d["karar_no"] = f"{m.group(1)}/{m.group(2)}"
    head = norm(text[:1500]).upper()
    if ibk_mi(norm(text)):
        d["daire"] = "İçtihatları Birleştirme Kurulu"
    elif "VERGI DAVA DAIRELERI KURULU" in head:
        d["daire"] = "Vergi Dava Daireleri Kurulu"
    elif "IDARI DAVA DAIRELERI KURULU" in head or "IDARE DAVA DAIRELERI KURULU" in head:
        d["daire"] = "İdare Dava Daireleri Kurulu"
    else:
        m = re.search(r"(\d{1,2})\.\s*DAIRE", head)
        if m:
            d["daire"] = f"{int(m.group(1))}. Daire"
        else:
            for k, v in _DAIRE_SOZ.items():
                if re.search(k + r"\s+DAIRE", head):
                    d["daire"] = v
                    break
    ms = list(_RE_TARIH.finditer(text[-3000:])) or list(
        re.finditer(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", text[-1500:]))
    if ms:
        g = ms[-1]
        try:
            d["karar_tarihi"] = datetime(int(g.group(3)), int(g.group(2)), int(g.group(1))).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return d


def ozet_cikar(text: str) -> str:
    """'Dava Konusu İstem' / 'İSTEMİN KONUSU' paragrafından kısa özet."""
    for pat in (r"Dava Konusu İstem\s*:\s*(.+?)(?:\n|$)", r"İSTEMİN KONUSU\s*:\s*(.+?)(?:\n|$)",
                r"Uyuşmazlık\s*;?\s*(.+?)(?:\n|$)"):
        m = re.search(pat, text, re.I)
        if m:
            s = m.group(1).strip()
            return (s[:600] + "…") if len(s) > 600 else s
    return ""


def ayristir(text: str, meta: dict = None) -> dict:
    """Metin + (varsa) servis meta verisi → veritabanı satırı."""
    meta = meta or {}
    ntext = norm(text)
    k = kunye_cikar(text, ntext)
    _t = meta.get("karar_tarihi") or k.get("karar_tarihi") or ""
    _yil = int(_t[:4]) if _t[:4].isdigit() else None
    rec = {
        "daire": meta.get("daire") or k.get("daire") or "",
        "esas_no": meta.get("esas_no") or k.get("esas_no") or "",
        "karar_no": meta.get("karar_no") or k.get("karar_no") or "",
        "karar_tarihi": meta.get("karar_tarihi") or k.get("karar_tarihi") or "",
        "kanun_maddeleri": kanun_maddeleri(text, _yil),
        "konu_etiketleri": konu_etiketleri(ntext),
        "sonuc": sonuc_belirle(ntext),
        "oy": oy_durumu(ntext),
        "kesinlik": kesinlik(ntext),
        "gumruk_skoru": gumruk_skoru(ntext),
        "ozet": ozet_cikar(text),
        "metin": text,
        "metin_norm": ntext,
    }
    if rec["sonuc"] in ("İçtihadı Birleştirme Kararı", "Aykırılık Giderme (Bağlayıcı)"):
        rec["konu_etiketleri"] = rec["konu_etiketleri"] + [BAGLAYICI_ETIKET]
        rec["kesinlik"] = "Kesin"
    rec["yil"] = int(rec["karar_tarihi"][:4]) if rec["karar_tarihi"][:4].isdigit() else None
    return rec


# ---------------------------------------------------------------------------
# 4. Veritabanı
# ---------------------------------------------------------------------------
SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS kararlar(
  id              INTEGER PRIMARY KEY,
  belge_id        TEXT UNIQUE,          -- bedesten documentId ya da 'dosya:<ad>'
  kaynak          TEXT,                 -- 'danistay' | 'dosya'
  daire           TEXT,
  esas_no         TEXT,
  karar_no        TEXT,
  karar_tarihi    TEXT,                 -- YYYY-MM-DD
  yil             INTEGER,
  kanun_maddeleri TEXT,                 -- JSON liste ['4458/234', ...]
  konu_etiketleri TEXT,                 -- JSON liste (metinden)
  sorgu_etiketleri TEXT,                -- JSON liste (hangi arama grubundan geldi)
  sonuc           TEXT,
  oy              TEXT,
  kesinlik        TEXT,
  gumruk_skoru    INTEGER,
  ozet            TEXT,
  metin           TEXT,
  metin_norm      TEXT,
  ham_tur         TEXT,
  metin_durumu    TEXT DEFAULT 'bekliyor', -- bekliyor | tamam | hata
  eklenme         TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS ix_yil   ON kararlar(yil);
CREATE INDEX IF NOT EXISTS ix_daire ON kararlar(daire);
CREATE INDEX IF NOT EXISTS ix_sonuc ON kararlar(sonuc);
CREATE INDEX IF NOT EXISTS ix_durum ON kararlar(metin_durumu);

CREATE VIRTUAL TABLE IF NOT EXISTS kararlar_fts USING fts5(
  metin_norm, kanun_maddeleri, konu_etiketleri,
  content='kararlar', content_rowid='id',
  tokenize="unicode61 remove_diacritics 2"
);
CREATE TRIGGER IF NOT EXISTS kararlar_ai AFTER INSERT ON kararlar BEGIN
  INSERT INTO kararlar_fts(rowid, metin_norm, kanun_maddeleri, konu_etiketleri)
  VALUES (new.id, new.metin_norm, new.kanun_maddeleri, new.konu_etiketleri);
END;
CREATE TRIGGER IF NOT EXISTS kararlar_ad AFTER DELETE ON kararlar BEGIN
  INSERT INTO kararlar_fts(kararlar_fts, rowid, metin_norm, kanun_maddeleri, konu_etiketleri)
  VALUES ('delete', old.id, old.metin_norm, old.kanun_maddeleri, old.konu_etiketleri);
END;
CREATE TRIGGER IF NOT EXISTS kararlar_au AFTER UPDATE ON kararlar BEGIN
  INSERT INTO kararlar_fts(kararlar_fts, rowid, metin_norm, kanun_maddeleri, konu_etiketleri)
  VALUES ('delete', old.id, old.metin_norm, old.kanun_maddeleri, old.konu_etiketleri);
  INSERT INTO kararlar_fts(rowid, metin_norm, kanun_maddeleri, konu_etiketleri)
  VALUES (new.id, new.metin_norm, new.kanun_maddeleri, new.konu_etiketleri);
END;

CREATE TABLE IF NOT EXISTS tarama_kaydi(       -- tamamlanan sorgu pencereleri (devam için)
  anahtar TEXT PRIMARY KEY, bulunan INTEGER, zaman TEXT DEFAULT (datetime('now','localtime'))
);
"""


def db_ac(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        con.executescript(SCHEMA)
    except sqlite3.OperationalError as e:
        if "fts5" in str(e).lower():
            raise SystemExit("Bu Python'un SQLite sürümünde FTS5 yok. Python 3.9+ (python.org veya Anaconda) kullanın.")
        raise
    return con


def meta_ekle(con, belge_id, meta: dict, sorgu_etiketi: str):
    """Arama sonucundan gelen künyeyi ekler; varsa sorgu etiketini birleştirir."""
    row = con.execute("SELECT id, sorgu_etiketleri FROM kararlar WHERE belge_id=?", (belge_id,)).fetchone()
    if row:
        tags = set(json.loads(row["sorgu_etiketleri"] or "[]"))
        if sorgu_etiketi not in tags:
            tags.add(sorgu_etiketi)
            con.execute("UPDATE kararlar SET sorgu_etiketleri=? WHERE id=?",
                        (json.dumps(sorted(tags), ensure_ascii=False), row["id"]))
        return False
    yil = int(meta["karar_tarihi"][:4]) if meta.get("karar_tarihi") else None
    con.execute(
        "INSERT INTO kararlar(belge_id,kaynak,daire,esas_no,karar_no,karar_tarihi,yil,sorgu_etiketleri,"
        "kanun_maddeleri,konu_etiketleri,metin_norm) VALUES(?,?,?,?,?,?,?,?,'[]','[]','')",
        (belge_id, "danistay", meta.get("daire"), meta.get("esas_no"), meta.get("karar_no"),
         meta.get("karar_tarihi"), yil, json.dumps([sorgu_etiketi], ensure_ascii=False)))
    return True


def metin_kaydet(con, belge_id, text, ham_tur="html"):
    row = con.execute("SELECT * FROM kararlar WHERE belge_id=?", (belge_id,)).fetchone()
    meta = dict(row) if row else {}
    rec = ayristir(text, {k: meta.get(k) for k in ("daire", "esas_no", "karar_no", "karar_tarihi")})
    vals = (rec["daire"], rec["esas_no"], rec["karar_no"], rec["karar_tarihi"], rec["yil"],
            json.dumps(rec["kanun_maddeleri"], ensure_ascii=False),
            json.dumps(rec["konu_etiketleri"], ensure_ascii=False),
            rec["sonuc"], rec["oy"], rec["kesinlik"], rec["gumruk_skoru"], rec["ozet"],
            rec["metin"], rec["metin_norm"], ham_tur)
    if row:
        con.execute(
            "UPDATE kararlar SET daire=?,esas_no=?,karar_no=?,karar_tarihi=?,yil=?,kanun_maddeleri=?,"
            "konu_etiketleri=?,sonuc=?,oy=?,kesinlik=?,gumruk_skoru=?,ozet=?,metin=?,metin_norm=?,ham_tur=?,"
            "metin_durumu='tamam' WHERE belge_id=?", vals + (belge_id,))
    else:
        con.execute(
            "INSERT INTO kararlar(daire,esas_no,karar_no,karar_tarihi,yil,kanun_maddeleri,konu_etiketleri,sonuc,"
            "oy,kesinlik,gumruk_skoru,ozet,metin,metin_norm,ham_tur,metin_durumu,belge_id,kaynak,sorgu_etiketleri)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'tamam',?,?,'[\"Elle eklenen\"]')",
            vals + (belge_id, "dosya" if belge_id.startswith("dosya:") else "danistay"))
    return rec


def yeniden_ayristir(con, sadece_kurullar=False):
    """Kurallar güncellendiğinde kayıtları yeniden etiketler."""
    q = "SELECT belge_id FROM kararlar WHERE metin_durumu='tamam'"
    if sadece_kurullar:
        q += " AND daire IN ('Vergi Dava Daireleri Kurulu','İdare Dava Daireleri Kurulu','İçtihatları Birleştirme Kurulu')"
    ids = [r[0] for r in con.execute(q)]
    for b in ids:
        t = con.execute("SELECT metin, ham_tur FROM kararlar WHERE belge_id=?", (b,)).fetchone()
        metin_kaydet(con, b, t["metin"], t["ham_tur"])
    con.commit()
    return len(ids)


# ---------------------------------------------------------------------------
# 5. Sorgu dili → FTS5
# ---------------------------------------------------------------------------
def fts_sorgusu(q: str) -> str:
    """
    Kullanıcı sorgusu:  kelime  "tam ifade"  -hariç  A VEYA B  kıymet*  YAKIN(royalti lisans)
    Varsayılan: tüm terimler (VE).
    """
    q = (q or "").strip()
    if not q:
        return ""
    toks = re.findall(r'-?"[^"]+"|YAKIN\([^)]*\)|NEAR\([^)]*\)|\S+', q)
    parts, neg = [], []
    for t in toks:
        up = norm(t).upper()
        if up in ("VEYA", "OR", "|"):
            parts.append("OR")
            continue
        if up in ("VE", "AND"):
            continue
        is_neg = t.startswith("-") and len(t) > 1
        t = t[1:] if is_neg else t
        if t.upper().startswith(("YAKIN(", "NEAR(")):
            inner = norm(t[t.index("(") + 1:-1])
            words = [re.sub(r'[^\w./]', "", w) for w in inner.split() if not w.isdigit()]
            dist = re.findall(r"\b(\d+)\b", inner)
            words = [w for w in words if w]
            if words:
                expr = "NEAR(" + " ".join(f'"{w}"' for w in words) + (f", {dist[0]}" if dist else ", 15") + ")"
                (neg if is_neg else parts).append(expr)
            continue
        star = t.endswith("*") or not t.startswith('"')   # Türkçe ekler: çıplak kelime = önek
        body = norm(t.strip('"').rstrip("*")).replace('"', "")
        body = re.sub(r"[^\w./' ]", " ", body).strip()
        if not body:
            continue
        if t.startswith('"'):
            star = True        # "gümrük kıymeti" → kıymetine/kıymetinin de eşleşsin
        expr = f'"{body}"' + ("*" if star else "")
        (neg if is_neg else parts).append(expr)
    # baştaki / sondaki / ardışık OR'ları temizle
    clean = []
    for p in parts:
        if p == "OR" and (not clean or clean[-1] == "OR"):
            continue
        clean.append(p)
    while clean and clean[-1] == "OR":
        clean.pop()
    s = " ".join(clean)
    if neg:
        s = (s or '"karar"') + " " + " ".join("NOT " + n for n in neg)
    return s


def vurgu_terimleri(q: str):
    """Arayüzde vurgulanacak normalleştirilmiş terimler."""
    out = []
    for t in re.findall(r'"[^"]+"|YAKIN\([^)]*\)|NEAR\([^)]*\)|\S+', q or ""):
        if t.startswith("-") or norm(t).upper() in ("VEYA", "OR", "VE", "AND"):
            continue
        if t.upper().startswith(("YAKIN(", "NEAR(")):
            out += [w for w in norm(t[t.index("(") + 1:-1]).split() if not w.isdigit()]
            continue
        w = norm(t.strip('"').rstrip("*"))
        if w:
            out.append(w)
    return out
