#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ffmpeg stdout(Annex-B H.264) → NAL 분리 → TR_FRM_SZ 크기에 맞춰 조각화 → payload yield
"""

import struct, time

# ── 조각 헤더 정의 (12B 예시) ────────────────────────────────
# 구조체 포맷: <HBBBBIHB B
#   H (2B) : 매직 값 (동기 확인용, 0x3248='H2')
#   B (1B) : 버전
#   B (1B) : flags (SOF/EOF/IDR 등 표시)
#   B (1B) : reserved
#   B (1B) : (align용, 여기서는 0)
#   I (4B) : pts_ms (밀리초 단위 표시시간)
#   H (2B) : frame_id (프레임 식별자, 16bit)
#   B (1B) : chunk_idx (조각 번호)
#   B (1B) : chunk_cnt (전체 조각 개수)
_CH_HDR   = struct.Struct('<HBBBBIHB B')
_CH_MAGIC = 0x3248  # 'H2' → 매직값

# 플래그 비트 정의
FLAG_SOF, FLAG_EOF, FLAG_IDR = 1, 2, 4


def iter_annexb_nals(bytestream):
    """
    ffmpeg stdout 같은 바이트스트림에서 Annex-B NAL을 하나씩 추출해 yield
    - Annex-B: NAL 앞에 0x000001 또는 0x00000001 start code가 붙는 형식
    """
    buf = bytearray()
    s3, s4 = b"\x00\x00\x01", b"\x00\x00\x00\x01"
    while True:
        chunk = bytestream.read(4096)
        if not chunk:
            break
        buf += chunk
        while True:
            # start code 검색
            i3, i4 = buf.find(s3), buf.find(s4)
            if i3 == -1 and i4 == -1:
                break
            i = i4 if (i4 != -1 and (i3 == -1 or i4 < i3)) else i3
            # 다음 start code 위치 찾기
            j3, j4 = buf.find(s3, i + 3), buf.find(s4, i + 4)
            nxt = [x for x in (j3, j4) if x != -1]
            if not nxt:
                break
            j = min(nxt)
            nal = bytes(buf[i:j])
            del buf[:j]
            # start code 제거
            while nal[:1] == b"\x00": nal = nal[1:]
            if nal[:1] == b"\x01": nal = nal[1:]
            if nal:
                yield nal


def h264_payload_iter(ffmpeg_stdout, tr_frm_sz: int, frame_id_start: int = 0):
    """
    ffmpeg stdout → NAL 분리 → 조각화 → payload yield
    - 매 조각은 항상 정확히 tr_frm_sz 크기
    - [조각 헤더(12B)] + [데이터 조각] + [부족분 0-padding]
    """
    payload_max = tr_frm_sz - _CH_HDR.size
    frame_id = frame_id_start
    for nal in iter_annexb_nals(ffmpeg_stdout):
        # H.264 NAL type 추출
        nal_type = nal[0] & 0x1F
        is_idr   = (nal_type == 5)  # IDR 프레임 여부
        # NAL을 payload_max 단위로 쪼개기
        parts = [nal[i:i+payload_max] for i in range(0, len(nal), payload_max)]
        cnt   = len(parts)
        pts   = int(time.time()*1000)  # 현재 시각을 PTS로 사용
        for idx, part in enumerate(parts):
            # 플래그 세팅: 시작(SOF), 끝(EOF), IDR
            flags = (FLAG_SOF if idx==0 else 0) | (FLAG_EOF if idx==cnt-1 else 0) | (FLAG_IDR if is_idr else 0)
            hdr = _CH_HDR.pack(_CH_MAGIC, 1, flags, 0, pts, frame_id & 0xFFFF, idx, cnt)
            # 마지막 조각은 padding
            if len(part) < payload_max:
                part = part + b"\x00" * (payload_max - len(part))
            yield hdr + part
        # IDR일 때만 frame_id 증가
        if is_idr:
            frame_id = (frame_id + 1) & 0xFFFF
