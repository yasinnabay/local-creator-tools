#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Radar: follow every update in your field (part of local-creator-tools).

- Watches topic-based RSS/Atom feeds AND plain pages with no feed
  (sentence-level diff on content change, e.g. platform policy pages).
- New items get a one-sentence AI summary (free NVIDIA-hosted LLM; optional).
- Scans every 3 hours + on demand; history persists on disk.
- Binds to 127.0.0.1 only; accepts requests only from allowed origins.
"""
import datetime
import hashlib
import html
import json
import os
import re
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PORT = 8767
HOME = os.path.expanduser("~")
BASE_DIR = os.path.join(HOME, ".creator-tools", "radar")
os.makedirs(BASE_DIR, exist_ok=True)
KAYNAK_DOSYA = os.path.join(BASE_DIR, "kaynaklar.json")
ITEM_DOSYA = os.path.join(BASE_DIR, "items.json")
SAYFA_DOSYA = os.path.join(BASE_DIR, "sayfalar.json")


UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Radar/1"
NVIDIA_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
TARAMA_ARALIGI = 3 * 3600   # otomatik tarama: 3 saat
MAX_ITEM = 500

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


def nvidia_key_yukle():
    """NVIDIA key from this tool's config.json (see config.json.example)."""
    try:
        with open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d.get("nvidia_key", ""), d.get("model", "nvidia/nemotron-3-ultra-550b-a55b")
    except Exception:
        return "", "nvidia/nemotron-3-ultra-550b-a55b"


NVIDIA_KEY, MODEL = nvidia_key_yukle()

# ---------------- durum ----------------
KILIT = threading.Lock()
KAYNAKLAR = {}      # konu -> [{ad,url}]
ITEMS = {}          # id -> item
SIRA = []           # id listesi (yeni once)
SON_TARAMA = 0.0
TARANIYOR = False
SON_HATA = ""


def kaynak_yukle():
    global KAYNAKLAR
    try:
        with open(KAYNAK_DOSYA, encoding="utf-8") as f:
            KAYNAKLAR = json.load(f)
    except Exception:
        KAYNAKLAR = {}


def kaynak_kaydet():
    try:
        with open(KAYNAK_DOSYA, "w", encoding="utf-8") as f:
            json.dump(KAYNAKLAR, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def item_yukle():
    global ITEMS, SIRA, SON_TARAMA
    try:
        with open(ITEM_DOSYA, encoding="utf-8") as f:
            d = json.load(f)
        ITEMS = d.get("items", {})
        SIRA = [i for i in d.get("sira", []) if i in ITEMS]
        SON_TARAMA = d.get("son_tarama", 0.0)
    except Exception:
        ITEMS, SIRA, SON_TARAMA = {}, [], 0.0


def item_kaydet():
    try:
        with KILIT:
            gov = json.dumps({"items": ITEMS, "sira": SIRA, "son_tarama": SON_TARAMA},
                             ensure_ascii=False)
        with open(ITEM_DOSYA, "w", encoding="utf-8") as f:
            f.write(gov)
    except Exception:
        pass


SAYFALAR = {}   # url -> {"hash":..., "metin":...} (sayfa-izleme temel durumu)


def sayfa_yukle():
    global SAYFALAR
    try:
        with open(SAYFA_DOSYA, encoding="utf-8") as f:
            SAYFALAR = json.load(f)
    except Exception:
        SAYFALAR = {}


def sayfa_kaydet():
    try:
        with open(SAYFA_DOSYA, "w", encoding="utf-8") as f:
            json.dump(SAYFALAR, f, ensure_ascii=False)
    except Exception:
        pass


kaynak_yukle()
item_yukle()
sayfa_yukle()

# ---------------- yardimcilar ----------------


def http_getir(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def temizle(metin, sinir=400):
    """HTML etiketlerini soy, boslugu topla, kes."""
    metin = html.unescape(re.sub(r"<[^>]+>", " ", metin or ""))
    metin = re.sub(r"\s+", " ", metin).strip()
    return metin[:sinir]


def tarih_coz(s):
    s = (s or "").strip()
    try:
        return parsedate_to_datetime(s).isoformat()
    except Exception:
        pass
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).isoformat()
    except Exception:
        return datetime.datetime.now().astimezone().isoformat()


def feed_coz(raw):
    """RSS 2.0 + Atom girdilerini ortak bicime cevir."""
    root = ET.fromstring(raw)
    girdiler = [el for el in root.iter() if el.tag.split("}")[-1] in ("item", "entry")]
    out = []
    for g in girdiler[:15]:
        baslik = link = tarih = ozet = ""
        for c in g.iter():
            if c is g:
                continue
            t = c.tag.split("}")[-1]
            if t == "title" and not baslik:
                baslik = (c.text or "").strip()
            elif t == "link" and not link:
                link = (c.get("href") or c.text or "").strip()
            elif t in ("pubDate", "published", "updated") and not tarih:
                tarih = (c.text or "").strip()
            elif t in ("description", "summary", "content") and not ozet:
                ozet = (c.text or "").strip()
        if not (baslik or link):
            continue
        out.append({"baslik": temizle(baslik, 200), "link": link,
                    "tarih": tarih_coz(tarih), "ozet": temizle(ozet, 400)})
    return out


def sayfa_metin(url):
    """Sayfanin gorunur metnini cikar (script/style soyulur, etiketler atilir)."""
    raw = http_getir(url).decode("utf-8", errors="replace")
    raw = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?is)<!--.*?-->", " ", raw)
    metin = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    # oturum kimligi gibi her istekte degisen uzun sayilari at (sahte-degisiklik onlemi)
    metin = re.sub(r"\d{8,}", "", metin)
    return re.sub(r"\s+", " ", metin).strip()


