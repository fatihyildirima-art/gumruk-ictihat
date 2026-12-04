# -*- coding: utf-8 -*-
"""
Danıştay Gümrük İçtihat Toplayıcı
---------------------------------
karararama.danistay.gov.tr arayüzünün kullandığı servisi (bedesten.adalet.gov.tr/emsal-karar)
arama_matrisi.json'daki konu × daire × tarih matrisiyle sistemli tarar, karar metinlerini indirir,
ayrıştırıp SQLite FTS5 veritabanına (gumruk_ictihat.db) yazar.

Komutlar:
  python danistay_topla.py test                 # tek sorgu ile bağlantı testi
  python danistay_topla.py tara                 # 1. aşama: künyeleri topla (arama matrisi)
  python danistay_topla.py metin                # 2. aşama: karar metinlerini indir + ayrıştır
  python danistay_topla.py hepsi                # tara + metin
  python danistay_topla.py durum                # veritabanı özeti
  python danistay_topla.py ice-aktar KLASOR     # PDF/DOCX/TXT/HTML kararları içe aktar
  python danistay_topla.py yeniden-ayristir     # etiket/sonuç kurallarını tüm kayıtlara yeniden uygula

Seçenekler: --db DOSYA  --grup "Menşe"  --daire "7. Daire"  --bekleme 0.8  --paralel 2  --ham-kaydet
Kesildiğinde (Ctrl+C) yeniden çalıştırın: tamamlanan pencereler ve metinler atlanır.
"""
import argparse
import http.client
import http.cookiejar
import socket
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cekirdek as ck  # noqa: E402

ARAYUZ = "https://karararama.danistay.gov.tr/"
SERVIS = "https://bedesten.adalet.gov.tr/emsal-karar/"
SAYFA_SINIRI = 100          # sitenin tek sorguda döndürdüğü azami kayıt
ACIK_GUN = 730              # son 2 yıl her güncellemede yeniden taranır (Danıştay kararları aylarca gecikmeyle yayımlıyor)
KLASOR = os.path.dirname(os.path.abspath(__file__))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


# ---------------------------------------------------------------------------
socket.setdefaulttimeout(60)


class Istemci:
    def __init__(self, bekleme=2.0):
        self.bekleme = bekleme
        self.cj = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        self.kilit = threading.Lock()
        self.son = 0.0
        self.istek = 0
        try:
            self.op.open(urllib.request.Request(ARAYUZ, headers=self._h(json_=False)), timeout=30).read()
        except Exception as e:
            print("  (uyarı) karşılama sayfası açılamadı:", e)

    def yenile(self):
        """Takılan bağlantıdan sonra temiz bir oturum aç."""
        self.cj = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))

    @staticmethod
    def _h(json_=True):
        h = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/130.0 Safari/537.36 GumrukIctihatArastirma/1.0",
            "Accept-Language": "tr-TR,tr;q=0.9",
            "Origin": "https://karararama.danistay.gov.tr",
            "Referer": ARAYUZ,
        }
        if json_:
            h.update({"Accept": "application/json", "Content-Type": "application/json", "AdaletCurrentPath": "/"})
        return h

    def _nazik_bekle(self):
        with self.kilit:
            fark = time.time() - self.son
            gerek = self.bekleme * (0.8 + 0.4 * random.random())
            if fark < gerek:
                time.sleep(gerek - fark)
            self.son = time.time()
            self.istek += 1

    def post(self, yol, veri, deneme=5):
        govde = json.dumps({"data": veri}, ensure_ascii=False).encode("utf-8")
        for i in range(deneme):
            self._nazik_bekle()
            try:
                req = urllib.request.Request(SERVIS + yol, data=govde, headers=self._h(), method="POST")
                with self.op.open(req, timeout=60) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 429:              # sunucu yavaşla diyor: kalıcı olarak yavaşla
                    with self.kilit:
                        self.bekleme = min(10.0, self.bekleme * 1.5)
                    bekle = min(300, 30 * (2 ** i))
                    print(f"  HTTP 429 — {bekle} sn bekleniyor, istek aralığı {self.bekleme:.1f} sn'ye çıkarıldı…",
                          flush=True)
                    time.sleep(bekle)
                    continue
                if e.code in (500, 502, 503, 504):
                    bekle = min(120, (2 ** i) * 5)
                    print(f"  HTTP {e.code} — {bekle} sn bekleniyor…")
                    time.sleep(bekle)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError,
                    http.client.HTTPException) as e:
                bekle = min(120, (2 ** i) * 5)
                print(f"  Bağlantı hatası ({e}) — {bekle} sn sonra tekrar…")
                time.sleep(bekle)
        raise RuntimeError(f"{yol}: {deneme} denemede yanıt alınamadı")


