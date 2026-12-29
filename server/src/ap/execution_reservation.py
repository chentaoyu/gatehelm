"""GH-79 使用的单次执行占用库，导入和构造均不打开存储。

平台首次配置时调用 SQLiteExecutionReservation.initialize(path)，运行进程用同一
路径构造实例并传给 authorize_execution 的 reserve_execution。路径须由平台独立
配置，位于本机文件系统的私有目录。平台须隔离业务进程对路径及祖先的修改，禁止
运行中移动、替换或直接修改该库及日志。使用支持文件锁和扩展属性的 macOS 本地卷。
其他 SQLite 访问应在独立进程中只读执行。

提交回执丢失或进程退出后，用 reconcile 核对双键并另行核对进程状态。即使查到
精确匹配也不补发许可。旧尝试永不复用，GH-79 决定是否分配新 attempt。存储失效
时保持阻断，由平台恢复可信存储和历史占用记录。初始化失败可能留下文件供排查，
不应在执行路径调用初始化。接入回退须保留占用库，不得为旧尝试恢复执行资格。
中断留下的本库日志由下一次写连接交给 SQLite 回滚。只读连接遇到热日志时返回
存储错误。旧版遗留的无标记日志无法证明归属，须保持阻断并由平台核对恢复。
"""
from __future__ import annotations

import ctypes
import fcntl
import os
import re
import sqlite3
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Self

from .change_scope import ExecutionReservation
from .change_scope_plan import check_manifest_path

_SCOPE_ID = re.compile(r"scope:[0-9a-f]{32}")
_EXECUTION_KEY = re.compile(r"exec:[0-9a-f]{32}")
_APPLICATION_ID = 0x47485253  # GHRS
_VERSION = 1
_TIMEOUT = 2.0
_JOURNAL = "-journal"
_SIDECARS = (_JOURNAL, "-wal", "-shm")
_JOURNAL_OWNER = b"org.gatehelm.reservation-journal"
_JOURNAL_MAGIC = bytes.fromhex("d9d505f920a163d7")
_SCHEMA = """CREATE TABLE execution_reservations (
    scope_id TEXT NOT NULL PRIMARY KEY,
    execution_key TEXT NOT NULL UNIQUE
) WITHOUT ROWID"""
_SCHEMA_ENTRIES = [
    ("index", "sqlite_autoindex_execution_reservations_2", "execution_reservations", None),
    ("table", "execution_reservations", "execution_reservations", _SCHEMA),
]


class ReservationStatus(StrEnum):
    MATCHED = "matched"
    UNOCCUPIED = "unoccupied"
    CONFLICT = "conflict"


class ReservationStoreError(RuntimeError):
    """占用库无法安全打开或与本版本不兼容。"""


def _check_identity(scope_id: str, execution_key: str) -> None:
    if type(scope_id) is not str or _SCOPE_ID.fullmatch(scope_id) is None:
        raise ValueError("scope_id 须为契约生成的完整 scope:<32hex>")
    if type(execution_key) is not str or _EXECUTION_KEY.fullmatch(execution_key) is None:
        raise ValueError("execution_key 须为契约生成的完整 exec:<32hex>")


def _check_file(info: os.stat_result, *, writable: bool) -> None:
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
            or info.st_mode & 0o7077 or not info.st_mode & stat.S_IRUSR):
        raise ReservationStoreError("占用库及日志须为归当前用户独占的普通文件")
    if writable and not info.st_mode & stat.S_IWUSR:
        raise ReservationStoreError("占用库不可写")


@contextmanager
def _directory_access(parent: Path) -> Iterator[int]:
    if parent.resolve(strict=True) != parent:
        raise ReservationStoreError("占用库目录须为无符号链接的绝对路径")
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o7077:
            raise ReservationStoreError("占用库须位于当前用户的私有目录")
        # 锁定目录 inode，避免不同拼写或进程在检查之后抢建辅助文件。
        # 只读也串行，以免同进程关闭检查头部的 fd 时释放 SQLite 的 POSIX 锁。
        deadline = time.monotonic() + _TIMEOUT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ReservationStoreError("等待占用库目录锁超时") from exc
                time.sleep(min(0.01, remaining))
        yield fd
    finally:
        os.close(fd)


