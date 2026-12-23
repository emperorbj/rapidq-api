import io
import struct
import uuid
import zlib
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from rapidq.models import Job, JobStatus
from rapidq.workers.runner import process_job
from tests.conftest import MakeJob, StoredObject

RunJob = Any
ARTIST = 0x013B
ORIENTATION = 0x0112


def image_bytes(
    size: tuple[int, int], fmt: str = "JPEG", mode: str = "RGB", **save: Any
) -> bytes:
    image = Image.new(
        mode, size, (30, 120, 200, 255)[: len(mode)] if mode != "L" else 128
    )
    buffer = io.BytesIO()
    image.save(buffer, fmt, **save)
    return buffer.getvalue()


def png_header_only(width: int, height: int) -> bytes:
    # A tiny file whose header claims a huge image: a decompression bomb
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00"))
        + chunk(b"IEND", b"")
    )


def photo_with_exif(orientation: int) -> bytes:
    exif = Image.Exif()
    exif[ORIENTATION] = orientation
    exif[ARTIST] = "Ada"
    return image_bytes((300, 100), exif=exif)


@pytest.fixture
def run_job(db: Session, make_job: MakeJob, bucket: dict[str, StoredObject]) -> RunJob:
    def run(
        job_type: str, content: bytes, filename: str = "photo.jpg", **options: Any
    ) -> Job:
        job = make_job(type=job_type, payload={})
        key = f"{job.project_id}/uploads/{uuid.uuid4()}/{filename}"
        bucket[key] = StoredObject(content, "application/octet-stream")
        job.payload = {"input_key": key, **options}
        db.commit()
        process_job(db, job.id, worker_id="w1")
        db.expire_all()
        stored = db.get(Job, job.id)
        assert stored is not None
        return stored

    return run


def completed(job: Job) -> dict[str, Any]:
    assert job.status == JobStatus.COMPLETED, job.attempt_history[-1].error
    assert job.result is not None
    return job.result


def opened(bucket: dict[str, StoredObject], result: dict[str, Any]) -> Image.Image:
    return Image.open(io.BytesIO(bucket[result["output_key"]].body))


def failure(job: Job) -> str:
    assert job.status == JobStatus.FAILED, job.status
    assert job.attempts == 1, "bad input must fail without retrying"
    return job.attempt_history[-1].error or ""


# --- resize_image ------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"width": 100}, (100, 50)),
        ({"height": 50}, (100, 50)),
        ({"width": 100, "height": 100}, (100, 50)),
        ({"width": 1000}, (400, 200)),
        ({"width": 800, "allow_upscale": True}, (800, 400)),
        ({"width": 100, "height": 100, "mode": "fill"}, (100, 100)),
        ({"width": 800, "height": 800, "mode": "fill"}, (200, 200)),
    ],
    ids=[
        "fit-width",
        "fit-height",
        "fit-box",
        "no-upscale",
        "upscale",
        "fill",
        "fill-no-upscale",
    ],
)
def test_resize_sizes(
    run_job: RunJob,
    bucket: dict[str, StoredObject],
    options: dict[str, Any],
    expected: tuple[int, int],
) -> None:
    result = completed(run_job("resize_image", image_bytes((400, 200)), **options))
    assert (result["width"], result["height"]) == expected
    assert result["original"] == {"width": 400, "height": 200}
    assert opened(bucket, result).size == expected
    assert result["output_key"].endswith("/resized.jpg")
    assert bucket[result["output_key"]].content_type == "image/jpeg"


