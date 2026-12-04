# -*- coding: utf-8 -*-
"""
Mütalaa (hukuki görüş) taslağı üretici — seçilen Danıştay kararlarından,
kullanıcının yazdığı olay/soru ile birlikte düzenlenebilir bir taslak çıkarır.
Yapay zekâ kullanmaz: alıntılar kararların kendi gerekçe bölümlerinden seçilir,
değerlendirme cümleleri istatistiklerden kurulur. Taslak mutlaka gözden geçirilmelidir.
"""
import html
import json
import re
from collections import Counter
from datetime import date

import cekirdek as ck

BAGLAYICI = ("İçtihadı Birleştirme Kararı", "Aykırılık Giderme (Bağlayıcı)")

AYLAR = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim",
         "Kasım", "Aralık"]


def tarih_tr(iso):
    try:
        y, m, d = iso.split("-")
        return f"{d}.{m}.{y}"
    except Exception:  # noqa: BLE001
        return iso or ""


def _ek(daire):
    return "'nun" if (daire or "").endswith("Kurulu") else "'nin"


def atif(r):
    return f"Danıştay {r['daire']}{_ek(r['daire'])} {tarih_tr(r['karar_tarihi'])} tarihli, E:{r['esas_no']}, K:{r['karar_no']} sayılı kararı"


def kisa_atif(r):
    return f"Danıştay {r['daire']}, E. {r['esas_no']}, K. {r['karar_no']}, T. {tarih_tr(r['karar_tarihi'])}"


# ---------------------------------------------------------------------------
# Kimin lehine? (tahmin)
# ---------------------------------------------------------------------------
_RX_TEMYIZ = re.compile(r"(TEMYİZ EDEN(?:LER)?|İSTEMİNDE BULUNAN|KARAR DÜZELTME (?:İSTEMİNDE BULUNAN|TALEP EDEN))"
                        r"\s*\((DAVALI|DAVACI)")


def lehine(r):
    """'Yükümlü' | 'İdare' | 'Karma' | 'Belirsiz' — temyiz edenin tarafı + sonuçtan tahmin."""
    s = r["sonuc"] or ""
    if s in BAGLAYICI:
        return "Bağlayıcı"
    if s.startswith("Kısmen"):
        return "Karma"
    if s == "İptal":
        return "Yükümlü"
    if s == "Dava Reddi":
        return "İdare"
    taraf = {x[1] for x in _RX_TEMYIZ.findall((r["metin"] or "")[:4000])}
    if len(taraf) != 1:
        return "Belirsiz"
    idare_temyiz = "DAVALI" in taraf
    if s in ("Bozma", "Israr Kararının Bozulması"):
        return "İdare" if idare_temyiz else "Yükümlü"
    if s in ("Onama", "Düzelterek Onama", "Israr Kararının Onanması"):
        return "Yükümlü" if idare_temyiz else "İdare"
    return "Belirsiz"


# ---------------------------------------------------------------------------
# Gerekçeden alıntı
# ---------------------------------------------------------------------------
_BAS = re.compile(r"^\s*(HUKUKİ DEĞERLENDİRME|İNCELEME VE GEREKÇE|ESAS YÖNÜNDEN|GEREKÇE)\s*:?", re.M)
_SON = re.compile(r"^\s*(KARAR SONUCU|SONUÇ|HÜKÜM)\s*:|^\s*[IVX]+\s*-\s*KARŞI OY|^\s*KARŞI OY", re.M)
_GUCLU = ["anlasil", "gerekmektedir", "hukuka uygun", "hukuka aykiri", "isabet", "yerinde", "mumkun degil",
          "bulunmamaktadir", "kanaatine", "sonucuna var", "dikkate alin", "bu durumda", "bu itibarla"]


def gerekce_bolumu(metin):
    m = _BAS.search(metin)
    bas = m.end() if m else int(len(metin) * 0.35)
    son_m = None
    for x in _SON.finditer(metin, bas):
        son_m = x
        break
    son = son_m.start() if son_m else len(metin)
    return metin[bas:son]


def hukum(metin):
    ms = list(re.finditer(r"^\s*(KARAR SONUCU|SONUÇ)\s*:", metin, re.M))
    if not ms:
        return ""
    t = metin[ms[-1].end():]
    t = re.split(r"\n\s*[IVX]*\s*-?\s*KARŞI OY", t)[0]
    t = re.sub(r"\s+", " ", t).strip()
    t = re.split(r"\s(?:3|4)\s*-\s", t)[0]          # harç/gider maddelerini at
    return kes(t, 420)


