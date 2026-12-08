"""Deliver only verified PNG data, never an image representing an error."""
import os
from pathlib import Path
import zlib

import vps


def png(project, path):
    root, _ = vps.source_directory(Path(project).expanduser())
    raw = Path(path)
    if raw.is_absolute():
        raw = raw.relative_to(root)
    parts = vps.safe_path(str(raw)).parts
    if not parts or not parts[-1].lower().endswith('.png'):
        raise ValueError('choose an existing verified PNG path')
    if any(p.casefold() == 'claude.md' or p in {'.git', '.ssh', '.config', '.agents', '.codex', '.claude', '.desktops', '.agent-auth'} for p in parts):
        raise ValueError('choose a verified project PNG outside private directories')
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd); fd = child
        source = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(source, 'rb') as f:
            header, width, height, color = vps.png_preview_header(f)
            data = header + f.read(vps.PNG_PREVIEW_MAX_BYTES + 1 - len(header))
    finally:
        os.close(fd)
    if len(data) > vps.PNG_PREVIEW_MAX_BYTES:
        raise ValueError('preview requires a regular PNG of at most 8 MiB')
    offset, compressed, ended = 8, bytearray(), False
    while offset + 12 <= len(data):
        size = int.from_bytes(data[offset:offset + 4], 'big')
        stop = offset + 12 + size
        if stop > len(data):
            raise ValueError('truncated PNG; preserve the transfer receipt')
        chunk = data[offset + 4:offset + 8 + size]
        if zlib.crc32(chunk) != int.from_bytes(data[offset + 8 + size:stop], 'big'):
            raise ValueError('PNG checksum mismatch; preserve the transfer receipt')
        if chunk[:4] == b'IDAT':
            compressed.extend(chunk[4:])
        if chunk[:4] == b'IEND':
            ended = size == 0 and stop == len(data)
            break
        offset = stop
    stride = 1 + width * (3 if color == 2 else 4)
    decoder = zlib.decompressobj()
    pixels = decoder.decompress(compressed, stride * height + 1)
    if not ended or not decoder.eof or decoder.unused_data or len(pixels) != stride * height or any(pixels[n] > 4 for n in range(0, len(pixels), stride)):
        raise ValueError('invalid PNG data; report text and do not retry image viewing')
    return data