def test_exif_rotation_is_applied_and_metadata_dropped_by_default(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    # Orientation 6 means "rotate 90 degrees": stored 300x100, shown 100x300
    result = completed(run_job("resize_image", photo_with_exif(6), width=1000))
    image = opened(bucket, result)
    assert image.size == (100, 300)
    assert ARTIST not in image.getexif()


def test_metadata_can_be_kept_without_rotating_twice(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    result = completed(
        run_job("resize_image", photo_with_exif(6), width=1000, keep_metadata=True)
    )
    exif = opened(bucket, result).getexif()
    assert exif[ARTIST] == "Ada"
    assert exif.get(ORIENTATION, 1) == 1, "pixels are already upright"


def test_non_web_formats_default_to_png(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    result = completed(
        run_job(
            "resize_image",
            image_bytes((40, 20), "GIF", "P"),
            filename="a.gif",
            width=20,
        )
    )
    assert (result["format"], opened(bucket, result).format) == ("png", "PNG")


# --- compress_image ----------------------------------------------------------


def test_compress_reduces_size_and_caps_dimensions(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    noisy = Image.effect_noise((600, 400), 80).convert("RGB")
    buffer = io.BytesIO()
    noisy.save(buffer, "JPEG", quality=98)
    result = completed(
        run_job("compress_image", buffer.getvalue(), quality=30, max_dimension=300)
    )
    assert (result["width"], result["height"]) == (300, 200)
    assert result["original_bytes"] == len(buffer.getvalue())
    assert result["size_bytes"] < result["original_bytes"]
    assert result["reduction_percent"] > 50
    assert result["output_key"].endswith("/compressed.jpg")


# --- convert_image -----------------------------------------------------------


def test_transparency_becomes_the_background_colour_in_jpeg(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    image = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    result = completed(
        run_job(
            "convert_image",
            buffer.getvalue(),
            filename="logo.png",
            format="jpeg",
            background="#FF0000",
        )
    )
    assert (result["source_format"], result["format"]) == ("png", "jpeg")
    red, green, blue = opened(bucket, result).convert("RGB").getpixel((5, 5))  # type: ignore[misc]
    assert red > 240 and green < 15 and blue < 15
    assert result["output_key"].endswith("/converted.jpg")


def test_webp_keeps_transparency(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    # Fully opaque images lose their alpha channel in WebP, so use real transparency
    image = Image.new("RGBA", (10, 10), (30, 120, 200, 0))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    result = completed(
        run_job("convert_image", buffer.getvalue(), filename="a.png", format="webp")
    )
    converted = opened(bucket, result)
    assert (converted.format, converted.mode) == ("WEBP", "RGBA")
    assert bucket[result["output_key"]].content_type == "image/webp"


# --- generate_thumbnail ------------------------------------------------------


def test_thumbnails_keep_shape_by_default(
    run_job: RunJob, bucket: dict[str, StoredObject]
) -> None:
    result = completed(
        run_job("generate_thumbnail", image_bytes((800, 400)), sizes=[128, 64, 2048])
    )
    assert [(t["size"], t["width"], t["height"]) for t in result["thumbnails"]] == [
        (64, 64, 32),
        (128, 128, 64),
        (2048, 800, 400),
    ]
    first = result["thumbnails"][0]
    assert first["output_key"].endswith("/thumbnail_64x32.webp")
    assert opened(bucket, first).format == "WEBP"


def test_square_thumbnails(run_job: RunJob) -> None:
    result = completed(
        run_job(
            "generate_thumbnail",
            image_bytes((800, 400)),
            sizes=[64, 512],
            square=True,
            format="png",
        )
    )
    assert [(t["width"], t["height"]) for t in result["thumbnails"]] == [
        (64, 64),
        (400, 400),
    ]


# --- hostile and broken inputs -----------------------------------------------


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"just some text, renamed to .jpg", "not a supported image"),
        (image_bytes((400, 200))[:400], "damaged or truncated"),
        (png_header_only(100_000, 100_000), "larger than 40,000,000 pixels"),
        (png_header_only(8000, 6000), "8000 x 6000; the limit is 40,000,000 pixels"),
    ],
    ids=["not-an-image", "truncated", "pillow-bomb-limit", "our-pixel-cap"],
)
def test_bad_images_fail_permanently(
    run_job: RunJob, content: bytes, message: str
) -> None:
    assert message in failure(run_job("resize_image", content, width=10))


def test_image_jobs_go_to_the_images_queues(
    client: TestClient, key_headers: dict[str, str], sqs_messages: list[Any]
) -> None:
    response = client.post(
        "/v1/jobs",
        json={
            "type": "generate_thumbnail",
            "payload": {"input_key": "k"},
            "priority": "low",
        },
        headers=key_headers,
    )
    assert response.status_code == 202
    assert (sqs_messages[-1].worker_type, sqs_messages[-1].priority) == (
        "images",
        "low",
    )


@pytest.mark.parametrize(
    ("job_type", "payload", "message"),
    [
        ("resize_image", {}, "give width, height or both"),
        ("resize_image", {"width": 10, "mode": "fill"}, "needs both width and height"),
        ("generate_thumbnail", {"sizes": [64, 64]}, "sizes must be unique"),
        ("convert_image", {"format": "jpeg", "background": "red"}, "background"),
        ("convert_image", {}, "format"),
    ],
    ids=["no-size", "fill-one-side", "duplicate-sizes", "bad-colour", "no-format"],
)
def test_invalid_image_payloads_are_rejected(
    client: TestClient,
    key_headers: dict[str, str],
    job_type: str,
    payload: dict[str, Any],
    message: str,
) -> None:
    response = client.post(
        "/v1/jobs",
        json={"type": job_type, "payload": {"input_key": "k", **payload}},
        headers=key_headers,
    )
    assert response.status_code == 422
    assert message in response.text