def kes(t, n):
    if len(t) <= n:
        return t
    t = t[:n]
    i = max(t.rfind(". "), t.rfind("; "))
    return (t[: i + 1] if i > n * 0.5 else t.rstrip() + "…")


def alinti(metin, terimler, uzunluk=1100):
    """Gerekçe bölümünden arama terimleriyle en çok örtüşen paragraf(lar)."""
    def bol_paras(t):
        ps = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n|\n(?=\S)", t)]
        return [p for p in ps if len(p) > 80]

    paras = bol_paras(gerekce_bolumu(metin or ""))
    normlar = [ck.norm(p) for p in paras]
    if terimler and not any(t in n for n in normlar for t in terimler):
        # Kurul ısrar kararları gerekçeyi Daire kararına gönderir → tüm metinde terim geçen paragraflar
        tum = bol_paras((metin or "")[600:])
        tum_n = [ck.norm(p) for p in tum]
        isabetli = [(p, n) for p, n in zip(tum, tum_n) if any(t in n for t in terimler)]
        if isabetli:
            paras, normlar = [x[0] for x in isabetli], [x[1] for x in isabetli]
    if not paras:
        return ""
    puan = []
    for i, p in enumerate(paras):
        n = normlar[i]
        s = sum(n.count(t) * 3 for t in terimler if t)
        s += sum(1 for g in _GUCLU if g in n)
        s += 1 if i >= len(paras) - 3 else 0           # sondaki paragraflar genelde sonucu bağlar
        s -= 2 if re.match(r"\d+\s*sayılı", p) and len(p) < 400 else 0   # salt mevzuat aktarımı
        s -= 4 if re.match(r"[\"“'(]*\(?\d+\)|[\"“]|madde\s*\d", p, re.I) else 0   # fıkra/madde alıntısı
        s += min(len(p), 900) / 450                   # çok kısa bağlayıcı cümleler yerine dolu paragraflar
        puan.append((s, i, sum(n.count(t) for t in terimler if t)))
    if any(x[2] for x in puan):                       # terim geçen paragraf varsa yalnız onlar
        puan = [x for x in puan if x[2]]
    puan.sort(reverse=True)
    sec = sorted(x[1] for x in puan[:2])
    metin_ = " […] ".join(paras[i] for i in sec)
    return kes(metin_, uzunluk)


# ---------------------------------------------------------------------------
# Taslak
# ---------------------------------------------------------------------------
YON_ADLARI = {"yukumlu": "yükümlü lehine", "idare": "idare lehine", "tarafsiz": "tarafsız (içtihat tespiti)"}


def _p(t):
    return f"<p>{html.escape(t)}</p>"


