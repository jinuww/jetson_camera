#!/usr/bin/env python3
# load_features_from_txt.py
# txt 파일의 "Param Value" 라인을 한 줄씩 읽어 DALSA GigE-V 카메라에 적용
# 사용 예) python3 load_features_from_txt.py best_config.txt

import sys
import ctypes
import os
from pathlib import Path
sys.path.append(os.path.dirname(__file__) + "/../gigev_common")

import pygigev  # includeded in ../gigev_common, DO NOT install from pip
from pygigev import GevPixelFormats as GPF

def main():
    # 1) 적용할 설정 파일 경로

    SAVE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../../../../config/camera_setting'))

    cfg_path = Path(SAVE_DIR + "/best_config.txt")  #경로 수정 필요
    # 2) 라이브러리 초기화 및 카메라 오픈 (첫 번째 카메라)
    pygigev.GevApiInitialize()
    n = pygigev.GevDeviceCount()

    cam_list = (pygigev.GEV_CAMERA_INFO * n)()
    num = ctypes.c_uint32(0)
    pygigev.GevGetCameraList(cam_list, n, ctypes.byref(num))

    handle = ctypes.c_void_p()
    pygigev.GevOpenCamera(ctypes.byref(cam_list[0]), pygigev.GevControlMode, ctypes.byref(handle))

    # 3) txt 라인 파싱: "파라미터 값" → 그대로 문자열로 Set
    with open(cfg_path, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            # 공백 기준 1번만 분리: 앞=파라미터, 뒤=값
            name, value = s.split(None, 1)
            pygigev.GevSetFeatureValueAsString(
                handle,
                name.encode("ascii"),
                value.encode("ascii")
            )
            print(f"[OK] {name} = {value}")

    # 4) 정리
    pygigev.GevCloseCamera(ctypes.byref(handle))
    pygigev.GevApiUninitialize()

if __name__ == "__main__":
    main()
