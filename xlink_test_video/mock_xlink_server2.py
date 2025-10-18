#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
XLink 모의 수신 서버 (UDP) — 바이트 기반 FIFO
- 랜덤 드랍(INJECT_RAND_DROP_RATE): 특정 요청 프레임을 '못 받은 척' → 이후 높아진 seq에서 0x08 NAK 유도
- 잘못된 길이(INJECT_BAD_PKTLEN_RATE): 정상 프레임이어도 길이 오류(0x02 NAK)처럼 응답
- FIFO 모델(바이트 큐):
    * 정상 수신 시 payload(보통 TrFrmSz)를 바이트 단위로 적재 (즉시 파일 기록 X)
    * 주기적 drain에서만 FIFO에서 바이트를 꺼내 dump 파일에 기록
- 드레인 스톨(확률/지속시간): 일정 시간 drain을 멈춰 FIFO가 자연 FULL → BUSY/STOP → 절반 이하로 비면 RUN(별도 이벤트) 송신
"""

import socket
import struct
import time
import random

import argparse
import os

import Service_server_struct as ss  # TR_FRM_SZ, build_ctrl_word, 비트필드 상수 재사용


# === 이벤트 상수 ===
XMT_EVENT  = 0x2000000F   # 송신 요청 (SET | RF_XMT_DATA)
ACK_EVENT  = 0x6000000F   # 성공 ACK (ACK | RF_XMT_DATA)
NAK_EVENT  = 0x8000000F   # NAK        (NAK | RF_XMT_DATA)
BUSY_EVENT = 0xC400000F   # BUSY/STOP  (BUSY | STOP | RF_XMT_DATA)
RUN_EVENT  = 0x4800000F   # ACK | RUN  | RF_XMT_DATA (별도 이벤트로 송신)

# === IDLE (세션 유지) ===
SERVICE_SET   = 0x20000000
SERVICE_ACK   = 0x60000000
SERVICE_IDLE  = 0x00000000
IDLE_REQ_EVENT = SERVICE_SET | SERVICE_IDLE      # 0x20000000
IDLE_ACK_EVENT = SERVICE_ACK | SERVICE_IDLE      # 0x60000000

# === ACK 묶음 규칙 ===
ACK_BYTE_THRESHOLD = 2048  # 누적 바이트(헤더포함)가 이만큼 쌓이거나
ACK_TIME_THRESHOLD = 1.0   # 마지막 ACK 이후 1초 지나면 ACK

# === TEST: force client inflight to hit 128 ===
FORCE_INFLIGHT_128 = False
if FORCE_INFLIGHT_128:
    ACK_BYTE_THRESHOLD = 1 << 30   # 매우 크게 → 누적바이트 임계치 못 넘김
    ACK_TIME_THRESHOLD = 1e9       # 매우 길게 → 시간 임계치도 못 넘김

# === FIFO 용량/속도 ===
FIFO_CAP_FRAMES = 128                  # 문서 기준 프레임 단위
FIFO_CAP_BYTES  = FIFO_CAP_FRAMES * ss.TR_FRM_SZ  # 바이트 용량으로 환산
# DRAIN_RATE_BPS  = 12500000  # 바이트/초 (100Mbps)
# DRAIN_RATE_BPS  = 125000  # 바이트/초 (1Mbps)
DRAIN_RATE_BPS  = 62500  # 바이트/초 (500kbps)

# === BUSY/RUN 타이밍 ===
BUSY_RESEND_PERIOD = 0.200  # FULL 동안 200ms 주기로 BUSY 재송
RUN_ON_HALF_LEVEL  = True   # 절반 이하로 비면 RUN으로 재개 통지

# === 세션 타임아웃 ===
SESSION_TIMEOUT_SEC = 6.0

# === 일반 테스트 옵션(응답 지연) ===
FIXED_DELAY = 0.0  # 응답 지연(s)

# === NAK 테스트 옵션 ===
INJECT_BAD_PKTLEN_RATE = 0.00  # 확률적으로 길이 오류(0x02) 발생
INJECT_RAND_DROP_RATE  = 0.00  # 확률적으로 패킷 드랍(0x08) 유도

# === FIFO 드레인 스톨(자연 BUSY 유도) ===
INJECT_FIFO_STALL_RATE   = 0.00
INJECT_FIFO_STALL_MIN_MS = 1200
INJECT_FIFO_STALL_MAX_MS = 1500

SOCK_TIMEOUT = 0.5
STRUCT_LEN   = 28 + ss.TR_FRM_SZ  # 한 요청 패킷의 전체 길이(헤더+payload)


def run_mock_server(listen_ip="127.0.0.1", listen_port=51003, dump_path="snet_dump.bin"):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((listen_ip, listen_port))
    sock.settimeout(SOCK_TIMEOUT)
    print(f"[MOCK] listening on udp://{listen_ip}:{listen_port}")
    print(f"[MOCK] dumping SnetFrame payload to: {os.path.abspath(dump_path)}")

    # 덤프 파일 핸들 (drain 단계에서만 기록)
    dump_fh = None
    def ensure_dump(open_mode="ab"):
        nonlocal dump_fh
        if dump_fh is None or dump_fh.closed:
            dump_fh = open(dump_path, open_mode)

    # 누적/상태
    cum_bytes = 0                 # 누적 바이트(ACK PktLen으로 회신)
    last_seq = None               # 마지막 정상 수신 시퀀스
    last_pk  = None               # 최근 product_key[4]
    last_ack_t = time.monotonic() # 마지막 ACK 시각
    last_client_addr = None       # 회신할 클라이언트 주소
    expected_seq = None           # 다음에 와야 하는 시퀀스

    # 바이트 기반 FIFO (payload 바이트들을 쌓음)
    fifo_bytes = bytearray()

    # BUSY/RUN용
    busy_active = False
    last_busy_sent_t = 0.0

    # 드레인 스톨 종료 시각(이 시각 전에는 drain 금지)
    no_drain_until = 0.0

    # 타임/드레인
    last_progress_t = time.monotonic()
    last_drain_t = time.monotonic()

    # =============== 송신 함수 (응답 지연 반영) ======================
    def _sendto(payload: bytes, addr):
        if FIXED_DELAY > 0:
            time.sleep(FIXED_DELAY)
        sock.sendto(payload, addr)

    # ========================= 회신 빌더 =============================
    def send_ack(pktlen_cum: int, fifo_frames_est: int):
        """누적 바이트(pktlen_cum)를 담아 ACK 회신. moreinfo에는 FIFO 점유(프레임 환산) 넣음."""
        nonlocal last_ack_t
        ctrl_ack = ss.build_ctrl_word(
            pkt_type=ss.PKT_TRANSFER_FRM, pkt_len=pktlen_cum, errinf=0,
            eth_first=0, eth_last=0, eth_num=0,
        )
        header = struct.pack('<5I', last_pk[0], last_pk[1], last_pk[2], last_pk[3], ACK_EVENT)
        ack = header + struct.pack('<I', ctrl_ack) + struct.pack('<I', fifo_frames_est)
        _sendto(ack, last_client_addr)
        print(f"[MOCK] ACK sent: seq={last_seq}, pktlen(cum)={pktlen_cum}, fifo_frames={fifo_frames_est}")
        last_ack_t = time.monotonic()

    def send_nak(errinf: int, moreinfo: int, addr, pk_tuple):
        """ErrInf(0x02/0x08)와 moreinfo(기대 시퀀스)로 NAK 회신."""
        ctrl_nak = ss.build_ctrl_word(
            pkt_type=ss.PKT_TRANSFER_FRM, pkt_len=0, errinf=errinf,
            eth_first=0, eth_last=0, eth_num=0,
        )
        header = struct.pack('<5I', pk_tuple[0], pk_tuple[1], pk_tuple[2], pk_tuple[3], NAK_EVENT)
        nak = header + struct.pack('<I', ctrl_nak) + struct.pack('<I', moreinfo)
        _sendto(nak, addr)

    def send_busy_stop():
        """FIFO full 상태 알림(BUSY/STOP)."""
        nonlocal last_busy_sent_t
        ctrl = ss.build_ctrl_word(
            pkt_type=ss.PKT_TRANSFER_FRM, pkt_len=0, errinf=0,
            eth_first=0, eth_last=0, eth_num=0,
        )
        fifo_frames_est = int(len(fifo_bytes) // ss.TR_FRM_SZ)
        header = struct.pack('<5I', last_pk[0], last_pk[1], last_pk[2], last_pk[3], BUSY_EVENT)
        msg = header + struct.pack('<I', ctrl) + struct.pack('<I', fifo_frames_est)
        _sendto(msg, last_client_addr)
        last_busy_sent_t = time.monotonic()
        print(f"[MOCK] BUSY/STOP sent (fifo_frames={fifo_frames_est})")

    def send_run_ack():
        """RUN(재개) 알림: 별도 RUN_EVENT로 보냄."""
        ctrl = ss.build_ctrl_word(
            pkt_type=ss.PKT_TRANSFER_FRM, pkt_len=0, errinf=0,
            eth_first=0, eth_last=0, eth_num=0,
        )
        fifo_frames_est = int(len(fifo_bytes) // ss.TR_FRM_SZ)
        header = struct.pack('<5I', last_pk[0], last_pk[1], last_pk[2], last_pk[3], RUN_EVENT)
        msg = header + struct.pack('<I', ctrl) + struct.pack('<I', fifo_frames_est)
        _sendto(msg, last_client_addr)
        print(f"[MOCK] RUN (resume) sent (fifo_frames={fifo_frames_est})")

    def send_idle_ack(pk_tuple, addr):
        """SERVICE_IDLE 응답: product_key[4] + IDLE_ACK_EVENT (총 20B)"""
        header = struct.pack('<5I', pk_tuple[0], pk_tuple[1], pk_tuple[2], pk_tuple[3], IDLE_ACK_EVENT)
        _sendto(header, addr)
        print("[MOCK] IDLE_ACK sent")

    # === 보조 ===
    def maybe_send_ack():
        """ACK 조건(시간/크기) 충족 시, 누적 바이트를 ACK하고 누적을 0으로 리셋.
           BUSY(active) 동안에는 문서 취지대로 ACK를 보내지 않는다."""
        nonlocal cum_bytes, busy_active
        if busy_active:
            return  # BUSY 중엔 ACK 금지
        now = time.monotonic()
        if (now - last_ack_t) >= ACK_TIME_THRESHOLD or cum_bytes >= ACK_BYTE_THRESHOLD:
            if cum_bytes > 0 and last_seq is not None and last_pk is not None and last_client_addr is not None:
                fifo_frames_est = int(len(fifo_bytes) // ss.TR_FRM_SZ)
                send_ack(cum_bytes, fifo_frames_est)
                cum_bytes = 0

    def drain_fifo():
        """시간에 따라 FIFO에서 바이트를 꺼내 덤프 파일에 기록.
        - no_drain_until 이전에는 drain 금지(스톨 구간)
        """
        nonlocal last_drain_t
        now = time.monotonic()
        if now < no_drain_until:
            return

        dt = now - last_drain_t
        if dt <= 0:
            return
        last_drain_t = now

        if not fifo_bytes:
            return

        drain_bytes = min(len(fifo_bytes), int(DRAIN_RATE_BPS * dt))
        if drain_bytes <= 0:
            return

        ensure_dump("ab")
        to_write = bytes(fifo_bytes[:drain_bytes])
        dump_fh.write(to_write)
        del fifo_bytes[:drain_bytes]

    def busy_run_fsm_tick():
        """BUSY 반복 송신과 RUN 전환(자연 FULL/해제 기준)."""
        nonlocal busy_active
        now = time.monotonic()
        if busy_active:
            # 200ms마다 BUSY 재송
            if (now - last_busy_sent_t) >= BUSY_RESEND_PERIOD:
                send_busy_stop()
            # FIFO 절반 이하로 비면 RUN 통지 후 BUSY 해제
            if RUN_ON_HALF_LEVEL and len(fifo_bytes) <= (FIFO_CAP_BYTES // 2):
                send_run_ack()
                busy_active = False
                # (선택) RUN 직후 즉시 ACK를 강제하고 싶다면 여기서 maybe_send_ack() 호출 가능

    def maybe_start_stall():
        """확률적으로 드레인 스톨 구간 시작."""
        nonlocal no_drain_until
        if INJECT_FIFO_STALL_RATE <= 0.0:
            return
        now = time.monotonic()
        if now < no_drain_until:
            return  # 이미 스톨 중
        if random.random() < INJECT_FIFO_STALL_RATE:
            stall_ms = random.randint(INJECT_FIFO_STALL_MIN_MS, INJECT_FIFO_STALL_MAX_MS)
            no_drain_until = now + (stall_ms / 1000.0)
            print(f"[MOCK][INJECT] FIFO drain STALL for ~{stall_ms} ms")

    def session_reset():
        """타임아웃 시 세션 초기화."""
        nonlocal expected_seq, cum_bytes, last_seq, last_pk
        nonlocal busy_active, last_progress_t, no_drain_until
        fifo_bytes.clear()
        print("[MOCK] *** Session reset ***")
        expected_seq = None
        cum_bytes = 0
        last_seq = None
        last_pk = None
        busy_active = False
        no_drain_until = 0.0
        last_progress_t = time.monotonic()
        try:
            if dump_fh and not dump_fh.closed:
                dump_fh.flush()
                dump_fh.close()
        except:
            pass

    # ========================= 메인 루프 ======================================
    try:
        while True:
            # 주기 처리
            drain_fifo()
            busy_run_fsm_tick()

            # 세션 타임아웃
            if (time.monotonic() - last_progress_t) > SESSION_TIMEOUT_SEC:
                session_reset()

            # 수신
            try:
                data, addr = sock.recvfrom(65535)  # IP/UDP 최대치 범위에서 안전 상한
            except socket.timeout:
                maybe_send_ack()
                continue

            # --- 20B 헤더 우선 파싱 (IDLE 지원) ---
            if len(data) < 20:
                print(f"[MOCK] ignore too-short packet {len(data)}B from {addr}")
                maybe_send_ack()
                continue

            try:
                pk0, pk1, pk2, pk3, event = struct.unpack_from('<5I', data, 0)
            except struct.error:
                print("[MOCK] bad header")
                maybe_send_ack()
                continue

            last_client_addr = addr
            pk_tuple = (pk0, pk1, pk2, pk3)

            # --- IDLE keep-alive 처리 (정확히 20B면 정상) ---
            if event == IDLE_REQ_EVENT:
                last_pk = pk_tuple
                last_progress_t = time.monotonic()  # 세션 타이머 리셋
                send_idle_ack(pk_tuple, addr)
                # IDLE은 RF_XMT ACK flush를 강제하지 않음
                continue

            # --- RF_XMT_DATA 등 나머지 이벤트는 28B 이상 필요 ---
            if len(data) < 28:
                print(f"[MOCK] ignore short non-IDLE packet {len(data)}B from {addr}")
                maybe_send_ack()
                continue

            if event != XMT_EVENT:
                print(f"[MOCK] ignore non-request event=0x{event:08X}")
                maybe_send_ack()
                continue

            # control/moreinfo
            try:
                ctrl_u32, moreinfo_u32 = struct.unpack_from('<2I', data, 20)
            except struct.error:
                print("[MOCK] bad control/moreinfo")
                maybe_send_ack()
                continue

            # 비트필드
            pkt_type = (ctrl_u32 >> ss.PKT_TYPE_OFS) & ss._mask(ss.PKT_TYPE_W)
            errinf   = (ctrl_u32 >> ss.ERRINF_OFS)   & ss._mask(ss.ERRINF_W)
            pktlen   = (ctrl_u32 >> ss.PKTLEN_OFS)   & ss._mask(ss.PKTLEN_W)

            # ★ pkt_type 검증: TRANSFER_FRM가 아니면 길이오류 취급(0x02)로 NAK
            if pkt_type != ss.PKT_TRANSFER_FRM:
                print(f"[MOCK] invalid pkt_type={pkt_type}, expect={ss.PKT_TRANSFER_FRM} → NAK(len)")
                send_nak(0x02, (expected_seq or 0), addr, pk_tuple)
                maybe_send_ack()
                continue

            if errinf != 0:
                print(f"[MOCK] request errinf={errinf}, ignore")
                maybe_send_ack()
                continue

            struct_len  = len(data)
            payload_len = struct_len - 28
            if payload_len <= 0:
                print("[MOCK] no payload?!")
                maybe_send_ack()
                continue

            # --- 길이 오류(0x02) 판단: 실제/확률적 검사 ---
            if pktlen != payload_len:
                print(f"[MOCK] warn: pktlen({pktlen}) != payload_len({payload_len})")
            bad_len_triggered = (pktlen != ss.TR_FRM_SZ) or (
                INJECT_BAD_PKTLEN_RATE > 0.0 and random.random() < INJECT_BAD_PKTLEN_RATE
            )
            if bad_len_triggered:
                # 길이 오류 NAK → 기대 시퀀스 유지(수신 거부)
                print(f"[MOCK] NAK(len) sent: expected TrFrmSz={ss.TR_FRM_SZ}, got pktlen={pktlen}, "
                      f"(inject={'yes' if pktlen==ss.TR_FRM_SZ else 'no'})")
                send_nak(0x02, (expected_seq or 0), addr, pk_tuple)
                maybe_send_ack()
                continue

            # --- 세션 초기화(첫 패킷) ---
            if expected_seq is None:
                expected_seq = moreinfo_u32
                ensure_dump("wb")  # 덤프 truncate
                print(f"[MOCK] new session → truncate dump, expect seq={expected_seq}")

            # === 드레인 스톨을 확률적으로 시작 ===
            maybe_start_stall()

            # --- 랜덤 드랍 가정: 현재 패킷을 '못 받은 척' ---
            if INJECT_RAND_DROP_RATE > 0.0 and random.random() < INJECT_RAND_DROP_RATE:
                print(f"[MOCK][INJECT] drop REQ seq={moreinfo_u32} (keep expected_seq={expected_seq})")
                maybe_send_ack()
                continue

            # --- 실제 시퀀스 체크: 누락/무순서면 0x08 NAK ---
            if moreinfo_u32 != expected_seq:
                send_nak(0x08, expected_seq, addr, pk_tuple)
                print(f"[MOCK] NAK(drop) sent: missing_seq={expected_seq}, got_seq={moreinfo_u32}")
                maybe_send_ack()
                continue

            # ------------------- 정상 수신 경로 -------------------------------
            # 수용 가능 여부(바이트) 판단
            space_bytes = max(0, FIFO_CAP_BYTES - len(fifo_bytes))
            if space_bytes < payload_len:
                # 꽉 차서 수용 불가 → BUSY/STOP 통지 (expected_seq 그대로 유지)
                if not busy_active:
                    busy_active = True
                    send_busy_stop()
                maybe_send_ack()
                continue

            # 수용 가능 → FIFO에 payload 바이트 적재(파일 기록은 drain에서)
            payload = data[28: 28 + payload_len]
            fifo_bytes += payload
            if (not busy_active) and len(fifo_bytes) >= FIFO_CAP_BYTES:
                busy_active = True
                send_busy_stop()

            # 누적/상태 갱신
            cum_bytes += struct_len
            last_seq  = moreinfo_u32
            last_pk   = pk_tuple
            expected_seq = (expected_seq + 1) & 0xFFFFFFFF
            last_progress_t = time.monotonic()

            # ACK 조건 검사(현재 FIFO 점유 프레임수를 moreinfo로 반영)
            fifo_frames_est = int(len(fifo_bytes) // ss.TR_FRM_SZ)
            if (time.monotonic() - last_ack_t) >= ACK_TIME_THRESHOLD or cum_bytes >= ACK_BYTE_THRESHOLD:
                if cum_bytes > 0:
                    # BUSY 중이면 maybe_send_ack()가 막아줄 테니 직접 호출 말고 조건만 확인
                    if not busy_active:
                        send_ack(cum_bytes, fifo_frames_est)
                        cum_bytes = 0

    except KeyboardInterrupt:
        print("\n[MOCK] Server stopped by user (Ctrl+C).")
    finally:
        try:
            if dump_fh and not dump_fh.closed:
                dump_fh.flush()
                dump_fh.close()
        finally:
            sock.close()
            print("[MOCK] socket closed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--ip", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=51003)
    parser.add_argument("--out", default="snet_dump.bin", help="output .bin file to accumulate SnetFrames")
    args = parser.parse_args()
    run_mock_server(args.ip, args.port, args.out)