def _utc(d: date, gun_sonu=False) -> str:
    """Türkiye saatiyle gün başı/sonu → sitenin gönderdiği UTC biçimi."""
    dt = datetime(d.year, d.month, d.day) - timedelta(hours=3)
    if gun_sonu:
        dt += timedelta(days=1) - timedelta(milliseconds=1)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


class ParametreHatasi(Exception):
    pass


def _temizle(k: str) -> str:
    """Servis yalnız harf/rakam kabul ediyor: '234. maddesi' → '234 maddesi', 'EUR.1' → 'EUR 1'."""
    import re
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]|_", " ", k)).strip()


def _ifade(k: str, tirnak: bool) -> str:
    k = _temizle(k)
    return f'"{k}"' if (tirnak and " " in k) else k


def arama(ist, daire, kelimeler, d1, d2, yon="DESC", tirnak=True):
    veri = {
        "itemTypeList": ["DANISTAYKARAR"],
        "birimAdiList": [daire] if daire else [],
        "esasNoYil": "", "esasNoSiraStart": "", "esasNoSiraEnd": "",
        "kararNoYil": "", "kararNoSiraStart": "", "kararNoSiraEnd": "",
        "kararTarihiStart": _utc(d1), "kararTarihiEnd": _utc(d2, True),
        "sortFieldKod": 0, "sortDirection": yon, "pageSize": SAYFA_SINIRI,
        "andKelimeler": [_ifade(k, tirnak) for k in kelimeler], "orKelimeler": [], "notKelimeler": [],
    }
    j = ist.post("getEmsalKarar", veri)
    data = j.get("data") if isinstance(j, dict) else None
    if data is None and "VALIDATION" in json.dumps(j):
        raise ParametreHatasi(((j.get("metadata") or {}).get("FMU") or "parametre hatası")[:160])
    if data is None:
        raise RuntimeError("Beklenmeyen yanıt: " + json.dumps(j, ensure_ascii=False)[:400])
    return data.get("emsalKararList") or []


def _meta(x):
    t = x.get("kararTarihiStr") or ""
    try:
        iso = datetime.strptime(t, "%d.%m.%Y").strftime("%Y-%m-%d")
    except ValueError:
        iso = (x.get("kararTarihi") or "")[:10]
    return {"daire": x.get("birimAdi"), "esas_no": x.get("esasNo"), "karar_no": x.get("kararNo"),
            "karar_tarihi": iso}


# ---------------------------------------------------------------------------
class Tarayici:
    def __init__(self, con, ist, tirnak=True):
        self.con, self.ist, self.tirnak = con, ist, tirnak
        self.yeni = 0
        self.uyari = []

    def _anahtar(self, etiket, daire, kel, d1, d2):
        return f"{etiket}|{daire}|{'+'.join(kel)}|{d1}|{d2}"

    def pencere(self, etiket, daire, kel, d1: date, d2: date, derinlik=0):
        anahtar = self._anahtar(etiket, daire, kel, d1, d2)
        if self.con.execute("SELECT 1 FROM tarama_kaydi WHERE anahtar=?", (anahtar,)).fetchone():
            return
        sonuc = arama(self.ist, daire, kel, d1, d2, tirnak=self.tirnak)
        if len(sonuc) >= SAYFA_SINIRI:
            if d1 < d2:                     # 100 sınırı → pencereyi ikiye böl
                orta = d1 + (d2 - d1) // 2
                self.pencere(etiket, daire, kel, d1, orta, derinlik + 1)
                self.pencere(etiket, daire, kel, orta + timedelta(days=1), d2, derinlik + 1)
                self._kaydet(anahtar, -1, d2)
                return
            # tek günde 100+ karar: ters sıralamayla ikinci 100'ü de al
            ters = arama(self.ist, daire, kel, d1, d2, yon="ASC", tirnak=self.tirnak)
            idler = {x["documentId"] for x in sonuc}
            sonuc += [x for x in ters if x["documentId"] not in idler]
            if len(sonuc) >= 2 * SAYFA_SINIRI:
                self.uyari.append(f"{d1} {daire} {kel}: tek günde 200+ karar, bir kısmı eksik olabilir")
        for x in sonuc:
            if ck.meta_ekle(self.con, str(x["documentId"]), _meta(x), etiket):
                self.yeni += 1
        self._kaydet(anahtar, len(sonuc), d2)
        self.con.commit()

    def _kaydet(self, anahtar, n, d2):
        # son ACIK_GUN gün açık kalsın: gecikmeyle yayımlanan kararlar da gelsin
        if d2 < date.today() - timedelta(days=ACIK_GUN):
            self.con.execute("INSERT OR REPLACE INTO tarama_kaydi(anahtar,bulunan) VALUES(?,?)", (anahtar, n))


