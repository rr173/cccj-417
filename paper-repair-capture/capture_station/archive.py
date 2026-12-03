"""Photo archive layout and immutable page-directory handling."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .errors import GroupNotReadableError
from .faults import FaultController, FaultPoints
from .fs import Disk, atomic_write_bytes, persist_directory_tree
from .model import (
    PageDirectory,
    PhotoInfo,
    SubmitRequest,
    json_dumps,
    now_iso,
    sha256_bytes,
)
from .stores import Layout


@dataclass(frozen=True)
class StagedPhotos:
    stage_dir: Path
    entries: tuple[PhotoInfo, ...]
    pages: tuple[str, ...]
    photo_count: int
    total_bytes: int


class PhotoArchive:
    def __init__(self, disk: Disk, layout: Layout):
        self.disk = disk
        self.layout = layout

    def stage_request(self, request: SubmitRequest, fault: FaultController | None = None) -> StagedPhotos:
        """Copy all test photo bytes into a lock-free staging directory.

        No operation/repair lock is held here.  Photo files are written to
        their private staging paths without per-file atomic rename overhead;
        after all bytes are copied, every file is fsynced and the staging
        directory tree is fsynced.  A crash before that boundary leaves only
        private partial staging state, never a published group.
        """

        nonce = secrets.token_hex(6)
        stage_dir = (
            self.layout.staging
            / request.repair_id
            / f"{request.operation_id}-{nonce}"
        )
        self.disk.mkdir(stage_dir, parents=True, exist_ok=True)
        # Persist the staging repair directory entry and the new attempt entry.
        self.disk.fsync_dir(self.layout.staging)
        self.disk.fsync_dir(stage_dir.parent)

        entries: list[PhotoInfo] = []
        ordered = sorted(request.photos, key=lambda p: (p.page, p.sequence))
        for photo in ordered:
            page_dir = stage_dir / "pages" / photo.page
            self.disk.mkdir(page_dir, parents=True, exist_ok=True)
            name = photo.generated_name
            rel_path = (Path("pages") / photo.page / name).as_posix()
            target = stage_dir / rel_path
            self.disk.write_bytes(target, bytes(photo.data))
            entries.append(
                PhotoInfo(
                    page=photo.page,
                    sequence=photo.sequence,
                    name=name,
                    rel_path=rel_path,
                    size=len(photo.data),
                    sha256=photo.digest,
                )
            )

        # Persist file contents first, then all directory entries in the known
        # two-page staging tree.  This replaces per-photo parent fsyncs while
        # retaining the same persistence boundary.
        for entry in entries:
            self.disk.fsync_file(stage_dir / entry.rel_path)
        persist_directory_tree(self.disk, stage_dir)
        if fault is not None:
            fault.hit(FaultPoints.PHOTOS_STAGED, self.disk)

        return StagedPhotos(
            stage_dir=stage_dir,
            entries=tuple(entries),
            pages=request.pages(),
            photo_count=len(entries),
            total_bytes=request.total_bytes(),
        )

    def build_directory(
        self,
        *,
        repair_id: str,
        version: int,
        operation_id: str,
        entries: Sequence[PhotoInfo],
        created_at: str | None = None,
    ) -> PageDirectory:
        pages: dict[str, list[PhotoInfo]] = {}
        for entry in entries:
            pages.setdefault(entry.page, []).append(entry)
        return PageDirectory(
            repair_id=repair_id,
            version=version,
            operation_id=operation_id,
            pages={page: tuple(items) for page, items in pages.items()},
            created_at=created_at or now_iso(),
        )

    def write_page_directory(self, stage_dir: Path, directory: PageDirectory) -> Path:
        path = Path(stage_dir) / "page-directory.json"
        atomic_write_bytes(
            self.disk,
            path,
            (json_dumps(directory.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )
        return path

    def group_dir(self, repair_id: str, version: int) -> Path:
        return self.layout.groups / repair_id / f"v{version}"

    def page_directory_path(self, group_dir: Path) -> Path:
        return Path(group_dir) / "page-directory.json"

    def read_page_directory(self, group_dir: str | Path) -> PageDirectory:
        path = self.page_directory_path(group_dir)
        if not self.disk.exists(path):
            raise GroupNotReadableError(f"page directory is missing: {path}")
        try:
            data = json.loads(self.disk.read_bytes(path).decode("utf-8"))
            return PageDirectory.from_dict(data)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise GroupNotReadableError(f"invalid page directory at {path}: {exc}") from exc

    def verify_group(
        self,
        group_dir: str | Path,
        directory: PageDirectory | None = None,
        *,
        check_hashes: bool = True,
    ) -> PageDirectory:
        group_path = Path(group_dir)
        catalog = directory or self.read_page_directory(group_path)
        for entries in catalog.pages.values():
            for info in entries:
                photo_path = group_path / info.rel_path
                if not self.disk.exists(photo_path):
                    raise GroupNotReadableError(
                        f"missing photo directory entry: {photo_path} ({info.page}/{info.sequence})"
                    )
                data = self.disk.read_bytes(photo_path)
                if len(data) != info.size:
                    raise GroupNotReadableError(
                        f"photo size mismatch for {info.rel_path}: "
                        f"got {len(data)}, expected {info.size}"
                    )
                if check_hashes and sha256_bytes(data) != info.sha256:
                    raise GroupNotReadableError(
                        f"photo hash mismatch for {info.rel_path}"
                    )
        return catalog

    def read_photo(self, group_dir: str | Path, info: PhotoInfo) -> bytes:
        path = Path(group_dir) / info.rel_path
        if not self.disk.exists(path):
            raise GroupNotReadableError(f"photo is missing: {path}")
        return self.disk.read_bytes(path)

    def reclaim_to_trash(self, group_dir: str | Path, *, repair_id: str, version: int) -> Path:
        """Atomically move a withdrawn unreferenced group into the trash."""
        group_path = Path(group_dir)
        trash_name = f"{repair_id}__v{version}__{secrets.token_hex(6)}"
        trash_path = self.layout.trash / trash_name
        self.disk.mkdir(self.layout.trash, parents=True, exist_ok=True)
        self.disk.rename(group_path, trash_path)
        # Persist both directory-entry changes (source removal and target add).
        self.disk.fsync_dir(group_path.parent)
        self.disk.fsync_dir(self.layout.trash)
        return trash_path

    def delete_tree(self, path: str | Path) -> None:
        self.disk.rmtree(path)
        self.disk.fsync_dir(Path(path).parent)
