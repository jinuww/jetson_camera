#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
txtLoad.py
- /mnt/data/best_config.txt 파일에서 "ParamName Value" 형태의 라인을 찾아 교체
- 경로 변경/백업/추가/파일 존재 확인 기능 없음. 대상 파일을 그대로 덮어씁니다.
사용 예:
    python txtLoad.py "autoBrightnessMode Off"
    python txtLoad.py gammaCorrection 0.9
"""
import sys
import re
from pathlib import Path
import os

SAVE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../../../../config/camera_setting'))

FILE_PATH = Path(SAVE_DIR + "/best_config.txt")  #경로 수정 필요

def change_value(cmd: str, path: Path = FILE_PATH) -> int:
    # 통합 유효성 검사: 문자열 타입 & "ParamName NewValue" 최소 2토큰 보장
    if not isinstance(cmd, str) or len(cmd.strip().split()) < 2:
        print("[ERROR] 명령은 'ParamName NewValue' 형식이어야 합니다.")
        return 2

    parts = cmd.strip().split()
    key = parts[0]
    new_value = " ".join(parts[1:])

    # 파일 존재 여부는 확인하지 않음(요구사항)
    text = path.read_text(encoding="utf-8")

    # 라인 시작(^) + 선택적 공백 + key + 공백 + 기존 값들 -> 그 라인 전체를 교체
    pattern = re.compile(rf"^(\s*){re.escape(key)}\s+.*$", flags=re.MULTILINE)

    def _repl(m):
        indent = m.group(1) or ""
        return f"{indent}{key} {new_value}"

    # 첫 번째 일치만 교체 (여러 줄 존재하면 가장 먼저 나오는 한 줄만 교체)
    new_text, n = pattern.subn(_repl, text, count=1)

    if n == 0:
        print(f("[ERROR] 파라미터를 찾을 수 없습니다: {key}"))
        return 1

    # 그대로 덮어쓰기 (백업/경로 변경/추가 없음)
    path.write_text(new_text, encoding="utf-8")
    print(f"[OK] '{key}' 값을 '{new_value}'로 변경했습니다. ({path})")
    return 0

if __name__ == "__main__":
    # "txtLoad.py Param NewValue ..." 형식도 허용
    cmd = " ".join(sys.argv[1:]).strip()
    if not cmd:
        print("사용법: python txtLoad.py \"ParamName NewValue\"")
        sys.exit(2)

    sys.exit(change_value(cmd))
