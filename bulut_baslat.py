# -*- coding: utf-8 -*-
"""
Gümrük İçtihat — bulut başlatıcısı (Render / Docker)
  1) Veritabanını özel veri deposundan (VERI_REPO, dataset) indirir.
  2) Arayüzü 7860 numaralı bağlantı noktasında sunar (erişim: /u/<ERISIM_ANAHTARI>/).
  3) Danıştay servisine erişimi dener; erişilebiliyorsa her pazar (TR saatiyle 03:00'ten sonra) güncelleme
     yapar ve güncel veritabanını veri deposuna geri yükler. Space uyurken güncelleme yapılamaz; uyanınca
     o haftanın güncellemesi eksikse hemen yapılır. Erişilemiyorsa güncellemeyi bilgisayar gönderir.
  4) Her 20 dakikada veri deposunu kontrol eder; bilgisayardan yeni veritabanı gönderildiyse indirip devreye alır.
Ortam: HF_TOKEN (gizli), ERISIM_ANAHTARI (gizli), VERI_REPO (değişken), PORT (platform verir)
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

UYG = os.path.dirname(os.path.abspath(__file__))
VERI = os.path.join(UYG, "veri")
DB = os.path.join(VERI, "gumruk_ictihat.db")
DURUM_DOSYA = os.path.join(VERI, "son_guncelleme.json")
VERI_REPO = os.environ.get("VERI_REPO", "")
TOKEN = os.environ.get("HF_TOKEN")
TR = timezone(timedelta(hours=3))
sys.path.insert(0, UYG)
os.makedirs(VERI, exist_ok=True)

GUNLUK = deque(maxlen=300)
DURUM = {"basladi": datetime.now(TR).isoformat(timespec="seconds"), "veri": "yükleniyor",
         "danistay_erisim": None, "guncelleme": "bekliyor"}
KILIT = threading.Lock()
HAZIR = threading.Event()
SURUM = {"sha": None}


class Yaz:
    """stdout'u hem HF günlüğüne hem uygulamadaki durum ekranına yazar."""

    def __init__(self, asil):
        self.asil = asil
        self.tampon = ""

    def write(self, s):
        self.asil.write(s)
        self.tampon += s
        while "\n" in self.tampon:
            satir, self.tampon = self.tampon.split("\n", 1)
            if satir.strip():
                GUNLUK.append(datetime.now(TR).strftime("[%d.%m %H:%M] ") + satir)

    def flush(self):
        self.asil.flush()

    def reconfigure(self, **_):
        pass


sys.stdout = Yaz(sys.__stdout__)
sys.stderr = sys.stdout


