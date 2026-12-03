"""A pinned, resumable read credential for one immutable old group."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from .archive import PhotoArchive
from .errors import LeaseError
from .model import PageDirectory, PhotoInfo, ReadCredential
from .stores import LeaseStore


@dataclass
class Reader:
    credential: ReadCredential
    archive: PhotoArchive
    leases: LeaseStore
    lease_record: dict[str, Any]

    @property
    def lease_id(self) -> str:
        return self.credential.lease_id

    @property
    def repair_id(self) -> str:
        return self.credential.repair_id

    @property
    def version(self) -> int:
        return self.credential.version

    @property
    def group_rel(self) -> str:
        return str(self.lease_record["group_rel"])

    @property
    def group_dir(self):
        return self.archive.layout.archive_root / self.group_rel

    def page_directory(self, *, refresh: bool = False) -> PageDirectory:
        if refresh or not hasattr(self, "_directory"):
            self._directory = self.archive.read_page_directory(self.group_dir)
            if self._directory.repair_id != self.repair_id or self._directory.version != self.version:
                raise LeaseError("lease points at a group whose directory identity changed")
        return self._directory

    def pages(self) -> tuple[str, ...]:
        return tuple(sorted(self.page_directory().pages))

    def list_photos(self, page: str | None = None) -> tuple[PhotoInfo, ...]:
        directory = self.page_directory()
        if page is None:
            return tuple(
                info
                for page_name in sorted(directory.pages)
                for info in sorted(directory.pages[page_name], key=lambda item: item.sequence)
            )
        if page not in directory.pages:
            raise KeyError(f"unknown page {page!r}; known pages: {self.pages()}")
        return tuple(sorted(directory.pages[page], key=lambda item: item.sequence))

    def read_photo(self, page: str, sequence: int, *, verify_hash: bool = True) -> bytes:
        directory = self.page_directory()
        info = directory.photo(page, sequence)
        data = self.archive.read_photo(self.group_dir, info)
        if verify_hash:
            import hashlib

            if hashlib.sha256(data).hexdigest() != info.sha256:
                raise LeaseError(f"pinned photo failed hash verification: {info.rel_path}")
        return data

    def iter_photos(self, page: str | None = None) -> Iterator[tuple[PhotoInfo, bytes]]:
        for info in self.list_photos(page):
            yield info, self.read_photo(info.page, info.sequence)

    def release(self) -> dict[str, Any]:
        record = self.leases.release(self.credential)
        # The credential remains a valid object syntactically, but future reads
        # must authenticate and fail because the lease is released.
        self.lease_record = record
        return record
