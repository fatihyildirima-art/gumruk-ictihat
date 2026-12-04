# -*- coding: utf-8 -*-
"""
Gümrük İçtihat Veritabanı — yerel okuma/filtreleme arayüzü (masaüstü + iPhone)
  python arayuz.py                 → yalnız bu bilgisayar: http://127.0.0.1:8765
  python arayuz.py --ag            → ev ağına da açar (iPhone); adres gizli erişim anahtarı içerir:
                                     http://<bilgisayar-IP>:8765/u/<anahtar>/
  python arayuz.py --baglan        → telefonu bağlamak için QR kodlu sayfayı açar
  --port 9000  --db baska.db  --tarayici-acma
Sunucu zaten çalışıyorsa ikinci kopya açılmaz; tarayıcıda mevcut olan açılır.
Standart kütüphane dışında bir şey gerektirmez.
"""
import os
import sys

# Anaconda python(w).exe 'activate' edilmeden çalıştırıldığında sqlite3 DLL'ini bulamaz → önce DLL yolları
for _alt in ("Library\\bin", "Library\\mingw-w64\\bin", "Library\\usr\\bin", "DLLs", ""):
    _d = os.path.join(sys.base_prefix, _alt)
    if os.path.isdir(_d):
        os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")
        try:
            os.add_dll_directory(_d)
        except (AttributeError, OSError):
            pass

import argparse
import csv
import html
import io
import ipaddress
import json
import re
import secrets
import socket
import sqlite3
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cekirdek as ck  # noqa: E402
import mutalaa as mt  # noqa: E402

KLASOR = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(KLASOR, "gumruk_ictihat.db")

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


class _Baglanti:
    """Tek, kalıcı okuma bağlantısı: SQLite önbelleği istekler arasında korunur (yavaş bulut sunucusunda
    her istekte yeniden açmak aramaları çok yavaşlatıyordu). close() bilerek etkisizdir."""

    def __init__(self, con):
        self._con = con

    def __getattr__(self, ad):
        return getattr(self._con, ad)

    def close(self):
        pass


_BAG = {"con": None, "imza": None}
_BAG_KILIT = threading.Lock()


def baglan():
    try:
        st_ = os.stat(DB)
        imza = (DB, st_.st_ino, st_.st_mtime_ns)
    except OSError:
        imza = (DB, None, None)
    with _BAG_KILIT:
        if _BAG["con"] is None or _BAG["imza"] != imza:    # ilk kullanım ya da veritabanı dosyası değişti
            eski = _BAG["con"]
            con = sqlite3.connect(DB, timeout=30, check_same_thread=False)
            con.row_factory = sqlite3.Row
            for pr in ("PRAGMA cache_size=-32768", "PRAGMA mmap_size=134217728", "PRAGMA temp_store=MEMORY"):
                try:
                    con.execute(pr)
                except sqlite3.Error:
                    pass
            _BAG["con"], _BAG["imza"] = con, imza
            if eski is not None:
                try:
                    eski.close()
                except sqlite3.Error:
                    pass
        return _Baglanti(_BAG["con"])


def _liste(v):
    return [x for x in (v or "").split("|") if x.strip()]