def sayfa_fark(eski, yeni):
    """Cumle bazli fark: eklenenler + cikanlar (kisa metin olarak)."""
    e = re.split(r"(?<=[.!?])\s+", eski)
    y = re.split(r"(?<=[.!?])\s+", yeni)
    e_kume, y_kume = set(e), set(y)
    eklenen = [c for c in y if c not in e_kume and len(c) > 25][:12]
    cikan = [c for c in e if c not in y_kume and len(c) > 25][:8]
    parcalar = []
    if eklenen:
        parcalar.append("YENİ: " + " | ".join(eklenen))
    if cikan:
        parcalar.append("KALDIRILAN: " + " | ".join(cikan))
    return "\n".join(parcalar)[:1500]


def sayfa_izle(konu, k):
    """Sayfa tipli kaynak: degisiklik varsa item uret. Yeni item'lari dondurur."""
    url = k["url"]
    metin = sayfa_metin(url)
    if len(metin) < 200:
        raise RuntimeError("sayfa metni cikarilamayacak kadar kisa")
    h = hashlib.md5(metin.encode("utf-8")).hexdigest()
    onceki = SAYFALAR.get(url)
    simdi = datetime.datetime.now().astimezone().isoformat()
    yeni_itemlar = []
    if onceki is None:
        # temel cizgi: izleme basladi kaydi (okundu isaretli, sadece bilgi)
        iid = hashlib.md5(("temel:" + url).encode("utf-8")).hexdigest()[:12]
        with KILIT:
            if iid not in ITEMS:
                ITEMS[iid] = {
                    "id": iid, "konu": konu, "kaynak": k.get("ad", ""),
                    "baslik": "İzlemeye alındı: " + k.get("ad", url),
                    "link": url, "tarih": simdi,
                    "ozet": "Bu sayfa artık izleniyor; içerik değişince burada göreceksin.",
                    "ozet_tr": "Sayfa izlemeye alındı; değişiklik olunca Türkçe özetle bildirilecek.",
                    "okundu": True, "eklendi": time.time(),
                }
    elif onceki.get("hash") != h:
        fark = sayfa_fark(onceki.get("metin", ""), metin) or "İçerik değişti (fark metni çıkarılamadı)."
        iid = hashlib.md5((url + h).encode("utf-8")).hexdigest()[:12]
        with KILIT:
            if iid not in ITEMS:
                ITEMS[iid] = {
                    "id": iid, "konu": konu, "kaynak": k.get("ad", ""),
                    "baslik": "Sayfa güncellendi: " + k.get("ad", url),
                    "link": url, "tarih": simdi,
                    "ozet": fark, "ozet_tr": "",
                    "okundu": False, "eklendi": time.time(),
                }
                yeni_itemlar.append(ITEMS[iid])
    SAYFALAR[url] = {"hash": h, "metin": metin[:60000]}
    return yeni_itemlar


def json_ayikla(metin):
    metin = re.sub(r"^```(?:json)?", "", metin.strip()).strip()
    metin = re.sub(r"```$", "", metin).strip()
    a, b = metin.find("["), metin.rfind("]")
    if a != -1 and b != -1:
        metin = metin[a:b + 1]
    return json.loads(metin)


