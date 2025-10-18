import struct

# --- 상수 ---
SERVICE_SET          = 0x20000000
SERVICE_ACK          = 0x60000000

SERVICE_RF_XMT_DATA  = 0x0000000F
SERVICE_IDLE         = 0x00000000

SERVICE_EVENT        = SERVICE_SET | SERVICE_RF_XMT_DATA  # 0x2000000F

IDLE_REQ_EVENT       = SERVICE_SET | SERVICE_IDLE      # 0x20000000
IDLE_ACK_EVENT       = SERVICE_ACK | SERVICE_IDLE      # 0x60000000

PKT_TRANSFER_FRM     = 2  
TR_FRM_SZ            = 1432  # UDP 한도(1460) 맞추기 위해 실무 고정값

# --- 비트필드 오프셋/폭 (U32 컨트롤워드) ---
PKT_TYPE_OFS, PKT_TYPE_W   = 0, 2
ERRINF_OFS,   ERRINF_W     = 2, 5
PKTLEN_OFS,   PKTLEN_W     = 7, 12
ETHFIRST_OFS, ETHFIRST_W   = 19, 1
ETHLAST_OFS,  ETHLAST_W    = 20, 1
ETHNUM_OFS,   ETHNUM_W     = 21, 11

def _mask(w): return (1 << w) - 1

def build_ctrl_word(pkt_type: int, pkt_len: int,
                    errinf=0, eth_first=0, eth_last=0, eth_num=0) -> int:
    """컨트롤 U32: [EthNum:11][EthLast:1][EthFirst:1][PktLen:12][ErrInf:5][PktType:2]"""
    if not (0 <= pkt_type <= _mask(PKT_TYPE_W)):  raise ValueError("pkt_type 범위 초과")
    if not (0 <= errinf   <= _mask(ERRINF_W)):    raise ValueError("errinf 범위 초과")
    if not (0 <= pkt_len  <= _mask(PKTLEN_W)):    raise ValueError("pkt_len 범위 초과")
    if not (0 <= eth_first<= _mask(ETHFIRST_W)):  raise ValueError("eth_first 범위 초과")
    if not (0 <= eth_last <= _mask(ETHLAST_W)):   raise ValueError("eth_last 범위 초과")
    if not (0 <= eth_num  <= _mask(ETHNUM_W)):    raise ValueError("eth_num 범위 초과")

    return (
        ((pkt_type  & _mask(PKT_TYPE_W)) << PKT_TYPE_OFS) |
        ((errinf    & _mask(ERRINF_W))   << ERRINF_OFS)   |
        ((pkt_len   & _mask(PKTLEN_W))   << PKTLEN_OFS)   |
        ((eth_first & _mask(ETHFIRST_W)) << ETHFIRST_OFS) |
        ((eth_last  & _mask(ETHLAST_W))  << ETHLAST_OFS)  |
        ((eth_num   & _mask(ETHNUM_W))   << ETHNUM_OFS)
    )

def pack_service_rf_xmt_request(product_key_u32, payload: bytes,
                                moreinfo_u32: int, pkt_type=PKT_TRANSFER_FRM) -> bytes:
    """
    전송 순서(LE):
    1) product_key[4] (U32×4)
    2) service_event   (U32)
    3) Control(U32)    = 비트필드(PktType, ErrInf=0, PktLen=len(payload), EthFirst/Last/Num=0)
    4) MoreInfo(U32)   = UDP 패킷 카운터
    5) Payload(U8×PktLen)
    """
    # --- 검증 ---
    if not (isinstance(product_key_u32, (list, tuple)) and len(product_key_u32) == 4):
        raise ValueError("product_key_u32는 U32 4개 리스트/튜플이어야 합니다.")
    for x in product_key_u32:
        if not (0 <= x <= 0xFFFFFFFF):
            raise ValueError("product_key_u32 값이 U32 범위를 벗어남")

    pkt_len = len(payload)
    if pkt_len != TR_FRM_SZ:
        raise ValueError(f"PktLen({pkt_len}) != TrFrmSz({TR_FRM_SZ})")
    total = 28 + pkt_len  # 20(공통헤더) + 4(컨트롤) + 4(MoreInfo) + payload
    if total > 1460:
        raise ValueError(f"UDP 한도 초과: total={total}B > 1460B")

    if not (0 <= moreinfo_u32 <= 0xFFFFFFFF):
        raise ValueError("MoreInfo(U32) 범위를 벗어남")

    # --- 1) 공통 헤더(20B) ---
    header = struct.pack('<5I', *product_key_u32, SERVICE_EVENT)  # <: Little Endian, I: uint32_t

    # --- 2) 컨트롤 U32(4B, 비트필드) ---
    ctrl = build_ctrl_word(pkt_type=pkt_type, pkt_len=pkt_len,
                           errinf=0, eth_first=0, eth_last=0, eth_num=0)
    ctrl_word = struct.pack('<I', ctrl)

    # --- 3) MoreInfo(U32) ---
    moreinfo = struct.pack('<I', moreinfo_u32)

    # --- 4) Payload ---
    return header + ctrl_word + moreinfo + payload

#=====================idle(세션 생존용)=====================================================

def pack_service_idle_request(product_key_u32) -> bytes:
    """
    SERVICE_IDLE_STRUCT (20B)
    - Request: service_event = 0x20000000
    - Response: service_event = 0x60000000
    (추가 필드 없음: 컨트롤워드/MoreInfo/페이로드 X)
    """
    if not (isinstance(product_key_u32, (list, tuple)) and len(product_key_u32) == 4):
        raise ValueError("product_key_u32는 U32 4개 리스트/튜플이어야 합니다.")
    for x in product_key_u32:
        if not (0 <= x <= 0xFFFFFFFF):
            raise ValueError("product_key_u32 값이 U32 범위를 벗어남")

    # 공통 헤더(LE): product_key[4], service_event
    return struct.pack('<5I', *product_key_u32, IDLE_REQ_EVENT)

def parse_service_idle_response(data: bytes, expect_product_key_u32=None):
    """
    IDLE 응답 판별:
    - 길이: 최소 20B
    - event == 0x60000000 이면 OK
    """
    if len(data) < 20:
        return None
    try:
        pk0, pk1, pk2, pk3, event = struct.unpack_from('<5I', data, 0)
    except struct.error:
        return None

    if expect_product_key_u32 is not None and [pk0, pk1, pk2, pk3] != list(expect_product_key_u32):
        return None

    return (event == IDLE_ACK_EVENT)




# ------------------ 사용 예시 ------------------
if __name__ == "__main__":
    product_key = [0x00112233, 0x44556677, 0x8899AABB, 0xCCDDEEFF]
    moreinfo    = 0  # UDP 패킷 카운터(프레임마다 +1)
    payload     = b'\xAA' * TR_FRM_SZ  # 정확히 1432바이트

    msg = pack_service_rf_xmt_request(product_key, payload, moreinfo)
    print(msg.hex())
 
    print(len(msg)) # 28 + 1432 = 1460
