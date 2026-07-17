#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Downloader: local media download + transcription server (part of local-creator-tools).

- Download video/audio via yt-dlp (uses your Chrome cookies for IG/YouTube/TikTok)
- Transcribe with faster-whisper large-v3 (local, private)
- Binds to 127.0.0.1 only; accepts requests only from allowed origins.

Run: python3 server.py  (or install the LaunchAgent via install.sh)
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PORT = 8765
HOME = os.path.expanduser("~")
INDIR_DIR = os.path.join(HOME, "CreatorTools", "downloads")  # not ~/Downloads: macOS TCC blocks background writes there
BASE_DIR = os.path.join(HOME, ".creator-tools", "downloader")
VENV_PY = os.path.join(BASE_DIR, "venv", "bin", "python")
WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "transcript_worker.py")
YTDLP_ADAYLAR = [
    os.path.join(HOME, ".local", "bin", "yt-dlp"),
    "/opt/homebrew/bin/yt-dlp",
    "/usr/local/bin/yt-dlp",
]
YTDLP = next((p for p in YTDLP_ADAYLAR if os.path.exists(p)), None)
FFMPEG_ADAYLAR = [
    os.path.join(HOME, ".local", "bin", "ffmpeg"),
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
]
FFMPEG = next((p for p in FFMPEG_ADAYLAR if os.path.exists(p)), None)
JOBS_DOSYA = os.path.join(BASE_DIR, "jobs.json")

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

os.makedirs(INDIR_DIR, exist_ok=True)
os.makedirs(BASE_DIR, exist_ok=True)

# ---------------- iş durumu ----------------
JOBS = {}          # id -> dict
JOBS_SIRA = []     # eklenme sırası (yeniler önce gösterilir)
KILIT = threading.Lock()
PROCLAR = {}       # id -> subprocess (iptal için)


def jobs_yukle():
    """Geçmişi diskten yükle (sunucu yeniden başlasa da kaybolmasın)."""
    global JOBS, JOBS_SIRA
    try:
        with open(JOBS_DOSYA, encoding="utf-8") as f:
            d = json.load(f)
        JOBS = d.get("jobs", {})
        JOBS_SIRA = [j for j in d.get("sira", []) if j in JOBS]
        # yeniden başlarken yarım kalanları hata say
        for j in JOBS.values():
            if j.get("durum") in ("çalışıyor", "kuyrukta"):
                j["durum"] = "hata"
                j["hata"] = "sunucu yeniden başladı, tekrar dene"
    except Exception:
        JOBS, JOBS_SIRA = {}, []


def jobs_kaydet():
    try:
        with KILIT:
            veri = {"jobs": JOBS, "sira": JOBS_SIRA}
            gov = json.dumps(veri, ensure_ascii=False)
        with open(JOBS_DOSYA, "w", encoding="utf-8") as f:
            f.write(gov)
    except Exception:
        pass


jobs_yukle()


def yeni_job(url, tur):
    jid = uuid.uuid4().hex[:10]
    with KILIT:
        JOBS[jid] = {
            "id": jid, "url": url, "tur": tur,
            "durum": "kuyrukta", "yuzde": 0, "asama": "",
            "baslik": "", "dosya": "", "hata": "", "ts": time.time(),
        }
        JOBS_SIRA.insert(0, jid)
        # geçmişte en fazla 200 kayıt tut
        while len(JOBS_SIRA) > 200:
            eski = JOBS_SIRA.pop()
            JOBS.pop(eski, None)
    jobs_kaydet()
    t = threading.Thread(target=calistir, args=(jid,), daemon=True)
    t.start()
    return jid


def guncelle(jid, **kw):
    with KILIT:
        if jid in JOBS:
            JOBS[jid].update(kw)
    # kalıcı geçmiş: durum/dosya değişince diske yaz (yüzde tıkırtısında yazma)
    if "durum" in kw or "dosya" in kw:
        jobs_kaydet()


