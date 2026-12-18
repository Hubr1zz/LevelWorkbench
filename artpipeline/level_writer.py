"""同一台机器的工作台和 region_edit CLI 只允许一个写入进程。"""
from contextlib import contextmanager
import hashlib
import os
import tempfile

from .level import EditError


@contextmanager
def level_writer(scene_path):
    # 锁随文件句柄释放。保留空文件以免解锁和下一次打开之间发生竞争。
    directory = os.path.normcase(os.path.dirname(os.path.realpath(scene_path)))
    key = hashlib.sha256(os.fsencode(directory)).hexdigest()
    with open(os.path.join(tempfile.gettempdir(), f"artpipeline-{key}.lock"), "a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise EditError("此场景已有工作台或 CLI 正在写入，请使用现有工作台或先关闭它。") from error
        yield