def uret(con, istek):
    ids = [int(i) for i in istek.get("ids", []) if str(i).isdigit()][:40]
    baslik = (istek.get("baslik") or "").strip() or "Gümrük mevzuatı uygulaması"
    olay = (istek.get("olay") or "").strip()
    soru = (istek.get("soru") or "").strip()
    yon = istek.get("yon") if istek.get("yon") in YON_ADLARI else "tarafsiz"
    hazirlayan = (istek.get("hazirlayan") or "").strip()
    kurum = (istek.get("kurum") or "").strip()
    sayi = (istek.get("sayi") or "").strip()
    terimler = ck.vurgu_terimleri(istek.get("q") or "") + ck.vurgu_terimleri(baslik)
    terimler = [t for t in dict.fromkeys(terimler) if len(t) > 2]

    rows = []
    for i in ids:
        r = con.execute("SELECT * FROM kararlar WHERE id=?", (i,)).fetchone()
        if r:
            rows.append(dict(r))
    if not rows:
        return {"hata": "Mütalaa için en az bir karar seçin."}
    for r in rows:
        r["_leh"] = lehine(r)
        r["_bag"] = r["sonuc"] in BAGLAYICI
        r["_mad"] = json.loads(r["kanun_maddeleri"] or "[]")
    rows.sort(key=lambda r: (not r["_bag"], r["daire"] not in ("Vergi Dava Daireleri Kurulu",),
                             -(int((r["karar_tarihi"] or "0").replace("-", "") or 0))))

    # --- istatistik
    bag = [r for r in rows if r["_bag"]]
    leh = Counter(r["_leh"] for r in rows if not r["_bag"])
    madde = Counter(m for r in rows for m in r["_mad"] if "/" in m)
    yillar = sorted(int(r["karar_tarihi"][:4]) for r in rows if r["karar_tarihi"])
    en_yeni = max(rows, key=lambda r: r["karar_tarihi"] or "")

    bolumler = []   # (başlık, [html paragraflar], [md paragraflar])

    def bolum(b, paras):
        bolumler.append((b, paras))

    # I. KONU
    konu_t = f"{baslik} hakkında" + (f" “{soru}” sorusuna ilişkin" if soru else "") + \
        " mevzuat hükümleri ve Danıştay içtihatları çerçevesinde görüş oluşturulması talep edilmektedir."
    bolum("I. KONU", [konu_t])

    # II. OLAY
    bolum("II. OLAY VE İNCELEME KONUSU", [p for p in re.split(r"\n\s*\n", olay) if p.strip()] or
          ["[Olayın özeti buraya yazılacaktır: yükümlü, beyanname tarih/sayısı, eşyanın tanımı, GTİP, "
           "tespit edilen hususlar ve tesis edilen/edilecek işlem.]"])

    # III. MEVZUAT
    mev = []
    if madde:
        en = madde.most_common(12)
        liste = "; ".join(f"{m.split('/')[0]} sayılı {ck.KANUN_ADLARI.get(m.split('/')[0], 'Kanun')} "
                          f"m. {m.split('/')[1]} ({c} kararda)" for m, c in en)
        mev.append(f"İncelenen kararlarda dayanılan başlıca mevzuat hükümleri şunlardır: {liste}.")
    mev.append("[İlgili madde metinleri ve ikincil düzenlemeler (yönetmelik, tebliğ, genelge) buraya "
               "aktarılacaktır.]")
    bolum("III. İLGİLİ MEVZUAT", mev)

    # IV. YARGISAL İÇTİHAT
    ict = []
    if bag:
        ict.append(f"Konuya ilişkin {len(bag)} adet bağlayıcı karar (İçtihadı Birleştirme / aykırılık giderme) "
                   "bulunmaktadır. 2575 sayılı Danıştay Kanunu'nun 39. maddesi uyarınca içtihadı birleştirme "
                   "kararları Danıştay daireleri ve idare için bağlayıcıdır.")
    for n, r in enumerate(rows, 1):
        a = alinti(r["metin"], terimler)
        hk = hukum(r["metin"] or "")
        t = f"{n}) {atif(r)}" + (" (BAĞLAYICI)" if r["_bag"] else "") + \
            (f"; sonuç: {r['sonuc']}" + (f", tahmini olarak {r['_leh'].lower()} lehine" if r["_leh"] in ("Yükümlü", "İdare") else "")) + ":"
        ict.append(t)
        if a:
            ict.append({"alinti": a})
        if hk:
            ict.append({"hukum": hk})
    bolum("IV. YARGISAL İÇTİHAT", ict)

    # V. DEĞERLENDİRME
    deg = []
    ozet = f"İncelenen {len(rows)} karar"
    if yillar:
        ozet += (f" ({yillar[0]} yılında verilmiş)" if yillar[0] == yillar[-1]
                 else f" ({yillar[0]}–{yillar[-1]} yılları arasında verilmiş)")
    parcalar = []
    if bag:
        parcalar.append(f"bağlayıcı nitelikte {len(bag)}")
    if leh.get("Yükümlü"):
        parcalar.append(f"yükümlü lehine sonuçlanan {leh['Yükümlü']}")
    if leh.get("İdare"):
        parcalar.append(f"idare lehine sonuçlanan {leh['İdare']}")
    if leh.get("Karma"):
        parcalar.append(f"kısmen her iki taraf lehine sonuçlanan {leh['Karma']}")
    if leh.get("Belirsiz"):
        parcalar.append(f"yönü otomatik belirlenemeyen {leh['Belirsiz']}")
    deg.append(ozet + " içinde " + ", ".join(parcalar) + " karar bulunmaktadır (yön tespiti, temyiz edenin "
               "tarafı ve karar sonucundan otomatik çıkarılmış olup kontrol edilmelidir).")
    if leh.get("Yükümlü", 0) != leh.get("İdare", 0):
        agir = "yükümlü" if leh.get("Yükümlü", 0) > leh.get("İdare", 0) else "idare"
        deg.append(f"Bu itibarla Danıştay'ın konuya ilişkin içtihadının ağırlıklı olarak {agir} lehine "
                   "şekillendiği değerlendirilmektedir.")
    deg.append(f"İncelenen kararlardan en güncel olanı {atif(en_yeni)} olup karar sonucu “{en_yeni['sonuc'] or '—'}” şeklindedir"
               + (f" (tahmini yönü: {en_yeni['_leh'].lower()} lehine)." if en_yeni["_leh"] in ("Yükümlü", "İdare") else "."))
    if bag:
        deg.append("Bağlayıcı kararlarda ortaya konulan ilke, somut olayın değerlendirilmesinde öncelikle "
                   "esas alınmalıdır.")
    deg.append("[Somut olayın yukarıdaki kararlarla benzer ve farklı yönleri burada karşılaştırılacaktır.]")
    bolum("V. DEĞERLENDİRME", deg)

    # VI. SONUÇ
    konu_k = soru or baslik
    if yon == "yukumlu":
        s = (f"Yukarıda yer verilen mevzuat hükümleri ve Danıştay içtihatları birlikte değerlendirildiğinde; "
             f"“{konu_k}” hususunda yükümlü lehine değerlendirme yapılmasının yerleşik yargısal içtihada uygun "
             "olacağı, aksi yönde tesis edilecek işlemlerin yargı denetiminde iptal edilme riskinin yüksek olduğu "
             "mütalaa olunmaktadır.")
    elif yon == "idare":
        s = (f"Yukarıda yer verilen mevzuat hükümleri ve Danıştay içtihatları birlikte değerlendirildiğinde; "
             f"“{konu_k}” hususunda idarece tesis edilen/edilecek işlemin mevzuata ve Danıştay'ın yerleşik "
             "içtihadına uygun olduğu mütalaa olunmaktadır.")
    else:
        agir = ("yükümlü lehine" if leh.get("Yükümlü", 0) > leh.get("İdare", 0)
                else "idare lehine" if leh.get("İdare", 0) > leh.get("Yükümlü", 0) else "farklı yönlerde")
        s = (f"Yukarıda yer verilen mevzuat hükümleri ve Danıştay içtihatları birlikte değerlendirildiğinde; "
             f"“{konu_k}” hususunda yargısal içtihadın ağırlıklı olarak {agir} oluştuğu, somut olayda "
             "işlem tesis edilirken söz konusu içtihadın dikkate alınmasının uygun olacağı mütalaa olunmaktadır.")
    bolum("VI. SONUÇ VE GÖRÜŞ", [s, "Takdirlerinize arz ederim."])

    # EK: emsal tablosu
    tablo = [{"no": n, "daire": r["daire"], "ek": f"E. {r['esas_no']} / K. {r['karar_no']}",
              "tarih": tarih_tr(r["karar_tarihi"]), "sonuc": r["sonuc"] or "",
              "lehine": r["_leh"], "maddeler": ", ".join(r["_mad"][:6])} for n, r in enumerate(rows, 1)]

    bugun = date.today()
    tarih_s = f"{bugun.day} {AYLAR[bugun.month - 1]} {bugun.year}"
    return {"html": _html(baslik, kurum, sayi, tarih_s, hazirlayan, bolumler, tablo),
            "md": _md(baslik, kurum, sayi, tarih_s, hazirlayan, bolumler, tablo),
            "ozet": {"karar": len(rows), "baglayici": len(bag), "lehine": dict(leh)}}


