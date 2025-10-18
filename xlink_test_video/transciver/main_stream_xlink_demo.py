#!/usr/bin/env python3
# -*- coding: utf-8 -*-




import os
import sys
import ctypes
import time
import signal
import threading
import numpy as np
import cv2

import zmq
import subprocess

from ctypes import c_char, c_int


sys.path.append(os.path.dirname(__file__) + "/../gigev_common")

import pygigev
from pygigev import GevPixelFormats as GPF

# ----
from h264_payload_generator import h264_payload_iter
from xlink_stream_adapter import send_rf_stream
import Service_server_struct as ss  # TR_FRM_SZ


# ================= =================
def ipAddr_to_string(ip):
    "Convert 32-bit integer to dotted IPv4 address."
    return ".".join(map(lambda n: str(ip >> n & 0xFF), [24, 16, 8, 0]))


def start_ffmpeg_encoder_stdout(width, height, fps, bitrate_kbps=500):
    """
    
    - stdin : raw BGR24
    - stdout: Annex-B H.264 (NAL stream)
    """
    cmd = [
        'ffmpeg', '-loglevel', 'error',
        '-f', 'rawvideo', '-pix_fmt', 'bgr24',
        '-s', f'{width}x{height}', '-r', str(fps),
        '-i', '-',
        '-c:v', 'libx264',
        '-preset', 'ultrafast',       
        '-tune', 'zerolatency',       
        '-b:v', f'{bitrate_kbps}k',
        '-maxrate', f'{bitrate_kbps}k',
        '-bufsize', f'{bitrate_kbps//2}k',
        '-bf', '0',                    # 
        '-g', str(fps),                
        '-keyint_min', str(fps),
        '-sc_threshold', '0',          # P
        '-f', 'h264', '-'
    ]
    
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)


# ============= ==============
def run_xlink_stream_thread(ffmpeg_proc, product_key_u32, dest_ip, dest_port):
    """

    """
    try:

        send_rf_stream(product_key_u32, payload_iter, dest_ip=dest_ip, dest_port=dest_port)
    except Exception as e:
        print(f"[XLINK-THREAD] error: {e!r}")


