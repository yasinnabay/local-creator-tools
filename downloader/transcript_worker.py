#!/usr/bin/env python3
"""
Transkript işçisi — İndirici sunucusu ayrı süreçte çalıştırır.
Downloader.app transcribe.py standardı: faster-whisper large-v3, en yüksek doğruluk.

Argümanlar:
    sys.argv[1] = girdi ses dosyası
    sys.argv[2] = çıktı txt dosyası
    sys.argv[3] = mod: "plain" (varsayılan) veya "timed"

Stdout protokolü (satır satır):
    LOAD_CACHED / LOAD_FRESH  — model durumu
    LANG:<kod>:<olasılık>     — algılanan dil
    DUR:<saniye>              — toplam süre (ilerleme için)
    SEG:<saniye>              — biten segment (ilerleme)
    DONE:<saniye>             — bitti
    ERR:<mesaj>               — hata
"""
import sys
import os


def fmt_ts(seconds: float) -> str:
    s = int(seconds)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def main():
    if len(sys.argv) < 3:
        print("ERR:bad_args", flush=True)
        sys.exit(2)

    audio_path = sys.argv[1]
    output_path = sys.argv[2]
    mode = sys.argv[3] if len(sys.argv) > 3 else "plain"

    if not os.path.exists(audio_path):
        print(f"ERR:audio_missing:{audio_path}", flush=True)
        sys.exit(2)

    # model önbellekte mi (ilk seferde ~3GB iner, kullanıcıya doğru mesaj için)
    hf_cache = os.path.expanduser("~/.cache/huggingface/hub")
    model_dir = os.path.join(hf_cache, "models--Systran--faster-whisper-large-v3")
    bin_path = os.path.join(model_dir, "snapshots")
    cached = False
    if os.path.isdir(bin_path):
        for snap in os.listdir(bin_path):
            if os.path.exists(os.path.join(bin_path, snap, "model.bin")):
                cached = True
                break
    print("LOAD_CACHED" if cached else "LOAD_FRESH", flush=True)

    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        print(f"ERR:import:{e}", flush=True)
        sys.exit(2)

    # large-v3 + int8: Downloader.app ile aynı kalite/hız ayarı
    model = WhisperModel("large-v3", device="cpu", compute_type="int8")

    segments, info = model.transcribe(
        audio_path,
        beam_size=5,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500),
        condition_on_previous_text=False,
    )

    print(f"LANG:{info.language}:{info.language_probability:.2f}", flush=True)
    print(f"DUR:{info.duration:.1f}", flush=True)

    plain_lines = []
    timed_lines = []
    last_progress = -1.0
    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        plain_lines.append(text)
        timed_lines.append(f"[{fmt_ts(seg.start)}] {text}")
        if seg.end - last_progress >= 1.0:
            print(f"SEG:{seg.end:.1f}", flush=True)
            last_progress = seg.end

    if mode == "timed":
        body = "\n".join(timed_lines)
    else:
        body = " ".join(plain_lines).strip()

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(body + "\n")

    print(f"DONE:{info.duration:.1f}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"ERR:runtime:{type(e).__name__}:{e}", flush=True)
        sys.exit(1)