def _html(baslik, kurum, sayi, tarih_s, hazirlayan, bolumler, tablo):
    e = html.escape
    o = []
    if kurum:
        o.append(f'<p class="kurum">{e(kurum)}</p>')
    o.append(f'<table class="ust"><tr><td>Sayı: {e(sayi or "…")}</td><td style="text-align:right">{e(tarih_s)}</td></tr>'
             f'<tr><td colspan="2">Konu: {e(baslik)}</td></tr></table>')
    o.append('<h1>MÜTALAA</h1>')
    for b, paras in bolumler:
        o.append(f"<h2>{e(b)}</h2>")
        for p in paras:
            if isinstance(p, dict) and "alinti" in p:
                o.append(f'<blockquote>“…{e(p["alinti"])}…”</blockquote>')
            elif isinstance(p, dict) and "hukum" in p:
                o.append(f'<p class="hk"><i>Hüküm:</i> {e(p["hukum"])}</p>')
            else:
                o.append(_p(p))
    o.append('<p class="imza">' + (e(hazirlayan) if hazirlayan else "[Ad Soyad]") + "<br>[Unvan]</p>")
    o.append('<h2>EK: EMSAL KARARLAR TABLOSU</h2><table class="emsal"><tr><th>#</th><th>Daire</th>'
             '<th>Esas / Karar</th><th>Tarih</th><th>Sonuç</th><th>Lehine (tahmini)</th><th>Maddeler</th></tr>')
    for t in tablo:
        o.append(f"<tr><td>{t['no']}</td><td>{e(t['daire'])}</td><td>{e(t['ek'])}</td><td>{e(t['tarih'])}</td>"
                 f"<td>{e(t['sonuc'])}</td><td>{e(t['lehine'])}</td><td>{e(t['maddeler'])}</td></tr>")
    o.append("</table>")
    o.append('<p class="not">Bu taslak Gümrük İçtihat Veritabanı tarafından otomatik hazırlanmıştır; köşeli '
             'parantez içindeki bölümler doldurulmalı, alıntılar ve sonuç/yön tespitleri karar metinlerinden '
             'kontrol edilmelidir.</p>')
    return "\n".join(o)


