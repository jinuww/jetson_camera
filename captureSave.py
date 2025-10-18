#!/usr/bin/env python3
# =======================================================================
# captureSave.py
#
# Minimal image capture using DALSA GigE-V (pygigev) by fixed IP.
# - Pixel format: BGR8Packed (preferred) or Mono8
# - Save to ./captureSave as uncompressed TIFF (fastest typical write)
# - No extra features, no error handling (per request)
# =======================================================================

import os
import sys
import ctypes
from datetime import datetime

# --- Make pygigev importable from this folder or ../gigev_common ---
THIS_DIR = os.path.dirname(os.path.abspath(__file__))
for p in [THIS_DIR, os.path.join(THIS_DIR, "../gigev_common")]:
    if p not in sys.path:
        sys.path.append(p)

import pygigev
from PIL import Image

IP = "192.168.0.190"                     # fixed camera IP
#SAVE_DIR = "/home/aiotycube/Desktop/sw_jetson/sw_jetson/nodes/data/raw_images" #해당 주소 맞춰서 변경
#SAVE_DIR = '../../../../../data/raw_images'
SAVE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../../../../data/raw_images'))
NUM_BUFFERS = 1                          # minimal: 1 buffer, capture 1 frame

def ip_to_uint32(ip_str: str) -> int:
    a, b, c, d = (int(x) for x in ip_str.split("."))
    return (a << 24) | (b << 16) | (c << 8) | d

def main():
    # Init & open camera by IP (exclusive access)
    if len(sys.argv) < 2:
        print("Error: You must enter a file name.")
        #("사용법: python captureSave.py <저장할_파일이름.png>")
        sys.exit(1)
    output_filename = sys.argv[1]    
    pygigev.GevApiInitialize()
    handle = ctypes.c_void_p()
    pygigev.GevOpenCameraByAddress(ip_to_uint32(IP), pygigev.GevExclusiveMode, ctypes.byref(handle))

    # (Optional) Force color format to BGR8Packed (works for color models)
    # If your camera is mono, comment the next line.
    pygigev.GevSetFeatureValueAsString(handle, b"PixelFormat", b"BGR8Packed")

    # Query payload size & format
    payload_size = ctypes.c_uint64(0)
    pixel_format = ctypes.c_uint32(0)
    pygigev.GevGetPayloadParameters(handle, ctypes.byref(payload_size), ctypes.byref(pixel_format))

    # Allocate transfer buffers (NUM_BUFFERS x payload_size)
    bufsize = payload_size.value
    buffer_addresses = (ctypes.c_void_p * NUM_BUFFERS)()
    backing = []  # keep references alive
    for i in range(NUM_BUFFERS):
        mem = (ctypes.c_char * bufsize)()
        backing.append(mem)
        buffer_addresses[i] = ctypes.cast(mem, ctypes.c_void_p)

    # Initialize transfer (asynchronous cycling), start & fetch a single frame
    pygigev.GevInitializeTransfer(handle, pygigev.Asynchronous, payload_size, NUM_BUFFERS, buffer_addresses)
    pygigev.GevStartTransfer(handle, NUM_BUFFERS)

    frame_ptr = ctypes.POINTER(pygigev.GEV_BUFFER_OBJECT)()
    tmout_ms = ctypes.c_uint32(1000)
    pygigev.GevWaitForNextFrame(handle, ctypes.byref(frame_ptr), tmout_ms.value)

    frame = frame_ptr.contents
    w, h = int(frame.w), int(frame.h)
    im_size = (w, h)

    # Build PIL image for only the formats we want to support: BGR8 or Mono8
    GPF = pygigev.GevPixelFormats
    if pixel_format.value == GPF.fmtBGR8Packed.value:
        # Decode BGR8 → RGB
        im = Image.frombuffer("RGB", im_size, ctypes.string_at(frame.address, w*h*3), "raw", "BGR", 0, 1)
    elif pixel_format.value == GPF.fmtMono8.value:
        im = Image.frombuffer("L", im_size, ctypes.string_at(frame.address, w*h), "raw", "L", 0, 1)
    else:
        # Fallback minimal: treat as Mono8 (kept simple as requested)
        im = Image.frombuffer("L", im_size, ctypes.string_at(frame.address, w*h), "raw", "L", 0, 1)

    # Save as uncompressed TIFF (fast I/O) into ./captureSave
    os.makedirs(SAVE_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    out_path = os.path.join(SAVE_DIR, output_filename)
    im.save(out_path, format="PNG", optimize=False, compress_level=0)
    print(out_path)

    # Stop & cleanup
    pygigev.GevStopTransfer(handle)
    pygigev.GevFreeTransfer(handle)
    pygigev.GevCloseCamera(ctypes.byref(handle))
    pygigev.GevApiUninitialize()
    return True

if __name__ == "__main__":
    main()
