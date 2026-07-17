#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Edit Assistant: audio/video -> timestamped transcript -> AI edit plan (part of local-creator-tools).

Flow:
  1. Upload an audio/video file (raw POST from the web UI).
  2. AssemblyAI produces a sentence-level timestamped transcript.
  3. A free NVIDIA-hosted LLM assigns an editing technique to every sentence
     (b-roll, zooms, split-screen comparisons, quote overlays, map animations...).
  4. You get a time-coded edit plan (table in the UI + Markdown/JSON download).

- Binds to 127.0.0.1 only; accepts requests only from allowed origins.
- API keys live in ~/.creator-tools/edit-assistant/config.json (see config.json.example).
"""
import json
import os
import re
import shutil
import threading
import time
import uuid
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

PORT = 8766
HOME = os.path.expanduser("~")
BASE_DIR = os.path.join(HOME, ".creator-tools", "edit-assistant")
OUT_DIR = os.path.join(HOME, "CreatorTools", "edit-plans")
CONF_PATH = os.path.join(BASE_DIR, "config.json")

os.makedirs(OUT_DIR, exist_ok=True)
os.makedirs(BASE_DIR, exist_ok=True)


def load_conf():
    try:
        with open(CONF_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


CONF = load_conf()
ASSEMBLYAI_KEY = CONF.get("assemblyai_key") or os.getenv("ASSEMBLYAI_KEY", "")
NVIDIA_KEY = CONF.get("nvidia_key") or os.getenv("NVIDIA_KEY", "")
MODEL = CONF.get("model", "nvidia/nemotron-3-ultra-550b-a55b")
YEDEK_MODEL = CONF.get("yedek_model", "z-ai/glm-5.2")

AAI = "https://api.assemblyai.com/v2"
NVIDIA_URL = "https://integrate.api.nvidia.com/v1/chat/completions"

def _originleri_yukle():
    """Allowed browser origins: defaults + optional "allowed_origins" in config.json."""
    varsayilan = {
        "http://localhost:8080", "http://127.0.0.1:8080",
        "http://localhost:8788", "http://127.0.0.1:8788",
    }
    try:
        with open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8") as f:
            ek = json.load(f).get("allowed_origins", [])
        return varsayilan | set(ek)
    except Exception:
        return varsayilan


IZINLI_ORIGINLER = _originleri_yukle()

# Batch basina kac cumle nemotron'a gonderilsin (token guvenligi)
BATCH = 12

SYSTEM_PROMPT = """Sen belgesel-haber tarzi bir video kurgu asistanisin. Sana numarali Turkce transkript cumleleri veriyorum. Her cumle icin en uygun gorsel edit teknigini secersin.

TEKNIK KUTUPHANESI (teknik_no: ad -> ne zaman):
1: Kararmis b-roll ustune metin -> soyut kavram/baslik vurgusu
2: Zoom + kaydirma + karartmali gecis -> varsayilan ritim (tetikleyici yoksa bunu kullan)
3: Split-screen karsilastirma + yesil rakam -> iki sey/sayi kiyaslaniyor
4: Kaynak ekran goruntusu + keyframe zoom -> tweet/haber/yasa/belge aktariliyor
5: Retro TV cerceve (sallanti + toz) -> dramatik/tarihi an (savas, lider, kriz)
6: Vinyet / kenar bulanikligi -> hizli pes pese b-roll dizisi
7: Fotoda bir kisiyi aydinlat digerini karart -> tek kisiye dikkat cekiliyor
8: Arka soluk/blur + ortada renkli maske + zoom -> tek gorselde vurgu/derinlik
9: Tirnakli alinti overlay (sari) -> birinin sozu aktariliyor
10: Katmanli b-roll (arka video + one maskeli foto) -> katmanli baglam
11: Harita animasyonu -> yer/ulke/cografya soyleniyor
12: Kayan grid + ikon+metin -> veri/istatistik/liste sunuluyor

STIL IMZASI: ritim 2-4 sn'de bir gorsel degisir; vurgu sari, para/pozitif yesil, tehlike kirmizi; sert gecislerde whoosh, vurucu anda hit; sabit foto bile yavas zoom (Ken Burns).

