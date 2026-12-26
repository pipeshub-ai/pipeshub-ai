"""Reading a zip member without trusting the size its directory entry declares."""

from __future__ import annotations

import zipfile

_READ_CHUNK = 64 * 1024
# bzip2 and LZMA inflate a whole input block per read, whatever size is asked for; office files use neither.
_ALLOWED_COMPRESSION = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})


def read_zip_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, max_bytes: int) -> bytes:
    """The member's bytes, at most *max_bytes* of them.

    ``ZipFile.read`` inflates the whole stream before it trims it to the declared size, so an entry that declares
    little can still fill the memory. In chunks, zipfile inflates one chunk per call. Raises ``zipfile.BadZipFile``
    for a member that is larger, or packed with another method than an office file uses.
    """
    if info.compress_type not in _ALLOWED_COMPRESSION:
        raise zipfile.BadZipFile(f"compression method {info.compress_type} is not allowed here")
    if info.file_size > max_bytes:
        raise zipfile.BadZipFile("the member is larger than allowed")
    chunks: list[bytes] = []
    size = 0
    with archive.open(info) as stream:
        while chunk := stream.read(_READ_CHUNK):
            size += len(chunk)
            if size > max_bytes:
                raise zipfile.BadZipFile("the member is larger than allowed")
            chunks.append(chunk)
    return b"".join(chunks)
