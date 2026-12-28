# -*- coding: utf-8 -*-
"""Подготовка окружения StreamCutter: ffmpeg, модели речи и GPU-движок (Vulkan whisper.cpp)."""
from __future__ import annotations

import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TOOLS = ROOT / "tools"
FFMPEG_DIR = TOOLS / "ffmpeg"
FFMPEG_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
    "ffmpeg-master-latest-win64-gpl.zip"
)


def have_ffmpeg() -> bool:
    return (FFMPEG_DIR / "ffmpeg.exe").is_file() and (FFMPEG_DIR / "ffprobe.exe").is_file()


def download_ffmpeg() -> None:
    print("  ffmpeg не найден — скачиваю сборку (~200 МБ, это может занять пару минут)…")
    FFMPEG_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = TOOLS / "ffmpeg.zip"

    def reporthook(block_num, block_size, total_size):
        if total_size and total_size > 0:
            done = min(total_size, block_num * block_size)
            pct = done * 100 // total_size
            sys.stdout.write(f"\r  ffmpeg: {pct}% ({done // (1024 * 1024)} / {total_size // (1024 * 1024)} МБ)")
            sys.stdout.flush()

    try:
        urllib.request.urlretrieve(FFMPEG_URL, zip_path, reporthook=reporthook)
    finally:
        sys.stdout.write("\n")

    try:
        with zipfile.ZipFile(zip_path) as zf:
            found = set()
            for name in zf.namelist():
                base = PurePosixPath(name).name
                if base in ("ffmpeg.exe", "ffprobe.exe"):
                    with zf.open(name) as src, open(FFMPEG_DIR / base, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    found.add(base)
        if not {"ffmpeg.exe", "ffprobe.exe"} <= found:
            raise RuntimeError("в архиве не найдены ffmpeg.exe/ffprobe.exe")
    finally:
        try:
            zip_path.unlink(missing_ok=True)
        except OSError:
            pass


def prepare_gpu() -> None:
    """GPU-распознавание (Vulkan whisper.cpp) и аппаратный энкодер видео."""
    try:
        from clipper import editor, stt
    except Exception as e:  # noqa: BLE001
        print(f"  GPU-компоненты: пропущено ({e})")
        return

    def logmsg(msg, level="info"):  # noqa: ANN001
        print("    " + str(msg))

    if stt.gpu_engine_installed():
        print("  GPU-распознавание (Vulkan whisper.cpp): уже установлено")
    else:
        print("  GPU-распознавание (Vulkan whisper.cpp): устанавливаю…")
        ok = stt.install_gpu_engine(log=logmsg)
        print("  GPU-распознавание: установлено" if ok else "  GPU-распознавание: не установлено (будет использован CPU)")

    if stt.gpu_engine_installed():
        if stt.ggml_model_ready("small"):
            print("  GPU-модель ggml-small: на месте")
        else:
            print("  GPU-модель ggml-small: скачиваю (~466 МБ)…")
            try:
                stt.ensure_ggml_model("small", log=logmsg)
                print("  GPU-модель ggml-small: готова")
            except Exception as e:  # noqa: BLE001
                print(f"  GPU-модель ggml-small: ошибка — {e}")

    try:
        hw = editor.detect_hw_encoder()
        if hw.get("ok"):
            print(f"  Аппаратный энкодер видео: {hw['label']} ({hw['encoder']})")
        else:
            print("  Аппаратный энкодер видео: недоступен (будет использован CPU libx264)")
    except Exception as e:  # noqa: BLE001
        print(f"  Аппаратный энкодер видео: проверить не удалось ({e})")


def main() -> int:
    if have_ffmpeg():
        print("  ffmpeg: уже установлен (tools\\ffmpeg)")
    else:
        try:
            download_ffmpeg()
            print("  ffmpeg: установлен (tools\\ffmpeg)")
        except Exception as e:  # noqa: BLE001
            print(f"  ffmpeg: ошибка загрузки — {e}")
            return 1

    model_dir = ROOT / "models" / "faster-whisper-small"
    if (model_dir / "model.bin").is_file():
        print("  CPU-модель речи faster-whisper-small: на месте")
    else:
        print("  CPU-модель речи: будет скачана автоматически при первом запуске нарезки (~460 МБ)")

    prepare_gpu()
    return 0


if __name__ == "__main__":
    sys.exit(main())
