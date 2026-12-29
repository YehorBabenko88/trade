"""A retained archive file must stay readable after the service account's rights change."""
import subprocess
import sys

import pytest

from grid import orderbook_archive


@pytest.mark.skipif(sys.platform != "win32", reason="Windows access lists")
def test_work_files_inherit_the_archive_folder_permissions(tmp_path):
    # mkdtemp cuts inheritance on Windows; a hard link then carries that into the archive.
    subprocess.run(["icacls", str(tmp_path), "/grant", "*S-1-1-0:(OI)(CI)R"], check=True, capture_output=True)
    work = orderbook_archive.work_directory(tmp_path)
    file = work / "book.zip"
    file.write_bytes(b"x")
    saved = tmp_path / "acl.txt"
    subprocess.run(["icacls", str(file), "/save", str(saved)], check=True, capture_output=True)
    assert ";WD)" in saved.read_text(encoding="utf-16-le")


def test_work_directories_are_unique_and_keep_the_cleanup_prefix(tmp_path):
    first, second = (orderbook_archive.work_directory(tmp_path) for _ in range(2))
    assert first != second and first.is_dir() and second.is_dir()
    assert first.name.startswith(orderbook_archive.WORK_PREFIX)