def eski_kaydi_ac(con):
    """Bitişi son ACIK_GUN gün içinde kalan pencerelerin 'tamamlandı' kaydını sil → yeniden taransınlar."""
    sinir = (date.today() - timedelta(days=ACIK_GUN)).isoformat()
    sil = [a for (a,) in con.execute("SELECT anahtar FROM tarama_kaydi") if a[-10:] >= sinir]
    con.executemany("DELETE FROM tarama_kaydi WHERE anahtar=?", [(a,) for a in sil])
    con.commit()
    return len(sil)


def tara(con, ist, matris, grup_filtre=None, daire_filtre=None, tirnak=True):
    acilan = eski_kaydi_ac(con)
    if acilan:
        print(f"Son {ACIK_GUN // 365} yılın {acilan} sorgu penceresi yeniden taranacak.", flush=True)
    t1 = date.fromisoformat(matris.get("tarih_baslangic", "2010-01-01"))
    t2 = date.fromisoformat(matris.get("tarih_bitis", "2026-12-31"))
    t2 = min(t2, date.today())
    tr = Tarayici(con, ist, tirnak)
    gruplar = matris["gruplar"]
    if grup_filtre:
        gruplar = [g for g in gruplar if ck.norm(grup_filtre) in ck.norm(g["etiket"])]
    toplam_sorgu = sum(len(g["sorgular"]) * len(g.get("daireler") or matris["varsayilan_daireler"]) for g in gruplar)
    sayac = 0
    bas = time.time()
    for g in gruplar:
        daireler = g.get("daireler") or matris["varsayilan_daireler"]
        if daire_filtre:
            daireler = [d for d in daireler if ck.norm(daire_filtre) == ck.norm(d)]
        for kel in g["sorgular"]:
            for daire in daireler:
                sayac += 1
                onceki = tr.yeni
                print(f"[{sayac}/{toplam_sorgu}] {g['etiket']} | {daire} | {' + '.join(kel)}", flush=True)
                for yil in range(t1.year, t2.year + 1):     # yıl yıl başla, gerekirse böl
                    a = max(t1, date(yil, 1, 1))
                    b = min(t2, date(yil, 12, 31))
                    try:
                        tr.pencere(g["etiket"], daire, kel, a, b)
                    except KeyboardInterrupt:
                        con.commit()
                        raise
                    except ParametreHatasi as e:
                        print(f"    Sorgu servisçe reddedildi, atlanıyor: {e}")
                        break
                    except Exception as e:
                        print(f"    {yil}: HATA {e}")
                print(f"    → yeni karar: {tr.yeni - onceki}   (toplam yeni: {tr.yeni}, istek: {ist.istek}, "
                      f"{int(time.time() - bas)} sn)", flush=True)
    for u in tr.uyari:
        print("UYARI:", u)
    return tr.yeni