def ytdlp_calistir(jid, args):
    """yt-dlp'yi --newline ile çalıştır, [download] % satırlarından ilerleme oku."""
    cmd = [YTDLP, "--cookies-from-browser", "chrome", "--no-warnings",
           "--no-playlist", "--newline", "--socket-timeout", "40"] + args
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    PROCLAR[jid] = p
    kuyruk = []
    for satir in p.stdout:
        satir = satir.strip()
        kuyruk.append(satir)
        if len(kuyruk) > 30:
            kuyruk.pop(0)
        m = re.search(r"\[download\]\s+([\d.]+)%", satir)
        if m:
            guncelle(jid, yuzde=float(m.group(1)))
    p.wait()
    PROCLAR.pop(jid, None)
    return p.returncode, "\n".join(kuyruk)


def dosya_bul(kalip):
    """İndirme klasöründe job id'sini içeren dosyayı bul."""
    for ad in os.listdir(INDIR_DIR):
        if kalip in ad and not ad.endswith((".part", ".ytdl")):
            return os.path.join(INDIR_DIR, ad)
    return None


def calistir(jid):
    job = JOBS.get(jid)
    if not job:
        return
    url, tur = job["url"], job["tur"]
    if not YTDLP:
        guncelle(jid, durum="hata", hata="yt-dlp bulunamadı (~/.local/bin/yt-dlp)")
        return
    try:
        # başlığı çek (hızlı, indirme yok)
        guncelle(jid, durum="çalışıyor", asama="bilgi alınıyor")
        try:
            b = subprocess.run(
                [YTDLP, "--cookies-from-browser", "chrome", "--no-warnings",
                 "--no-playlist", "--skip-download", "--print", "%(title).120s", url],
                capture_output=True, text=True, timeout=60)
            baslik = (b.stdout or "").strip().splitlines()[-1] if b.stdout.strip() else ""
            if baslik:
                guncelle(jid, baslik=baslik)
        except Exception:
            pass

        sablon = os.path.join(INDIR_DIR, f"%(title).80s [{jid}].%(ext)s")

        if tur == "video":
            guncelle(jid, asama="video indiriliyor")
            if FFMPEG:
                # en iyi görüntü+ses, mp4 kabında birleştir; h264 önceliği (QuickTime AV1 açmıyor)
                args = ["-f", "bestvideo[vcodec^=avc1]+bestaudio[ext=m4a]/"
                              "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                        "--merge-output-format", "mp4",
                        "--ffmpeg-location", FFMPEG, "-o", sablon, url]
            else:
                # ffmpeg yok → birleştirme gerektirmeyen tek dosya mp4
                args = ["-f", "mp4/best", "-o", sablon, url]
            kod, log = ytdlp_calistir(jid, args)
            if kod != 0:
                guncelle(jid, durum="hata", hata=son_hata(log))
                return
            dosya = dosya_bul(jid)
            guncelle(jid, durum="bitti", yuzde=100, dosya=dosya or "", asama="")
            return

        # ses ve transkript: önce en iyi ses
        guncelle(jid, asama="ses indiriliyor")
        ses_args = ["-f", "bestaudio[ext=m4a]/bestaudio/best", "-o", sablon, url]
        if tur == "ses" and FFMPEG:
            # gerçek m4a'ya dönüştür (DASH parçası her oynatıcıda açılmıyor)
            ses_args = ["-f", "bestaudio[ext=m4a]/bestaudio/best",
                        "--ffmpeg-location", FFMPEG,
                        "-x", "--audio-format", "m4a", "-o", sablon, url]
        kod, log = ytdlp_calistir(jid, ses_args)
        if kod != 0:
            guncelle(jid, durum="hata", hata=son_hata(log))
            return
        ses = dosya_bul(jid)
        if not ses:
            guncelle(jid, durum="hata", hata="indirilen ses dosyası bulunamadı")
            return

        if tur == "ses":
            guncelle(jid, durum="bitti", yuzde=100, dosya=ses, asama="")
            return

        # transkript (düz / zaman damgalı) — Downloader.app protokolü
        if not os.path.exists(VENV_PY):
            guncelle(jid, durum="hata", hata="whisper venv eksik (~/.indirici/venv)")
            return
        mod = "timed" if tur == "transkript-zamanli" else "plain"
        cikti = os.path.splitext(ses)[0] + (".zamanli.txt" if mod == "timed" else ".txt")
        guncelle(jid, yuzde=0, asama="model yükleniyor (large-v3)")
        p = subprocess.Popen([VENV_PY, WORKER, ses, cikti, mod],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        PROCLAR[jid] = p
        sure = 0.0
        son = ""
        for satir in p.stdout:
            satir = satir.strip()
            son = satir or son
            if satir == "LOAD_FRESH":
                guncelle(jid, asama="model indiriliyor (ilk sefer ~3GB)")
            elif satir.startswith("LANG:"):
                guncelle(jid, asama="çevriliyor (" + satir.split(":")[1] + ")")
            elif satir.startswith("DUR:"):
                try:
                    sure = float(satir.split(":")[1])
                except ValueError:
                    sure = 0.0
            elif satir.startswith("SEG:") and sure > 0:
                try:
                    guncelle(jid, yuzde=min(99.0, 100.0 * float(satir.split(":")[1]) / sure))
                except ValueError:
                    pass
        p.wait()
        PROCLAR.pop(jid, None)
        if p.returncode != 0 or not os.path.exists(cikti):
            guncelle(jid, durum="hata", hata="transkript hatası: " + son[:300])
            return
        guncelle(jid, durum="bitti", yuzde=100, dosya=cikti, asama="")
    except Exception as e:
        guncelle(jid, durum="hata", hata=f"{type(e).__name__}: {e}")


def son_hata(log):
    """yt-dlp log kuyruğundan anlamlı hata satırını çek."""
    for satir in reversed(log.splitlines()):
        if "ERROR" in satir or "error" in satir.lower():
            return satir[:300]
    return (log.splitlines()[-1] if log.strip() else "bilinmeyen hata")[:300]


# ---------------- HTTP ----------------
class Istek(BaseHTTPRequestHandler):
    server_version = "Indirici/1"

    def log_message(self, fmt, *args):
        pass  # sessiz

    # --- yardımcılar ---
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

    def _medya_akit(self, d):
        """Dosyayı tarayıcıda oynatılabilir şekilde akıt (Range/seek destekli)."""
        UZANTI_TIP = {
            "mp4": "video/mp4", "m4v": "video/mp4", "mov": "video/quicktime",
            "webm": "video/webm", "mkv": "video/x-matroska",
            "m4a": "audio/mp4", "mp3": "audio/mpeg", "aac": "audio/aac",
            "wav": "audio/wav", "ogg": "audio/ogg", "opus": "audio/ogg",
            "txt": "text/plain; charset=utf-8",
        }
        tip = UZANTI_TIP.get(d.rsplit(".", 1)[-1].lower(), "application/octet-stream")
        boyut = os.path.getsize(d)
        bas, son = 0, boyut - 1
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    bas = int(m.group(1))
                if m.group(2):
                    son = min(int(m.group(2)), boyut - 1)
            if bas >= boyut or bas > son:
                self.send_response(416)
                self._cors()
                self.send_header("Content-Range", f"bytes */{boyut}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {bas}-{son}/{boyut}")
        else:
            self.send_response(200)
        self._cors()
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", tip)
        self.send_header("Content-Length", str(son - bas + 1))
        self.end_headers()
        try:
            with open(d, "rb") as f:
                f.seek(bas)
                kalan = son - bas + 1
                while kalan > 0:
                    parca = f.read(min(1 << 20, kalan))
                    if not parca:
                        break
                    self.wfile.write(parca)
                    kalan -= len(parca)
        except (BrokenPipeError, ConnectionResetError):
            pass  # tarayıcı seek yapınca bağlantıyı koparır, normal

    def do_HEAD(self):
        """Tarayıcı medya ön-denetimi: gövdesiz üstbilgi."""
        if not self._origin_ok():
            return self._json({"hata": "origin izinli değil"}, 403)
        yol = urlparse(self.path).path
        m = re.match(r"^/(media|file)/([a-f0-9]{10})$", yol)
        job = JOBS.get(m.group(2)) if m else None
        if not job or not job.get("dosya") or not os.path.exists(job["dosya"]):
            self.send_response(404)
            self._cors()
            self.end_headers()
            return
        self.send_response(200)
        self._cors()
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(os.path.getsize(job["dosya"])))
        self.end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        # Chrome Private/Local Network Access preflight'ı
        if self.headers.get("Access-Control-Request-Private-Network") == "true":
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_GET(self):
        if not self._origin_ok():
            return self._json({"hata": "origin izinli değil"}, 403)
        yol = urlparse(self.path).path

        if yol == "/health":
            return self._json({
                "ok": True, "surum": 2,
                "ytdlp": bool(YTDLP),
                "ffmpeg": bool(FFMPEG),
                "whisper": os.path.exists(VENV_PY),
                "klasor": INDIR_DIR,
            })

        if yol == "/jobs":
            with KILIT:
                liste = [JOBS[j] for j in JOBS_SIRA if j in JOBS]
            return self._json(liste[:50])

        # medya akışı: tarayıcıda oynatma (Range/seek destekli)
        m = re.match(r"^/media/([a-f0-9]{10})$", yol)
        if m:
            job = JOBS.get(m.group(1))
            if not job or not job.get("dosya") or not os.path.exists(job["dosya"]):
                return self._json({"hata": "dosya yok"}, 404)
            return self._medya_akit(job["dosya"])

        # transkript içeriği: indirme yerine sitede kopyalanabilir metin
        m = re.match(r"^/icerik/([a-f0-9]{10})$", yol)
        if m:
            job = JOBS.get(m.group(1))
            if not job or not job.get("dosya") or not os.path.exists(job["dosya"]):
                return self._json({"hata": "dosya yok"}, 404)
            if not job["dosya"].endswith(".txt"):
                return self._json({"hata": "bu iş metin değil"}, 400)
            try:
                with open(job["dosya"], encoding="utf-8", errors="replace") as f:
                    metin = f.read(2_000_000)
            except Exception as e:
                return self._json({"hata": f"okunamadı: {e}"}, 500)
            return self._json({"metin": metin})

        m = re.match(r"^/file/([a-f0-9]{10})$", yol)
        if m:
            job = JOBS.get(m.group(1))
            if not job or not job.get("dosya") or not os.path.exists(job["dosya"]):
                return self._json({"hata": "dosya yok"}, 404)
            d = job["dosya"]
            ad = os.path.basename(d)
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.path.getsize(d)))
            # RFC 5987: türkçe/boşluklu dosya adları için
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" +
                             re.sub(r"[^A-Za-z0-9._-]", lambda c: "%%%02X" % ord(c.group(0)[0])
                                    if ord(c.group(0)[0]) < 128 else
                                    "".join("%%%02X" % b for b in c.group(0).encode("utf-8")), ad))
            self.end_headers()
            with open(d, "rb") as f:
                shutil.copyfileobj(f, self.wfile)
            return

        return self._json({"hata": "bulunamadı"}, 404)

    def do_POST(self):
        if not self._origin_ok():
            return self._json({"hata": "origin izinli değil"}, 403)
        yol = urlparse(self.path).path

        if yol == "/job":
            try:
                n = int(self.headers.get("Content-Length", 0))
                veri = json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return self._json({"hata": "geçersiz istek"}, 400)
            url = (veri.get("url") or "").strip()
            tur = veri.get("tur") or "video"
            if tur not in ("video", "ses", "transkript", "transkript-zamanli"):
                return self._json({"hata": "geçersiz tür"}, 400)
            if not re.match(r"^https?://", url):
                return self._json({"hata": "geçerli bir bağlantı yapıştır (https://…)"}, 400)
            return self._json({"id": yeni_job(url, tur)})

        m = re.match(r"^/iptal/([a-f0-9]{10})$", yol)
        if m:
            jid = m.group(1)
            p = PROCLAR.get(jid)
            if p:
                try:
                    p.terminate()
                except Exception:
                    pass
            guncelle(jid, durum="iptal", asama="")
            return self._json({"ok": True})

        # tekli/toplu silme: kayıt + diskteki dosya birlikte silinir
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
                p = PROCLAR.pop(jid, None)
                if p:
                    try:
                        p.terminate()
                    except Exception:
                        pass
                dosya = job.get("dosya")
                if dosya and os.path.exists(dosya):
                    try:
                        os.remove(dosya)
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
        print(f"Downloader already running (port {PORT}).")
        return
    print(f"Downloader server ready -> http://127.0.0.1:{PORT}")
    print(f"Downloads folder: {INDIR_DIR}")
    sunucu.serve_forever()


if __name__ == "__main__":
    main()