def kosullar(p):
    """İstek parametreleri → (FROM/JOIN, WHERE, parametreler, fts_var)"""
    where, args = ["k.metin_durumu='tamam'"], []
    q = (p.get("q") or "").strip()
    fts = ck.fts_sorgusu(q)
    veya = [ck.fts_sorgusu(w) for w in re.findall(r'"[^"]+"|\S+', p.get("veya") or "")]
    veya = [v for v in veya if v and not v.startswith("NOT")]
    if veya:
        v = "(" + " OR ".join(veya) + ")"
        fts = f"({fts}) AND {v}" if fts else v
    join = ""
    if fts:
        join = " JOIN kararlar_fts ON kararlar_fts.rowid=k.id AND kararlar_fts MATCH ?"
        args.append(fts)
    if p.get("y1"):
        where.append("k.yil>=?"); args.append(int(p["y1"]))
    if p.get("y2"):
        where.append("k.yil<=?"); args.append(int(p["y2"]))
    d = _liste(p.get("daire"))
    if d:
        where.append("k.daire IN (%s)" % ",".join("?" * len(d))); args += d
    s = _liste(p.get("sonuc"))
    if s:
        where.append("k.sonuc IN (%s)" % ",".join("?" * len(s))); args += s
    for konu in _liste(p.get("konu")):
        js = json.dumps(konu, ensure_ascii=False)
        where.append("(k.konu_etiketleri LIKE ? OR k.sorgu_etiketleri LIKE ?)")
        args += [f"%{js}%", f"%{js}%"]
    for m in re.split(r"[,\s;]+", p.get("madde") or ""):
        m = m.strip()
        if not m:
            continue
        if "/" in m:
            where.append("k.kanun_maddeleri LIKE ?"); args.append(f'%"{m}"%')
        else:
            where.append("(k.kanun_maddeleri LIKE ? OR k.kanun_maddeleri LIKE ?)")
            args += [f'%"{m}/%', f'%"{m}"%']
    if p.get("t1"):
        where.append("k.karar_tarihi>=?"); args.append(p["t1"])
    if p.get("t2"):
        where.append("k.karar_tarihi<=?"); args.append(p["t2"])
    o = _liste(p.get("oy"))
    if o:
        where.append("k.oy IN (%s)" % ",".join("?" * len(o))); args += o
    if p.get("baglayici") == "1":
        where.append("k.sonuc IN ('İçtihadı Birleştirme Kararı','Aykırılık Giderme (Bağlayıcı)')")
    if p.get("kesin") == "1":
        where.append("k.kesinlik='Kesin'")
    if p.get("gumruk") == "1":
        where.append("k.gumruk_skoru>=2")
    if p.get("esas"):
        where.append("(k.esas_no LIKE ? OR k.karar_no LIKE ?)"); args += [f"%{p['esas']}%"] * 2
    return join, " AND ".join(where), args, bool(fts)