def _check_snapshot(db: sqlite3.Connection) -> None:
    # quick_check 不核对表数据与所有索引条目。完整检查随记录和索引增长，
    # 必须在与争用判定相同的事务快照里做，包括查询未命中的情况。
    entries = db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    ).fetchall()
    if entries != _SCHEMA_ENTRIES:
        raise ReservationStoreError("占用库表结构不兼容")
    if db.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]:
        raise ReservationStoreError("占用库完整性检查失败")
    for scope_id, execution_key in db.execute(
        "SELECT scope_id, execution_key FROM execution_reservations NOT INDEXED"
    ):
        try:
            _check_identity(scope_id, execution_key)
        except ValueError as exc:
            raise ReservationStoreError("占用库包含不符合契约的身份") from exc


def _matching_rows(db: sqlite3.Connection, scope_id: str, execution_key: str) -> list[tuple[str, str]]:
    return db.execute(
        "SELECT scope_id, execution_key FROM execution_reservations "
        "WHERE scope_id = ? OR execution_key = ?", (scope_id, execution_key),
    ).fetchall()


def _journal_owner(fd: int, main: os.stat_result, *, create: bool) -> None:
    journal = os.fstat(fd)
    _check_file(journal, writable=create)
    # APFS 文件编号和创建时间在写入及同卷重启后不变。绑定两端，复制日志
    # 或复制其扩展属性到另一文件都不能取得归属。两端都位于已锁定的目录。
    stamp = f"1:{main.st_ino}:{main.st_birthtime.hex()}:{journal.st_ino}:{journal.st_birthtime.hex()}".encode("ascii")
    libc = ctypes.CDLL(None, use_errno=True)
    # macOS 的 fd 扩展属性接口。标记附着在 SQLite 实际打开的日志 inode 上。
    xattr = libc.fsetxattr if create else libc.fgetxattr
    xattr.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int)
    xattr.restype = ctypes.c_int if create else ctypes.c_ssize_t
    if create:
        # Darwin XATTR_CREATE：已有标记时禁止覆盖。
        if xattr(fd, _JOURNAL_OWNER, stamp, len(stamp), 0, 0x0002) != 0:
            error = ctypes.get_errno()
            raise ReservationStoreError("无法登记占用库日志归属") from OSError(error, os.strerror(error))
    else:
        marker = ctypes.create_string_buffer(len(stamp))
        if xattr(fd, _JOURNAL_OWNER, marker, len(marker), 0, 0) != len(stamp) or marker.raw != stamp:
            raise ReservationStoreError("无法确认 SQLite 回滚日志归属")
        if os.read(fd, 8) not in (b"", b"\0" * 8, _JOURNAL_MAGIC):
            raise ReservationStoreError("占用库回滚日志头不兼容")


