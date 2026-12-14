import io
import tarfile

import pytest

from relay.seed import run, safe_extract


def _tar(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class FakeS3:
    def __init__(self, archive=None):
        self.archive = archive
        self.deleted = False

    def head_object(self, **kwargs):
        if self.archive is None:
            raise RuntimeError("404")
        return {"ContentLength": len(self.archive)}

    def get_object(self, **kwargs):
        return {"Body": io.BytesIO(self.archive)}

    def delete_object(self, **kwargs):
        self.deleted = True


def test_seeds_once_and_deletes_the_upload(tmp_path):
    s3 = FakeS3(_tar([("data/accounts.json", b"{}"), ("data/123.d/key", b"k")]))
    assert run(s3, "b", "k", str(tmp_path)) == 0
    assert (tmp_path / "data" / "accounts.json").exists() and s3.deleted
    assert oct((tmp_path / "data" / "123.d" / "key").stat().st_mode & 0o777) == "0o600"
    again = FakeS3(_tar([("data/accounts.json", b"NEW")]))
    assert run(again, "b", "k", str(tmp_path)) == 0 and not again.deleted  # never overwrites


def test_fails_without_account_or_seed(tmp_path):
    assert run(FakeS3(), "b", "k", str(tmp_path)) == 1
    assert run(FakeS3(_tar([("other.txt", b"x")])), "b", "k", str(tmp_path)) == 1


@pytest.mark.parametrize("entries", [[("../escape", b"x")], [("/abs/path", b"x")], [("data/link", None)]])
def test_rejects_unsafe_archives(tmp_path, entries):
    with pytest.raises(ValueError):
        safe_extract(_tar(entries), str(tmp_path))
