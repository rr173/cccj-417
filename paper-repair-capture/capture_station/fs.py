"""Filesystem abstraction with a real local backend and a power-loss model.

The station protocol only depends on :class:`Disk`.  :class:`LocalDisk`
uses the operating system's atomic rename/replace and ``fsync`` calls.
:class:`SimulatedPowerDisk` keeps a separate durable tree: writes and
directory changes are volatile until the corresponding explicit ``fsync``
call.  ``power_cycle()`` discards everything that was not persisted, which
lets the fault simulator reproduce the required ordering, including a
directory rename acknowledgement before the parent directory entry is
persisted.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import os
import shutil
import threading
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Protocol

from .errors import CaptureStationError


class Disk(Protocol):
    list_calls: int

    def exists(self, path: str | os.PathLike[str]) -> bool: ...

    def is_dir(self, path: str | os.PathLike[str]) -> bool: ...

    def mkdir(
        self,
        path: str | os.PathLike[str],
        *,
        parents: bool = True,
        exist_ok: bool = True,
    ) -> None: ...

    def write_bytes(self, path: str | os.PathLike[str], data: bytes) -> None: ...

    def read_bytes(self, path: str | os.PathLike[str]) -> bytes: ...

    def rename(self, src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None: ...

    def replace(self, src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None: ...

    def unlink(self, path: str | os.PathLike[str], *, missing_ok: bool = False) -> None: ...

    def rmtree(self, path: str | os.PathLike[str]) -> None: ...

    def list_names(self, path: str | os.PathLike[str]) -> list[str]: ...

    def fsync_file(self, path: str | os.PathLike[str]) -> None: ...

    def fsync_dir(self, path: str | os.PathLike[str]) -> None: ...

    @contextmanager
    def lock(self, path: str | os.PathLike[str]) -> Iterator[None]: ...

    def power_cycle(self) -> None: ...


def norm_path(path: str | os.PathLike[str]) -> str:
    text = os.fspath(path)
    if not text:
        raise ValueError("empty path")
    if not text.startswith("/"):
        # The station always passes absolute roots, but keeping this strict
        # makes the memory backend's tree semantics predictable.
        text = os.path.abspath(text)
    return PurePosixPath(text).as_posix()


class LocalDisk:
    """Production-ish disk backend for the local capture station."""

    def __init__(self) -> None:
        self.list_calls = 0
        self.listed_paths: list[str] = []
        self._lock_guard = threading.Lock()
        self._thread_locks: dict[str, threading.RLock] = {}

    def exists(self, path: str | os.PathLike[str]) -> bool:
        return os.path.exists(os.fspath(path))

    def is_dir(self, path: str | os.PathLike[str]) -> bool:
        return os.path.isdir(os.fspath(path))

    def mkdir(
        self,
        path: str | os.PathLike[str],
        *,
        parents: bool = True,
        exist_ok: bool = True,
    ) -> None:
        Path(path).mkdir(parents=parents, exist_ok=exist_ok)

    def write_bytes(self, path: str | os.PathLike[str], data: bytes) -> None:
        with open(path, "wb") as handle:
            handle.write(data)

    def read_bytes(self, path: str | os.PathLike[str]) -> bytes:
        with open(path, "rb") as handle:
            return handle.read()

    def rename(self, src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        os.rename(os.fspath(src), os.fspath(dst))

    def replace(self, src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        os.replace(os.fspath(src), os.fspath(dst))

    def unlink(self, path: str | os.PathLike[str], *, missing_ok: bool = False) -> None:
        try:
            os.unlink(os.fspath(path))
        except FileNotFoundError:
            if not missing_ok:
                raise

    def rmtree(self, path: str | os.PathLike[str]) -> None:
        shutil.rmtree(os.fspath(path))

    def list_names(self, path: str | os.PathLike[str]) -> list[str]:
        normalized = norm_path(path)
        self.list_calls += 1
        self.listed_paths.append(normalized)
        return os.listdir(os.fspath(path))

    def fsync_file(self, path: str | os.PathLike[str]) -> None:
        fd = os.open(os.fspath(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def fsync_dir(self, path: str | os.PathLike[str]) -> None:
        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        fd = os.open(os.fspath(path), flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @contextmanager
    def lock(self, path: str | os.PathLike[str]) -> Iterator[None]:
        lock_path = Path(path)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def power_cycle(self) -> None:
        raise CaptureStationError(
            "LocalDisk performs real OS writes and cannot model an instantaneous "
            "power loss; use SimulatedPowerDisk for the fault matrix or the "
            "subprocess fault worker for process-crash tests."
        )


class _MemNode:
    __slots__ = (
        "name",
        "is_dir",
        "data",
        "persisted_data",
        "children",
    )

    def __init__(self, name: str, *, is_dir: bool):
        self.name = name
        self.is_dir = is_dir
        self.data: bytes = b""
        # None means no file content has ever been explicitly fsynced.
        self.persisted_data: bytes | None = None
        self.children: dict[str, _MemNode] = {}

    def copy_state(self) -> "_MemNode":
        node = _MemNode(self.name, is_dir=self.is_dir)
        node.data = bytes(self.data)
        node.persisted_data = None if self.persisted_data is None else bytes(self.persisted_data)
        node.children = {name: child.copy_state() for name, child in self.children.items()}
        return node


class SimulatedPowerDisk:
    """In-memory filesystem with explicit persistence and power cycling."""

    def __init__(self) -> None:
        self.live_root = _MemNode("", is_dir=True)
        self.durable_root = _MemNode("", is_dir=True)
        self.list_calls = 0
        self.listed_paths: list[str] = []
        self.power_cycles = 0
        self._lock_guard = threading.Lock()
        self._thread_locks: dict[str, threading.RLock] = {}

    # -- path traversal -------------------------------------------------

    @staticmethod
    def _parts(path: str | os.PathLike[str]) -> list[str]:
        text = norm_path(path)
        parts = PurePosixPath(text).parts
        return [part for part in parts if part not in ("/", "")]

    def _live_node(self, path: str | os.PathLike[str]) -> _MemNode:
        node = self.live_root
        for part in self._parts(path):
            try:
                node = node.children[part]
            except KeyError as exc:
                raise FileNotFoundError(f"no such path: {norm_path(path)}") from exc
        return node

    def _durable_node(self, path: str | os.PathLike[str]) -> _MemNode:
        node = self.durable_root
        for part in self._parts(path):
            try:
                node = node.children[part]
            except KeyError as exc:
                raise FileNotFoundError(f"no durable path: {norm_path(path)}") from exc
        return node

    def _parent_and_name(
        self, path: str | os.PathLike[str], *, root: _MemNode, create_parent: bool = False
    ) -> tuple[_MemNode, str]:
        parts = self._parts(path)
        if not parts:
            raise ValueError(f"cannot operate on filesystem root: {path!r}")
        parent = root
        for part in parts[:-1]:
            child = parent.children.get(part)
            if child is None:
                if not create_parent:
                    raise FileNotFoundError(f"no such parent directory: {path!r}")
                child = _MemNode(part, is_dir=True)
                parent.children[part] = child
            if not child.is_dir:
                raise NotADirectoryError(f"not a directory: {part}")
            parent = child
        return parent, parts[-1]

    # -- Disk implementation -------------------------------------------

    def exists(self, path: str | os.PathLike[str]) -> bool:
        try:
            self._live_node(path)
            return True
        except FileNotFoundError:
            return False

    def is_dir(self, path: str | os.PathLike[str]) -> bool:
        try:
            return self._live_node(path).is_dir
        except FileNotFoundError:
            return False

    def mkdir(
        self,
        path: str | os.PathLike[str],
        *,
        parents: bool = True,
        exist_ok: bool = True,
    ) -> None:
        try:
            node = self._live_node(path)
        except FileNotFoundError:
            parent, name = self._parent_and_name(
                path, root=self.live_root, create_parent=parents
            )
            if name in parent.children:
                if not exist_ok:
                    raise FileExistsError(f"path exists: {path}")
                return
            parent.children[name] = _MemNode(name, is_dir=True)
            return
        if not node.is_dir:
            raise FileExistsError(f"path exists and is not a directory: {path}")
        if not exist_ok:
            raise FileExistsError(f"directory exists: {path}")

    def write_bytes(self, path: str | os.PathLike[str], data: bytes) -> None:
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("data must be bytes")
        try:
            node = self._live_node(path)
        except FileNotFoundError:
            parent, name = self._parent_and_name(
                path, root=self.live_root, create_parent=True
            )
            node = _MemNode(name, is_dir=False)
            parent.children[name] = node
        if node.is_dir:
            raise IsADirectoryError(f"is a directory: {path}")
        node.data = bytes(data)

    def read_bytes(self, path: str | os.PathLike[str]) -> bytes:
        node = self._live_node(path)
        if node.is_dir:
            raise IsADirectoryError(f"is a directory: {path}")
        return bytes(node.data)

    def rename(self, src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        src_text, dst_text = norm_path(src), norm_path(dst)
        src_parent, src_name = self._parent_and_name(src, root=self.live_root)
        if src_name not in src_parent.children:
            raise FileNotFoundError(f"no such source: {src_text}")
        dst_parent, dst_name = self._parent_and_name(dst, root=self.live_root, create_parent=True)
        if dst_name in dst_parent.children:
            raise FileExistsError(f"destination exists: {dst_text}")
        node = src_parent.children.pop(src_name)
        node.name = dst_name
        dst_parent.children[dst_name] = node

    def replace(self, src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        src_parent, src_name = self._parent_and_name(src, root=self.live_root)
        if src_name not in src_parent.children:
            raise FileNotFoundError(f"no such source: {norm_path(src)}")
        dst_parent, dst_name = self._parent_and_name(dst, root=self.live_root, create_parent=True)
        if dst_name in dst_parent.children:
            del dst_parent.children[dst_name]
        node = src_parent.children.pop(src_name)
        node.name = dst_name
        dst_parent.children[dst_name] = node

    def unlink(self, path: str | os.PathLike[str], *, missing_ok: bool = False) -> None:
        try:
            parent, name = self._parent_and_name(path, root=self.live_root)
            node = parent.children.get(name)
            if node is None:
                raise FileNotFoundError(path)
            if node.is_dir:
                raise IsADirectoryError(f"cannot unlink directory: {path}")
            del parent.children[name]
        except FileNotFoundError:
            if not missing_ok:
                raise

    def rmtree(self, path: str | os.PathLike[str]) -> None:
        parent, name = self._parent_and_name(path, root=self.live_root)
        if name not in parent.children:
            raise FileNotFoundError(f"no such path: {norm_path(path)}")
        del parent.children[name]

    def list_names(self, path: str | os.PathLike[str]) -> list[str]:
        normalized = norm_path(path)
        node = self._live_node(path)
        if not node.is_dir:
            raise NotADirectoryError(normalized)
        self.list_calls += 1
        self.listed_paths.append(normalized)
        return sorted(node.children)

    def fsync_file(self, path: str | os.PathLike[str]) -> None:
        node = self._live_node(path)
        if node.is_dir:
            raise IsADirectoryError(f"is a directory: {path}")
        node.persisted_data = bytes(node.data)

    def fsync_dir(self, path: str | os.PathLike[str]) -> None:
        live_dir = self._live_node(path)
        if not live_dir.is_dir:
            raise NotADirectoryError(norm_path(path))

        # Make sure the durable model has a directory node for this exact
        # directory.  Its own parent entry is normally persisted by an
        # fsync of the parent; syncing here also makes root/path calls simple.
        try:
            durable_dir = self._durable_node(path)
            if not durable_dir.is_dir:
                raise NotADirectoryError(f"durable path is not a directory: {path}")
        except FileNotFoundError:
            parent, name = self._parent_and_name(
                path, root=self.durable_root, create_parent=True
            )
            durable_dir = _MemNode(name, is_dir=True)
            parent.children[name] = durable_dir

        current_names = set(live_dir.children)
        for name in list(durable_dir.children):
            if name not in current_names:
                # A deletion/rename-away is not durable until this fsync.
                del durable_dir.children[name]

        for name, live_child in live_dir.children.items():
            if live_child.is_dir:
                durable_child = durable_dir.children.get(name)
                if durable_child is None or not durable_child.is_dir:
                    durable_child = _MemNode(name, is_dir=True)
                    durable_dir.children[name] = durable_child
                # Child directory contents are synced by fsyncing that child
                # directory explicitly, mirroring real directory inodes.
            else:
                if live_child.persisted_data is None:
                    # The directory entry may be visible, but its file bytes
                    # have not been explicitly persisted.  A power cycle is
                    # allowed to lose them; omit the durable file.
                    durable_dir.children.pop(name, None)
                    continue
                durable_file = durable_dir.children.get(name)
                if durable_file is None or durable_file.is_dir:
                    durable_file = _MemNode(name, is_dir=False)
                    durable_dir.children[name] = durable_file
                durable_file.data = bytes(live_child.persisted_data)
                durable_file.persisted_data = bytes(live_child.persisted_data)

    def power_cycle(self) -> None:
        """Simulate loss of power and reboot into the last persisted state."""
        self.live_root = copy.deepcopy(self.durable_root)
        self.power_cycles += 1

    @contextmanager
    def lock(self, path: str | os.PathLike[str]) -> Iterator[None]:
        key = norm_path(path)
        with self._lock_guard:
            lock = self._thread_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._thread_locks[key] = lock
        lock.acquire()
        try:
            yield
        finally:
            lock.release()


def atomic_write_bytes(disk: Disk, path: str | os.PathLike[str], data: bytes) -> None:
    """Write ``path`` atomically and persist both file data and directory entry.

    The temporary file is fsynced before ``replace``; the destination parent
    directory is fsynced after the rename.  This is the persistence-first
    primitive used for every JSON ticket/manifest and staged photo.
    """

    destination = Path(path)
    parent = destination.parent
    disk.mkdir(parent, parents=True, exist_ok=True)
    tmp_name = f".{destination.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    tmp_path = parent / tmp_name
    try:
        disk.write_bytes(tmp_path, data)
        disk.fsync_file(tmp_path)
        disk.replace(tmp_path, destination)
        disk.fsync_dir(parent)
    except BaseException:
        # Best-effort cleanup of an uncommitted temporary file.  If the disk
        # is a power-loss model and the failure is a simulated crash, this
        # code may not run because the injector raises after power_cycle().
        with contextlib.suppress(FileNotFoundError):
            disk.unlink(tmp_path, missing_ok=True)
        raise


def ensure_durable_directory(disk: Disk, path: str | os.PathLike[str]) -> None:
    """Create a directory and persist its entry in its parent directory."""

    directory = Path(path)
    disk.mkdir(directory, parents=True, exist_ok=True)
    disk.fsync_dir(directory.parent)


def persist_directory_tree(disk: Disk, path: str | os.PathLike[str]) -> None:
    """Fsync every directory in a known photo group.

    File bytes were already fsynced when written.  After a directory rename,
    fsyncing the moved tree's directories makes the whole new hierarchy
    durable in both the real backend and the explicit power model.  This
    traversal is restricted to one submission's immutable group; it is never
    used for global recovery or GC.
    """

    root = Path(path)
    disk.fsync_dir(root)
    for name in disk.list_names(root):
        child = root / name
        if disk.is_dir(child):
            persist_directory_tree(disk, child)
