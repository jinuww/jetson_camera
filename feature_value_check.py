#!/usr/bin/env python3

# =======================================================================
#
# feature_test.py
#
# Example showing how to grab 2 images from the first camera
# detected and display one of them using a PIL Image.

import sys
import ctypes
import time

from PIL import Image

#
#
# Get the common support code for the GigE-V Framework for Linux
# (Change this if directory structure is changed).
import os

sys.path.append(os.path.dirname(__file__) + "/../gigev_common")


import pygigev  # includeded in ../gigev_common, DO NOT install from pip
from pygigev import GevPixelFormats as GPF
def ipAddr_to_string(ip):
    "Convert 32-bit integer to dotted IPv4 address."
    return ".".join(map(lambda n: str(ip >> n & 0xFF), [24, 16, 8, 0]))

def main():
    # Initialize the API
    pygigev.GevApiInitialize()

    # Allocate a maximum number of camera info structures.
    maxCameras = 16
    numFound = (ctypes.c_uint32)(0)
    camera_info = (pygigev.GEV_CAMERA_INFO * maxCameras)()

    # Get the camera list
    status = pygigev.GevGetCameraList(camera_info, maxCameras, ctypes.byref(numFound))
    if status != 0:
        print("Error ", status, "getting camera list - exitting")
        quit()

    if numFound.value == 0:
        print("No cameras found - exitting")
        quit()

    # Proceed
    print(numFound.value, " Cameras found")
    for camIndex in range(numFound.value):
        print("ip = ", ipAddr_to_string(camera_info[camIndex].ipAddr))

    # Select the first camera and open it.
    camIndex = 0
    print("Opening camera #", camIndex)
    handle = (ctypes.c_void_p)()
    status = pygigev.GevOpenCamera(
        camera_info[camIndex], pygigev.GevExclusiveMode, ctypes.byref(handle)
    )
    

    
    print("IS_COLOR_CORRECTION_MODE_AVAILABLE 값 확인")    
    feature_name = b"IS_COLOR_CORRECTION_MODE_AVAILABLE"
    value_buffer_size = 64
    value_buffer = ctypes.create_string_buffer(value_buffer_size)  # 이게 result string이 들어갈 버퍼

    feature_type = ctypes.c_int()

    # 함수 호출
    status = pygigev.GevGetFeatureValueAsString(
    handle,
    feature_name,
    ctypes.byref(feature_type),
    value_buffer_size,
    value_buffer
)

    if status == 0:
        print("Value:", value_buffer.value.decode())
    else:
        print("GevGetFeatureValueAsString failed with status:", status)
        
    feature_name = b"pColorCorrectionModeReg"
    print(f"{feature_name} 값 확인")
    value_buffer_size = 64
    value_buffer = ctypes.create_string_buffer(value_buffer_size)  # 이게 result string이 들어갈 버퍼

    feature_type = ctypes.c_int()

    # 함수 호출
    status = pygigev.GevGetFeatureValueAsString(
    handle,
    feature_name,
    ctypes.byref(feature_type),
    value_buffer_size,
    value_buffer
)

    if status == 0:
        print("Value:", value_buffer.value.decode())
    else:
        print("GevGetFeatureValueAsString failed with status:", status)
	    
	    
main()
