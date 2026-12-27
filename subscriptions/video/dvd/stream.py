"""Read native DVD MPEG-PS packs. Unsupported or scrambled input is rejected."""

from .iso import BLOCK, read, require

_VIDEO = 1
_AUDIO = 2
_PREFIX = b"\x00\x00\x01"


def _pes(pack, offset, end, stream_id):
    require(offset + 9 < end)
    flags = pack[offset + 6]
    if flags & 0x30:
        raise ValueError("不支持加密的 DVD 内容")
    require(flags & 0xC0 == 0x80)
    timestamps = pack[offset + 7] >> 6
    length = pack[offset + 8]
    require(timestamps != 1 and length >= (0, 0, 5, 10)[timestamps])
    payload = offset + 9 + length
    require(payload < end)
    if stream_id == 0xE0:
        return _VIDEO
    if 0xC0 <= stream_id <= 0xC7:
        return _AUDIO
    require(stream_id == 0xBD)
    substream = pack[payload]
    if 0x20 <= substream <= 0x3F:
        return 0  # DVD subpicture
    require(0x80 <= substream <= 0x97 or 0xA0 <= substream <= 0xA7)
    return _AUDIO


def _pack(pack, nav):
    require(pack[:4] == b"\0\0\1\xba")
    require(pack[4] & 0xC4 == 0x44 and pack[6] & 4 and pack[8] & 4)
    require(pack[9] & 1 and pack[12] & 3 == 3 and pack[13] & 0xF8 == 0xF8)
    start = 14 + (pack[13] & 7)
    require(pack[14:start] == b"\xff" * (start - 14))
    if nav:
        # Navigation sectors contain system, PCI and DSI packets. Never
        # interpret DVD commands or substitute them for MPEG audio/video.
        require(start == 14 and pack[14:20] == b"\0\0\1\xbb\0\x12")
        require(pack[38:45] == b"\0\0\1\xbf\x03\xd4\0")
        require(pack[1024:1031] == b"\0\0\1\xbf\x03\xfa\1")
        return 0
    streams = 0
    while start < BLOCK:
        require(start + 6 <= BLOCK and pack[start : start + 3] == _PREFIX)
        stream_id = pack[start + 3]
        length = pack[start + 4] * 256 + pack[start + 5]
        end = start + 6 + length
        require(length and end <= BLOCK)
        if stream_id != 0xBE:  # padding
            streams |= _pes(pack, start, end, stream_id)
        start = end
    return streams


def transfer(reader, disc, chapter, target=None):
    """Sample the start for enumeration, or verify every selected pack for extraction."""
    streams, total = 0, 0
    for logical, physical, count in disc.ranges(chapter):
        while count:
            blocks = min(count, 512 if target is not None else 32)
            data = read(reader, physical * BLOCK, blocks * BLOCK)
            view = memoryview(data)
            for i in range(blocks):
                pack = view[i * BLOCK : (i + 1) * BLOCK]
                streams |= _pack(pack, logical + i in disc.navigation)
            total += len(data)
            if target is None:
                if streams:
                    return
                require(total < 256 * BLOCK)
            else:
                require(target.write(data) == len(data))
            count -= blocks
            logical += blocks
            physical += blocks
    require(streams == (_VIDEO | _AUDIO) and total == chapter.size)
