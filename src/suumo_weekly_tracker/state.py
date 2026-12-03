import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any


@contextmanager
def run_lock(directory: Path) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("同じスプレッドシートの更新が実行中です。") from None
        yield


def write_json(path: Path, data: Any) -> None:
    """書き込みが中断されても、既存ファイルを壊さず、不完全なJSONを公開しない。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".tmp-", delete=False
    ) as temp:
        temporary_path = Path(temp.name)
        try:
            json.dump(data, temp, ensure_ascii=False, allow_nan=False)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temporary_path, path)
        finally:
            temporary_path.unlink(missing_ok=True)