# ==============  ==============
def main():
    # ----  ----
    PRODUCT_KEY = [0xAAAAAAAA, 0xBBBBBBBB, 0xCCCCCCCC, 0xDDDDDDDD]  
    XLINK_IP, XLINK_PORT = "192.168.1.1", 51003
    FPS = 15
    ENCODER_BITRATE_KBPS = 500  

  
    context = zmq.Context()
    pub = context.socket(zmq.PUB)         # socket 
    pub.bind("tcp://127.0.0.1:5005")

    # --------
    pygigev.GevApiInitialize()

    maxCameras = 16
    numFound = (ctypes.c_uint32)(0)
    camera_info = (pygigev.GEV_CAMERA_INFO * maxCameras)()

    status = pygigev.GevGetCameraList(camera_info, maxCameras, ctypes.byref(numFound))
    if status != 0 or numFound.value == 0:
        print("Camera not found or GevGetCameraList error:", status)
        return

    print(numFound.value, "Cameras found")
    for camIndex in range(numFound.value):
        print("ip =", ipAddr_to_string(camera_info[camIndex].ipAddr))

    camIndex = 0
    print("Opening camera:", camIndex)
    handle = (ctypes.c_void_p)()
    status = pygigev.GevOpenCamera(
        camera_info[camIndex], pygigev.GevExclusiveMode, ctypes.byref(handle)
    )
    if status != 0:
        print("GevOpenCamera error:", status); return

 
    for pf in (b"RGB8", b"BGR8", b"RGB8Packed"):
        stat = pygigev.GevSetFeatureValueAsString(handle, b"PixelFormat", pf)
        if stat == 0:
            print("PixelFormat ", pf.decode())
            break

    #
    payload_size = (ctypes.c_uint64)()
    pixel_format = (ctypes.c_uint32)()
    status = pygigev.GevGetPayloadParameters(
        handle, ctypes.byref(payload_size), ctypes.byref(pixel_format)
    )
    pixel_format_unpacked = pygigev.GevGetUnpackedPixelType(pixel_format)
    print("payload_size:", payload_size.value,
          "pixel_format =", hex(pixel_format.value),
          "unpacked =", hex(pixel_format_unpacked))

 
    feature_strlen = (ctypes.c_int)(pygigev.MAX_GEVSTRING_LENGTH)
    unused = (ctypes.c_int)(0)
    width_name = b"Width"; height_name = b"Height"

    width_str = ((ctypes.c_char) * feature_strlen.value)()
    height_str = ((ctypes.c_char) * feature_strlen.value)()
    pygigev.GevGetFeatureValueAsString(handle, width_name, unused, feature_strlen, width_str)
    pygigev.GevGetFeatureValueAsString(handle, height_name, ctypes.byref(unused), feature_strlen, height_str)

    W, H = int(width_str.value), int(height_str.value)
    print(f"Width={W}, Height={H}, FPS={FPS}")

    #
    numBuffers = 4
    buffer_addresses = ((ctypes.c_void_p) * numBuffers)()
    bufsize = max(payload_size.value, W * H * pygigev.GevGetPixelSizeInBytes(pixel_format_unpacked))

    tmp_buf_store = []  # Python 
    for i in range(numBuffers):
        tmp = ((ctypes.c_char) * bufsize)()
        tmp_buf_store.append(tmp)
        buffer_addresses[i] = ctypes.cast(tmp, ctypes.c_void_p)

    pygigev.GevInitializeTransfer(handle, pygigev.Asynchronous,
                                  payload_size, numBuffers, buffer_addresses)

    # ---- ffmpestdout=h264 Annex-B) ----
    ffmpeg_proc = start_ffmpeg_encoder_stdout(W, H, FPS, bitrate_kbps=ENCODER_BITRATE_KBPS)

    # ---- XLink  ----
    tx_thread = threading.Thread(
        target=run_xlink_stream_thread,
        args=(ffmpeg_proc, PRODUCT_KEY, XLINK_IP, XLINK_PORT),
        daemon=True
    )
    tx_thread.start()

    # -------
    GEV_INFINITE = 0xFFFFFFFF
    pygigev.GevStartTransfer(handle, GEV_INFINITE)

    # 
    running = True
    def on_sigint(signum, frame):
        nonlocal running
        running = False
    signal.signal(signal.SIGINT, on_sigint)
    signal.signal(signal.SIGTERM, on_sigint)

    try:
        while running:
            tmout = ctypes.c_uint32(3000)  #
            buf_ptr = ctypes.POINTER(pygigev.GEV_BUFFER_OBJECT)()
            status = pygigev.GevWaitForNextFrame(handle, ctypes.byref(buf_ptr), tmout.value)
            if status != 0:
                continue

            buf = buf_ptr.contents
            if buf.status != 0:
                print("Frame err:", buf.status)
                continue

            # ---- numpy (BGR) ----
            if pixel_format.value == GPF.fmtRGB8Packed.value:
                arr = np.ctypeslib.as_array(
                    (ctypes.c_uint8 * buf.recv_size).from_address(buf.address))
                frame = arr.reshape((buf.h, buf.w, 3))         # RGB
                frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR) # Ope
            elif pixel_format.value == GPF.fmtBGR8Packed.value:
                arr = np.ctypeslib.as_array(
                    (ctypes.c_uint8 * buf.recv_size).from_address(buf.address))
                frame = arr.reshape((buf.h, buf.w, 3))         # R
            else:
     
                arr = np.ctypeslib.as_array(
                    (ctypes.c_uint8 * buf.recv_size).from_address(buf.address))
                frame = arr.reshape((buf.h, buf.w))
         
                frame = cv2.cvtColor(frame, cv2.COLOR_BayerBG2BGR)

            # -----
            comp = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()
      
            np_j = np.frombuffer(comp, np.uint8)
            preview = cv2.imdecode(np_j, cv2.IMREAD_COLOR)
            cv2.imshow("Live Preview", preview)

            # ---- ff----
            try:
                ffmpeg_proc.stdin.write(frame.tobytes())
            except BrokenPipeError:
                print("[ffmpeg] stdin closed"); break

            if cv2.waitKey(1) & 0xFF == ord('q'):
                break

    finally:
        # ---- ----
        try:
            pygigev.GevStopTransfer(handle)
            pygigev.GevFreeTransfer(handle)
            pygigev.GevCloseCamera(ctypes.byref(handle))
        except Exception:
            pass
        try:
            pygigev.GevApiUninitialize()
        except Exception:
            pass
        try:
            pub.close()
            context.term()
        except Exception:
            pass
        try:
            cv2.destroyAllWindows()
        except Exception:
            pass
        try:
            ffmpeg_proc.stdin.close()
        except Exception:
            pass
        try:
            ffmpeg_proc.terminate()
        except Exception:
            pass


if __name__ == "__main__":
    main()
