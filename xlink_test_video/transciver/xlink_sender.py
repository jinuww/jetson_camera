#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
xlink_sender.py
---------------
XLink RF 전송 요청(SERVICE_RF_XMT_DATA)을 UDP로 송신하는 테스트용 코드.

- NAK 되감기(nak_rollback) 로직 유지
- RUN 재개 직전 idx 한 번만 전진(resume_bump_idx) 유지
- inflight>0 & 무응답 지속 시 SERVICE_IDLE keep-alive 유지

+ 변경: inflight 카운팅을 단순 정수 → deque/set 기반으로 변경
  * 중복 재전송 시 inflight를 또 올리지 않음
  * ACK는 프레임 수만큼 앞에서 pop
  * NAK(expected_seq) 수신 시 expected_seq 이상은 뒤에서 제거
"""

import socket
import struct
import sys
import select
import time
from collections import deque

import Service_server_struct as ss

# ==================== 기본 설정 ====================
XLINK_IP       = "192.168.1.1"
XLINK_PORT     = 51003
MAX_INFLIGHT   = 128
SOCK_TIMEOUT   = 2.0

# === 서비스 이벤트 값 정의 ===
XMT_EVENT   = 0x2000000F                 # SET | RF_XMT_DATA
ACK_EVENTS  = {0x4000000F, 0x6000000F}   # ACK | RF_XMT_DATA
NAK_EVENT   = 0x8000000F                 # NAK | RF_XMT_DATA
BUSY_EVENT  = 0xC400000F                 # BUSY | STOP | RF_XMT_DATA
RUN_EVENT   = 0x4800000F                 # ACK  | RUN  | RF_XMT_DATA

# === IDLE 이벤트 (세션 유지용) ===
IDLE_REQ_EVENT = 0x20000000   # SERVICE_SET | SERVICE_IDLE
IDLE_ACK_EVENT = 0x60000000   # SERVICE_ACK | SERVICE_IDLE

# --- IDLE keep-alive 튜닝값 ---
IDLE_THRESHOLD_S = 3.0  # 6초 동안 아무것도 안보내면 세션 종료되므로 안전하게 3초 지나면 idle이라도 보냄
IDLE_MIN_GAP_S   = 3.0  #

# === ErrInf 코드 ===
ERR_RF_XMT_FAIL_LEN = 0x02  # 길이 오류
ERR_RF_XMT_PKT_DROP = 0x08  # 드롭/순서 오류

# 구조체 하나의 전체 길이(헤더 + payload)
STRUCT_LEN = 28 + ss.TR_FRM_SZ

# 송신 후 짧게 서버 응답을 기다려주는 시간(초)
FEEDBACK_WAIT_S = 0.003  # select 함수가 xlink로부터 답장 받을 때 까지 기다려보는 시간: 3ms

# ==================== 유틸 함수 ====================
def _disable_connreset(sock: socket.socket):
    if sys.platform.startswith("win"):
        try:
            SIO_UDP_CONNRESET = 0x9800000C
            sock.ioctl(SIO_UDP_CONNRESET, struct.pack('I', 0))
        except (OSError, ValueError, AttributeError):
            pass

def chunkify(data: bytes, size: int = ss.TR_FRM_SZ):
    for offset in range(0, len(data), size):
        chunk = data[offset: offset + size]
        if len(chunk) < size:
            chunk = chunk.ljust(size, b'\x00')
        yield chunk

def _parse_ctrl(ctrl_u32: int):
    pkt_type = (ctrl_u32 >> ss.PKT_TYPE_OFS) & ss._mask(ss.PKT_TYPE_W)
    errinf   = (ctrl_u32 >> ss.ERRINF_OFS)   & ss._mask(ss.ERRINF_W)
    pktlen   = (ctrl_u32 >> ss.PKTLEN_OFS)   & ss._mask(ss.PKTLEN_W)
    return pkt_type, errinf, pktlen

# === IDLE 패킷 빌더 ===
def pack_service_idle_request(product_key_u32) -> bytes:
    if not (isinstance(product_key_u32, (list, tuple)) and len(product_key_u32) == 4):
        raise ValueError("product_key_u32는 U32 4개 리스트/튜플이어야 합니다.")
    for x in product_key_u32:
        if not (0 <= x <= 0xFFFFFFFF):
            raise ValueError("product_key_u32 값이 U32 범위를 벗어남")
    return struct.pack('<5I', *product_key_u32, IDLE_REQ_EVENT)

def _recv_service_resp_nonblock(sock: socket.socket, expect_product_key_u32=None):
    r, _, _ = select.select([sock], [], [], 0)   # 논블로킹 폴링
    if not r:
        return None
    try:
        data = sock.recv(2048)
    except ConnectionResetError:
        return None
    if len(data) < 20:
        return None

    try:
        pk0, pk1, pk2, pk3, event = struct.unpack_from('<5I', data, 0)
    except struct.error:
        return None

    if expect_product_key_u32 is not None and [pk0, pk1, pk2, pk3] != list(expect_product_key_u32):
        return None

    if event == IDLE_ACK_EVENT:
        return (event, 0, None, None)

    if len(data) < 28:
        return None
    try:
        ctrl_u32, moreinfo_u32 = struct.unpack_from('<2I', data, 20)
    except struct.error:
        return None

    pkt_type, errinf, pktlen = _parse_ctrl(ctrl_u32)
    if pkt_type != ss.PKT_TRANSFER_FRM:
        return None

    if event in ACK_EVENTS:
        if errinf != 0:
            return None
        return (event, 0, moreinfo_u32, pktlen)
    elif event == NAK_EVENT:
        return (event, errinf, moreinfo_u32, None)
    elif event in (BUSY_EVENT, RUN_EVENT):
        return (event, 0, moreinfo_u32, None)
    return None

def _recv_service_resp_block(sock: socket.socket, timeout: float, expect_product_key_u32=None):
    sock.settimeout(timeout)
    try:
        data = sock.recv(2048)
    except (socket.timeout, ConnectionResetError):
        return None

    if len(data) < 20:
        return None

    try:
        pk0, pk1, pk2, pk3, event = struct.unpack_from('<5I', data, 0)
    except struct.error:
        return None

    if expect_product_key_u32 is not None and [pk0, pk1, pk2, pk3] != list(expect_product_key_u32):
        return None

    if event == IDLE_ACK_EVENT:
        return (event, 0, None, None)

    if len(data) < 28:
        return None

    try:
        ctrl_u32, moreinfo_u32 = struct.unpack_from('<2I', data, 20)
    except struct.error:
        return None

    pkt_type, errinf, pktlen = _parse_ctrl(ctrl_u32)
    if pkt_type != ss.PKT_TRANSFER_FRM:
        return None

    if event in ACK_EVENTS:
        if errinf != 0:
            return None
        return (event, 0, moreinfo_u32, pktlen)
    elif event == NAK_EVENT:
        return (event, errinf, moreinfo_u32, None)
    elif event in (BUSY_EVENT, RUN_EVENT):
        return (event, 0, moreinfo_u32, None)
    return None

# ==================== 메인 송신 함수 ====================
def send_rf_downlink(product_key_u32, frame_bytes: bytes,
                     dest_ip: str = XLINK_IP, dest_port: int = XLINK_PORT,
                     start_counter: int = 0):

    frames = list(chunkify(frame_bytes, ss.TR_FRM_SZ))
    total_frames = len(frames)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    _disable_connreset(sock)
    sock.settimeout(SOCK_TIMEOUT)
    sock.connect((dest_ip, dest_port))

    # === inflight을 deque/set으로 관리
    inflight_q = deque()  # 보낸 순서대로 보관
    inflight_set = set()  # 중복 방지

    idx = start_counter
    paused = False
    nak_rollback = False

    # IDLE/세션 유지
    last_idle_sent = 0.0

    def inflight_len():
        return len(inflight_q)

    def inflight_add(seq):
        """중복 전송이면 inflight는 증가시키지 않음."""
        if seq not in inflight_set:
            inflight_q.append(seq)
            inflight_set.add(seq)
        return len(inflight_q)

    def inflight_ack(frames_acked):
        """ACK된 프레임 개수만큼 앞에서 제거."""
        nonlocal inflight_q, inflight_set
        n = min(frames_acked, len(inflight_q))
        for _ in range(n):
            s = inflight_q.popleft()
            inflight_set.discard(s)
        return len(inflight_q)

    def inflight_drop_from(expected_seq):
        """NAK(expected_seq) 수신 시 expected_seq 이상은 뒤에서 제거."""
        nonlocal inflight_q, inflight_set
        while inflight_q and inflight_q[-1] >= expected_seq:
            s = inflight_q.pop()
            inflight_set.discard(s)
        return len(inflight_q)

    def maybe_send_idle(now):
        nonlocal last_idle_sent
        # inflight>0 또는 BUSY(pause) 중이면 keep-alive  (★ 추가)
        if ((inflight_len() > 0) or paused) and (now - last_idle_sent) >= IDLE_MIN_GAP_S:
            idle_msg = pack_service_idle_request(product_key_u32)
            sock.send(idle_msg)
            last_idle_sent = now
            print("[SEND][IDLE] keep-alive")

    print(f"[SEND] total_frames={total_frames}, start_seq={idx}")

    try:
        while True:
            # 1) 아직 전송할 프레임이 남은 경우
            while idx < total_frames:
                # ---- BUSY 상태 처리 ----
                if paused:
                    resp = _recv_service_resp_block(sock, timeout=SOCK_TIMEOUT,
                                                    expect_product_key_u32=product_key_u32)
                    if not resp:
                        maybe_send_idle(time.monotonic())
                        continue
                    event, errinf, moreinfo, ack_bytes = resp

                    if event in ACK_EVENTS and ack_bytes is not None:
                        frames_acked = ack_bytes // STRUCT_LEN
                        before = inflight_len()
                        after  = inflight_ack(frames_acked)
                        print(f"[ACK][PAUSE] ack_bytes={ack_bytes}, frames_acked={frames_acked}, inflight_before={before}")
                        print(f"[ACK][PAUSE] inflight_after={after}")
                    elif event == NAK_EVENT:
                        if errinf == ERR_RF_XMT_FAIL_LEN:
                            print(f"[NAK:LEN][PAUSE] expected_seq={moreinfo}")
                        else:
                            print(f"[NAK:PKT_DROP][PAUSE] expected_seq={moreinfo}")
                        idx = moreinfo
                        inflight_drop_from(moreinfo)
                        nak_rollback = True
                        if errinf == ERR_RF_XMT_FAIL_LEN:
                            frames = list(chunkify(frame_bytes, ss.TR_FRM_SZ))
                            total_frames = len(frames)
                        paused = False
                        break
                    elif event == RUN_EVENT:
                        print(f"[RUN] resume, fifo_frames={moreinfo}")
                        paused = False
                    elif event == BUSY_EVENT:
                        print(f"[BUSY][STILL] fifo_frames={moreinfo}")
                    elif event == IDLE_ACK_EVENT:
                        print("[IDLE][PAUSE] keep-alive ACK")
                    continue

                # ---- MAX_INFLIGHT 초과 시 ACK 대기 ----
                while inflight_len() >= MAX_INFLIGHT:
                    resp = _recv_service_resp_block(sock, timeout=SOCK_TIMEOUT,
                                                    expect_product_key_u32=product_key_u32)
                    if not resp:
                        maybe_send_idle(time.monotonic())
                        continue
                    event, errinf, moreinfo, ack_bytes = resp

                    if event in ACK_EVENTS and ack_bytes is not None:
                        frames_acked = ack_bytes // STRUCT_LEN
                        before = inflight_len()
                        after  = inflight_ack(frames_acked)
                        print(f"[ACK][BLOCK] ack_bytes={ack_bytes}, frames_acked={frames_acked}, inflight_before={before}")
                        print(f"[ACK][BLOCK] inflight_after={after}")
                    elif event == NAK_EVENT:
                        if errinf == ERR_RF_XMT_FAIL_LEN:
                            print(f"[NAK:LEN][BLOCK] expected_seq={moreinfo}")
                        else:
                            print(f"[NAK:PKT_DROP][BLOCK] expected_seq={moreinfo}")
                        idx = moreinfo
                        inflight_drop_from(moreinfo)
                        nak_rollback = True
                        if errinf == ERR_RF_XMT_FAIL_LEN:
                            frames = list(chunkify(frame_bytes, ss.TR_FRM_SZ))
                            total_frames = len(frames)
                        break
                    elif event == BUSY_EVENT:
                        print(f"[BUSY][BLOCK] fifo_frames={moreinfo}")
                        paused = True
                        break
                    elif event == RUN_EVENT:
                        print(f"[RUN][BLOCK] fifo_frames={moreinfo}")
                    elif event == IDLE_ACK_EVENT:
                        print("[IDLE][BLOCK] keep-alive ACK")

                if paused:
                    continue

                if idx >= total_frames:
                    break  # 안전가드

                # ---- 실제 프레임 전송 ----
                packet = ss.pack_service_rf_xmt_request(product_key_u32, frames[idx], idx)
                sock.send(packet)
                after = inflight_add(idx)  # 중복이면 길이 변화 없음
                print(f"[SEND] seq={idx}, inflight_now={after}")
                idx = (idx + 1) & 0xFFFFFFFF  # ★ 보낸 직후 즉시 증가

                # ---- 짧게 피드백 기다림 ----
                select.select([sock], [], [], FEEDBACK_WAIT_S)

                # ---- 논블로킹으로 즉시 응답 확인 ----
                while True:
                    resp = _recv_service_resp_nonblock(sock, expect_product_key_u32=product_key_u32)
                    if not resp:
                        break
                    event, errinf, moreinfo, ack_bytes = resp

                    if event in ACK_EVENTS and ack_bytes is not None:
                        frames_acked = ack_bytes // STRUCT_LEN
                        before = inflight_len()
                        after  = inflight_ack(frames_acked)
                        print(f"[ACK][NB] ack_bytes={ack_bytes}, frames_acked={frames_acked}, inflight_before={before}")
                        print(f"[ACK][NB] inflight_after={after}")
                    elif event == NAK_EVENT:
                        if errinf == ERR_RF_XMT_FAIL_LEN:
                            print(f"[NAK:LEN][NB] expected_seq={moreinfo}")
                        else:
                            print(f"[NAK:PKT_DROP][NB] expected_seq={moreinfo}")
                        idx = moreinfo
                        inflight_drop_from(moreinfo)
                        nak_rollback = True
                        if errinf == ERR_RF_XMT_FAIL_LEN:
                            frames = list(chunkify(frame_bytes, ss.TR_FRM_SZ))
                            total_frames = len(frames)
                        break
                    elif event == BUSY_EVENT:
                        print(f"[BUSY][NB] fifo_frames={moreinfo}")
                        paused = True
                        break
                    elif event == RUN_EVENT:
                        print(f"[RUN][NB] fifo_frames={moreinfo}")
                    elif event == IDLE_ACK_EVENT:
                        print("[IDLE][NB] keep-alive ACK")

                maybe_send_idle(time.monotonic())

                if paused:
                    continue
                if nak_rollback:
                    print(f"[RETRY] resend same seq={idx} (nak_rollback)")
                    nak_rollback = False
                    continue

                # ★ 기존의 idx 증가 라인은 제거됨 (보낸 직후에 증가했음)

            # 2) 모든 프레임 전송 후 남은 ACK 처리
            while inflight_len() > 0 or paused:
                # 루프 진입 시점에도 keep-alive 시도 (응답 유무와 무관)
                maybe_send_idle(time.monotonic())

                resp = _recv_service_resp_block(sock, timeout=SOCK_TIMEOUT,
                                                expect_product_key_u32=product_key_u32)
                if not resp:
                    # 응답이 없을 때도 keep-alive 시도 (기존 동작 유지)
                    maybe_send_idle(time.monotonic())
                    continue

                event, errinf, moreinfo, ack_bytes = resp

                if event in ACK_EVENTS and ack_bytes is not None:
                    frames_acked = ack_bytes // STRUCT_LEN
                    before = inflight_len()
                    after  = inflight_ack(frames_acked)
                    print(f"[ACK][FINAL] ack_bytes={ack_bytes}, frames_acked={frames_acked}, inflight_before={before}")
                    print(f"[ACK][FINAL] inflight_after={after}")
                    maybe_send_idle(time.monotonic())

                elif event == BUSY_EVENT:
                    print(f"[BUSY][FINAL] fifo_frames={moreinfo}")
                    paused = True
                    maybe_send_idle(time.monotonic())

                elif event == RUN_EVENT:
                    print(f"[RUN][FINAL] fifo_frames={moreinfo}")
                    paused = False
                    maybe_send_idle(time.monotonic())

                elif event == NAK_EVENT:
                    if errinf == ERR_RF_XMT_FAIL_LEN:
                        print(f"[NAK:LEN][FINAL] expected_seq={moreinfo} → resume retransmit")
                    else:
                        print(f"[NAK:PKT_DROP][FINAL] expected_seq={moreinfo} → resume retransmit")
                    idx = moreinfo
                    inflight_drop_from(moreinfo)
                    nak_rollback = True

                    if errinf == ERR_RF_XMT_FAIL_LEN:
                        frames = list(chunkify(frame_bytes, ss.TR_FRM_SZ))
                        total_frames = len(frames)
                    paused = False
                    # 여기서는 즉시 루프 탈출해서 재전송 경로로
                    break

                elif event == IDLE_ACK_EVENT:
                    print("[IDLE][FINAL] keep-alive ACK")  # ★ 로그 정리

            if idx < total_frames:
                continue
            break

        print("[SENDER] done.")
    finally:
        sock.close()