KURALLAR:
- Her cumleyi ATLAMADAN isle.
- Cumlede belirgin tetikleyici yoksa teknik_no 2 ata, bos birakma.
- broll_arama: kullanicinin stok/arsiv aramasi icin 2-4 terim (Turkce+Ingilizce olabilir).
- metin_overlay: ekrana yazi cikacaksa kisa metin, yoksa bos string.
- Uzun tire isareti KULLANMA.
- SADECE gecerli JSON array dondur, baska hicbir aciklama yazma.

CIKTI FORMATI (her cumle icin bir nesne):
[{"sira":1,"teknik_no":1,"teknik":"Kararmis b-roll ustune metin","broll_arama":"Ankara gece silueti, meclis binasi","metin_overlay":"ANKARA'DA NE OLDU?","ses_efekti":"alcak drone + whoosh","neden":"Merak uyandiran acilis kavrami"}]"""

# ---------------- HTTP yardimci ----------------


def http_istek(url, method="GET", headers=None, data=None, timeout=180):
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def http_json(url, method="GET", headers=None, obj=None, timeout=180):
    body = json.dumps(obj).encode("utf-8") if obj is not None else None
    h = dict(headers or {})
    if body is not None:
        h["Content-Type"] = "application/json"
    st, raw = http_istek(url, method, h, body, timeout)
    return st, json.loads(raw.decode("utf-8"))


# ---------------- AssemblyAI ----------------


def aai_upload(path):
    """Yerel dosyayi AssemblyAI'ye yukle, upload_url dondur."""
    with open(path, "rb") as f:
        st, raw = http_istek(
            AAI + "/upload", "POST",
            {"authorization": ASSEMBLYAI_KEY}, f.read(), timeout=600)
    return json.loads(raw.decode("utf-8"))["upload_url"]


def aai_baslat(upload_url):
    st, d = http_json(
        AAI + "/transcript", "POST",
        {"authorization": ASSEMBLYAI_KEY},
        {"audio_url": upload_url, "language_code": "tr",
         "punctuate": True, "format_text": True})
    return d["id"]


def aai_bekle(tid, ilerle=None):
    """Transkript bitene kadar bekle. ilerle(callback) status verir."""
    while True:
        st, d = http_json(
            AAI + "/transcript/" + tid, "GET",
            {"authorization": ASSEMBLYAI_KEY})
        durum = d.get("status")
        if ilerle:
            ilerle(durum)
        if durum == "completed":
            return d
        if durum == "error":
            raise RuntimeError("AssemblyAI: " + str(d.get("error", "bilinmeyen")))
        time.sleep(3)


def aai_cumleler(tid):
    """Cumle bazli zaman damgali liste (start/end ms)."""
    st, d = http_json(
        AAI + "/transcript/" + tid + "/sentences", "GET",
        {"authorization": ASSEMBLYAI_KEY})
    return d.get("sentences", [])


# ---------------- nemotron kurgu ----------------


def nvidia_cagir(cumle_bloklari, model):
    """Numarali cumle listesi -> teknik atamalari (JSON array)."""
    liste = "\n".join(f'{c["sira"]}) {c["metin"]}' for c in cumle_bloklari)
    st, d = http_json(
        NVIDIA_URL, "POST",
        {"Authorization": "Bearer " + NVIDIA_KEY},
        {"model": model,
         "messages": [
             {"role": "system", "content": SYSTEM_PROMPT},
             {"role": "user", "content": "Cumleler:\n" + liste}],
         "temperature": 0.3, "top_p": 0.95, "max_tokens": 4000, "stream": False},
        timeout=180)
    icerik = d["choices"][0]["message"]["content"]
    return json_ayikla(icerik)


def json_ayikla(metin):
    """Model ciktisindan JSON array'i cikar (kod bloklari/onsoz temizle)."""
    metin = metin.strip()
    metin = re.sub(r"^```(?:json)?", "", metin).strip()
    metin = re.sub(r"```$", "", metin).strip()
    a = metin.find("[")
    b = metin.rfind("]")
    if a != -1 and b != -1:
        metin = metin[a:b + 1]
    return json.loads(metin)