# ---------------------------------------------------------------------------
def _zaman_sinirli(fn, args, sure):
    """fn(*args) çalıştırır; 'sure' saniyede bitmezse TimeoutError (takılan istek tüm işi durdurmasın)."""
    kutu = {}

    def is_():
        try:
            kutu["ok"] = fn(*args)
        except BaseException as e:  # noqa: BLE001
            kutu["err"] = e
    t = threading.Thread(target=is_, daemon=True)
    t.start()
    t.join(sure)
    if t.is_alive():
        raise TimeoutError(f"{sure} sn içinde yanıt gelmedi")
    if "err" in kutu:
        raise kutu["err"]
    return kutu["ok"]


def metinleri_indir(con, ist, paralel=1, ham_kaydet=False, limit=None):
    bekleyen = [r[0] for r in con.execute(
        "SELECT belge_id FROM kararlar WHERE kaynak='danistay' AND metin_durumu!='tamam' "
        "ORDER BY (metin_durumu='hata'), karar_tarihi DESC")]
    if limit:
        bekleyen = bekleyen[:limit]
    n = len(bekleyen)
    print(f"İndirilecek karar metni: {n}", flush=True)
    if not n:
        return 0
    ham_dir = os.path.join(KLASOR, "ham_kararlar")
    if ham_kaydet:
        os.makedirs(ham_dir, exist_ok=True)

    def getir(bid):
        j = ist.post("getDocContent", {"documentId": bid}, deneme=3)
        d = (j or {}).get("data") or {}
        if not d.get("content"):
            raise RuntimeError("boş içerik")
        return d["content"], d.get("mimeType", "")

    tamam = hata = zaman_asimi = art_arda_asim = 0
    bas = time.time()
    son_yazim = time.time()
    for i, bid in enumerate(bekleyen, 1):
        try:
            b64, mime = _zaman_sinirli(getir, (bid,), 120)
            text, raw, tur = ck.decode_doc_content(b64, mime)
            if ham_kaydet:
                with open(os.path.join(ham_dir, f"{bid}.{tur}"), "wb") as fh:
                    fh.write(raw)
            ck.metin_kaydet(con, bid, text, tur)
            tamam += 1
            art_arda_asim = 0
        except KeyboardInterrupt:
            con.commit()
            raise
        except TimeoutError as e:
            zaman_asimi += 1
            art_arda_asim += 1
            print(f"  [{time.strftime('%H:%M')}] {bid}: {e} — atlandı, sonra yeniden denenecek", flush=True)
            ist.yenile()
            if art_arda_asim >= 5:
                print(f"  [{time.strftime('%H:%M')}] Sunucu art arda yanıt vermiyor; 5 dk ara veriliyor…", flush=True)
                time.sleep(300)
                art_arda_asim = 0
        except Exception as e:
            hata += 1
            con.execute("UPDATE kararlar SET metin_durumu='hata' WHERE belge_id=?", (bid,))
            if hata <= 30:
                print(f"  [{time.strftime('%H:%M')}] {bid}: {e}", flush=True)
        if i % 10 == 0 or i == n or time.time() - son_yazim > 60:
            con.commit()
            son_yazim = time.time()
            hiz = i / max(1, time.time() - bas)
            kalan = (n - i) / hiz if hiz else 0
            print(f"  [{time.strftime('%H:%M')}] {i}/{n}  tamam={tamam} hata={hata} zaman_aşımı={zaman_asimi}  "
                  f"~{int(kalan // 3600)} sa {int(kalan % 3600 // 60)} dk kaldı", flush=True)
    con.commit()
    return tamam


def ice_aktar(con, klasor):
    uz = (".pdf", ".docx", ".txt", ".html", ".htm", ".udf")
    n = 0
    for kok, _, dosyalar in os.walk(klasor):
        for ad in dosyalar:
            if not ad.lower().endswith(uz):
                continue
            yol = os.path.join(kok, ad)
            try:
                text = ck.read_any(yol)
                if len(text) < 200:
                    print("  atlandı (metin çok kısa / taranmış PDF olabilir):", ad)
                    continue
                rec = ck.metin_kaydet(con, "dosya:" + os.path.relpath(yol, klasor), text, os.path.splitext(ad)[1][1:])
                n += 1
                print(f"  + {ad}  →  {rec['daire']} E.{rec['esas_no']} K.{rec['karar_no']}  {rec['sonuc']}")
            except Exception as e:
                print("  HATA", ad, e)
    con.commit()
    return n