def parca(metin, mnorm, terimler, uzunluk=320):
    """Arama terimlerinin geçtiği yerden vurgulu kısa alıntı (HTML)."""
    poz = None
    for t in terimler:
        i = mnorm.find(t)
        if i != -1 and (poz is None or i < poz):
            poz = i
    if poz is None:
        bas = 0
        for key in ("dava konusu istem", "istemin konusu"):
            j = mnorm.find(key)
            if j != -1:
                bas = j
                break
    else:
        bas = max(0, poz - uzunluk // 3)
    son = min(len(metin), bas + uzunluk)
    alinti, nalinti = metin[bas:son], mnorm[bas:son]
    isaret = [False] * len(alinti)
    for t in terimler:
        if not t:
            continue
        for m in re.finditer(re.escape(t), nalinti):
            for k in range(m.start(), m.end()):
                isaret[k] = True
    out, acik = [], False
    for ch, f in zip(alinti, isaret):
        if f and not acik:
            out.append("<mark>"); acik = True
        if not f and acik:
            out.append("</mark>"); acik = False
        out.append(html.escape(ch))
    if acik:
        out.append("</mark>")
    s = "".join(out).replace("\n", " ")
    return ("…" if bas > 0 else "") + s + ("…" if son < len(metin) else "")


SIRALAMA = {
    "yeni": "k.karar_tarihi DESC",
    "eski": "k.karar_tarihi ASC",
    "daire": "k.daire, k.karar_tarihi DESC",
}


def ara(p):
    con = baglan()
    join, where, args, fts = kosullar(p)
    sira = p.get("sira") or ("alaka" if fts else "yeni")
    order = "bm25(kararlar_fts)" if (sira == "alaka" and fts) else SIRALAMA.get(sira, SIRALAMA["yeni"])
    sayfa = max(1, int(p.get("s") or 1))
    n = min(200, int(p.get("n") or 40))
    base = f"FROM kararlar k{join} WHERE {where}"
    try:   # toplam ve yıl dağılımı tek geçişte (FTS sorgusu bir kez çalışır)
        yil_dag = [list(x) for x in con.execute(f"SELECT k.yil, count(*) {base} GROUP BY 1 ORDER BY 1", args)]
    except sqlite3.OperationalError as e:
        return {"hata": f"Sorgu anlaşılamadı: {e}"}
    toplam = sum(x[1] for x in yil_dag)
    rows = con.execute(
        f"SELECT k.id,k.daire,k.esas_no,k.karar_no,k.karar_tarihi,k.sonuc,k.kesinlik,k.oy,k.konu_etiketleri,"
        f"k.sorgu_etiketleri,k.kanun_maddeleri,k.metin {base} ORDER BY {order} "
        f"LIMIT ? OFFSET ?", args + [n, (sayfa - 1) * n]).fetchall() if toplam else []
    terimler = ck.vurgu_terimleri(p.get("q")) + ck.vurgu_terimleri(p.get("veya"))
    out = []
    for r in rows:
        out.append({
            "id": r["id"], "daire": r["daire"], "esas_no": r["esas_no"], "karar_no": r["karar_no"],
            "karar_tarihi": r["karar_tarihi"], "sonuc": r["sonuc"], "kesinlik": r["kesinlik"], "oy": r["oy"],
            "konu": json.loads(r["konu_etiketleri"] or "[]"),
            "sorgu": json.loads(r["sorgu_etiketleri"] or "[]"),
            "maddeler": json.loads(r["kanun_maddeleri"] or "[]")[:12],
            "parca": parca(r["metin"] or "", ck.norm(r["metin"] or ""), terimler),
        })
    con.close()
    return {"toplam": toplam, "sayfa": sayfa, "n": n, "sonuclar": out, "dagilim": {"yil": yil_dag},
            "terimler": terimler}


def karar(i):
    con = baglan()
    r = con.execute("SELECT * FROM kararlar WHERE id=?", (int(i),)).fetchone()
    con.close()
    if not r:
        return {"hata": "bulunamadı"}
    d = dict(r)
    d.pop("metin_norm", None)
    for k in ("kanun_maddeleri", "konu_etiketleri", "sorgu_etiketleri"):
        d[k] = json.loads(d[k] or "[]")
    d["madde_adlari"] = {m: ck.KANUN_ADLARI.get(m.split("/")[0], "") for m in d["kanun_maddeleri"]}
    return d


def _son_guncelleme():
    try:
        with open(os.path.join(os.path.dirname(DB), "son_guncelleme.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


_META = {"imza": None, "veri": None}


def meta():
    con = baglan()
    imza = (_BAG["imza"], _son_guncelleme())
    if _META["imza"] == imza:                      # tüm tabloyu taramak yavaş; dosya değişmedikçe önbellekten
        return _META["veri"]
    q = lambda s: [list(x) for x in con.execute(s).fetchall()]  # noqa: E731
    w = "WHERE metin_durumu='tamam'"
    maddeler = {}
    for (js,) in con.execute(f"SELECT kanun_maddeleri FROM kararlar {w}"):
        for m in json.loads(js or "[]"):
            maddeler[m] = maddeler.get(m, 0) + 1
    konular = {}
    for (a, b) in con.execute(f"SELECT konu_etiketleri, sorgu_etiketleri FROM kararlar {w}"):
        for t in set(json.loads(a or "[]")) | set(json.loads(b or "[]")):
            konular[t] = konular.get(t, 0) + 1
    res = {
        "toplam": con.execute(f"SELECT count(*) FROM kararlar {w}").fetchone()[0],
        "bekleyen": con.execute("SELECT count(*) FROM kararlar WHERE metin_durumu!='tamam'").fetchone()[0],
        "daireler": q(f"SELECT daire, count(*) FROM kararlar {w} GROUP BY 1 ORDER BY 2 DESC"),
        "sonuclar": q(f"SELECT sonuc, count(*) FROM kararlar {w} GROUP BY 1 ORDER BY 2 DESC"),
        "yillar": q(f"SELECT min(yil), max(yil) FROM kararlar {w}")[0],
        "konular": sorted(konular.items(), key=lambda x: -x[1]),
        "maddeler": sorted(maddeler.items(), key=lambda x: -x[1])[:40],
        "madde_adlari": ck.KANUN_ADLARI,
        "son_guncelleme": _son_guncelleme(),
        "oylar": q(f"SELECT oy, count(*) FROM kararlar {w} AND oy<>'' GROUP BY 1 ORDER BY 2 DESC"),
        "baglayici": con.execute(f"SELECT count(*) FROM kararlar {w} AND sonuc IN "
                                 "('İçtihadı Birleştirme Kararı','Aykırılık Giderme (Bağlayıcı)')").fetchone()[0],
        "son_kararlar": [dict(id=r[0], daire=r[1], esas_no=r[2], karar_no=r[3], karar_tarihi=r[4], sonuc=r[5],
                              konu=json.loads(r[6] or "[]")) for r in con.execute(
            f"SELECT id,daire,esas_no,karar_no,karar_tarihi,sonuc,konu_etiketleri FROM kararlar {w} "
            "AND gumruk_skoru>=2 ORDER BY karar_tarihi DESC LIMIT 8")],
        "bu_yil": con.execute(f"SELECT count(*) FROM kararlar {w} AND yil=(SELECT max(yil) FROM kararlar {w})").fetchone()[0],
    }
    con.close()
    _META["imza"], _META["veri"] = imza, res
    return res


def disa_csv(p):
    con = baglan()
    join, where, args, fts = kosullar(p)
    rows = con.execute(
        f"SELECT k.daire,k.esas_no,k.karar_no,k.karar_tarihi,k.sonuc,k.kesinlik,k.oy,k.kanun_maddeleri,"
        f"k.konu_etiketleri,k.sorgu_etiketleri,k.ozet FROM kararlar k{join} WHERE {where} "
        f"ORDER BY k.karar_tarihi DESC LIMIT 20000", args).fetchall()
    con.close()
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Daire", "Esas No", "Karar No", "Karar Tarihi", "Sonuç", "Kesinlik", "Oy", "Kanun Maddeleri",
                "Konu Etiketleri", "Sorgu Grupları", "Özet"])
    for r in rows:
        w.writerow([r[0], r[1], r[2], r[3], r[4], r[5], r[6],
                    ", ".join(json.loads(r[7] or "[]")), ", ".join(json.loads(r[8] or "[]")),
                    ", ".join(json.loads(r[9] or "[]")), r[10]])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def paket(ids):
    """Seçili kararları Gümrük İçtihat Analiz Asistanı'na yüklenecek tek .md dosyada toplar."""
    con = baglan()
    parts = ["# Gümrük İçtihat Analiz Paketi\n",
             f"Karar sayısı: {len(ids)}\n\n"
             "> Bu dosyayı Claude'a yükleyip 'Gümrük İçtihat Analiz Asistanı' ile künye tablosu, "
             "bozma/onama karşılaştırması, emsal tablosu ve dilekçe argümanı isteyebilirsiniz.\n"]
    for n, i in enumerate(ids, 1):
        r = con.execute("SELECT * FROM kararlar WHERE id=?", (int(i),)).fetchone()
        if not r:
            continue
        parts.append(
            f"\n---\n\n## [{n}] Danıştay {r['daire']} — E. {r['esas_no']}, K. {r['karar_no']}, "
            f"T. {ck_tarih(r['karar_tarihi'])}\n\n"
            f"- **Sonuç (otomatik):** {r['sonuc']}  |  **Kesinlik:** {r['kesinlik']}  |  **Oy:** {r['oy']}\n"
            f"- **Kanun maddeleri (otomatik):** {', '.join(json.loads(r['kanun_maddeleri'] or '[]'))}\n"
            f"- **Konu etiketleri:** {', '.join(json.loads(r['konu_etiketleri'] or '[]'))}\n"
            f"- **Belge kimliği:** {r['belge_id']}\n\n### Karar metni\n\n{r['metin']}\n")
    con.close()
    return "".join(parts).encode("utf-8")


def ck_tarih(iso):
    try:
        y, m, d = iso.split("-")
        return f"{d}.{m}.{y}"
    except Exception:
        return iso or ""


# ---------------------------------------------------------------------------
# iPhone / ağ erişimi
# ---------------------------------------------------------------------------
ANAHTAR_DOSYA = os.path.join(KLASOR, "erisim_anahtari.txt")
AG_ACIK = False
BULUT = bool(os.environ.get("ERISIM_ANAHTARI"))   # Hugging Face Space'te çalışıyor
DURUM_FN = None                                   # bulut modunda durum/günlük bilgisi veren fonksiyon
HAZIR_FN = None                                   # bulut modunda: veritabanı indirildi mi?


def anahtar():
    """Telefon adresine gömülen gizli erişim anahtarı (ilk kullanımda üretilir)."""
    if os.environ.get("ERISIM_ANAHTARI"):
        return os.environ["ERISIM_ANAHTARI"].strip()
    if os.path.exists(ANAHTAR_DOSYA):
        k = open(ANAHTAR_DOSYA, encoding="utf-8").read().strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{16,}", k):
            return k
    k = secrets.token_urlsafe(18)
    with open(ANAHTAR_DOSYA, "w", encoding="utf-8") as f:
        f.write(k)
    return k


def ag_adresleri():
    """[('Ev ağı (Wi-Fi)', '192.168.1.20'), ('Tailscale', '100.x.y.z'), ...]"""
    ipler = set()
    try:
        s_ = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s_.connect(("10.255.255.255", 1))          # paket gönderilmez; yalnız yerel IP belirlenir
        ipler.add(s_.getsockname()[0])
        s_.close()
    except OSError:
        pass
    try:
        for bilgi in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ipler.add(bilgi[4][0])
    except OSError:
        pass
    out = []
    for ip in sorted(ipler):
        a = ipaddress.ip_address(ip)
        if a.is_loopback or a.is_link_local:
            continue
        if a in ipaddress.ip_network("100.64.0.0/10"):
            out.append(("Tailscale (evin dışından erişim)", ip))
        elif a.is_private:
            out.append(("Ev ağı (aynı Wi-Fi)", ip))
    return out


def paket_html(ids):
    """Seçili kararları telefonda internetsiz okunacak tek, kendi kendine yeten HTML dosyası."""
    con = baglan()
    rows = [con.execute("SELECT * FROM kararlar WHERE id=?", (int(i),)).fetchone() for i in ids]
    con.close()
    rows = [r for r in rows if r]
    toc, govde = [], []
    for n, r in enumerate(rows, 1):
        atif = f"Danıştay {r['daire']}, E. {r['esas_no']}, K. {r['karar_no']}, T. {ck_tarih(r['karar_tarihi'])}"
        toc.append(f'<li><a href="#k{n}">{html.escape(atif)}</a> <span class="s">{html.escape(r["sonuc"] or "")}</span></li>')
        govde.append(
            f'<section id="k{n}"><h2>{html.escape(atif)}</h2>'
            f'<p class="m">{html.escape(r["sonuc"] or "")} · {html.escape(r["kesinlik"] or "")} · '
            f'{html.escape(", ".join(json.loads(r["kanun_maddeleri"] or "[]"))[:300])}</p>'
            f'<div class="t">{html.escape(r["metin"] or "")}</div><p><a href="#ust">↑ İçindekiler</a></p></section>')
    sayfa = f"""<!DOCTYPE html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Gümrük İçtihat — {len(rows)} karar</title>
<style>body{{margin:0;font:17px/1.6 Georgia,serif;color:#1d2430;background:#faf8f3}}
header{{background:#143d59;color:#fff;padding:18px 16px;font:600 18px -apple-system,sans-serif}}
main{{padding:0 16px 40px;max-width:820px;margin:auto}}li{{margin:8px 0}}a{{color:#1f6f8b}}
h2{{font-size:18px;color:#143d59;border-top:2px solid #e3dfd6;padding-top:18px}}
.m{{font:13px -apple-system,sans-serif;color:#6b7280}}.s{{font:12px -apple-system,sans-serif;color:#a16207}}
.t{{white-space:pre-wrap}}</style></head><body><header id="ust">Gümrük İçtihat · {len(rows)} karar</header>
<main><ol>{''.join(toc)}</ol>{''.join(govde)}</main></body></html>"""
    return sayfa.encode("utf-8")


def manifest(taban):
    return {
        "name": "Gümrük İçtihat", "short_name": "Gümrük İçtihat",
        "description": "Danıştay gümrük ve dış ticaret kararları",
        "start_url": taban, "scope": taban, "display": "standalone",
        "background_color": "#143d59", "theme_color": "#143d59", "lang": "tr",
        "icons": [{"src": taban + "ikon-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": taban + "ikon-512.png", "sizes": "512x512", "type": "image/png"}],
    }


def baglan_sayfasi(port):
    k = anahtar()
    adresler = ag_adresleri()
    kartlar = "".join(
        f'<div class="kart"><h3>{html.escape(ad)}</h3><div class="qr" data-url="http://{ip}:{port}/u/{k}/"></div>'
        f'<code>http://{ip}:{port}/u/{k}/</code></div>' for ad, ip in adresler) or \
        "<p>Ağ adresi bulunamadı. Bilgisayar Wi-Fi'ye bağlı mı?</p>"
    uyari = "" if AG_ACIK else ('<p class="uy">Sunucu şu an yalnız bu bilgisayara açık. Telefon erişimi için '
                                '<b>9_TELEFON_ERISIMI_KUR.bat</b> dosyasını çalıştırın.</p>')
    return f"""<!DOCTYPE html><html lang="tr"><head><meta charset="utf-8"><title>iPhone'u bağla</title>
<style>body{{font:15px/1.5 "Segoe UI",sans-serif;background:#f4f2ed;color:#1d2430;margin:0}}
header{{background:#143d59;color:#fff;padding:16px 24px;font:600 18px Georgia,serif}}main{{padding:20px 24px;max-width:980px}}
.kartlar{{display:flex;gap:24px;flex-wrap:wrap}}.kart{{background:#fff;border:1px solid #e3dfd6;border-radius:12px;padding:16px}}
.kart h3{{margin:0 0 8px;font-size:14px;color:#143d59}}code{{font-size:12px;word-break:break-all;display:block;max-width:300px;margin-top:8px}}
ol li{{margin:6px 0}}.uy{{background:#fff4d6;border:1px solid #f0d58a;padding:10px;border-radius:8px}}</style></head>
<body><header>Gümrük İçtihat · iPhone'u bağla</header><main>{uyari}
<ol><li>iPhone'da <b>Kamera</b>'yı açıp aşağıdaki QR koduna tutun ve çıkan bağlantıya dokunun (Safari'de açılmalı).</li>
<li>Safari'de alttaki <b>Paylaş</b> düğmesine (kare + yukarı ok) dokunun → <b>Ana Ekrana Ekle</b> → <b>Ekle</b>.</li>
<li>Artık ana ekrandaki <b>Gümrük İçtihat</b> simgesi uygulama gibi tam ekran açılır.</li></ol>
<p>Evde, aynı Wi-Fi'deyken soldaki kodu kullanın. Evin dışından erişim için bilgisayara ve iPhone'a
<b>Tailscale</b> kurulursa burada ikinci bir kod belirir; onu da ayrıca ana ekrana ekleyebilirsiniz.</p>
<div class="kartlar">{kartlar}</div>
<p style="color:#6b7280;margin-top:18px">Adres gizli bir erişim anahtarı içerir; yalnız kendi cihazlarınızda kullanın.
Anahtarı değiştirmek için klasördeki <code style="display:inline">erisim_anahtari.txt</code> dosyasını silip sunucuyu yeniden başlatın.</p>
</main><script src="/qr.js"></script><script>
document.querySelectorAll(".qr").forEach(d=>{{const q=qrcode(0,"M");q.addData(d.dataset.url);q.make();d.innerHTML=q.createSvgTag({{cellSize:5,margin:2}})}});
</script></body></html>"""


STATIK = {"/ikon-180.png": "image/png", "/ikon-192.png": "image/png", "/ikon-512.png": "image/png",
          "/qr.js": "application/javascript; charset=utf-8"}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _gonder(self, body, tip="application/json; charset=utf-8", ek=None, kod=200):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(kod)
        self.send_header("Content-Type", tip)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (ek or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _yerel(self):
        if BULUT:                                  # bulutta herkes anahtar göstermeli
            return False
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            return False

    def _yol(self, yol):
        """Erişim denetimi → (iç yol, taban) ya da None (yanıt gönderildi)."""
        # Erişim: bu bilgisayardan serbest; başka cihazdan yalnız /u/<anahtar>/ altından
        onek = f"/u/{anahtar()}"
        if yol == onek:
            self.send_response(301)
            self.send_header("Location", onek + "/")
            self.end_headers()
            return None
        if yol.startswith(onek + "/"):
            return yol[len(onek):], onek + "/"
        if self._yerel():
            return yol, "/"
        self._gonder("<h3>Erişim anahtarı gerekli.</h3><p>Bilgisayardaki bağlantı sayfasındaki QR kodunu kullanın.</p>",
                     "text/html; charset=utf-8", kod=403)
        return None

    def do_POST(self):
        u = urlparse(self.path)
        r = self._yol(u.path)
        if r is None:
            return
        yol, _ = r
        if HAZIR_FN and not HAZIR_FN():
            return self._gonder({"hata": "Veritabanı hazırlanıyor, birkaç saniye sonra yeniden deneyin."}, kod=503)
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 2_000_000)
            veri = json.loads(self.rfile.read(n) or b"{}")
            if yol == "/api/mutalaa":
                con = baglan()
                try:
                    return self._gonder(mt.uret(con, veri))
                finally:
                    con.close()
            self.send_error(404)
        except Exception as e:  # noqa: BLE001
            self._gonder({"hata": str(e)})

    def do_GET(self):
        u = urlparse(self.path)
        yol = u.path
        p = {k: v[-1] for k, v in parse_qs(u.query).items()}
        if yol == "/saglik":                       # platform sağlık kontrolü (anahtarsız)
            return self._gonder("ok", "text/plain; charset=utf-8")
        r = self._yol(yol)
        if r is None:
            return
        yol, taban = r
        if HAZIR_FN and not HAZIR_FN() and not yol.endswith(".png") and yol not in ("/qr.js", "/manifest.webmanifest"):
            if yol.startswith("/api/"):
                return self._gonder({"hata": "Veritabanı hazırlanıyor, birkaç saniye sonra yeniden deneyin."}, kod=503)
            return self._gonder('<!DOCTYPE html><meta charset="utf-8"><meta http-equiv="refresh" content="5">'
                                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                                '<body style="font:17px -apple-system,sans-serif;background:#143d59;color:#fff;'
                                'display:flex;align-items:center;justify-content:center;height:90vh;text-align:center">'
                                '<div>⚖️<br><b>Gümrük İçtihat</b><br>Uyanıyor, veritabanı hazırlanıyor…<br>'
                                '<small>(sayfa kendiliğinden yenilenir)</small></div>',
                                "text/html; charset=utf-8", kod=503)
        try:
            if yol in ("/", "/index.html"):
                with open(os.path.join(KLASOR, "arayuz.html"), "rb") as f:
                    return self._gonder(f.read(), "text/html; charset=utf-8")
            if yol == "/manifest.webmanifest":
                return self._gonder(manifest(taban), "application/manifest+json; charset=utf-8")
            if yol in STATIK:
                fp = os.path.join(KLASOR, "mobil", yol.lstrip("/"))
                if os.path.exists(fp):
                    with open(fp, "rb") as f:
                        return self._gonder(f.read(), STATIK[yol], {"Cache-Control": "max-age=86400"})
            if yol == "/baglan" and self._yerel():
                return self._gonder(baglan_sayfasi(self.server.server_address[1]), "text/html; charset=utf-8")
            if yol == "/api/durum" and DURUM_FN:
                return self._gonder(DURUM_FN())
            if yol == "/api/meta":
                return self._gonder(meta())
            if yol == "/api/ara":
                return self._gonder(ara(p))
            if yol == "/api/aday":
                con = baglan()
                try:
                    return self._gonder(mt.adaylar(con, sys.modules[__name__], p))
                finally:
                    con.close()
            if yol == "/api/karar":
                return self._gonder(karar(p.get("id", 0)))
            if yol == "/api/csv":
                return self._gonder(disa_csv(p), "text/csv; charset=utf-8",
                                    {"Content-Disposition": "attachment; filename=gumruk_ictihat_sonuclar.csv"})
            if yol == "/api/paket":
                ids = [x for x in (p.get("ids") or "").split(",") if x.isdigit()][:150]
                if p.get("tur") == "html":
                    return self._gonder(paket_html(ids), "text/html; charset=utf-8",
                                        {"Content-Disposition": "attachment; filename=gumruk_ictihat_kararlar.html"})
                ad = quote("gumruk_ictihat_analiz_paketi.md")
                return self._gonder(paket(ids), "text/markdown; charset=utf-8",
                                    {"Content-Disposition": f"attachment; filename={ad}"})
            self.send_error(404)
        except Exception as e:  # arayüzde göster
            self._gonder({"hata": str(e)})


def calisiyor_mu(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def main():
    global DB, AG_ACIK
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--ag", action="store_true", help="ev ağına aç (iPhone erişimi)")
    ap.add_argument("--baglan", action="store_true", help="telefon bağlantı sayfasını aç")
    ap.add_argument("--tarayici-acma", action="store_true")
    a = ap.parse_args()
    DB = a.db
    AG_ACIK = a.ag
    sayfa = "baglan" if a.baglan else ""
    url = f"http://127.0.0.1:{a.port}/{sayfa}"
    if calisiyor_mu(a.port):                       # arka planda zaten çalışıyor
        print("Sunucu zaten çalışıyor:", url)
        if not a.tarayici_acma:
            webbrowser.open(url)
        return
    if not os.path.exists(DB):
        print("Veritabanı bulunamadı:", DB)
        print("Önce: python danistay_topla.py hepsi   (ya da ice-aktar KLASOR)")
        ck.db_ac(DB).close()
    anahtar()
    srv = ThreadingHTTPServer(("0.0.0.0" if a.ag else "127.0.0.1", a.port), H)
    print(f"Gümrük İçtihat arayüzü çalışıyor: {url}" + ("  (ev ağına açık)" if a.ag else "") + "   (kapatmak için Ctrl+C)")
    if not a.tarayici_acma:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