def _md(baslik, kurum, sayi, tarih_s, hazirlayan, bolumler, tablo):
    o = []
    if kurum:
        o.append(f"**{kurum}**\n")
    o.append(f"Sayı: {sayi or '…'}  \nTarih: {tarih_s}  \nKonu: {baslik}\n\n# MÜTALAA\n")
    for b, paras in bolumler:
        o.append(f"\n## {b}\n")
        for p in paras:
            if isinstance(p, dict) and "alinti" in p:
                o.append(f"> “…{p['alinti']}…”\n")
            elif isinstance(p, dict) and "hukum" in p:
                o.append(f"*Hüküm:* {p['hukum']}\n")
            else:
                o.append(p + "\n")
    o.append(f"\n{hazirlayan or '[Ad Soyad]'}  \n[Unvan]\n")
    o.append("\n## EK: EMSAL KARARLAR TABLOSU\n\n| # | Daire | Esas / Karar | Tarih | Sonuç | Lehine (tahmini) | Maddeler |\n"
             "|---|---|---|---|---|---|---|")
    for t in tablo:
        o.append(f"| {t['no']} | {t['daire']} | {t['ek']} | {t['tarih']} | {t['sonuc']} | {t['lehine']} | {t['maddeler']} |")
    return "\n".join(o) + "\n"


# ---------------------------------------------------------------------------
# Aday kararlar
# ---------------------------------------------------------------------------
def adaylar(con, arayuz_mod, p, n=25):
    """Arama + bağlayıcı kararlar önde; her birine lehine tahmini ve gerekçe alıntısı."""
    q = dict(p)
    q.setdefault("gumruk", "1")
    q["sira"] = "alaka" if (q.get("q") or "").strip() else "yeni"
    q["n"] = str(n)
    q["s"] = "1"
    sonuc_bag = arayuz_mod.ara(dict(q, sonuc="|".join(BAGLAYICI), n="8"))
    sonuc = arayuz_mod.ara(q)
    if sonuc.get("hata"):
        return sonuc
    gor, out = set(), []
    terimler = ck.vurgu_terimleri(p.get("q") or "") + ck.vurgu_terimleri(p.get("veya") or "")
    for x in (sonuc_bag.get("sonuclar") or []) + sonuc["sonuclar"]:
        if x["id"] in gor:
            continue
        gor.add(x["id"])
        r = con.execute("SELECT id,daire,esas_no,karar_no,karar_tarihi,sonuc,metin FROM kararlar WHERE id=?",
                        (x["id"],)).fetchone()
        r = dict(r)
        x["lehine"] = lehine(r)
        x["baglayici"] = r["sonuc"] in BAGLAYICI
        x["alinti"] = html.escape(kes(alinti(r["metin"], terimler, 600), 600))
        out.append(x)
    return {"toplam": sonuc["toplam"], "sonuclar": out, "terimler": terimler}
