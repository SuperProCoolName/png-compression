import argparse
import math
from pathlib import Path

from PIL import Image

# Отключаем ограничение Pillow на очень большие изображения.
# Если вам это не нужно, закомментируйте строку.
Image.MAX_IMAGE_PIXELS = None

# Используем MiB: 1024 * 1024.
# Если хотите считать 1 MB как 1_000_000 байт, замените на MB = 1_000_000
MB = 1_000_000


def human(size: int) -> str:
    return f"{size / MB:.2f} MB"


def quiet_unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def is_inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def iter_png(folder: Path, recursive: bool):
    if recursive:
        for p in folder.rglob("*"):
            if p.is_file() and p.suffix.lower() == ".png":
                yield p
    else:
        for p in folder.iterdir():
            if p.is_file() and p.suffix.lower() == ".png":
                yield p


def save_png(img: Image.Image, path: Path) -> None:
    """
    Сохраняет PNG с максимальным сжатием.
    Некоторые режимы изображения переводит в более стандартные.
    """
    icc_profile = img.info.get("icc_profile")

    if img.mode in ("CMYK", "YCbCr", "LAB", "HSV"):
        img = img.convert("RGB")
    elif img.mode in ("I;16", "I;16L", "I;16B", "I"):
        # 16-bit/integer grayscale -> 8-bit.
        # Если есть информация о прозрачности, конвертируем в RGBA.
        img = img.convert("RGBA" if "transparency" in img.info else "RGB")

    save_kwargs = {
        "format": "PNG",
        "optimize": True,
        "compress_level": 9,
    }

    if icc_profile:
        save_kwargs["icc_profile"] = icc_profile

    img.save(path, **save_kwargs)


def compress_png(src: Path, dst: Path, target_bytes: int):
    """
    Сжимает PNG до target_bytes или меньше.
    Сначала пробует оптимизацию без изменения размера.
    Если не помогает — уменьшает разрешение.
    """
    with Image.open(src) as im:
        im.load()

        # Шаг 1: пробуем сжать без изменения пикселей.
        save_png(im, dst)

        if dst.stat().st_size <= target_bytes:
            return True, "только оптимизация, разрешение не менялось"

        # Шаг 2: если не хватило — уменьшаем разрешение итерациями.
        work = im

        if work.mode == "P":
            # Палитру с прозрачностью безопаснее конвертировать в RGBA перед ресайзом.
            work = work.convert("RGBA")
        elif work.mode not in ("RGB", "RGBA", "L", "LA", "1"):
            work = work.convert("RGBA")

        orig_w, orig_h = work.size
        last_size = dst.stat().st_size

        # Примерная начальная оценка масштаба.
        # Размер PNG примерно зависит от количества пикселей, поэтому sqrt.
        scale = math.sqrt(target_bytes / last_size) * 0.90
        scale = max(0.05, min(scale, 0.95))

        for _ in range(40):
            new_w = max(1, int(orig_w * scale))
            new_h = max(1, int(orig_h * scale))

            resized = work.resize((new_w, new_h), Image.LANCZOS)
            save_png(resized, dst)

            last_size = dst.stat().st_size

            if last_size <= target_bytes:
                return True, f"уменьшено до {new_w}x{new_h}"

            # Корректируем масштаб для следующей попытки.
            factor = math.sqrt(target_bytes / last_size) * 0.90
            if factor >= 1.0:
                factor = 0.85

            scale *= factor
            scale = max(scale, 0.01)

            if new_w == 1 and new_h == 1:
                break

        return (
            last_size <= target_bytes,
            f"не удалось, последний вес {human(last_size)}",
        )


def main():
    parser = argparse.ArgumentParser(
        description="Сжимает PNG файлы больше threshold-mb до target-mb.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    parser.add_argument("folder", type=Path, help="Папка с PNG файлами")
    parser.add_argument(
        "--threshold-mb",
        type=float,
        default=10.0,
        help="Обрабатывать файлы больше этого размера",
    )
    parser.add_argument(
        "--target-mb", type=float, default=9.0, help="Целевой размер файла"
    )
    parser.add_argument(
        "--recursive", action="store_true", help="Искать PNG во вложенных папках"
    )
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="Перезаписывать исходные файлы. Без этого флага создается отдельная выходная папка.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Куда сохранять результат, если не используется --in-place",
    )

    args = parser.parse_args()

    folder = args.folder.expanduser().resolve()

    if not folder.is_dir():
        raise SystemExit(f"Папка не найдена: {folder}")

    if args.threshold_mb <= 0 or args.target_mb <= 0:
        raise SystemExit("threshold-mb и target-mb должны быть больше 0")

    threshold_bytes = int(args.threshold_mb * MB)
    target_bytes = int(args.target_mb * MB)

    if target_bytes >= threshold_bytes:
        print(
            "Внимание: target-mb должен быть меньше threshold-mb, иначе обработка может не иметь смысла."
        )

    out_root = None

    if not args.in_place:
        if args.output_dir:
            out_root = args.output_dir.expanduser().resolve()
        else:
            out_root = folder / "compressed"

        out_root.mkdir(parents=True, exist_ok=True)

    ok_count = 0
    skip_count = 0
    fail_count = 0

    for src in iter_png(folder, args.recursive):
        src = src.resolve()

        # Чтобы при рекурсии не обрабатывать уже созданные сжатые файлы.
        if out_root and is_inside(src, out_root):
            continue

        try:
            size = src.stat().st_size
        except OSError as e:
            print(f"[ОШИБКА] {src}: {e}")
            fail_count += 1
            continue

        if size < threshold_bytes:
            print(f"[ПРОПУСК] {src} ({human(size)}) <= {args.threshold_mb:.2f} MB")
            skip_count += 1
            continue

        if args.in_place:
            tmp = src.with_name(src.name + ".tmp.png")

            try:
                ok, info = compress_png(src, tmp, target_bytes)

                if ok:
                    tmp.replace(src)
                    new_size = src.stat().st_size
                    print(
                        f"[ГОТОВО] {src} ({human(size)} -> {human(new_size)}; {info})"
                    )
                    ok_count += 1
                else:
                    quiet_unlink(tmp)
                    print(f"[НЕ ВЫШЛО] {src}: {info}")
                    fail_count += 1

            except Exception as e:
                quiet_unlink(tmp)
                print(f"[ОШИБКА] {src}: {e}")
                fail_count += 1

        else:
            rel = src.relative_to(folder)
            dst = out_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)

            try:
                ok, info = compress_png(src, dst, target_bytes)

                if ok:
                    new_size = dst.stat().st_size
                    print(
                        f"[ГОТОВО] {src} -> {dst} ({human(size)} -> {human(new_size)}; {info})"
                    )
                    ok_count += 1
                else:
                    quiet_unlink(dst)
                    print(f"[НЕ ВЫШЛО] {src}: {info}")
                    fail_count += 1

            except Exception as e:
                quiet_unlink(dst)
                print(f"[ОШИБКА] {src}: {e}")
                fail_count += 1

    print("\nИтог:")
    print(f"  сжато: {ok_count}")
    print(f"  пропущено: {skip_count}")
    print(f"  ошибок/неудач: {fail_count}")

    if out_root:
        print(f"  результат лежит в: {out_root}")


if __name__ == "__main__":
    main()