def ozetle(yeniler):
    """Yeni maddelere nemotron ile tek cumlelik Turkce ozet yaz (10'arli batch)."""
    if not NVIDIA_KEY:
        return
    SYS = ("Sen Turkce bir haber ozetleyicisisin. YouTube kanali isleten bir icerik ureticisi "
           "icin her maddeye TEK cumlelik Turkce ozet yaz (onun isini nasil etkiledigine odaklan). "
           "Icerigi 'YENİ:'/'KALDIRILAN:' ile baslayan sayfa-degisikligi maddelerinde en fazla iki "
           "cumleyle NEYIN degistigini somut aktar. Uzun tire kullanma. SADECE gecerli JSON array "
           'dondur: [{"id":"...","ozet":"..."}]')
    for bi in range(0, len(yeniler), 10):
        blok = yeniler[bi:bi + 10]
        liste = [{"id": i["id"], "baslik": i["baslik"], "icerik": i["ozet"]} for i in blok]
        try:
            govde = json.dumps({
                "model": MODEL,
                "messages": [{"role": "system", "content": SYS},
                             {"role": "user", "content": json.dumps(liste, ensure_ascii=False)}],
                "temperature": 0.2, "top_p": 0.95, "max_tokens": 2000, "stream": False,
            }).encode("utf-8")
            req = urllib.request.Request(
                NVIDIA_URL, data=govde, method="POST",
                headers={"Authorization": "Bearer " + NVIDIA_KEY,
                         "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as r:
                d = json.loads(r.read().decode("utf-8"))
            for satir in json_ayikla(d["choices"][0]["message"]["content"]):
                iid = str(satir.get("id", ""))
                with KILIT:
                    if iid in ITEMS:
                        ITEMS[iid]["ozet_tr"] = str(satir.get("ozet", ""))[:300]
        except Exception:
            continue  # ozet olmadan da liste calisir


def tara():
    """Tum kaynaklari tara, yeni maddeleri ekle, ozetle, kaydet."""
    global TARANIYOR, SON_TARAMA, SON_HATA
    with KILIT:
        if TARANIYOR:
            return
        TARANIYOR = True
    hatalar = []
    yeniler = []
    try:
        for konu, kaynaklar in list(KAYNAKLAR.items()):
            for k in kaynaklar:
                # sayfa-izleme tipi: RSS degil, icerik degisimi takibi
                if k.get("tip") == "sayfa":
                    try:
                        yeniler.extend(sayfa_izle(konu, k))
                    except Exception as e:
                        hatalar.append(f"{k.get('ad', k['url'])}: {type(e).__name__}")
                    continue
                try:
                    girdiler = feed_coz(http_getir(k["url"]))
                except Exception as e:
                    hatalar.append(f"{k.get('ad', k['url'])}: {type(e).__name__}")
                    continue
                for g in girdiler:
                    iid = hashlib.md5((g["link"] or g["baslik"]).encode("utf-8")).hexdigest()[:12]
                    with KILIT:
                        if iid in ITEMS:
                            continue
                        ITEMS[iid] = {
                            "id": iid, "konu": konu, "kaynak": k.get("ad", ""),
                            "baslik": g["baslik"], "link": g["link"],
                            "tarih": g["tarih"], "ozet": g["ozet"], "ozet_tr": "",
                            "okundu": False, "eklendi": time.time(),
                        }
                    yeniler.append(ITEMS[iid])
        # siralama: tarih (yeni once) + boyut siniri
        with KILIT:
            global SIRA
            SIRA = sorted(ITEMS.keys(), key=lambda i: ITEMS[i]["tarih"], reverse=True)
            for fazla in SIRA[MAX_ITEM:]:
                ITEMS.pop(fazla, None)
            SIRA = SIRA[:MAX_ITEM]
        SON_TARAMA = time.time()
        SON_HATA = "; ".join(hatalar)[:200]
        item_kaydet()
        sayfa_kaydet()
        # ozeti eksik kalanlari da (onceki basarisiz batch'ler dahil) yeniden dene
        with KILIT:
            eksikler = [ITEMS[i] for i in SIRA if i in ITEMS and not ITEMS[i]["ozet_tr"]][:40]
        if eksikler:
            ozetle(eksikler)
            item_kaydet()
    finally:
        with KILIT:
            TARANIYOR = False


def dongusel_tarama():
    time.sleep(10)  # acilista once sunucu otursun
    while True:
        try:
            tara()
        except Exception:
            pass
        time.sleep(TARAMA_ARALIGI)


threading.Thread(target=dongusel_tarama, daemon=True).start()

# ---------------- HTTP ----------------


class Istek(BaseHTTPRequestHandler):
    server_version = "Radar/1"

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

    def _govde(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return None

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        if self.headers.get("Access-Control-Request-Private-Network") == "true":
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_GET(self):
        if not self._origin_ok():
            return self._json({"hata": "origin izinli değil"}, 403)
        yol = urlparse(self.path).path

        if yol == "/health":
            return self._json({
                "ok": True, "surum": 1, "ai": bool(NVIDIA_KEY), "model": MODEL,
                "konu_sayisi": len(KAYNAKLAR),
                "kaynak_sayisi": sum(len(v) for v in KAYNAKLAR.values()),
                "son_tarama": SON_TARAMA, "taraniyor": TARANIYOR,
            })

        if yol == "/items":
            with KILIT:
                liste = [ITEMS[i] for i in SIRA if i in ITEMS]
                konular = []
                for konu in KAYNAKLAR:
                    okunmamis = sum(1 for x in liste if x["konu"] == konu and not x["okundu"])
                    konular.append({"ad": konu, "okunmamis": okunmamis,
                                    "kaynak_sayisi": len(KAYNAKLAR[konu])})
            return self._json({"son": SON_TARAMA, "taraniyor": TARANIYOR,
                               "hata": SON_HATA, "konular": konular, "items": liste[:300]})

        if yol == "/kaynaklar":
            return self._json(KAYNAKLAR)

        return self._json({"hata": "bulunamadı"}, 404)

    def do_POST(self):
        if not self._origin_ok():
            return self._json({"hata": "origin izinli değil"}, 403)
        yol = urlparse(self.path).path

        if yol == "/yenile":
            threading.Thread(target=tara, daemon=True).start()
            return self._json({"ok": True})

        if yol == "/okundu":
            v = self._govde()
            if v is None:
                return self._json({"hata": "geçersiz istek"}, 400)
            with KILIT:
                if v.get("hepsi"):
                    konu = v.get("konu") or None
                    for x in ITEMS.values():
                        if konu is None or x["konu"] == konu:
                            x["okundu"] = True
                else:
                    for iid in v.get("ids") or []:
                        if iid in ITEMS:
                            ITEMS[iid]["okundu"] = True
            item_kaydet()
            return self._json({"ok": True})

        if yol == "/sil":
            v = self._govde()
            if v is None:
                return self._json({"hata": "geçersiz istek"}, 400)
            with KILIT:
                for iid in v.get("ids") or []:
                    ITEMS.pop(iid, None)
                    if iid in SIRA:
                        SIRA.remove(iid)
            item_kaydet()
            return self._json({"ok": True})

        if yol == "/kaynak-ekle":
            v = self._govde()
            if not v or not (v.get("konu") or "").strip() or not (v.get("url") or "").strip():
                return self._json({"hata": "konu ve RSS adresi gerekli"}, 400)
            konu = v["konu"].strip()
            url = v["url"].strip()
            tip = "sayfa" if v.get("tip") == "sayfa" else "rss"
            if not re.match(r"^https?://", url):
                return self._json({"hata": "geçerli bir adres yapıştır (https://…)"}, 400)
            # once dogrula: kaynak okunabiliyor mu?
            girdi_sayisi = 0
            if tip == "rss":
                try:
                    girdiler = feed_coz(http_getir(url))
                    if not girdiler:
                        return self._json({"hata": "adres açıldı ama RSS/Atom girdisi bulunamadı; sayfa izleme tipini dene"}, 400)
                    girdi_sayisi = len(girdiler)
                except Exception as e:
                    return self._json({"hata": f"kaynak okunamadı: {type(e).__name__}"}, 400)
            else:
                try:
                    metin = sayfa_metin(url)
                    if len(metin) < 200:
                        return self._json({"hata": "sayfadan yeterli metin çıkarılamadı"}, 400)
                except Exception as e:
                    return self._json({"hata": f"sayfa okunamadı: {type(e).__name__}"}, 400)
            ad = (v.get("ad") or "").strip() or urlparse(url).netloc
            with KILIT:
                KAYNAKLAR.setdefault(konu, [])
                if any(k["url"] == url for k in KAYNAKLAR[konu]):
                    return self._json({"hata": "bu kaynak zaten ekli"}, 400)
                kayit = {"ad": ad, "url": url}
                if tip == "sayfa":
                    kayit["tip"] = "sayfa"
                KAYNAKLAR[konu].append(kayit)
            kaynak_kaydet()
            threading.Thread(target=tara, daemon=True).start()
            return self._json({"ok": True, "girdi_sayisi": girdi_sayisi, "tip": tip})

        if yol == "/kaynak-sil":
            v = self._govde()
            if not v:
                return self._json({"hata": "geçersiz istek"}, 400)
            konu, url = v.get("konu", ""), v.get("url", "")
            with KILIT:
                if konu in KAYNAKLAR:
                    KAYNAKLAR[konu] = [k for k in KAYNAKLAR[konu] if k["url"] != url]
                    if not KAYNAKLAR[konu]:
                        del KAYNAKLAR[konu]
            kaynak_kaydet()
            return self._json({"ok": True})

        return self._json({"hata": "bulunamadı"}, 404)


def main():
    try:
        sunucu = ThreadingHTTPServer(("127.0.0.1", PORT), Istek)
    except OSError:
        print(f"Radar already running (port {PORT}).")
        return
    print(f"Radar server ready -> http://127.0.0.1:{PORT}")
    print(f"Konular: {', '.join(KAYNAKLAR) or 'yok'} | AI özet: {'açık' if NVIDIA_KEY else 'kapalı'}")
    sunucu.serve_forever()


if __name__ == "__main__":
    main()