class SQLiteExecutionReservation(ExecutionReservation):
    """持久的双键占用回调。reconcile 只返回对账状态，失败时抛异常。"""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(check_manifest_path(path, "占用库路径"))
        if (self._path.anchor != "/" or not self._path.name
                or self._path.name.casefold().endswith(_SIDECARS)):
            raise ValueError("占用库路径须指向独立文件")

    @classmethod
    def initialize(cls, path: Path | str) -> Self:
        """显式新建占用库。已有文件或日志时拒绝，初始化失败保留现场。"""
        store = cls(path)
        with _directory_access(store._path.parent) as directory:
            store._check_sidecars(directory, main=None)
            fd = os.open(store._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.fchmod(fd, 0o600)
                main = os.fstat(fd)
            finally:
                os.close(fd)
            store._prepare_journal(directory, main)
            with store._connect(writable=True) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SCHEMA)
                db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
                db.execute(f"PRAGMA user_version = {_VERSION}")
                db.commit()
        return store

    def _check_sidecars(self, directory: int, *, main: os.stat_result | None) -> bool:
        names = os.listdir(directory)
        if main is not None and self._path.name not in names:
            raise ReservationStoreError("占用库路径须使用文件系统登记的名称")
        journal_exists = False
        for suffix in _SIDECARS:
            sidecar = self._path.with_name(self._path.name + suffix)
            try:
                sidecar.lstat()
            except FileNotFoundError:
                continue
            if main is None or suffix != _JOURNAL or sidecar.name not in names:
                raise ReservationStoreError("占用库存在非预期的 SQLite 辅助文件")
            fd = os.open(sidecar, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                _journal_owner(fd, main, create=False)
            finally:
                os.close(fd)
            journal_exists = True
        return journal_exists

    def _prepare_journal(self, directory: int, main: os.stat_result) -> None:
        # 先在 SQLite 不会打开的同目录临时文件上登记归属，再原子发布。
        # Darwin RENAME_EXCL 不覆盖已有文件，也不会留下第二个链接。
        if self._check_sidecars(directory, main=main):
            return
        name = self._path.name + _JOURNAL
        fd, temporary = tempfile.mkstemp(prefix=".gatehelm-journal-", dir=self._path.parent)
        try:
            os.fchmod(fd, 0o600)
            _journal_owner(fd, main, create=True)
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            rename = ctypes.CDLL(None, use_errno=True).renameatx_np
            rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
            rename.restype = ctypes.c_int
            if rename(directory, os.fsencode(os.path.basename(temporary)), directory, os.fsencode(name), 0x0004):
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error), name)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        finally:
            os.close(fd)
        os.fsync(directory)

    def _check_header(self, *, writable: bool) -> os.stat_result:
        fd = os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            _check_file(info, writable=writable)
            header = os.read(fd, 100)
        finally:
            os.close(fd)
        # WAL 格式即使用 mode=ro 打开也可能创建辅助文件，先检查文件头。
        page_size = 65536 if header[16:18] == b"\0\x01" else int.from_bytes(header[16:18], "big")
        if (len(header) != 100 or header[:16] != b"SQLite format 3\x00"
                or header[18:20] != b"\x01\x01"
                or not 512 <= page_size <= 65536 or page_size & (page_size - 1)
                or info.st_size < page_size or info.st_size % page_size
                or int.from_bytes(header[60:64], "big") != _VERSION
                or int.from_bytes(header[68:72], "big") != _APPLICATION_ID):
            raise ReservationStoreError("占用库文件格式或版本不兼容")
        return info

    @contextmanager
    def _connect(self, *, writable: bool) -> Iterator[sqlite3.Connection]:
        mode = "rw" if writable else "ro"
        with closing(sqlite3.connect(
            self._path.as_uri() + f"?mode={mode}", uri=True, timeout=_TIMEOUT, isolation_level=None,
        )) as db:
            db.execute("PRAGMA trusted_schema = OFF")
            if writable:
                db.execute("PRAGMA fullfsync = ON")
                db.execute("PRAGMA synchronous = EXTRA")
            else:
                db.execute("PRAGMA query_only = ON")
            if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise ReservationStoreError("占用库须使用 DELETE 日志模式")
            yield db

    def __call__(self, *, scope_id: str, execution_key: str) -> bool:
        _check_identity(scope_id, execution_key)
        with _directory_access(self._path.parent) as directory:
            main = self._check_header(writable=True)
            self._check_sidecars(directory, main=main)
            with self._connect(writable=True) as db:
                db.execute("BEGIN IMMEDIATE")
                _check_snapshot(db)
                if _matching_rows(db, scope_id, execution_key):
                    db.rollback()
                    return False
                self._prepare_journal(directory, main)
                inserted = db.execute(
                    "INSERT INTO execution_reservations (scope_id, execution_key) VALUES (?, ?)",
                    (scope_id, execution_key),
                ).rowcount
                if inserted != 1:
                    raise ReservationStoreError("占用插入结果未知")
                db.commit()
        return True

    def reconcile(self, *, scope_id: str, execution_key: str) -> ReservationStatus:
        """在一个只读快照中核对双键，存储异常时传播异常。"""
        _check_identity(scope_id, execution_key)
        with _directory_access(self._path.parent) as directory:
            main = self._check_header(writable=False)
            self._check_sidecars(directory, main=main)
            with self._connect(writable=False) as db:
                db.execute("BEGIN")
                _check_snapshot(db)
                rows = _matching_rows(db, scope_id, execution_key)
        if (scope_id, execution_key) in rows:
            return ReservationStatus.MATCHED
        if rows:
            return ReservationStatus.CONFLICT
        return ReservationStatus.UNOCCUPIED
