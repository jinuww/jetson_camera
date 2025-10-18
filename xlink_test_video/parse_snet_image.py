#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
from snet_frame2 import SnetFrame

def get_next_bytes_factory(data: bytes):
    idx = 0
    def get(n: int) -> bytes:
        nonlocal idx
        chunk = data[idx:idx+n]
        if len(chunk) < n:
            raise EOFError
        idx += n
        return chunk
    return get

if len(sys.argv) != 3:
    print("Usage: python3 parse_snet_image.py snet_dump.bin out.jpg")
    sys.exit(1)

with open(sys.argv[1], 'rb') as f:
    raw = f.read()
get_next = get_next_bytes_factory(raw)

chunks = []
while True:
    try:
        frame = SnetFrame.deserialize(get_next)
        if frame is None:
            break
        chunks.append(frame.payload_data)
    except EOFError:
        break

with open(sys.argv[2], 'wb') as fout:
    fout.write(b''.join(chunks))

print(f"Reconstructed image {sys.argv[2]}")
