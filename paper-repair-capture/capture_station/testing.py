"""Deterministic test-byte helpers.

The real studio would capture JPEG/TIFF bytes from the portable camera.  In
this simulation every image is replaced by reproducible test bytes, which
makes crash/recovery and hash verification deterministic.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable

from .model import PhotoInput, SubmitRequest


def test_bytes(seed: str | int, size: int = 128) -> bytes:
    """Return ``size`` deterministic bytes derived from ``seed``."""
    if size < 1:
        raise ValueError("size must be positive")
    seed_text = str(seed)
    prefix = b"PAPER-REPAIR-TEST-PHOTO/v1\n"
    if size <= len(prefix):
        return prefix[:size]

    body = bytearray()
    counter = 0
    while len(body) < size - len(prefix):
        digest = hashlib.sha256(f"{seed_text}:{counter}".encode("utf-8")).digest()
        body.extend(digest)
        counter += 1
    return bytes(prefix + bytes(body[: size - len(prefix)]))


def deterministic_photo(
    page: str,
    sequence: int,
    *,
    seed: str | int | None = None,
    size: int = 128,
    filename: str | None = None,
) -> PhotoInput:
    if seed is None:
        seed = f"photo:{page}:{sequence}"
    return PhotoInput(
        page=page,
        sequence=sequence,
        data=test_bytes(f"{seed}:{page}:{sequence}", size),
        filename=filename,
    )


def make_photos(
    pages: Iterable[str] = ("front", "back"),
    *,
    per_page: int = 3,
    size: int = 128,
    seed_prefix: str = "repair",
) -> tuple[PhotoInput, ...]:
    photos: list[PhotoInput] = []
    for page in pages:
        for sequence in range(1, per_page + 1):
            photos.append(
                deterministic_photo(
                    page,
                    sequence,
                    seed=f"{seed_prefix}:{page}:{sequence}",
                    size=size,
                )
            )
    return tuple(photos)


def make_demo_request(
    operation_id: str,
    repair_id: str,
    *,
    pages: Iterable[str] = ("front", "back"),
    per_page: int = 3,
    size: int = 128,
    seed_prefix: str | None = None,
    client: str = "simulated-capture-station",
    metadata: dict | None = None,
) -> SubmitRequest:
    page_tuple = tuple(pages)
    if seed_prefix is None:
        seed_prefix = f"{repair_id}:{operation_id}"
    photos = make_photos(
        page_tuple,
        per_page=per_page,
        size=size,
        seed_prefix=seed_prefix,
    )
    return SubmitRequest(
        operation_id=operation_id,
        repair_id=repair_id,
        photos=photos,
        client=client,
        metadata=metadata or {"simulated": True, "pages": list(page_tuple)},
    )