def ms_ts(ms):
    ms = int(ms)
    s, msn = divmod(ms, 1000)
    m, sn = divmod(s, 60)
    return f"{m:02d}:{sn:02d}.{msn:03d}"


# ---------------- is durumu (İndirici deseni) ----------------
JOBS = {}
JOBS_SIRA = []
KILIT = threading.Lock()
JOBS_DOSYA = os.path.join(BASE_DIR, "jobs.json")


def jobs_yukle():
    """Geçmişi diskten yükle (sunucu yeniden başlasa da kaybolmasın)."""
    global JOBS, JOBS_SIRA
    try:
        with open(JOBS_DOSYA, encoding="utf-8") as f:
            d = json.load(f)
        JOBS = d.get("jobs", {})
        JOBS_SIRA = [j for j in d.get("sira", []) if j in JOBS]
        for j in JOBS.values():
            if j.get("durum") in ("çalışıyor", "kuyrukta"):
                j["durum"] = "hata"
                j["hata"] = "sunucu yeniden başladı, tekrar dene"
    except Exception:
        JOBS, JOBS_SIRA = {}, []


def jobs_kaydet():
    try:
        with KILIT:
            gov = json.dumps({"jobs": JOBS, "sira": JOBS_SIRA}, ensure_ascii=False)
        with open(JOBS_DOSYA, "w", encoding="utf-8") as f:
            f.write(gov)
    except Exception:
        pass


jobs_yukle()


def yeni_job(dosya_yolu, dosya_adi):
    jid = uuid.uuid4().hex[:10]
    with KILIT:
        JOBS[jid] = {
            "id": jid, "dosya_adi": dosya_adi,
            "durum": "kuyrukta", "yuzde": 0, "asama": "",
            "cumle_sayisi": 0, "hata": "", "ts": time.time(),
            "kurgu": [], "transkript": "",
        }
        JOBS_SIRA.insert(0, jid)
        while len(JOBS_SIRA) > 200:
            JOBS.pop(JOBS_SIRA.pop(), None)
    jobs_kaydet()
    t = threading.Thread(target=calistir, args=(jid, dosya_yolu), daemon=True)
    t.start()
    return jid


def guncelle(jid, **kw):
    with KILIT:
        if jid in JOBS:
            JOBS[jid].update(kw)
    if "durum" in kw:
        jobs_kaydet()