def durum_fn():
    d = dict(DURUM)
    d["gunluk"] = list(GUNLUK)[-80:]
    try:
        d["son_guncelleme"] = json.load(open(DURUM_DOSYA, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        d["son_guncelleme"] = None
    return d


# ---------------------------------------------------------------------------
def uzak_sha():
    """Veri deposundaki veritabanının sürüm kimliği (değiştiyse yeni veri gelmiştir)."""
    from huggingface_hub import HfApi
    info = HfApi(token=TOKEN).dataset_info(VERI_REPO, files_metadata=True)
    for f in info.siblings or []:
        if f.rfilename == "gumruk_ictihat.db":
            lfs = getattr(f, "lfs", None)
            return (lfs.get("sha256") if isinstance(lfs, dict) else getattr(lfs, "sha256", None)) or f.blob_id
    return None


def veri_indir(hedef=VERI):
    from huggingface_hub import hf_hub_download
    for ad in ("gumruk_ictihat.db", "son_guncelleme.json"):
        try:
            yol = hf_hub_download(VERI_REPO, ad, repo_type="dataset", token=TOKEN, local_dir=hedef,
                                  force_download=hedef != VERI)
            print(f"İndirildi: {ad} ({os.path.getsize(yol) // 1_000_000} MB)")
        except Exception as e:  # noqa: BLE001
            print(f"{ad} indirilemedi: {e}")
    try:
        SURUM["sha"] = uzak_sha()
    except Exception:  # noqa: BLE001
        pass


def veri_izle():
    """Bilgisayardan gönderilen yeni veritabanını fark edip devreye alır."""
    while True:
        time.sleep(1200)
        try:
            sha = uzak_sha()
            if not sha or sha == SURUM["sha"] or KILIT.locked():
                continue
            print("Veri deposunda yeni veritabanı var; indiriliyor…")
            tmpd = tempfile.mkdtemp(prefix="yeni_veri_")
            veri_indir(tmpd)
            with KILIT:
                for ek in ("-wal", "-shm"):
                    try:
                        os.remove(DB + ek)
                    except OSError:
                        pass
                os.replace(os.path.join(tmpd, "gumruk_ictihat.db"), DB)
                if os.path.exists(os.path.join(tmpd, "son_guncelleme.json")):
                    os.replace(os.path.join(tmpd, "son_guncelleme.json"), DURUM_DOSYA)
            shutil.rmtree(tmpd, ignore_errors=True)
            SURUM["sha"] = sha
            print("Yeni veritabanı devreye alındı.")
        except Exception as e:  # noqa: BLE001
            print(f"Veri kontrolü başarısız: {e}")


def veri_yukle(ozet):
    """Tutarlı bir kopya alıp (sqlite backup) veri deposuna yükler."""
    from huggingface_hub import HfApi
    api = HfApi(token=TOKEN)
    tmp = os.path.join(tempfile.gettempdir(), "gumruk_ictihat_yukleme.db")
    src = sqlite3.connect(DB)
    dst = sqlite3.connect(tmp)
    src.backup(dst)
    dst.execute("PRAGMA journal_mode=DELETE")
    dst.close()
    src.close()
    api.upload_file(path_or_fileobj=tmp, path_in_repo="gumruk_ictihat.db", repo_id=VERI_REPO,
                    repo_type="dataset", commit_message=f"Bulut güncellemesi: +{ozet.get('eklenen', 0)} karar")
    api.upload_file(path_or_fileobj=json.dumps(ozet, ensure_ascii=False, indent=1).encode("utf-8"),
                    path_in_repo="son_guncelleme.json", repo_id=VERI_REPO, repo_type="dataset",
                    commit_message="Güncelleme bilgisi")
    os.remove(tmp)
    try:
        SURUM["sha"] = uzak_sha()
    except Exception:  # noqa: BLE001
        pass
    print("Güncel veritabanı veri deposuna yüklendi.")


# ---------------------------------------------------------------------------
def bu_haftanin_pazari(simdi):
    gun = (simdi.weekday() - 6) % 7
    return (simdi - timedelta(days=gun)).replace(hour=0, minute=0, second=0, microsecond=0)


def son_basarili():
    try:
        t = datetime.fromisoformat(json.load(open(DURUM_DOSYA, encoding="utf-8"))["son_basarili"])
        return t if t.tzinfo else t.replace(tzinfo=TR)
    except Exception:  # noqa: BLE001
        return None


def guncelleme_gerekli(simdi):
    pazar = bu_haftanin_pazari(simdi)
    if simdi < pazar + timedelta(hours=3):        # pazar 03:00'ten önce: geçen haftanınki geçerli
        pazar -= timedelta(days=7)
    son = son_basarili()
    return son is None or son < pazar


def danistay_test():
    import danistay_topla as dt
    try:
        ist = dt.Istemci(2.0)
        bugun = datetime.now(TR).date()
        r = dt.arama(ist, "7. Daire", ["gümrük"], bugun - timedelta(days=400), bugun)
        DURUM["danistay_erisim"] = True
        print(f"Danıştay servisine erişim VAR (deneme sorgusu {len(r)} kayıt döndürdü).")
        return ist
    except Exception as e:  # noqa: BLE001
        DURUM["danistay_erisim"] = False
        print(f"Danıştay servisine buluttan erişilemedi: {e}. Güncellemeyi bilgisayar gönderecek.")
        return None


def guncelle(ist):
    import cekirdek as ck
    import danistay_topla as dt
    with KILIT:
        DURUM["guncelleme"] = "çalışıyor"
        print("=" * 40 + "\nHaftalık bulut güncellemesi başladı")
        con = ck.db_ac(DB)
        once = con.execute("SELECT count(*) FROM kararlar WHERE metin_durumu='tamam'").fetchone()[0]
        matris = json.load(open(os.path.join(UYG, "arama_matrisi.json"), encoding="utf-8"))
        yeni = dt.tara(con, ist, matris)
        inen = dt.metinleri_indir(con, ist, 1)
        sonra = con.execute("SELECT count(*) FROM kararlar WHERE metin_durumu='tamam'").fetchone()[0]
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        ozet = {"son_basarili": datetime.now(TR).isoformat(timespec="seconds"), "kaynak": "bulut",
                "yeni_kunye": yeni, "inen_metin": inen, "toplam_karar": sonra, "eklenen": sonra - once}
        with open(DURUM_DOSYA, "w", encoding="utf-8") as f:
            json.dump(ozet, f, ensure_ascii=False, indent=1)
        print(f"Bitti: {sonra - once} yeni karar, toplam {sonra}.")
        veri_yukle(ozet)
        DURUM["guncelleme"] = "tamam"


def zamanlayici():
    ist = danistay_test()
    while True:
        try:
            simdi = datetime.now(TR)
            if guncelleme_gerekli(simdi):
                if ist is None:
                    ist = danistay_test()
                if ist is not None:
                    guncelle(ist)
                else:
                    DURUM["guncelleme"] = "Danıştay'a buluttan erişilemiyor; bilgisayardan gönderim bekleniyor"
        except Exception:  # noqa: BLE001
            DURUM["guncelleme"] = "hata (günlüğe bakın)"
            print("Güncelleme hatası:\n" + traceback.format_exc())
        time.sleep(1800)


# ---------------------------------------------------------------------------
def main():
    import arayuz
    import cekirdek as ck
    arayuz.DB = DB
    arayuz.AG_ACIK = True
    arayuz.DURUM_FN = durum_fn
    arayuz.HAZIR_FN = HAZIR.is_set
    port = int(os.environ.get("PORT", "7860"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), arayuz.H)       # önce bağlan: platform hemen yanıt görsün
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Sunucu {port} numaralı bağlantı noktasında; veritabanı hazırlanıyor…")
    if VERI_REPO and not os.path.exists(DB):
        veri_indir()
    if not os.path.exists(DB):
        ck.db_ac(DB).close()
        print("Veri deposunda veritabanı yok; boş veritabanı oluşturuldu.")
    con = ck.db_ac(DB)
    n = con.execute("SELECT count(*) FROM kararlar WHERE metin_durumu='tamam'").fetchone()[0]
    con.close()
    DURUM["veri"] = f"{n} karar"
    HAZIR.set()
    print(f"Veritabanı hazır: {n} karar.")
    if TOKEN and VERI_REPO:
        threading.Thread(target=zamanlayici, daemon=True).start()
        threading.Thread(target=veri_izle, daemon=True).start()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
