#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
기존 xlink_sender.py의 ACK/NAK/IDLE 로직을 그대로 재사용해서
payload 제너레이터를 실시간 스트리밍 전송에 맞게 래핑.
"""

import socket, select, time
from collections import deque
import Service_server_struct as ss
import xlink_sender as xs   # 기존 송신기 모듈의 상수/함수 재사용

# XLink 전송 구조체 전체 길이 = 헤더(28B) + payload(TR_FRM_SZ)
STRUCT_LEN = 28 + ss.TR_FRM_SZ


def send_rf_stream(product_key_u32, payload_iter,
                   dest_ip=xs.XLINK_IP, dest_port=xs.XLINK_PORT,
                   start_counter=0):
    """
    payload_iter에서 나오는 payload(TR_FRM_SZ)를 하나씩 XLink로 전송
    - inflight 큐 관리
    - ACK/NAK/IDLE 처리
    - BUSY 상태 시 대기
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    xs._disable_connreset(sock)       # Windows UDP connreset 방지
    sock.settimeout(xs.SOCK_TIMEOUT)  # 타임아웃 설정
    sock.connect((dest_ip, dest_port))

    # inflight 관리: deque + set (순서와 중복제거)
    inflight_q, inflight_set = deque(), set()

    def inflight_len(): return len(inflight_q)
    def inflight_add(seq):
        if seq not in inflight_set:
            inflight_q.append(seq); inflight_set.add(seq)
    def inflight_ack(nframes):
        # ACK된 프레임만큼 큐에서 제거
        for _ in range(min(nframes, len(inflight_q))):
            inflight_set.discard(inflight_q.popleft())
    def inflight_drop_from(expected_seq):
        # NAK(expected_seq) 이상은 제거
        while inflight_q and inflight_q[-1] >= expected_seq:
            inflight_set.discard(inflight_q.pop())

    # IDLE keep-alive 관리
    last_idle = 0.0
    def maybe_send_idle():
        nonlocal last_idle
        now = time.monotonic()
        if (inflight_len() > 0) and (now - last_idle >= xs.IDLE_MIN_GAP_S):
            sock.send(xs.pack_service_idle_request(product_key_u32))
            last_idle = now

    # 전송 시퀀스 관리 변수
    idx, paused, nak_rollback = start_counter, False, False

    try:
        for payload in payload_iter:
            # payload 유효성 체크
            if not isinstance(payload, (bytes, bytearray)) or len(payload) != ss.TR_FRM_SZ:
                raise ValueError(f"payload must be TR_FRM_SZ({ss.TR_FRM_SZ}) bytes")

            # ── 1) BUSY 상태 해제까지 대기 ──────────────────────
            while paused:
                resp = xs._recv_service_resp_block(sock, xs.SOCK_TIMEOUT, product_key_u32)
                if not resp: maybe_send_idle(); continue
                event, errinf, moreinfo, ack_bytes = resp
                if event in xs.ACK_EVENTS and ack_bytes is not None:
                    inflight_ack(ack_bytes // STRUCT_LEN)
                elif event == xs.NAK_EVENT:
                    idx = moreinfo; inflight_drop_from(moreinfo); nak_rollback = True; paused = False
                elif event == xs.RUN_EVENT:
                    paused = False
                elif event == xs.BUSY_EVENT:
                    pass

            # ── 2) inflight 가득 찼으면 ACK 대기 ────────────────
            while inflight_len() >= xs.MAX_INFLIGHT and not paused:
                resp = xs._recv_service_resp_block(sock, xs.SOCK_TIMEOUT, product_key_u32)
                if not resp: maybe_send_idle(); continue
                event, errinf, moreinfo, ack_bytes = resp
                if event in xs.ACK_EVENTS and ack_bytes is not None:
                    inflight_ack(ack_bytes // STRUCT_LEN)
                elif event == xs.NAK_EVENT:
                    idx = moreinfo; inflight_drop_from(moreinfo); nak_rollback = True; break
                elif event == xs.BUSY_EVENT:
                    paused = True; break
                elif event == xs.RUN_EVENT:
                    pass

            if paused: maybe_send_idle(); continue

            # ── 3) 실제 전송 ────────────────────────────────────
            pkt = ss.pack_service_rf_xmt_request(product_key_u32, payload, idx)
            sock.send(pkt)
            inflight_add(idx)
            idx = (idx + 1) & 0xFFFFFFFF

            # ── 4) 짧은 논블로킹 응답 처리 ──────────────────────
            select.select([sock], [], [], xs.FEEDBACK_WAIT_S)
            while True:
                resp = xs._recv_service_resp_nonblock(sock, product_key_u32)
                if not resp: break
                event, errinf, moreinfo, ack_bytes = resp
                if event in xs.ACK_EVENTS and ack_bytes is not None:
                    inflight_ack(ack_bytes // STRUCT_LEN)
                elif event == xs.NAK_EVENT:
                    idx = moreinfo; inflight_drop_from(moreinfo); nak_rollback = True; break
                elif event == xs.BUSY_EVENT:
                    paused = True; break
                elif event == xs.RUN_EVENT:
                    pass

            maybe_send_idle()
            if nak_rollback:
                # NAK 발생 시 같은 seq부터 다시 보냄
                nak_rollback = False

        # ── 5) 제너레이터 종료 후 남은 ACK 처리 ───────────────
        while inflight_len() > 0 or paused:
            resp = xs._recv_service_resp_block(sock, xs.SOCK_TIMEOUT, product_key_u32)
            if not resp: maybe_send_idle(); continue
            event, errinf, moreinfo, ack_bytes = resp
            if event in xs.ACK_EVENTS and ack_bytes is not None:
                inflight_ack(ack_bytes // STRUCT_LEN)
            elif event == xs.BUSY_EVENT:
                paused = True
            elif event == xs.RUN_EVENT:
                paused = False
            elif event == xs.NAK_EVENT:
                idx = moreinfo; inflight_drop_from(moreinfo); paused = False
    finally:
        sock.close()