def durum(con):
    q = lambda s: con.execute(s).fetchall()  # noqa: E731
    print("Toplam karar:", q("SELECT count(*) FROM kararlar")[0][0])
    print("Metin durumu:", dict(q("SELECT metin_durumu, count(*) FROM kararlar GROUP BY 1")))
    print("Daire:", dict(q("SELECT daire, count(*) FROM kararlar GROUP BY 1 ORDER BY 2 DESC")))
    print("Sonuç:", dict(q("SELECT sonuc, count(*) FROM kararlar WHERE metin_durumu='tamam' GROUP BY 1 ORDER BY 2 DESC")))
    print("Yıl:", dict(q("SELECT yil, count(*) FROM kararlar GROUP BY 1 ORDER BY 1")))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("komut", choices=["test", "tara", "metin", "hepsi", "durum", "ice-aktar", "yeniden-ayristir"])
    ap.add_argument("klasor", nargs="?")
    ap.add_argument("--db", default=os.path.join(KLASOR, "gumruk_ictihat.db"))
    ap.add_argument("--matris", default=os.path.join(KLASOR, "arama_matrisi.json"))
    ap.add_argument("--grup", help="yalnız adı bunu içeren grup(lar)")
    ap.add_argument("--daire", help="yalnız bu daire, ör. '7. Daire'")
    ap.add_argument("--bekleme", type=float, default=2.0, help="istekler arası saniye (nazik tarama)")
    ap.add_argument("--paralel", type=int, default=1, help="metin indirmede eşzamanlı istek")
    ap.add_argument("--limit", type=int, help="metin aşamasında en fazla N karar")
    ap.add_argument("--ham-kaydet", action="store_true", help="ham HTML/PDF'leri ham_kararlar/ klasörüne yaz")
    ap.add_argument("--tirnaksiz", action="store_true", help="çok kelimeli ifadeleri tırnaksız gönder")
    a = ap.parse_args()

    con = ck.db_ac(a.db)
    if a.komut == "durum":
        return durum(con)
    if a.komut == "ice-aktar":
        if not a.klasor:
            sys.exit("Kullanım: python danistay_topla.py ice-aktar KLASOR")
        print("İçe aktarılan:", ice_aktar(con, a.klasor))
        return
    if a.komut == "yeniden-ayristir":
        print("Yeniden ayrıştırılan:", ck.yeniden_ayristir(con))
        return

    ist = Istemci(a.bekleme)
    if a.komut == "test":
        r = arama(ist, "7. Daire", ["4458 sayılı", "ek tahakkuk"], date(2024, 1, 1), date(2024, 12, 31))
        print(f"Bağlantı başarılı. 2024 / 7. Daire / '4458 sayılı + ek tahakkuk' → {len(r)} kayıt (azami 100).")
        for x in r[:5]:
            print("  ", x.get("birimAdi"), x.get("esasNo"), x.get("kararNo"), x.get("kararTarihiStr"))
        if r:
            j = ist.post("getDocContent", {"documentId": r[0]["documentId"]})
            text, _, tur = ck.decode_doc_content(j["data"]["content"], j["data"].get("mimeType", ""))
            rec = ck.ayristir(text)
            print(f"\nÖrnek metin ({tur}, {len(text)} karakter) ayrıştırması:")
            for k in ("daire", "esas_no", "karar_no", "karar_tarihi", "sonuc", "kesinlik", "kanun_maddeleri",
                      "konu_etiketleri"):
                print(f"   {k:16}: {rec[k]}")
        return

    matris = json.load(open(a.matris, encoding="utf-8"))
    try:
        if a.komut in ("tara", "hepsi"):
            print("Yeni bulunan karar:", tara(con, ist, matris, a.grup, a.daire, not a.tirnaksiz))
        if a.komut in ("metin", "hepsi"):
            print("İndirilen metin:", metinleri_indir(con, ist, a.paralel, a.ham_kaydet, a.limit))
    except KeyboardInterrupt:
        con.commit()
        print("\nDurduruldu. Aynı komutla kaldığınız yerden devam edebilirsiniz.")
    durum(con)


if __name__ == "__main__":
    main()