def calistir(jid, dosya_yolu):
    try:
        if not ASSEMBLYAI_KEY or not NVIDIA_KEY:
            guncelle(jid, durum="hata", hata="config.json'da API key eksik")
            return

        guncelle(jid, durum="çalışıyor", asama="ses yükleniyor (AssemblyAI)", yuzde=5)
        upload_url = aai_upload(dosya_yolu)

        guncelle(jid, asama="transkript başladı", yuzde=15)
        tid = aai_baslat(upload_url)

        def ilerle(durum):
            guncelle(jid, asama="çevriliyor (" + str(durum) + ")")
        aai_bekle(tid, ilerle)

        guncelle(jid, asama="cümleler alınıyor", yuzde=45)
        cumleler = aai_cumleler(tid)
        if not cumleler:
            guncelle(jid, durum="hata", hata="transkriptte cümle bulunamadı (ses boş olabilir)")
            return

        tam_metin = " ".join(c.get("text", "") for c in cumleler)
        guncelle(jid, cumle_sayisi=len(cumleler), transkript=tam_metin,
                 asama="kurgu üretiliyor (nemotron)", yuzde=55)

        # cumleleri numarala, batch batch nemotron'a gonder
        sirali = []
        for i, c in enumerate(cumleler, 1):
            sirali.append({"sira": i, "metin": c.get("text", ""),
                           "start": c.get("start", 0), "end": c.get("end", 0)})

        atamalar = {}
        toplam_batch = (len(sirali) + BATCH - 1) // BATCH
        for bi in range(0, len(sirali), BATCH):
            blok = sirali[bi:bi + BATCH]
            model = MODEL
            try:
                sonuc = nvidia_cagir(blok, model)
            except Exception:
                # birincil model takilirsa yedek modeli dene
                sonuc = nvidia_cagir(blok, YEDEK_MODEL)
            for r in sonuc:
                atamalar[int(r.get("sira", 0))] = r
            tamamlanan = (bi // BATCH) + 1
            guncelle(jid, yuzde=55 + int(40 * tamamlanan / toplam_batch),
                     asama=f"kurgu üretiliyor ({tamamlanan}/{toplam_batch})")

        # zaman damgasi + AI atamasini birlestir
        kurgu = []
        for c in sirali:
            r = atamalar.get(c["sira"], {})
            kurgu.append({
                "sira": c["sira"],
                "baslangic": ms_ts(c["start"]),
                "bitis": ms_ts(c["end"]),
                "soylenen": c["metin"],
                "teknik_no": r.get("teknik_no", 2),
                "teknik": r.get("teknik", "Zoom + kaydırma (varsayılan ritim)"),
                "broll_arama": r.get("broll_arama", ""),
                "metin_overlay": r.get("metin_overlay", ""),
                "ses_efekti": r.get("ses_efekti", ""),
                "neden": r.get("neden", ""),
            })

        # ciktiyi diske yaz (json + markdown)
        taban = os.path.join(OUT_DIR, jid)
        with open(taban + ".json", "w", encoding="utf-8") as f:
            json.dump({"dosya": JOBS[jid]["dosya_adi"], "kurgu": kurgu},
                      f, ensure_ascii=False, indent=2)
        with open(taban + ".md", "w", encoding="utf-8") as f:
            f.write(markdown_tablo(JOBS[jid]["dosya_adi"], kurgu))

        guncelle(jid, durum="bitti", yuzde=100, asama="", kurgu=kurgu)
    except urllib.error.HTTPError as e:
        govde = ""
        try:
            govde = e.read().decode("utf-8")[:200]
        except Exception:
            pass
        guncelle(jid, durum="hata", hata=f"HTTP {e.code}: {govde}")
    except Exception as e:
        guncelle(jid, durum="hata", hata=f"{type(e).__name__}: {e}")
    finally:
        try:
            os.remove(dosya_yolu)
        except Exception:
            pass


def markdown_tablo(dosya, kurgu):
    satirlar = [f"# Kurgu Planı: {dosya}\n",
                "| # | Zaman | Söylenen | Teknik | B-roll arama | Metin | Ses | Neden |",
                "|---|-------|----------|--------|--------------|-------|-----|-------|"]
    for k in kurgu:
        satirlar.append(
            f"| {k['sira']} | {k['baslangic']}-{k['bitis']} | {k['soylenen']} | "
            f"#{k['teknik_no']} {k['teknik']} | {k['broll_arama']} | "
            f"{k['metin_overlay']} | {k['ses_efekti']} | {k['neden']} |")
    return "\n".join(satirlar) + "\n"


# ---------------- HTTP ----------------
class Istek(BaseHTTPRequestHandler):
    server_version = "EditAsistani/1"

    def log_message(self, fmt, *args):
        pass

    def _origin_ok(self):
        o = self.headers.get("Origin")
        return (o is None) or (o in IZINLI_ORIGINLER)

    def _cors(self):
        o = self.headers.get("Origin")
        if o and o in IZINLI_ORIGINLER:
            self.send_header("Access-Control-Allow-Origin", o)
            self.send_header("Vary", "Origin")

    def _json(self, veri, kod=200):
        gov = json.dumps(veri, ensure_ascii=False).encode("utf-8")
        self.send_response(kod)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(gov)))
        self.end_headers()
        self.wfile.write(gov)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Dosya-Adi")
        self.send_header("Access-Control-Max-Age", "600")
        if self.headers.get("Access-Control-Request-Private-Network") == "true":
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_GET(self):
        if not self._origin_ok():
            return self._json({"hata": "origin izinli değil"}, 403)
        yol = urlparse(self.path).path
        q = parse_qs(urlparse(self.path).query)

        if yol == "/health":
            return self._json({
                "ok": True, "surum": 1,
                "assemblyai": bool(ASSEMBLYAI_KEY),
                "nvidia": bool(NVIDIA_KEY),
                "model": MODEL, "klasor": OUT_DIR,
            })

        if yol == "/jobs":
            with KILIT:
                liste = []
                for j in JOBS_SIRA:
                    if j in JOBS:
                        d = dict(JOBS[j])
                        d.pop("kurgu", None)  # liste hafif olsun
                        liste.append(d)
            return self._json(liste[:50])

        m = re.match(r"^/kurgu/([a-f0-9]{10})$", yol)
        if m:
            job = JOBS.get(m.group(1))
            if not job:
                return self._json({"hata": "iş yok"}, 404)
            return self._json({"id": job["id"], "durum": job["durum"],
                               "kurgu": job.get("kurgu", []),
                               "transkript": job.get("transkript", "")})

        m = re.match(r"^/indir/([a-f0-9]{10})$", yol)
        if m:
            jid = m.group(1)
            fmt = (q.get("format", ["md"])[0])
            uzanti = "json" if fmt == "json" else "md"
            yol_d = os.path.join(OUT_DIR, jid + "." + uzanti)
            if not os.path.exists(yol_d):
                return self._json({"hata": "dosya yok"}, 404)
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.path.getsize(yol_d)))
            self.send_header("Content-Disposition",
                             f"attachment; filename=kurgu-{jid}.{uzanti}")
            self.end_headers()
            with open(yol_d, "rb") as f:
                shutil.copyfileobj(f, self.wfile)
            return

        return self._json({"hata": "bulunamadı"}, 404)

    def do_POST(self):
        if not self._origin_ok():
            return self._json({"hata": "origin izinli değil"}, 403)
        yol = urlparse(self.path).path

        if yol == "/job":
            dosya_adi = unquote(self.headers.get("X-Dosya-Adi", "ses"))
            try:
                n = int(self.headers.get("Content-Length", 0))
            except ValueError:
                n = 0
            if n <= 0:
                return self._json({"hata": "dosya boş"}, 400)
            # gelen binary'i gecici dosyaya yaz
            guvenli = re.sub(r"[^A-Za-z0-9._-]", "_", dosya_adi)[-60:]
            gecici = os.path.join(OUT_DIR, uuid.uuid4().hex[:8] + "_" + guvenli)
            kalan = n
            with open(gecici, "wb") as f:
                while kalan > 0:
                    parca = self.rfile.read(min(1 << 20, kalan))
                    if not parca:
                        break
                    f.write(parca)
                    kalan -= len(parca)
            return self._json({"id": yeni_job(gecici, dosya_adi)})

        # tekli/toplu silme: kayıt + çıktı dosyaları (json/md) birlikte silinir
        if yol == "/sil":
            try:
                n = int(self.headers.get("Content-Length", 0))
                veri = json.loads(self.rfile.read(n).decode("utf-8"))
                ids = veri.get("ids") or []
            except Exception:
                return self._json({"hata": "geçersiz istek"}, 400)
            silinen = 0
            for jid in ids:
                with KILIT:
                    job = JOBS.pop(jid, None)
                    if jid in JOBS_SIRA:
                        JOBS_SIRA.remove(jid)
                if not job:
                    continue
                for uz in (".json", ".md"):
                    yol_d = os.path.join(OUT_DIR, jid + uz)
                    if os.path.exists(yol_d):
                        try:
                            os.remove(yol_d)
                        except Exception:
                            pass
                silinen += 1
            jobs_kaydet()
            return self._json({"ok": True, "silinen": silinen})

        return self._json({"hata": "bulunamadı"}, 404)


def main():
    try:
        sunucu = ThreadingHTTPServer(("127.0.0.1", PORT), Istek)
    except OSError:
        print(f"Edit Assistant already running (port {PORT}).")
        return
    print(f"Edit Assistant server ready -> http://127.0.0.1:{PORT}")
    print(f"Output folder: {OUT_DIR}")
    print(f"Model: {MODEL}")
    sunucu.serve_forever()


if __name__ == "__main__":
    main()
