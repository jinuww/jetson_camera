# snet_frame.py
from dataclasses import dataclass, field
from typing import ClassVar, Optional, Callable
from traceback import format_exception
from sys import exc_info

# Sync bytes
_SYNC_A = 0xF3
_SYNC_B = 0x50
_SYNC_C = 0x00

@dataclass
class SnetFrame:
    crc: int = 0
    fcid_major: int = 0
    fcid_sub:   int = 0

    control_urgent: bool = False
    control_extended: bool = False
    control_crc_check: bool = True
    control_multi_frame: bool = False
    control_time_tag_setting: bool = False
    control_time_tagged: bool = False
    data_length: int = 0
    """ Automatically calculated when `payload_data` is set.
    """
    time_tag: int = 0
    extension_versno: int = 0
    extension_dfc_id: int = 0
    extension_rfu: int = 0
    channel_info: int = 0
    control_qos: bool = False
    control_pdu_type_id: bool = False
    control_arq: bool = False
    control_rfu: int = 0
    time_tag_sub: int = 0
    scid: int = 0
    seqno: int = 0
    # payload_data: bytes = b''
    payload_data: bytes = field(default_factory=bytes)

    def __post_init__(self):
        # payload_data 길이에 맞춰 data_length 자동 설정
        self.data_length = len(self.payload_data)
    
    @staticmethod
    def get_max_data_length() -> int:
        return 255

    def assert_valid_field_values(self):
        assert (self.crc >> 14) == 0
        assert (self.fcid_major >> 6) == 0
        assert (self.fcid_sub   >>10) == 0
        # payload 길이와 data_length 일치
        assert (self.data_length == len(self.payload_data))
        assert (self.data_length <= self.get_max_data_length())
        # time tag
        assert (self.time_tag >> 32) == 0
        # extension header
        if self.control_extended:
            assert (self.extension_versno >> 2) == 0
            assert (self.extension_dfc_id >> 2) == 0
            assert (self.extension_rfu >> 4) == 0
            assert (self.channel_info >> 8) == 0
            assert (self.control_rfu >> 5) == 0
            assert (self.time_tag_sub >> 16) == 0
            assert (self.scid >> 10) == 0
            assert (self.seqno >> 14) == 0


    def _calculate_crc_field(self, data_bytes: bytes) -> int:
        crc = 0x3FFF
        for b in data_bytes:
            for _ in range(8):
                bit = (b & 0x80) != 0
                top = (crc & 0x2000) != 0
                crc = ((crc << 1) & 0x3FFF) ^ (0x21E8 if bit ^ top else 0)
                b <<= 1
        return crc

    def serialize(self, auto_crc: bool = True, update_crc: bool = False) -> bytes:
        # 필드 유효성 검사
        try:
            self.assert_valid_field_values()
        except AssertionError:
            exc_type, exc_value, ext_traceback = exc_info()
            info = repr(format_exception(exc_type, exc_value, ext_traceback))
            print("Snet serialize error:", info)
            return None
        
        assert 0 <= self.fcid_major < (1<<6)
        assert 0 <= self.fcid_sub   < (1<<10)
        length = len(self.payload_data)
        assert length <= self.get_max_data_length()

        buf = bytearray()
        # SYNC
        buf += bytes((_SYNC_A, _SYNC_B))
        buf += b"\x00\x00"  # CRC placeholder

        # FCID
        buf.append((self.fcid_major << 2) | ((self.fcid_sub >> 8) & 0x03))
        buf.append(self.fcid_sub & 0xFF)

        # Control + length
        ctrl = (
            (self.control_urgent << 5) |
            (self.control_extended << 4) |
            (self.control_crc_check << 3) |
            (self.control_multi_frame << 2) |
            (self.control_time_tag_setting << 1) |
            (self.control_time_tagged << 0)
        )
        buf.append((ctrl << 2) | ((length >> 8) & 0x03))
        buf.append(length & 0xFF)

        # Payload
        buf += self.payload_data

        # CRC 계산 & 삽입
        if auto_crc and self.control_crc_check:
            crc_val = self._calculate_crc_field(buf[4:])
            if update_crc:
                self.crc = crc_val
            buf[2] = (_SYNC_C << 6) | ((crc_val >> 8) & 0x3F)
            buf[3] = crc_val & 0xFF

        return bytes(buf)

    @classmethod
    def deserialize(cls,
                    get_next_bytes: Callable[[int], bytes]
                   ) -> Optional['SnetFrame']:
        # Sync 찾기
        prev = get_next_bytes(1)[0]
        curr = get_next_bytes(1)[0]
        while not (prev==_SYNC_A and curr==_SYNC_B):
            prev, curr = curr, get_next_bytes(1)[0]

        # 헤더 수신
        hdr = bytes(get_next_bytes(6))

        crc        = (((hdr[0] & 0x3F) << 8) | hdr[1])
        fcid_major = (hdr[2] >> 2) & 0x3F
        fcid_sub   = ((hdr[2] & 0x03) << 8) | hdr[3]
        ctrl       = (hdr[4] >> 2) & 0x3F
        length     = ((hdr[4] & 0x03) << 8) | hdr[5]

        # Payload
        payload = bytes(get_next_bytes(length))

        # CRC 검증 
        if crc != 0:
            calc = cls()._calculate_crc_field(hdr[2:] + payload)
            if calc != crc:
                print("CRC mismatch!", calc, crc)
                return None

        frame = cls(crc=crc,
                    fcid_major=fcid_major,
                    fcid_sub=fcid_sub,
                    payload_data=payload)
      
        return frame