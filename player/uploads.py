SIGNATURES = {
    ".jpg": (0, b"\xff\xd8\xff"),
    ".jpeg": (0, b"\xff\xd8\xff"),
    ".png": (0, b"\x89PNG\r\n\x1a\n"),
    ".mp4": (4, b"ftyp"),
}
HEAD_BYTES = 8


def matches(suffix, head):
    offset, magic = SIGNATURES[suffix]
    return head[offset:offset + len(magic)] == magic
