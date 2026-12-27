"""Stage complete files and publish exclusively, except for a verified revision."""

import ctypes
import errno
import os
import shutil
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex
from stat import S_ISREG

_NO_LINK = {
    errno.EXDEV,
    errno.EPERM,
    errno.EACCES,
    errno.EOPNOTSUPP,
    errno.ENOTSUP,
    errno.ENOSYS,
    errno.EMLINK,
}
_BLOCK = 1024 * 1024


def _version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def regular(path):
    info = path.lstat()
    if not S_ISREG(info.st_mode) or path.resolve(strict=True) != path:
        raise ValueError("拒绝非普通文件或符号链接")
    return info


def verify(path, expected):
    info = regular(path)
    if _version(info) != _version(expected):
        raise ValueError("交付期间文件发生变化")
    return info


@contextmanager
def open_source(path, expected):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        if _version(os.fstat(fd)) != _version(expected):
            raise ValueError("交付期间文件发生变化")
        yield file


def _identical(source, original, target, existing):
    if os.path.samestat(original, existing):
        return True
    if original.st_size != existing.st_size:
        return False
    # Only a restart after a cross-volume copy pays for a byte comparison.
    with open_source(source, original) as left, open_source(target, existing) as right:
        while chunk := left.read(_BLOCK):
            if chunk != right.read(_BLOCK):
                return False
        return not right.read(1)


def _publish(fd, temp, name):
    try:
        os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        return
    except OSError as exc:
        if exc.errno not in _NO_LINK:
            raise
    # An ordinary rename would silently replace a racing writer. Both supported
    # platforms expose exclusive rename through libc, absent from Python's os.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, flag = getattr(libc, "renameatx_np", None), 0x4  # RENAME_EXCL
    else:
        rename, flag = getattr(libc, "renameat2", None), 1  # RENAME_NOREPLACE
    if rename is None:
        raise ValueError("文件系统不支持安全交付")
    if rename(fd, os.fsencode(temp), fd, os.fsencode(name), flag):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _discard(fd, name, created):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if os.path.samestat(created, info):
            os.unlink(name, dir_fd=fd)
    except FileNotFoundError:
        pass  # Exclusive rename already consumed the temporary entry.


@dataclass(frozen=True)
class Revision:
    """An authorized anime upgrade must preserve the exact inode for rollback."""

    target: Path
    prior: os.stat_result
    backup: Path

    def reserve(self, fd):
        verify(self.target, self.prior)
        try:
            os.link(
                self.target.name,
                self.backup.name,
                src_dir_fd=fd,
                dst_dir_fd=fd,
                follow_symlinks=False,
            )
        except FileExistsError:
            # An interrupted attempt may already have linked this exact inode.
            pass
        except OSError as exc:
            if exc.errno in _NO_LINK:
                raise ValueError("无法安全备份原视频，已取消升级") from None
            raise
        verify(self.backup, self.prior)

    def replace(self, fd, temp):
        verify(self.backup, self.prior)
        verify(self.target, self.prior)
        os.replace(temp, self.target.name, src_dir_fd=fd, dst_dir_fd=fd)


@contextmanager
def _folder(path):
    original = path.lstat()
    if path.resolve(strict=True) != path:
        raise ValueError("拒绝目录链接")
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(os.fstat(fd), original):
            raise ValueError("交付期间目录发生变化")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _prepare(fd, source, original, target, revision):
    """Yield a commit step, or verify an earlier delivery without rewriting it."""
    verify(source, original)
    try:
        existing = regular(target)
    except FileNotFoundError:
        existing = None
    if existing is not None and not revision:
        if not _identical(source, original, target, existing):
            raise ValueError("保留已有文件，版本或字幕冲突")

        def recovered():
            verify(source, original)
            return verify(target, existing)

        yield recovered
        return

    folder = target.parent
    temp = ".delivery-" + token_hex(16) + ".part"
    # Only register cleanup after acquiring a scratch file we own. A name
    # collision must leave the other writer's inode untouched.
    with ExitStack() as cleanup:
        try:
            os.link(source, temp, dst_dir_fd=fd, follow_symlinks=False)
            created = os.stat(temp, dir_fd=fd, follow_symlinks=False)
            cleanup.callback(_discard, fd, temp, created)
            if _version(created) != _version(original):
                raise ValueError("交付期间文件发生变化")
        except OSError as exc:
            if exc.errno not in _NO_LINK:
                raise
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
            mode = (original.st_mode & 0o666) | 0o400
            with os.fdopen(os.open(temp, flags, mode, dir_fd=fd), "wb") as output:
                cleanup.callback(_discard, fd, temp, os.fstat(output.fileno()))
                with open_source(source, original) as reader:
                    shutil.copyfileobj(reader, output, _BLOCK)
                output.flush()
                os.fsync(output.fileno())
                created = os.fstat(output.fileno())
                if created.st_size != original.st_size:
                    raise OSError(errno.EIO, "复制未完成")

        def commit():
            verify(source, original)
            verify(folder / temp, created)
            if not os.path.samestat(os.fstat(fd), folder.lstat()):
                raise ValueError("交付期间目录发生变化")
            if revision:
                revision.replace(fd, temp)
            else:
                _publish(fd, temp, target.name)
            return verify(target, created)

        yield commit


@contextmanager
def staged(files, revision=None):
    """Hold only one destination descriptor per folder, even with many captions."""
    with ExitStack() as stack:
        folders = {}
        commits = []
        for source, original, target in files:
            if target.parent not in folders:
                folders[target.parent] = stack.enter_context(_folder(target.parent))
            fd = folders[target.parent]
            replace = revision if revision and target == revision.target else None
            commits.append(
                stack.enter_context(_prepare(fd, source, original, target, replace))
            )
        if revision:
            revision.reserve(folders[revision.target.parent])
        yield commits
