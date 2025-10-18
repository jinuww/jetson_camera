#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
지상국 복원기:
- 송신측(XLink 이전 단계 테스트)에서 UDP로 보내온 조각 payload를 받아
  조각 헤더(12B)를 파싱하고, 완성된 NAL을 Annex-B 형식으로 stdout에 흘려보낸다.
- stdout은 ffplay 등에 파이프로 연결하여 실시간 재생할 수 있다.

지원 입력:
1) "조각 payload만" 온 경우: datagram 길이 == TR_FRM_SZ
2) "XLink 28B 헤더 + payload" 온 경우: datagram 길이 == 28 + TR_FRM_SZ
   → 자동으로 28바이트(XLink 헤더)를 건너뛰고 payload만 파싱

사용 예:
  Linux/macOS:
    python3 ground_reassembler_ffplay.py --port 6000 | ffplay -fflags nobuffer -flags low_delay -probesize 32 -analyzeduration 0 -f h264 -i -
  Windows(PowerShell):
    python .\ground_reassembler_ffplay.py --port 6000 | ffplay -fflags nobuffer -flags low_delay -probesize 32 -analyzeduration 0 -f h264 -i -

참고:
- 조각 헤더 형식(12B): '<HBBBBIHB B'
  Magic(0x3248), Ver, Flags(SOF/EOF/IDR), Reserved, PTS(ms), FrameID(16b), ChunkIdx, ChunkCnt
