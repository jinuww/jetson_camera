import sys
import ctypes
import time
import cv2
import numpy as np
from PIL import Image
import os
import subprocess
import sys
import socket
import zmq
from ctypes import c_char, c_int
sys.path.append(os.path.dirname(__file__) + "/../gigev_common")

import pygigev
from pygigev import GevPixelFormats as GPF

def ipAddr_to_string(ip):
    "Convert 32-bit integer to dotted IPv4 address."
    return ".".join(map(lambda n: str(ip >> n & 0xFF), [24, 16, 8, 0]))

def start_ffmpeg_process(width: int, height: int, fps: int, dest_ip: str, dest_port: int):
    command = [
        'ffmpeg',
        '-f', 'rawvideo',
        '-pix_fmt', 'bgr24',
        '-s', f'{width}x{height}',
        '-r', str(fps),
        '-i', '-',
        '-c:v', 'libx264',
        '-preset', 'veryfast',
        '-tune', 'zerolatency',
        '-g', str(fps),           # GOP 길이 = fps → 1초마다 I‐프레임
        '-keyint_min', str(fps),  # 최소 I‐프레임 간격을 동일하게 고정
        '-sc_threshold', '0',     # 씬 체인지(scene change)에도 I‐프레임을 고정 간격에만 삽입
        '-f', 'mpegts',
        f'udp://{dest_ip}:{dest_port}?pkt_size=1316'
    ]
    return subprocess.Popen(command, stdin=subprocess.PIPE)

def main():
    pygigev.GevApiInitialize()

    context = zmq.Context()
    socket = context.socket(zmq.PUB)
    socket.bind("tcp://192.168.0.5:5005")

    ffmpeg_proc = start_ffmpeg_process(640, 360, 15, '192.168.0.33', 5005)


    maxCameras = 16
    numFound = (ctypes.c_uint32)(0)
    camera_info = (pygigev.GEV_CAMERA_INFO * maxCameras)()

    status = pygigev.GevGetCameraList(camera_info, maxCameras, ctypes.byref(numFound))
    if status != 0:
        print("Error ", status, "getting camera list - exitting")
        quit()

    if numFound.value == 0:
        print("No cameras found - exitting")
        quit()

    print(numFound.value, " Cameras found")
    for camIndex in range(numFound.value):
        print("ip = ", ipAddr_to_string(camera_info[camIndex].ipAddr))

    # Select the first camera and open it.
    camIndex = 0
    print("Opening camera :", camIndex)
    handle = (ctypes.c_void_p)()
    status = pygigev.GevOpenCamera(
        camera_info[camIndex], pygigev.GevExclusiveMode, ctypes.byref(handle)
    )

    for pf in (b"RGB8", b"BGR8", b"RGB8Packed"):
        stat = pygigev.GevSetFeatureValueAsString(handle, b"PixelFormat", pf)
        if stat == 0:
            print("PixelFormat →", pf.decode())
            break

    payload_size = (ctypes.c_uint64)()
    pixel_format = (ctypes.c_uint32)()
    status = pygigev.GevGetPayloadParameters(
        handle, ctypes.byref(payload_size), ctypes.byref(pixel_format)
    )
    pixel_format_unpacked = pygigev.GevGetUnpackedPixelType(pixel_format)

    # Get the Width and Height (extra information)
    feature_strlen = (ctypes.c_int)(pygigev.MAX_GEVSTRING_LENGTH)
    unused = (ctypes.c_int)(0)
    if sys.version_info > (3, 0):
        width_name = b"Width"
        height_name = b"Height"
    else:
        width_name = "Width"
        height_name = "Height"

    width_str = ((ctypes.c_char) * feature_strlen.value)()
    height_str = ((ctypes.c_char) * feature_strlen.value)()
    status = pygigev.GevGetFeatureValueAsString(
        handle, width_name, unused, feature_strlen, width_str
    )
    status = pygigev.GevGetFeatureValueAsString(
        handle, height_name, ctypes.byref(unused), feature_strlen, height_str
    )

    numBuffers = 4
    buffer_addresses = ((ctypes.c_void_p) * numBuffers)()
    bufsize = max(payload_size.value,
              int(width_str.value) *
              int(height_str.value) *
              pygigev.GevGetPixelSizeInBytes(pixel_format_unpacked))

    tmp_buf_store = []                     # Python GC 방지용
    for i in range(numBuffers):
        tmp = ((ctypes.c_char) * bufsize)()
        tmp_buf_store.append(tmp)          # 참조 보관
        buffer_addresses[i] = ctypes.cast(tmp, ctypes.c_void_p)

    pygigev.GevInitializeTransfer(handle, pygigev.Asynchronous,
                              payload_size, numBuffers, buffer_addresses)

    # ── 2) 스트리밍 시작 (무한) ────────────────────────────────
    GEV_INFINITE = 0xFFFFFFFF
    pygigev.GevStartTransfer(handle, GEV_INFINITE)

    try:
        while True:
            tmout = ctypes.c_uint32(3000)              # 1 초 타임아웃
            buf_ptr = ctypes.POINTER(pygigev.GEV_BUFFER_OBJECT)()
            status = pygigev.GevWaitForNextFrame(handle,
                                                ctypes.byref(buf_ptr),
                                                tmout.value)
            if status != 0:
                continue                               # 타임아웃 등

            buf = buf_ptr.contents
            if buf.status != 0:
                print("Frame err:", buf.status)
                continue
            #print(pixel_format.value)
        # ── 3) 포맷별 디코딩 → NumPy ───────────────────────
            if pixel_format.value == GPF.fmtRGB8Packed.value:
                #print("rgb8")
                arr = np.ctypeslib.as_array(
                          (ctypes.c_uint8 * buf.recv_size)
                          .from_address(buf.address))
                frame = arr.reshape((buf.h, buf.w, 3))        # RGB
                frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR) # OpenCV는 BGR

            elif pixel_format.value == GPF.fmtBGR8Packed.value:
                #print("brg8")
                arr = np.ctypeslib.as_array(
                          (ctypes.c_uint8 * buf.recv_size)
                          .from_address(buf.address))
                frame = arr.reshape((buf.h, buf.w, 3))        # 이미 BGR

            else:
                #print("mono")
                # Mono8 등은 Gray → BGR로 변환(보기 편하게)
                arr = np.ctypeslib.as_array(
                          (ctypes.c_uint8 * buf.recv_size)
                          .from_address(buf.address))
                frame = arr.reshape((buf.h, buf.w))
                frame = cv2.cvtColor(frame, cv2.COLOR_BayerBG2BGR)
    
            # ── 4) 화면 출력 ───────────────────────────────────
            comp_frame = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 90])[1]
            comp_frame = comp_frame.tobytes()

            socket.send(comp_frame)

            nparr = np.frombuffer(comp_frame, np.uint8)

            decomp_frame = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
            cv2.imshow("Live Preview", decomp_frame)
            
            #cv2.imshow("Preview", frame)
            ffmpeg_proc.stdin.write(frame.tobytes())

            if cv2.waitKey(1) & 0xFF == ord('q'):
                break

    finally:
    # ── 5) 정리 ──────────────────────────────────────────
        pygigev.GevStopTransfer(handle)
        pygigev.GevFreeTransfer(handle)
        pygigev.GevCloseCamera(ctypes.byref(handle))
        pygigev.GevApiUninitialize()
        socket.close()
        cv2.destroyAllWindows()

main()
