"""Reading user uploads with a size cap."""
from typing import BinaryIO

CHUNK_BYTES = 1024 * 1024


class UploadTooLarge(Exception):
    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        super().__init__(f"The file is larger than {max_bytes // (1024 * 1024)} MB, the most an import accepts.")


def read_capped(stream: BinaryIO, max_bytes: int) -> bytes:
    """Read `stream` in 1 MB chunks and stop as soon as it passes `max_bytes` (UploadTooLarge),
    so an oversized upload is never held in memory whole."""
    chunks: list[bytes] = []
    total = 0
    while chunk := stream.read(CHUNK_BYTES):
        total += len(chunk)
        if total > max_bytes:
            raise UploadTooLarge(max_bytes)
        chunks.append(chunk)
    return b"".join(chunks)
