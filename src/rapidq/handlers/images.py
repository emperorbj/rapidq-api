import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from rapidq.handlers.catalog import (
    CompressImagePayload,
    ConvertImagePayload,
    GenerateThumbnailPayload,
    ImageFormat,
    ImagePayload,
    JobContext,
    PermanentJobError,
    ResizeImagePayload,
)
from rapidq.handlers.files import download_input, upload_output

# Decompression-bomb cap: about 8000 x 5000; checked from the header before decoding
MAX_PIXELS = 40_000_000
# Only these decoders ever see untrusted files
ALLOWED_INPUTS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")
_PILLOW_NAMES: dict[ImageFormat, str] = {"jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}
_EXTENSIONS: dict[ImageFormat, str] = {"jpeg": "jpg", "png": "png", "webp": "webp"}
_CONTENT_TYPES: dict[ImageFormat, str] = {
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}
_RESAMPLE = Image.Resampling.LANCZOS


def _open_image(path: Path) -> tuple[Image.Image, str]:
    try:
        image = Image.open(path, formats=ALLOWED_INPUTS)
    except UnidentifiedImageError as exc:
        raise PermanentJobError(
            "File is not a supported image (JPEG, PNG, WebP, GIF, BMP or TIFF)"
        ) from exc
    except Image.DecompressionBombError as exc:
        # Pillow's own, larger limit can trip inside open() before our check below
        raise PermanentJobError(f"Image is larger than {MAX_PIXELS:,} pixels") from exc
    except OSError as exc:
        # After UnidentifiedImageError, which is a subclass of OSError
        raise PermanentJobError("Image is damaged or truncated") from exc
    width, height = image.size
    if width * height > MAX_PIXELS:
        raise PermanentJobError(
            f"Image is {width} x {height}; the limit is {MAX_PIXELS:,} pixels"
        )
    source_format = str(image.format)
    try:
        image.load()
        # Rotate by the EXIF orientation first, so dropping metadata can't turn photos sideways
        upright = ImageOps.exif_transpose(image)
    except (OSError, SyntaxError) as exc:
        raise PermanentJobError("Image is damaged or truncated") from exc
    return upright, source_format


def _output_format(payload: ImagePayload, source_format: str) -> ImageFormat:
    if payload.format:
        return payload.format
    by_pillow_name = {name: fmt for fmt, name in _PILLOW_NAMES.items()}
    return by_pillow_name.get(source_format, "png")


def _for_format(image: Image.Image, fmt: ImageFormat, background: str) -> Image.Image:
    if fmt != "jpeg":
        return (
            image
            if image.mode in ("RGB", "RGBA", "L", "LA", "P")
            else image.convert("RGBA")
        )
    # JPEG has no transparency: flatten onto the background colour
    if image.mode in ("RGBA", "LA", "P"):
        rgba = image.convert("RGBA")
        flat = Image.new("RGB", rgba.size, background)
        flat.paste(rgba, mask=rgba.getchannel("A"))
        return flat
    return image if image.mode in ("RGB", "L") else image.convert("RGB")


def _save(
    image: Image.Image,
    source: Image.Image,
    path: Path,
    fmt: ImageFormat,
    payload: ImagePayload,
) -> None:
    options: dict[str, Any] = {"optimize": True}
    if fmt in ("jpeg", "webp"):
        options["quality"] = payload.quality
    if payload.keep_metadata and (exif := source.info.get("exif")):
        options["exif"] = exif
    _for_format(image, fmt, payload.background).save(
        path, _PILLOW_NAMES[fmt], **options
    )


def _store(
    ctx: JobContext,
    image: Image.Image,
    source: Image.Image,
    directory: Path,
    stem: str,
    fmt: ImageFormat,
    payload: ImagePayload,
) -> dict[str, Any]:
    path = directory / f"{stem}.{_EXTENSIONS[fmt]}"
    _save(image, source, path, fmt, payload)
    return {
        "output_key": upload_output(ctx, path, path.name, _CONTENT_TYPES[fmt]),
        "format": fmt,
        "width": image.width,
        "height": image.height,
        "size_bytes": path.stat().st_size,
    }


def _scaled(
    image: Image.Image, width: int | None, height: int | None, upscale: bool
) -> Image.Image:
    # Largest size inside the box that keeps the image's shape
    scale = min(
        width / image.width if width else float("inf"),
        height / image.height if height else float("inf"),
    )
    if scale >= 1 and not upscale:
        return image.copy()
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    return image.resize(size, _RESAMPLE)


def resize_image(payload: ResizeImagePayload, ctx: JobContext) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as directory:
        source, source_format = _open_image(
            download_input(ctx, payload.input_key, Path(directory))
        )
        if payload.mode == "fill" and payload.width and payload.height:
            box = (payload.width, payload.height)
            if not payload.allow_upscale:
                # Without upscaling, never fill a box larger than the image itself
                shrink = min(1, source.width / box[0], source.height / box[1])
                box = (max(1, round(box[0] * shrink)), max(1, round(box[1] * shrink)))
            result = ImageOps.fit(source, box, _RESAMPLE)
        else:
            result = _scaled(
                source, payload.width, payload.height, payload.allow_upscale
            )
        fmt = _output_format(payload, source_format)
        return {
            "original": {"width": source.width, "height": source.height},
            **_store(ctx, result, source, Path(directory), "resized", fmt, payload),
        }


def compress_image(payload: CompressImagePayload, ctx: JobContext) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as directory:
        input_path = download_input(ctx, payload.input_key, Path(directory))
        original_bytes = input_path.stat().st_size
        source, source_format = _open_image(input_path)
        limit = payload.max_dimension
        result = _scaled(source, limit, limit, upscale=False) if limit else source
        fmt = _output_format(payload, source_format)
        stored = _store(
            ctx, result, source, Path(directory), "compressed", fmt, payload
        )
        saved = original_bytes - stored["size_bytes"]
        return {
            **stored,
            "original_bytes": original_bytes,
            # Negative when re-encoding made the file bigger (e.g. an already-optimised PNG)
            "reduction_percent": round(100 * saved / original_bytes, 1),
        }


def convert_image(payload: ConvertImagePayload, ctx: JobContext) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as directory:
        source, source_format = _open_image(
            download_input(ctx, payload.input_key, Path(directory))
        )
        stored = _store(
            ctx, source, source, Path(directory), "converted", payload.format, payload
        )
        return {"source_format": source_format.lower(), **stored}


def generate_thumbnail(
    payload: GenerateThumbnailPayload, ctx: JobContext
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as directory:
        source, source_format = _open_image(
            download_input(ctx, payload.input_key, Path(directory))
        )
        fmt = _output_format(payload, source_format)
        thumbnails = []
        for size in sorted(payload.sizes):
            if payload.square:
                side = min(size, source.width, source.height)
                thumb = ImageOps.fit(source, (side, side), _RESAMPLE)
            else:
                thumb = _scaled(source, size, size, upscale=False)
            stem = f"thumbnail_{thumb.width}x{thumb.height}"
            thumbnails.append(
                {
                    "size": size,
                    **_store(ctx, thumb, source, Path(directory), stem, fmt, payload),
                }
            )
        return {
            "original": {"width": source.width, "height": source.height},
            "thumbnails": thumbnails,
        }
