"""Domain objects and serialization for the capture station.

The system intentionally has no database.  Every durable fact is a small
JSON ticket/manifest file or an immutable directory of test photo bytes.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from .errors import ValidationError

MAX_PHOTOS_PER_SUBMISSION = 10_000
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
SAFE_PAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def validate_identifier(value: str, kind: str = "identifier") -> str:
    if not isinstance(value, str) or not SAFE_ID_RE.fullmatch(value):
        raise ValueError(
            f"unsafe {kind}: {value!r}; use 1-128 chars from [A-Za-z0-9_.-] "
            "and start with an alphanumeric character"
        )
    if value in {".", ".."}:
        raise ValueError(f"unsafe {kind}: {value!r}")
    return value


def validate_page_name(page: str) -> str:
    if not isinstance(page, str) or not SAFE_PAGE_RE.fullmatch(page):
        raise ValueError(
            f"unsafe page name: {page!r}; use 1-64 chars from [A-Za-z0-9_-]"
        )
    return page


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(value: Any) -> bytes:
    """Deterministic JSON used for fingerprints and persisted manifests."""
    return (
        json_dumps(value, sort_keys=True, separators=(",", ":"))
        .encode("utf-8")
    )


def json_dumps(
    value: Any,
    *,
    sort_keys: bool = False,
    indent: int | None = None,
    separators: tuple[str, str] | None = None,
) -> str:
    import json

    return json.dumps(
        value,
        sort_keys=sort_keys,
        indent=indent,
        separators=separators,
        ensure_ascii=False,
        allow_nan=False,
    )


@dataclass(frozen=True)
class PhotoInput:
    """One captured photo.

    In this simulator ``data`` stands in for the camera's image bytes.  Real
    deployments would stream the same bytes into the staging directory.
    """

    page: str
    sequence: int
    data: bytes
    filename: str | None = None

    def __post_init__(self) -> None:
        validate_page_name(self.page)
        if not isinstance(self.sequence, int) or isinstance(self.sequence, bool):
            raise ValueError("photo sequence must be an integer")
        if self.sequence < 0 or self.sequence > 10_000_000:
            raise ValueError("photo sequence is outside the supported range")
        if not isinstance(self.data, (bytes, bytearray)):
            raise TypeError("photo data must be bytes")
        if not self.data:
            raise ValueError("test photo bytes must not be empty")
        if self.filename is not None:
            # Filenames are generated from page/sequence; a caller-supplied
            # name is only accepted if it is a plain safe basename.
            name = self.filename
            if "/" in name or "\x00" in name or name in {".", ".."}:
                raise ValueError(f"unsafe photo filename: {name!r}")

    @property
    def digest(self) -> str:
        return sha256_bytes(bytes(self.data))

    @property
    def generated_name(self) -> str:
        suffix = ".bin"
        if self.filename and self.filename.lower().endswith((".jpg", ".jpeg", ".png", ".tif", ".tiff")):
            suffix = self.filename[self.filename.rfind(".") :]
        return f"{self.sequence:08d}{suffix}"


@dataclass(frozen=True)
class SubmitRequest:
    operation_id: str
    repair_id: str
    photos: tuple[PhotoInput, ...]
    client: str = "paper-restoration-station"
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_identifier(self.operation_id, "operation_id")
        validate_identifier(self.repair_id, "repair_id")
        if not self.client or not isinstance(self.client, str):
            raise ValueError("client must be a non-empty string")
        if not isinstance(self.metadata, Mapping):
            raise TypeError("metadata must be a mapping")
        if len(self.photos) == 0:
            raise ValueError("a repair submission must contain at least one photo")
        if len(self.photos) > MAX_PHOTOS_PER_SUBMISSION:
            raise ValidationError(
                f"one submission may contain at most {MAX_PHOTOS_PER_SUBMISSION} photos; "
                f"got {len(self.photos)}"
            )
        seen: set[tuple[str, int]] = set()
        for photo in self.photos:
            key = (photo.page, photo.sequence)
            if key in seen:
                raise ValueError(f"duplicate photo for page={photo.page!r}, sequence={photo.sequence}")
            seen.add(key)

    @classmethod
    def from_iterable(
        cls,
        operation_id: str,
        repair_id: str,
        photos: Iterable[PhotoInput],
        client: str = "paper-restoration-station",
        metadata: Mapping[str, Any] | None = None,
    ) -> "SubmitRequest":
        return cls(
            operation_id=operation_id,
            repair_id=repair_id,
            photos=tuple(photos),
            client=client,
            metadata=dict(metadata or {}),
        )

    def fingerprint(self) -> str:
        """Stable identity of the logical operation payload.

        The fingerprint includes each photo's page, sequence, length and
        SHA-256.  It does not include filesystem paths or timestamps.
        """
        payload = {
            "schema": "capture-submit-request/v1",
            "operation_id": self.operation_id,
            "repair_id": self.repair_id,
            "client": self.client,
            "metadata": self.metadata,
            "photos": [
                {
                    "page": p.page,
                    "sequence": p.sequence,
                    "name": p.generated_name,
                    "size": len(p.data),
                    "sha256": p.digest,
                }
                for p in sorted(self.photos, key=lambda p: (p.page, p.sequence))
            ],
        }
        return hashlib.sha256(canonical_json(payload)).hexdigest()

    def pages(self) -> tuple[str, ...]:
        return tuple(sorted({p.page for p in self.photos}))

    def total_bytes(self) -> int:
        return sum(len(p.data) for p in self.photos)


@dataclass(frozen=True)
class PhotoInfo:
    page: str
    sequence: int
    name: str
    rel_path: str
    size: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "sequence": self.sequence,
            "name": self.name,
            "path": self.rel_path,
            "size": self.size,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PhotoInfo":
        return cls(
            page=str(data["page"]),
            sequence=int(data["sequence"]),
            name=str(data["name"]),
            rel_path=str(data["path"]),
            size=int(data["size"]),
            sha256=str(data["sha256"]),
        )


@dataclass(frozen=True)
class PageDirectory:
    """The atomically published directory for one repair version."""

    repair_id: str
    version: int
    operation_id: str
    pages: Mapping[str, tuple[PhotoInfo, ...]]
    created_at: str
    schema: str = "paper-repair-page-directory/v1"

    @property
    def photo_count(self) -> int:
        return sum(len(items) for items in self.pages.values())

    @property
    def total_bytes(self) -> int:
        return sum(item.size for items in self.pages.values() for item in items)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "repair_id": self.repair_id,
            "version": self.version,
            "operation_id": self.operation_id,
            "created_at": self.created_at,
            "photo_count": self.photo_count,
            "total_bytes": self.total_bytes,
            "pages": {
                page: [photo.to_dict() for photo in sorted(items, key=lambda x: x.sequence)]
                for page, items in sorted(self.pages.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PageDirectory":
        pages: dict[str, tuple[PhotoInfo, ...]] = {}
        for page, entries in data["pages"].items():
            pages[page] = tuple(PhotoInfo.from_dict(entry) for entry in entries)
        return cls(
            repair_id=str(data["repair_id"]),
            version=int(data["version"]),
            operation_id=str(data["operation_id"]),
            pages=pages,
            created_at=str(data["created_at"]),
            schema=str(data.get("schema", "paper-repair-page-directory/v1")),
        )

    def photo(self, page: str, sequence: int) -> PhotoInfo:
        for item in self.pages.get(page, ()):
            if item.sequence == sequence:
                return item
        raise KeyError(f"photo not found: {page}/{sequence}")


@dataclass(frozen=True)
class SubmitResult:
    operation_id: str
    repair_id: str
    version: int
    group_rel: str
    page_directory_rel: str
    photo_count: int
    total_bytes: int
    pages: tuple[str, ...]
    committed_at: str
    idempotent_replay: bool = False
    resumed: bool = False

    @property
    def version_label(self) -> str:
        return f"v{self.version}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "repair_id": self.repair_id,
            "version": self.version,
            "version_label": self.version_label,
            "group_rel": self.group_rel,
            "page_directory_rel": self.page_directory_rel,
            "photo_count": self.photo_count,
            "total_bytes": self.total_bytes,
            "pages": list(self.pages),
            "committed_at": self.committed_at,
            "idempotent_replay": self.idempotent_replay,
            "resumed": self.resumed,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SubmitResult":
        return cls(
            operation_id=str(data["operation_id"]),
            repair_id=str(data["repair_id"]),
            version=int(data["version"]),
            group_rel=str(data["group_rel"]),
            page_directory_rel=str(data["page_directory_rel"]),
            photo_count=int(data["photo_count"]),
            total_bytes=int(data["total_bytes"]),
            pages=tuple(str(x) for x in data.get("pages", ())),
            committed_at=str(data["committed_at"]),
            idempotent_replay=bool(data.get("idempotent_replay", False)),
            resumed=bool(data.get("resumed", False)),
        )


@dataclass(frozen=True)
class ReadCredential:
    lease_id: str
    token: str
    repair_id: str
    version: int

    def to_json(self) -> str:
        return json_dumps(self.to_dict(), sort_keys=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "token": self.token,
            "repair_id": self.repair_id,
            "version": self.version,
        }

    @classmethod
    def from_json(cls, text: str | bytes) -> "ReadCredential":
        import json

        data = json.loads(text)
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReadCredential":
        return cls(
            lease_id=str(data["lease_id"]),
            token=str(data["token"]),
            repair_id=str(data["repair_id"]),
            version=int(data["version"]),
        )


@dataclass(frozen=True)
class RecoveryReport:
    operations_seen: int = 0
    committed_operations: int = 0
    completed_pending: int = 0
    pending_remaining: int = 0
    leases_active: int = 0
    withdrawals_seen: int = 0
    photo_list_calls: int = 0
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "operations_seen": self.operations_seen,
            "committed_operations": self.committed_operations,
            "completed_pending": self.completed_pending,
            "pending_remaining": self.pending_remaining,
            "leases_active": self.leases_active,
            "withdrawals_seen": self.withdrawals_seen,
            "photo_list_calls": self.photo_list_calls,
            "notes": list(self.notes),
        }