- Annex-B 출력 시 NAL 앞에 0x00000001 start code를 붙인다.
"""

import sys
import socket
import struct
import time
from collections import defaultdict

import Service_server_struct as ss  # TR_FRM_SZ 사용

# ======= 설정 =======
LISTEN_IP   = "0.0.0.0"
LISTEN_PORT = 6000                 # 필요 시 --port 로 변경
RECV_BUF    = 2048                 # UDP recvfrom 버퍼
DROP_MS     = 300                  # 프레임 완성 타임아웃(ms). 저지연용
VERBOSE     = True

# XLink 서비스 헤더 길이(문서 기준 28B)
XLINK_HDR_LEN = 28

# 조각 헤더(12B): Magic(2) + Ver(1) + Flags(1) + Reserved(1) + Align(1)
#                 + PTS_ms(4) + FrameID(2) + ChunkIdx(1) + ChunkCnt(1)
CH_HDR = struct.Struct("<HBBBBIHB B")
CH_MAGIC = 0x3248  # 'H2'

FLAG_SOF = 1
FLAG_EOF = 2
FLAG_IDR = 4

ANNEXB_START4 = b"\x00\x00\x00\x01"


def log(*a):
    if VERBOSE:
        print(*a, file=sys.stderr)


def parse_chunk_header(buf: bytes):
    """조각 헤더 파싱 (앞 12바이트). (hdr_dict, payload_bytes) 반환"""
    if len(buf) < CH_HDR.size:
        return None, None
    magic, ver, flags, reserved, align, pts_ms, frame_id, chunk_idx, chunk_cnt = CH_HDR.unpack_from(buf, 0)
    if magic != CH_MAGIC:
        return None, None
    payload = buf[CH_HDR.size:]
    return {
        "ver": ver,
        "flags": flags,
        "pts_ms": pts_ms,
        "frame_id": frame_id,
        "chunk_idx": chunk_idx,
        "chunk_cnt": chunk_cnt,
    }, payload


class Reassembler:
    """
    (frame_id, chunk_cnt) 키로 조각을 모아 완성되면 NAL 바이트열 반환.
    chunk_idx=0..cnt-1가 모두 모이면 Annex-B로 내보낼 NAL을 만든다.
    """
    def __init__(self, drop_ms: int):
        self.frames = {}  # key -> { "ts":monotonic_ms, "cnt":N, "got":set, "parts":[bytes or None] }

        # 통계
        self.frames_out = 0
        self.frames_drop = 0

        self.drop_ms = drop_ms

    def _now_ms(self):
        return int(time.monotonic() * 1000)

    def push_chunk(self, hdr, chunk_payload):
        fid = hdr["frame_id"]
        cnt = hdr["chunk_cnt"]
        idx = hdr["chunk_idx"]

        if cnt <= 0:
            return None  # 이상치

        key = (fid, cnt)
        st = self.frames.get(key)
        if st is None:
            st = {
                "ts": self._now_ms(),
                "cnt": cnt,
                "got": set(),
                "parts": [None] * cnt,
                "is_idr": bool(hdr["flags"] & FLAG_IDR),
            }
            self.frames[key] = st

        if 0 <= idx < st["cnt"] and st["parts"][idx] is None:
            st["parts"][idx] = chunk_payload
            st["got"].add(idx)

        # 완성 여부 체크
        if len(st["got"]) == st["cnt"]:
            # 모든 파트 이어붙이기 (padding 포함이라 그대로 이어붙이면 OK)
            nal = b"".join(st["parts"])

            # 뒤쪽 0 padding 제거(선택). 그냥 두어도 디코더는 무시하지만, 깔끔하게:
            nal = nal.rstrip(b"\x00")

            # Annex-B start code 붙여 내보내기
            annexb = ANNEXB_START4 + nal

            self.frames_out += 1
            del self.frames[key]
            return annexb

        # 타임아웃 드롭
        if (self._now_ms() - st["ts"]) > self.drop_ms:
            self.frames_drop += 1
            del self.frames[key]
            log(f"[DROP] frame_id={fid} cnt={cnt} got={len(st['got'])}/{st['cnt']}")
            return None

        return None


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--ip", default=LISTEN_IP, help="bind ip (default: 0.0.0.0)")
    ap.add_argument("--port", type=int, default=LISTEN_PORT, help="bind port (default: 6000)")
    ap.add_argument("--quiet", action="store_true", help="less logging")
    args = ap.parse_args()

    global VERBOSE
    if args.quiet:
        VERBOSE = False

    tr_frm_sz = ss.TR_FRM_SZ
    struct_len = XLINK_HDR_LEN + tr_frm_sz  # XLink헤더+payload 총 길이
    log(f"[SETUP] TR_FRM_SZ={tr_frm_sz}, expect datagram len = {tr_frm_sz} or {struct_len}")

    # UDP 소켓 준비
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((args.ip, args.port))
    sock.settimeout(0.5)
    log(f"[LISTEN] udp://{args.ip}:{args.port}")

    reasm = Reassembler(drop_ms=DROP_MS)

    # stdout 이진 모드
    out = sys.stdout.buffer

    try:
        while True:
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                # 주기적으로 살아있음 표시(옵션)
                continue

            # 어떤 길이로 올지에 따라 분기:
            # 1) payload만 오는 경우
            if len(data) == tr_frm_sz:
                payload = data
            # 2) XLink 헤더가 앞에 붙은 경우(28+TR_FRM_SZ)
            elif len(data) == struct_len:
                payload = data[XLINK_HDR_LEN:]
            else:
                # 길이가 애매하면 스킵
                log(f"[SKIP] unexpected datagram size={len(data)} from {addr}")
                continue

            hdr, chunk = parse_chunk_header(payload)
            if hdr is None:
                log("[SKIP] invalid chunk header (magic mismatch or too short)")
                continue

            # 조각 입력 → 완성 시 Annex-B NAL 반환
            annexb = reasm.push_chunk(hdr, chunk)
            if annexb:
                # NAL을 stdout으로 즉시 밀어낸다(ffplay 파이프 입력)
                out.write(annexb)
                out.flush()

                if VERBOSE:
                    flags = hdr["flags"]
                    is_idr = bool(flags & FLAG_IDR)
                    log(f"[NAL OUT] frame_id={hdr['frame_id']} idr={is_idr} size={len(annexb)}B")

    except KeyboardInterrupt:
        pass
    finally:
        log(f"[STATS] out={reasm.frames_out}, drop={reasm.frames_drop}")
        try:
            sock.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
