"""MHO98方言のインプロセス・フェイク機器。

phase0の実機検証(docs/verification/mho98-phase0.md)で観測した応答形式と
癖(quirk)を再現する。特に以下は実測に基づく:

- 不正/未知ニモニックは**無応答**(クライアントがタイムアウト)+ エラーキューに
  `-100,"Command err"` → 本実装では `SilentTimeout` を即時送出する(実スリープはしない)
- `:MEASure:ITEM? VAVerage,...` は受理されず `-222,"Data out of range"` が積まれる
  (`VAVG` は受理される)
- scale は 1-2-5 にスナップ**しない**(`snap_to_125=True` は requested≠applied の
  ストレスケース用であり、実機挙動ではない)
- NR3応答に指数1桁形式(`1.000000E+1`)が混ざる
"""

from __future__ import annotations

import io
import json
import math
import re
import zlib
from collections import deque
from collections.abc import Callable
from datetime import datetime

from PIL import Image

__all__ = ["FakeScope", "SilentTimeout"]

IDN = "RIGOL TECHNOLOGIES,MHO98,FAKE0000000001,00.01.00"

NO_ERROR = '0,"No error"'
COMMAND_ERROR = '-100,"Command err"'
OUT_OF_RANGE = '-222,"Data out of range"'
#: M2実機実測: 無効化中の `:HISTogram:STATistics:RESult?` が `[]` を返しつつ
#: **エラーキューを汚す**(沈黙はしない)。共有状態の汚染なので再現が要る
EXECUTE_ERROR = '-200,"Command execute failed"'

# phase0実測のプリアンブル。yorigin(第9要素)だけは定数ではなく、
# チャンネルoffsetの生カウント換算(= offset / yincrement)で動的に決まる。
# 実機MHO98でも offset -0.064 V のとき yorigin=-9.0 を観測している。
PREAMBLE_HEAD = "0,0,1000,1,2.000000E-6,-1.000000E-3,0.000000,6.8267E-02"
YINCREMENT = 6.8267e-02
YREFERENCE = 128

WAVEFORM_POINTS = 1000
RAW_MIN = 127  # offset=0(yorigin=0)で volts = (127-0-128)*6.8267e-2 = -0.068 V
RAW_MAX = 174  # offset=0(yorigin=0)で volts = (174-0-128)*6.8267e-2 =  3.140 V

SRATE = "5.0000E+06"
MDEPTH = "1.0000E+04"

SCREENSHOT_SIZE = (32, 24)


class SilentTimeout(Exception):
    """機器が無応答であることを表す。

    実機は不正ニモニックに対し応答を返さず、クライアント側がタイムアウトする。
    フェイクでは待たずに即座にこれを送出する(トランスポートがTIMEOUTへ変換する)。
    """


# ---------------------------------------------------------------------------
# SCPIニモニックのユーティリティ
# ---------------------------------------------------------------------------


def _forms(spec: str) -> tuple[str, str]:
    """`'CHANnel'` → `('CHAN', 'CHANNEL')`(短形式, 長形式)。"""
    short = "".join(c for c in spec if not c.islower()).upper()
    return short, spec.upper()


def _mn(spec: str) -> str:
    """ニモニック仕様から短形式/長形式の双方を受理する正規表現断片を作る。"""
    short, long = _forms(spec)
    if short == long:
        return re.escape(short)
    return re.escape(short) + f"(?:{re.escape(long[len(short) :])})?"


def _mn_indexed(spec: str) -> str:
    """末尾の番号をニモニック本体から切り離して正規表現断片を作る。

    `SOURce1` をそのまま `_mn` に渡すと短形が `SOUR1` / 長形が `SOURCE1` となり、
    共通接頭辞が取れずに壊れたパターン(`SOUR1(?:E1)?`)になる。番号を外して
    `SOUR(?:CE)?1` を組み立てる(`LSOurce1` → `LSO(?:URCE)?1` も同様)。
    """
    body = spec.rstrip("0123456789")
    return _mn(body) + spec[len(body) :]


def _normalize(token: str, specs: tuple[str, ...]) -> str | None:
    """列挙値トークンを短形式へ正規化する。未知なら None。"""
    text = token.strip().upper()
    for spec in specs:
        short, long = _forms(spec)
        if text in (short, long):
            return short
    return None


def _nr3(value: float) -> str:
    """標準的なNR3表記(指数2桁): `3.000000E+00`。"""
    return f"{value:.6E}"


def _nr3_single_digit_exponent(value: float) -> str:
    """phase0で観測した指数1桁のNR3表記: `1.000000E+1`。"""
    return re.sub(r"E([+-])0*(\d)$", r"E\1\2", f"{value:.6E}")


def _snap_125(value: float) -> float:
    """1-2-5系列へ切り下げる(実機MHO98はスナップしない。試験用の癖)。"""
    if value <= 0:
        return value
    exponent = math.floor(math.log10(value))
    mantissa = value / 10.0**exponent
    for step in (5.0, 2.0, 1.0):
        if mantissa + 1e-12 >= step:
            return step * 10.0**exponent
    return 10.0**exponent


def _block(payload: bytes) -> bytes:
    """definite-length block(9桁長)+ 末尾改行にフレーミングする。"""
    return b"#9" + f"{len(payload):09d}".encode("ascii") + payload + b"\n"


# ---------------------------------------------------------------------------
# 固定データ
# ---------------------------------------------------------------------------


def _build_waveform() -> bytes:
    """決定的な正弦波1周期(raw最小127 / raw最大174)。"""
    center = (RAW_MAX + RAW_MIN) / 2.0
    amplitude = (RAW_MAX - RAW_MIN) / 2.0
    samples = bytearray()
    for i in range(WAVEFORM_POINTS):
        raw = round(center + amplitude * math.sin(2.0 * math.pi * i / WAVEFORM_POINTS))
        samples.append(min(RAW_MAX, max(RAW_MIN, int(raw))))
    return bytes(samples)


def _build_png() -> bytes:
    """小さな決定的PNG(先頭は `\\x89PNG\\r\\n\\x1a\\n`)。"""
    width, height = SCREENSHOT_SIZE
    image = Image.new("RGB", (width, height))
    image.putdata(
        [
            ((x * 8) % 256, (y * 10) % 256, 128)
            for y in range(height)
            for x in range(width)
        ]
    )
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


# 測定項目(短形式/長形式の双方を受理)。値は1kHz/3.268Vppプローブ補償信号相当。
_MEASUREMENTS: tuple[tuple[str, str], ...] = (
    ("FREQuency", "1.0001E+03"),
    ("PERiod", "9.999E-04"),
    ("VPP", "3.268E+00"),
    ("VMAX", "3.140E+00"),
    ("VMIN", "-6.8267E-02"),
    ("VAVG", "1.634E+00"),  # VAVerage は実機で不可(-222)
    ("VRMS", "1.836E+00"),
    ("PDUTy", "5.002E-01"),  # 単位は比率
    ("RTIMe", "1.0E-06"),
    ("FTIMe", "1.0E-06"),
    # M4 で公開した残り31項目(ガイド3.17.2 の <item> 全41トークン)。
    # 値は同じ 1kHz / 3.268Vpp 補償信号から算術的に矛盾しない範囲で置いた。
    ("NWIDth", "4.998E-04"),
    ("PWIDth", "5.002E-04"),
    ("NDUTy", "4.998E-01"),
    ("TVMAX", "2.500E-04"),
    ("TVMIN", "7.500E-04"),
    ("VTOP", "3.100E+00"),
    ("VBASe", "-2.000E-02"),
    ("VAMP", "3.120E+00"),
    ("VUPPer", "2.788E+00"),
    ("VMID", "1.540E+00"),
    ("VLOWer", "2.920E-01"),
    ("PVRMs", "1.840E+00"),
    ("ACRMs", "1.556E+00"),
    ("OVERshoot", "1.282E-02"),
    ("PREShoot", "0.000E+00"),
    ("MARea", "8.170E-04"),
    ("MPARea", "8.171E-07"),
    ("PSLewrate", "3.120E+06"),
    ("NSLewrate", "-3.120E+06"),
    ("PPULses", "1.000E+01"),
    ("NPULses", "1.000E+01"),
    ("PEDGes", "1.000E+01"),
    ("NEDGes", "1.000E+01"),
    ("RRDelay", "1.000E-05"),
    ("RFDelay", "2.000E-05"),
    ("FRDelay", "-1.000E-05"),
    ("FFDelay", "1.000E-05"),
    ("RRPHase", "3.600E+00"),
    ("RFPHase", "7.200E+00"),
    ("FRPHase", "-3.600E+00"),
    ("FFPHase", "3.600E+00"),
)

_MEASURE_VALUES: dict[str, str] = {}
for _spec, _value in _MEASUREMENTS:
    _short, _long = _forms(_spec)
    _MEASURE_VALUES[_short] = _value
    _MEASURE_VALUES[_long] = _value

# オプション照会の `<type>`(MHO900プログラミングガイド 3.24.18/3.24.19)。
# 実機はこのリスト外のトークンにも沈黙する(docs/verification/mho98-unlicensed.md)。
_OPTION_TYPES = (
    "BND",
    "AFG100",
    "AFG50",
    "AUDIO",
    "CAN-FD",
    "FLEX",
    "AERO",
    "RLU-05",
    "BWU03T05",
    "BWU03T08",
    "BWU05T08",
)

_COUPLINGS = ("DC", "AC", "GND")
_BWLIMITS = ("OFF", "20M", "100M", "250M")
_IMPEDANCES = ("OMEG", "FIFTy")
#: `:TRIGger:MODE` の値(ガイド3.27.1)。標準搭載11種のみ。
#: **罠**: window は MODEが `WINDow`(単数)/ サブツリーは `:WINDows`(複数)、
#: setup&hold は MODEが `SETup` / サブツリーは `:SHOLd`。
_TRIGGER_MODES = (
    "EDGE",
    "PULSe",
    "SLOPe",
    "PATTern",
    "DURation",
    "TIMeout",
    "RUNT",
    "WINDow",
    "DELay",
    "SETup",
    "NEDGe",
    "VIDeo",
    "RS232",
    "IIC",
    "SPI",
    "CAN",
    "LIN",
    # オプション必須(issue #74)。ドライバはライセンス導入済みのときだけ使う
    "FLEXray",
    "IIS",
    "M1553",
)
_TRIGGER_SOURCES = tuple(f"CHANnel{n}" for n in range(1, 5)) + tuple(
    f"D{n}" for n in range(16)
)
_POLARITIES = ("POSitive", "NEGative")
#: サブツリーのニモニック → 属性表。`:TRIGger:MODE` の値とは別物なので分けている
_TRIGGER_SUBTREE_PROPS: dict[str, tuple[tuple[str, str, object, object], ...]] = {
    # オプション必須(3.27.25-27)。既定値は実機の初期応答
    "FLEXray": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("level", "LEVel", "nr3", 0.0),
        ("baud", "BAUD", ("int", 2_500_000, 10_000_000), 10_000_000),
        ("ch", "CH", ("A", "B"), "A"),
        ("when", "WHEN", ("FRAMe", "SYMBol", "ERRor", "TSS"), "FRAM"),
        ("pos", "POS", ("TSS", "FSS", "FES", "DTS"), "TSS"),
        ("frame", "FRAMe", ("NULL", "SYNC", "STAR", "ANY"), "ANY"),
        ("symbol", "SYMBol", ("CAS", "WUS"), "CAS"),
        ("error", "ERRor", ("HEAD", "TRAiler", "DECode", "ANY"), "HEAD"),
    ),
    "IIS": (
        ("clock", "SOURce:CLOCk", _TRIGGER_SOURCES, "CHAN1"),
        ("data_src", "SOURce:DATA", _TRIGGER_SOURCES, "CHAN3"),
        ("ws", "SOURce:WSELect", _TRIGGER_SOURCES, "CHAN2"),
        ("clevel", "CLEVel", "nr3", 0.0),
        ("slevel", "SLEVel", "nr3", 0.0),
        ("dlevel", "DLEVel", "nr3", 0.0),
        ("slope", "CLOCk:SLOPe", _POLARITIES, "POS"),
        ("align", "ALIGnment", ("IIS", "LJ", "RJ"), "IIS"),
        ("when", "WHEN", ("EQUal", "NOTequal", "LESSthan", "GREaterthan", "INRange", "OUTRange"), "EQU"),
        ("audio", "AUDio", ("LEFT", "RIGHt", "EITHer"), "LEFT"),
        ("width", "WIDTh", ("int", 4, 32), 4),
        ("uwidth", "UWIDth", ("int", 4, 32), 4),
        ("data", "DATA", ("int", 0, 2**32 - 1), 0),
    ),
    "M1553": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("when", "WHEN", ("SYNCbreak", "DATA", "CMD", "STATus", "ERRor"), "SYNC"),
        ("polarity", "POLarity", _POLARITIES, "POS"),
        ("sync", "SYNC", ("DATA", "STATus", "ALL"), "DATA"),
        ("error", "ERRor", ("SYNC", "ERR"), "SYNC"),
        ("datcomp", "DATComp", ("EQUal", "NOTequal", "GREaterthan", "LESSthan", "INRange", "OUTRange"), "EQU"),
        ("datvalue", "DATValue", ("int", 0, 65535), 0),
        ("alevel", "ALEVel", "nr3", 0.015),
        ("blevel", "BLEVel", "nr3", 0.0),
    ),
    "EDGE": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("level", "LEVel", "nr3", 0.0),
        ("slope", "SLOPe", ("POSitive", "NEGative", "RFALl"), "POS"),
    ),
    "PULSe": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("level", "LEVel", "nr3", 0.0),
        ("polarity", "POLarity", _POLARITIES, "POS"),
        ("when", "WHEN", ("GREater", "LESS", "GLESs"), "GRE"),
        ("uwidth", "UWIDth", "nr3", 2.0e-6),
        ("lwidth", "LWIDth", "nr3", 1.0e-6),
    ),
    "SLOPe": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("polarity", "POLarity", _POLARITIES, "POS"),
        ("when", "WHEN", ("GREater", "LESS", "GLESs"), "GRE"),
        ("tupper", "TUPPer", "nr3", 1.0e-6),
        ("tlower", "TLOWer", "nr3", 1.0e-6),
        ("window", "WINDow", ("TA", "TB", "TAB"), "TA"),
        ("alevel", "ALEVel", "nr3", 0.1),
        ("blevel", "BLEVel", "nr3", -0.1),
    ),
    "PATTern": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("level", "LEVel", "nr3", 0.0),
        # 実機はch別のカンマ区切りを返す(アナログ4 + デジタル/MATH分で24個)
        ("pattern", "PATTern", "csv", "H,X,X,X" + ",X" * 20),
    ),
    "DURation": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("level", "LEVel", "nr3", 0.0),
        ("type", "TYPE", "csv", "L,X,X,X"),
        ("when", "WHEN", ("GREater", "LESS", "GLESs", "UNGLess"), "GRE"),
        ("tupper", "TUPPer", "nr3", 2.0e-6),
        ("tlower", "TLOWer", "nr3", 1.0e-6),
    ),
    "TIMeout": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("level", "LEVel", "nr3", 0.0),
        ("slope", "SLOPe", ("POSitive", "NEGative", "RFALl"), "POS"),
        ("time", "TIME", "nr3", 1.0e-6),
    ),
    "VIDeo": (
        ("source", "SOURce", tuple(f"CHANnel{n}" for n in range(1, 5)), "CHAN1"),
        ("polarity", "POLarity", _POLARITIES, "POS"),
        ("mode", "MODE", ("ODDField", "EVENfield", "LINE", "ALINes"), "ALIN"),
        ("line", "LINE", ("int", 1, 1125), 1),
        ("standard", "STANdard", (
            "PALSecam", "NTSC", "480P", "576P", "720P60", "720P50", "720P30", "720P25",
            "720P24", "1080P60", "1080P50", "1080P30", "1080P25", "1080P24", "1080I60",
            "1080I50",
        ), "NTSC"),
        ("level", "LEVel", "nr3", 0.0),
    ),
    "RUNT": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("polarity", "POLarity", _POLARITIES, "POS"),
        ("when", "WHEN", ("NONE", "GREater", "LESS", "GLESs"), "NONE"),
        ("wupper", "WUPPer", "nr3", 2.0e-6),
        ("wlower", "WLOWer", "nr3", 1.0e-6),
        ("alevel", "ALEVel", "nr3", 0.1),
        ("blevel", "BLEVel", "nr3", -0.1),
    ),
    "WINDows": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("slope", "SLOPe", ("POSitive", "NEGative", "RFALl"), "POS"),
        ("position", "POSition", ("EXIT", "ENTer", "TIME"), "EXIT"),
        ("time", "TIME", "nr3", 1.0e-6),
        ("alevel", "ALEVel", "nr3", 0.1),
        ("blevel", "BLEVel", "nr3", -0.1),
    ),
    "DELay": (
        ("sa", "SA", _TRIGGER_SOURCES, "CHAN1"),
        ("aslop", "ASLop", _POLARITIES, "POS"),
        ("sb", "SB", _TRIGGER_SOURCES, "CHAN2"),
        ("bslop", "BSLop", _POLARITIES, "POS"),
        ("type", "TYPE", ("GREater", "LESS", "GLESs", "GOUT"), "GRE"),
        ("tupper", "TUPPer", "nr3", 2.0e-6),
        ("tlower", "TLOWer", "nr3", 1.0e-6),
        ("alevel", "ALEVel", "nr3", 0.0),
        ("blevel", "BLEVel", "nr3", 0.0),
    ),
    "SHOLd": (
        ("dsrc", "DSRC", _TRIGGER_SOURCES, "CHAN1"),
        ("csrc", "CSRC", _TRIGGER_SOURCES, "CHAN2"),
        ("slope", "SLOPe", _POLARITIES, "POS"),
        ("pattern", "PATTern", ("H", "L"), "H"),
        ("type", "TYPE", ("SETup", "HOLD", "SETHold"), "SET"),
        ("stime", "STIMe", "nr3", 2.0e-6),
        ("htime", "HTIMe", "nr3", 1.0e-6),
        ("dlevel", "DLEVel", "nr3", 0.0),
        ("clevel", "CLEVel", "nr3", 0.0),
    ),
    "NEDGe": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("level", "LEVel", "nr3", 0.0),
        ("slope", "SLOPe", _POLARITIES, "POS"),
        ("idle", "IDLE", "nr3", 1.0e-6),
        ("edge", "EDGE", ("int", 1, 65535), 1),
    ),
    # シリアルバス(ガイド3.27.20-24)。デコード側の :BUS<n> とは別サブシステム
    "RS232": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("level", "LEVel", "nr3", 0.0),
        ("polarity", "POLarity", _POLARITIES, "POS"),
        ("when", "WHEN", ("STARt", "ERRor", "CERRor", "DATA"), "STAR"),
        ("baud", "BAUD", ("int", 1, 20_000_000), 9600),
        ("buser", "BUSer", ("int", 1, 20_000_000), 9600),
        ("width", "WIDTh", ("5", "6", "7", "8"), "8"),
        ("stop", "STOP", ("1", "1.5", "2"), "1"),
        ("parity", "PARity", ("EVEN", "ODD", "NONE"), "NONE"),
        ("data", "DATA", ("int", 0, 255), 0),
    ),
    "IIC": (
        ("scl", "SCL", _TRIGGER_SOURCES, "CHAN1"),
        ("clevel", "CLEVel", "nr3", 0.0),
        ("sda", "SDA", _TRIGGER_SOURCES, "CHAN2"),
        ("dlevel", "DLEVel", "nr3", 0.0),
        (
            "when",
            "WHEN",
            ("STARt", "RESTart", "STOP", "NACKnowledge", "ADDRess", "DATA", "ADATa"),
            "STAR",
        ),
        ("awidth", "AWIDth", ("7", "8", "10"), "7"),
        ("address", "ADDRess", ("int", 0, 1023), 0),
        ("direction", "DIRection", ("READ", "WRITe", "RWRite"), "READ"),
        ("dbytes", "DBYTes", ("int", 1, 5), 1),
        ("data", "DATA", ("int", 0, 2**40 - 1), 0),
    ),
    "SPI": (
        ("clk", "CLK", _TRIGGER_SOURCES, "CHAN1"),
        ("clevel", "CLEVel", "nr3", 0.0),
        ("slope", "SLOPe", _POLARITIES, "POS"),
        ("miso", "MISO", _TRIGGER_SOURCES, "CHAN2"),
        ("dlevel", "DLEVel", "nr3", 0.0),
        ("cs", "CS", _TRIGGER_SOURCES, "CHAN3"),
        ("slevel", "SLEVel", "nr3", 0.0),
        ("mode", "MODE", ("HIGH", "LOW"), "HIGH"),
        ("when", "WHEN", ("CS", "TIMeout"), "CS"),
        ("timeout", "TIMeout", "nr3", 1.0e-6),
        ("width", "WIDTh", ("int", 4, 32), 8),
        ("data", "DATA", ("int", 0, 2**32 - 1), 0),
    ),
    "CAN": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("level", "LEVel", "nr3", 0.0),
        ("baud", "BAUD", ("int", 10_000, 5_000_000), 1_000_000),
        ("stype", "STYPe", ("H", "L", "RXTX", "DIFFerential"), "H"),
        (
            "when",
            "WHEN",
            (
                "SOF", "EOF", "IDRemote", "OVERload", "IDFRame", "DATaframe",
                "IDData", "ERFRame", "ERANswer", "ERCHeck", "ERFormat",
                "ERRandom", "ERBit",
            ),
            "SOF",
        ),
        ("spoint", "SPOint", ("int", 10, 90), 50),
        ("extended", "EXTended", "bool", False),
        ("define", "DEFine", ("DATA", "ID"), "DATA"),
        ("dwidth", "DWIDth", ("int", 1, 8), 1),
        ("data", "DATA", ("int", 0, 2**64 - 1), 0),
    ),
    "LIN": (
        ("source", "SOURce", _TRIGGER_SOURCES, "CHAN1"),
        ("level", "LEVel", "nr3", 0.0),
        ("standard", "STANdard", ("1X", "2X", "BOTH"), "2X"),
        ("baud", "BAUD", ("int", 1_000, 20_000_000), 9600),
        ("samplepoint", "SAMPlepoint", ("int", 10, 90), 50),
        (
            "when",
            "WHEN",
            ("SYNCbreak", "ID", "DATA", "IDData", "SLEep", "WAKeup", "ERRor"),
            "SYNC",
        ),
        ("error", "ERRor", ("SYNC", "ID", "CHECk"), "SYNC"),
        ("id", "ID", ("int", 0, 63), 0),
        # 実機は2進マスクを返す(未設定ビットは X)
        ("data", "DATA", "bitmask", "XXXXXXXX"),
    ),
}
_SLOPES = ("POSitive", "NEGative", "RFALl")
_SWEEPS = ("AUTO", "NORMal", "SINGle")
_WAVEFORM_MODES = ("NORMal", "MAXimum", "RAW")
_WAVEFORM_FORMATS = ("BYTE", "WORD", "ASCii")

_CHANNEL = _mn("CHANnel") + r"([1-4])"
_VALUE = r"(\S+)"

# チャンネル属性: 内部キー → ニモニック仕様
_CHANNEL_PROPS: tuple[tuple[str, str], ...] = (
    ("display", "DISPlay"),
    ("scale", "SCALe"),
    ("offset", "OFFSet"),
    ("coupling", "COUPling"),
    ("probe", "PROBe"),
    ("bwlimit", "BWLimit"),
    ("impedance", "IMPedance"),
)

#: チャンネルの追加属性(ガイド3.6。issue #67)。ラベルの既定は "CH<n>"(実機)
_CHANNEL_EXTRA_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("invert", "INVert", "bool", False),
    ("vernier", "VERNier", "bool", False),
    ("units", "UNITs", ("WATT", "AMPere", "VOLTage", "UNKNown"), "VOLT"),
    ("label", "LABel:CONTent", "str", None),
    ("label_show", "LABel:SHOW", "bool", False),
    ("bias", "POSition", "nr3", 0.0),
    ("delay_cal", "TCALibrate", "nr3", 0.0),
)

#: 水平軸の拡張(ガイド3.26)。既定値は実機の初期応答に合わせる
_TIMEBASE_EXTRA_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("vernier", "VERNier", "bool", False),
    ("href_mode", "HREFerence:MODE", ("CENTer", "LB", "RB", "TRIG", "USER"), "CENT"),
    ("href_position", "HREFerence:POSition", ("int", -500, 500), 0),
    ("roll", "ROLL", ("int", 0, 1), 1),
    ("delay_enabled", "DELay:ENABle", "bool", False),
    ("delay_scale", "DELay:SCALe", "nr3", 5.0e-7),
    ("delay_offset", "DELay:OFFSet", "nr3", 0.0),
)

#: オートセットの挙動設定(ガイド3.2.2-5)。既定値は実機の初期応答
_AUTOSET_OPTION_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("peak", "PEAK", "bool", True),
    ("opench", "OPENch", "bool", False),
    ("overlap", "OVERlap", "bool", True),
    ("keepcoup", "KEEPcoup", "bool", False),
)

#: 表示の設定(ガイド3.9。issue #101)
_DISPLAY_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("persistence", "GRADing:TIME", ("MIN", "0.1", "0.2", "0.5", "1", "2", "5", "10", "INFinite"), "MIN"),
    ("wave_brightness", "WBRightness", ("int", 1, 100), 100),
    ("grid", "GRID", ("FULL", "HALF", "NONE"), "FULL"),
    ("grid_brightness", "GBRightness", ("int", 0, 100), 50),
    ("cursor_brightness", "CBRightness", ("int", 0, 100), 80),
    ("rulers", "RULers", "bool", True),
    ("ruler_tracking", "MOVE", "bool", False),
    ("color_grade", "COLor", "bool", False),
    ("freeze", "WHOLd", "bool", False),
)

#: ボード線図(ガイド3.5。issue #102)。既定値は実機の初期応答
_BODE_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("enabled", "ENABle", "bool", False),
    ("running", "RUNStop", "bool", False),
    ("sweep", "SWEeptype", ("LOG", "LINE"), "LOG"),
    ("ref_in", "REF:IN", tuple(f"CHANnel{n}" for n in range(1, 5)), "CHAN1"),
    ("ref_out", "REF:OUT", tuple(f"CHANnel{n}" for n in range(1, 5)), "CHAN2"),
    ("start", "STARt", "nr3", 100.0),
    ("stop", "STOP", "nr3", 1.0e6),
    ("points", "POINts", ("int", 10, 100), 10),
    ("gain", "GAINcurve:ENABle", "bool", True),
    ("phase", "PHASEcurve:ENABle", "bool", True),
)

_TRIGGER_STATUS = {"RUN": "TD", "STOP": "STOP", "SINGLE": "WAIT"}

# ---------------------------------------------------------------------------
# シリアルデコード(:BUS<n> / docs/verification/mho98-unlicensed.md 3章)
# ---------------------------------------------------------------------------

BUS_COUNT = 4

_BUS_MODES = ("PARallel", "RS232", "SPI", "IIC", "LIN", "CAN", "IIS", "FLEXray", "M1553")
_BUS_FORMATS = ("HEX", "ASCii", "DEC", "BIN")

#: 閾値の `<type>`(実機で確認済みのトークンだけ。ガイドの `I2SClk` は実機が沈黙するので載せない。
#: I2S のクロックは `CLK` を使う)
_THRESHOLD_TYPES = (
    "TX", "RX", "SCL", "SDA", "CLK", "MISO", "MOSI", "CS", "CAN", "LIN", "PAL", "PALCLK",
    "FLEX", "1553", "DATA", "WS",
)

#: `:BUS<n>:DATA?` ペイロード先頭のデコード種別トークン(モード短形式 → トークン)。
#: RS232 は実機実測(docs/verification/mho98-phase4.md)、PARALLEL はガイドの例。
#: それ以外は 要実機検証(ここではモード名をそのまま返す)。
_BUS_DATA_TOKENS = {"PAR": "PARALLEL", "IIC": "I2C"}

#: プロトコル別のイベントテーブル(ヘッダ行, 行...)。
#: RS232 のヘッダは実機実測。行の中身と他プロトコルの列構成は 要実機検証。
_BUS_DATA_TABLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "RS232": ("Time,Tx/Rx,Data,Error,", ("-2.47us,Tx,0x55,,", "-2.444us,Tx,0xAA,,")),
    "PAR": ("Time,Data,", ("-2.47us,0,", "-2.444us,1,")),
}
#: 列構成が未確認のプロトコル用のフォールバック(要実機検証)
_BUS_DATA_DEFAULT = _BUS_DATA_TABLES["PAR"]

_SOURCES = (
    tuple(f"CHANnel{n}" for n in range(1, 5))
    + tuple(f"D{n}" for n in range(16))
    + ("OFF",)
)

#: パラレルのデータソース(ガイド3.4.10.1)。デジタルchのグループ・アナログch・USER
_PARALLEL_BUSES = (
    "D7D0", "D15D8", "D15D0", "D0D7", "D8D15", "D0D15",
    "CHANnel1", "CHANnel2", "CHANnel3", "CHANnel4", "USER",
)

#: ビット別ソース(ガイド3.4.10.6)。`OFF` は値域に無いので `_SOURCES` から外す
_PARALLEL_BIT_SOURCES = _SOURCES[:-1]

#: データソースが USER のときだけ書けるパラレル項目(ガイド3.4.10.4-3.4.10.6 の
#: Remark。実機実測でも USER 以外では `-200` で拒否される —
#: docs/verification/mho98-phase4.md 5章)。`:SOURce` は専用ハンドラ側で見る
_PARALLEL_USER_ONLY = frozenset({"width", "bitx"})

#: プロトコル別プロパティ: (内部キー, ニモニック仕様, 型, 既定値)。
#: 型: "bool" / "int" / "float" / "src" / 列挙のタプル。
#: 既定値はMHO900プログラミングガイド 3.4 の初期値(BAUD 9600 等は実機実測とも一致)。
_BUS_PROTOCOL_PROPS: dict[str, tuple[tuple[str, str, object, object], ...]] = {
    "RS232": (
        ("tx", "TX", "src", "CHAN1"),
        ("rx", "RX", "src", "OFF"),
        ("polarity", "POLarity", ("POSitive", "NEGative"), "POS"),
        ("parity", "PARity", ("NONE", "ODD", "EVEN"), "NONE"),
        ("endian", "ENDian", ("MSB", "LSB"), "LSB"),
        ("baud", "BAUD", "int", 9600),
        ("dbits", "DBITs", ("5", "6", "7", "8", "9"), "8"),
        ("sbits", "SBITs", ("1", "1.5", "2"), "1"),
    ),
    "IIC": (
        ("scl", "SCLK:SOURce", "src", "CHAN1"),
        ("sda", "SDA:SOURce", "src", "CHAN2"),
        ("exchange", "EXCHange", "bool", False),
        ("addbits", "ADDBits", ("7", "8", "10"), "7"),
    ),
    "SPI": (
        ("sclk", "SCLK:SOURce", "src", "CHAN1"),
        ("slope", "SCLK:SLOPe", ("POSitive", "NEGative"), "POS"),
        ("miso", "MISO:SOURce", "src", "OFF"),
        ("mosi", "MOSI:SOURce", "src", "CHAN2"),
        ("polarity", "POLarity", ("HIGH", "LOW"), "LOW"),
        ("dbits", "DBITs", "int", 8),
        ("endian", "ENDian", ("MSB", "LSB"), "MSB"),
        ("mode", "MODE", ("CS", "TIMeout"), "CS"),
        ("timeout", "TIMeout:TIME", "float", 1.0e-6),
        ("ss", "SS:SOURce", "src", "CHAN1"),
        ("ss_polarity", "SS:POLarity", ("HIGH", "LOW"), "LOW"),
    ),
    # オプション必須(3.4.16-3.4.18)。既定値はガイドの Default 欄
    "IIS": (
        ("clock", "SOURce:CLOCk", "src", "CHAN1"),
        ("data", "SOURce:DATA", "src", "CHAN2"),
        ("ws", "SOURce:WSELect", "src", "CHAN3"),
        ("align", "ALIGnment", ("IIS", "RJ", "LJ"), "IIS"),
        ("slope", "CLOCk:SLOPe", ("NEGative", "POSitive"), "POS"),
        ("rwidth", "RWIDth", "int", 4),
        ("recwidth", "RECewidth", "int", 4),
        ("wslow", "WSLow", ("LEFT", "RIGHt"), "LEFT"),
        ("endian", "ENDian", ("MSB", "LSB"), "MSB"),
        ("polarity", "POLarity", ("POSitive", "NEGative"), "POS"),
    ),
    "FLEXray": (
        ("source", "SOURce", "src", "CHAN1"),
        ("baud", "BAUD", "int", 10_000_000),
        ("spoint", "SPOint", "int", 50),
        ("stype", "STYPe", ("BP", "BM", "RT"), "BP"),
        ("channel", "CHANnel", ("A", "B"), "A"),
    ),
    "M1553": (("source", "SOURce", "src", "CHAN1"),),
    "CAN": (
        ("source", "SOURce", "src", "CHAN1"),
        ("stype", "STYPe", ("TX", "RX", "CANH", "CANL", "DIFFerential"), "TX"),
        ("baud", "BAUD", "int", 1000000),
        ("spoint", "SPOint", "int", 50),
        # CAN-FD(3.4.14.4 / 3.4.14.6)。既定値は実機の初期応答
        ("fd_baud", "FDBaud", "int", 1000000),
        ("fd_spoint", "FDSPoint", "int", 80),
    ),
    "LIN": (
        ("source", "SOURce", "src", "CHAN1"),
        ("parity", "PARity", "bool", False),
        ("standard", "STANdard", ("V1X", "V2X", "MIXed"), "V2X"),
        ("baud", "BAUD", "int", 9600),
    ),
    "PARallel": (
        ("bus", "BUS", _PARALLEL_BUSES, "CHAN1"),
        ("clk", "CLK", "src", "OFF"),
        ("slope", "SLOPe", ("POSitive", "NEGative"), "POS"),
        ("width", "WIDTh", "int", 8),
        ("bitx", "BITX", "int", 0),
        ("endian", "ENDian", ("MSB", "LSB"), "MSB"),
        ("polarity", "POLarity", ("POSitive", "NEGative"), "POS"),
    ),
}


# ---------------------------------------------------------------------------
# 信号発生(:SOURce<n> / docs/verification/mho98-afg.md)
# ---------------------------------------------------------------------------

#: 信号発生チャンネル数(実機実測: :SOURce3 は沈黙する)
AFG_COUNT = 2

_AFG_FUNCTIONS = (
    "SINusoid", "SQUare", "RAMP", "NOISe", "DC", "ARB", "EXPRise", "EXPFall",
    "ECG1", "GAUSsian", "LORentz", "HAVersine", "SINC",
)
_AFG_IMPEDANCES = ("OMEG", "FIFTy")

#: 実機が返すトークンのうち、短形正規化では再現できないもの(実測: 設定後の
#: `:SOURce1:IMPedance?` は長形の `FIFTy` を返す)。
_AFG_RESPONSE_FORMS = {"FIFT": "FIFTy"}

#: 信号発生の属性: (内部キー, ニモニック仕様, 型, 既定値)。
#: 型 "nr3" は指数1桁NR3(`1.000000E+3`)、"dec6" は小数6桁(`0.000000`)で、
#: いずれも実機プローブの応答形式そのまま(mho98-afg.md 1章)。
#: 範囲外値のサイレントクランプは**再現しない**(実機固有の癖であり、
#: ドライバ側の対処は requested / applied の突合に集約されている)。
_AFG_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("output", "OUTPut:STATe", "bool", False),
    ("function", "FUNCtion", _AFG_FUNCTIONS, "SIN"),
    ("frequency", "FREQuency", "nr3", 1000.0),
    ("amplitude", "VOLTage:AMPLitude", "nr3", 5.0),
    ("offset", "VOLTage:OFFSet", "dec6", 0.0),
    ("phase", "PHASe", "dec6", 0.0),
    ("impedance", "IMPedance", _AFG_IMPEDANCES, "OMEG"),
    ("duty", "FUNCtion:SQUare:DUTY", "nr3", 50.0),
    ("symmetry", "FUNCtion:RAMP:SYMMetry", "nr3", 50.0),
)

# -- 信号発生: 変調(:SOURce<n>:MOD:* / ガイド3.25.15-25)--------------------

_AFG_MOD_TYPES = ("AM", "FM", "PM")
_AFG_MOD_WAVEFORMS = ("SINusoid", "SQUare", "TRIangle", "UPRamp", "DNRamp", "NOISe")

#: type短形式 → (深さ/偏移キー, SCPIパス)。ガイドの初期値そのまま。
_AFG_MOD_DEPTH_PATHS: dict[str, tuple[str, str]] = {
    "AM": ("depth", "DEPTh"),
    "FM": ("dev", "DEViation"),
    "PM": ("dev", "DEViation"),
}
_AFG_MOD_DEFAULTS: dict[str, dict[str, object]] = {
    "am": {"depth": 100.0, "freq": 100.0, "func": "SIN"},
    "fm": {"dev": 1000.0, "freq": 100.0, "func": "SIN"},
    "pm": {"dev": 90.0, "freq": 100.0, "func": "SIN"},
}


# ---------------------------------------------------------------------------
# MATH演算(:MATH<n> / MHO900プログラミングガイド 3.16章)
# ---------------------------------------------------------------------------

#: MATH演算チャンネル数(ガイド3.16: <n> = 1〜4)
MATH_COUNT = 4

_MATH_OPERATORS = (
    "ADD", "SUBTract", "MULTiply", "DIVision", "AND", "OR", "XOR", "NOT", "FFT",
    "INTG", "DIFF", "SQRT", "LG", "LN", "EXP", "ABS", "LPASs", "HPASs", "BPASs",
    "BSTop", "AXB",
)
#: 演算ソース(ガイド3.16.3/3.16.4)。MATH<m> は m<n のみ有効だが、
#: そのカスケード則の検証はドライバ側の責務(フェイクは形状のみ受理)。
_MATH_SOURCES = (
    tuple(f"CHANnel{n}" for n in range(1, 5))
    + tuple(f"REF{n}" for n in range(1, 11))
    + tuple(f"MATH{n}" for n in range(1, MATH_COUNT))
)
#: 論理演算ソース(ガイド3.16.5/3.16.6)
_MATH_LSOURCES = tuple(f"D{n}" for n in range(16)) + tuple(
    f"CHANnel{n}" for n in range(1, 5)
)
_MATH_FFT_WINDOWS = (
    "RECTangle", "BLACkman", "HANNing", "HAMMing", "FLATtop", "TRIangle",
)
_MATH_FFT_UNITS = ("VRMS", "DB")
_MATH_FFT_MODES = ("NORMal", "AVERage", "MAXHold")
_MATH_FFT_SEARCH_ORDERS = ("AMPorder", "FREQorder")
_MATH_FILTER_TYPES = ("LPASs", "HPASs", "BPASs", "BSTop")

#: MATH演算の属性: (内部キー, ニモニック仕様, 型, 既定値)。
#: 型 "nr3" は指数1桁NR3(ガイドの返却例 `2.000000E-1` と一致)。
#: 既定値はガイド3.16章の Default 列。ただし SCALe / FILTer:W1 / W2 は設定依存の
#: 動的値(Default欄が "Refer to Remarks")、SEARch:NUM / THReshold は逐語抽出が
#: ページ跨ぎで欠落しているため、いずれも代表値を置いている(実機未検証)。
#: HSCale / HCENter は意図的に非対応(FREQuency:STARt/END で表現する)。
_MATH_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("display", "DISPlay", "bool", False),
    ("operator", "OPERator", _MATH_OPERATORS, "ADD"),
    ("source1", "SOURce1", _MATH_SOURCES, "CHAN1"),
    ("source2", "SOURce2", _MATH_SOURCES, "CHAN1"),
    ("lsource1", "LSOurce1", _MATH_LSOURCES, "CHAN1"),
    ("lsource2", "LSOurce2", _MATH_LSOURCES, "CHAN1"),
    ("scale", "SCALe", "nr3", 1.0),
    ("offset", "OFFSet", "nr3", 0.0),
    ("invert", "INVert", "bool", False),
    ("fft_source", "FFT:SOURce", _MATH_SOURCES, "CHAN1"),
    ("fft_window", "FFT:WINDow", _MATH_FFT_WINDOWS, "HANN"),
    ("fft_unit", "FFT:UNIT", _MATH_FFT_UNITS, "DB"),
    ("fft_mode", "FFT:MODE", _MATH_FFT_MODES, "NORM"),
    ("fft_avcnt", "FFT:AVCNt", "int", 10),
    ("fft_scale", "FFT:SCALe", "nr3", 2.0),
    ("fft_offset", "FFT:OFFSet", "nr3", 0.0),
    ("fft_freq_start", "FFT:FREQuency:STARt", "nr3", 1.0),
    ("fft_freq_end", "FFT:FREQuency:END", "nr3", 1.0e7),
    ("fft_search", "FFT:SEARch:ENABle", "bool", False),
    ("fft_search_num", "FFT:SEARch:NUM", "int", 5),
    ("fft_search_threshold", "FFT:SEARch:THReshold", "nr3", -40.0),
    ("fft_search_excursion", "FFT:SEARch:EXCursion", "nr3", 1.8),
    ("fft_search_order", "FFT:SEARch:ORDer", _MATH_FFT_SEARCH_ORDERS, "AMP"),
    ("filter_type", "FILTer:TYPE", _MATH_FILTER_TYPES, "LPAS"),
    ("filter_w1", "FILTer:W1", "nr3", 1.0e6),
    ("filter_w2", "FILTer:W2", "nr3", 1.0e7),
)

#: `:MATH<n>:FFT:SEARch:RES?` の定型ピーク表(ガイド3.16.30の返却例そのまま)
_MATH_FFT_PEAKS = (
    "1,2.50000MHz,-24.98dBV",
    "2,3.50000MHz,-27.84dBV",
    "3,4.50000MHz,-30.04dBV",
    "4,5.50125MHz,-31.5dBV",
    "5,6.50125MHz,-32.34dBV",
)

_MATH_SOURCE = _mn("MATH") + rf"([1-{MATH_COUNT}])"

# ---------------------------------------------------------------------------
# カーソル / 周波数カウンタ / 電圧計 / ヒストグラム(ガイド3.7・3.8・3.10・3.11)
# ---------------------------------------------------------------------------
#
# いずれも番号を持たない単一サブシステム。属性表の形式はMATH/AFGと共通で
# (内部キー, ニモニック仕様, 型, 既定値)。型 ("int", 下限, 上限) は値域つき整数。

#: 測定不能を表す番兵値(実機は ±9.9E37 前後を返す)
INVALID_VALUE = 9.9e37

_CURSOR_MODES = ("OFF", "MANual", "TRACk", "XY")
_CURSOR_TYPES = ("TIME", "AMPLitude")
#: カーソルのソース(ガイド3.8.3/3.8.9/3.8.10)。REF/デジタルは取らない
_CURSOR_SOURCES = (
    tuple(f"CHANnel{n}" for n in range(1, 5))
    + tuple(f"MATH{n}" for n in range(1, MATH_COUNT + 1))
    + ("NONE",)
)
#: MANual/TRACk 共通の位置属性(CAX/CBXは秒、CAY/CBYはV)。既定値は画面の
#: 1/4・3/4 位置に相当する代表値(ガイドのDefault欄は設定依存 = 実機未検証)
_CURSOR_POSITIONS: tuple[tuple[str, str, object, object], ...] = (
    ("cax", "CAX", "nr3", -2.0e-4),
    ("cay", "CAY", "nr3", -1.0),
    ("cbx", "CBX", "nr3", 2.0e-4),
    ("cby", "CBY", "nr3", 1.0),
)
_CURSOR_MANUAL_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("type", "TYPE", _CURSOR_TYPES, "TIME"),
    ("source", "SOURce", _CURSOR_SOURCES, "CHAN1"),
) + _CURSOR_POSITIONS
_CURSOR_TRACK_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("source1", "SOURce1", _CURSOR_SOURCES, "CHAN1"),
    ("source2", "SOURce2", _CURSOR_SOURCES, "CHAN1"),
) + _CURSOR_POSITIONS
#: 読み取り専用の位置クエリ(ガイド3.8.7-3.8.8)。CAX等の格納値をそのまま返す
_CURSOR_READOUTS: tuple[tuple[str, str], ...] = (
    ("AXValue", "cax"),
    ("AYValue", "cay"),
    ("BXValue", "cbx"),
    ("BYValue", "cby"),
)

_COUNTER_MODES = ("FREQuency", "PERiod", "TOTalize")
#: カウンタのソース(ガイド3.7.3)。デジタルchも取る
_COUNTER_SOURCES = tuple(f"D{n}" for n in range(16)) + tuple(
    f"CHANnel{n}" for n in range(1, 5)
)
_COUNTER_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("enable", "ENABle", "bool", False),
    ("source", "SOURce", _COUNTER_SOURCES, "CHAN1"),
    ("mode", "MODE", _COUNTER_MODES, "FREQ"),
    ("ndigits", "NDIGits", ("int", 3, 6), 4),
    ("totalize", "TOTalize:ENABle", "bool", False),
)
#: `:COUNter:CURRent?` の値。周波数/周期は定値、TOTalizeは総カウント(要実機検証)
_COUNTER_VALUES = {"FREQ": 1.0e3, "PER": 1.0e-3}
_COUNTER_TOTAL = 1234.0

_DVM_MODES = ("ACRMs", "DC", "DCRMs")
_DVM_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("enable", "ENABle", "bool", False),
    ("source", "SOURce", tuple(f"CHANnel{n}" for n in range(1, 5)), "CHAN1"),
    ("mode", "MODE", _DVM_MODES, "ACRM"),
)
#: `:DVM:CURRent?` の値(DC 1V + 0.5Vpp正弦を当てた想定の代表値。要実機検証)
_DVM_VALUES = {"ACRM": 0.35, "DC": 1.0, "DCRM": 1.06}

#: メモリ深さの選択肢(ガイド3.3.2)
_MEMORY_DEPTHS = (
    1_000, 10_000, 100_000, 1_000_000, 10_000_000, 25_000_000, 50_000_000,
    100_000_000, 125_000_000, 200_000_000, 250_000_000, 500_000_000,
)
#: 取得モード(ガイド3.3)。既定値はガイドの Default 欄と実機の初期応答に従う
_ACQUIRE_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("mode", "TYPE", ("NORMal", "PEAK", "AVERages", "HRESolution"), "NORM"),
    # **実機実測**: 2のべき乗以外は -200 で拒否(ガイド3.3.1 の「切り下げ」は
    # 前面パネルのテンキー入力の話で、SCPIには当てはまらない)
    ("averages", "AVERages", ("pow2", 2, 65536), 2),
    # **実機実測**: HRESolution モード以外では同じ値の書き込みでも -200
    ("adc_bits", "BITS", ("hres", ("14", "16")), "14"),
)
#: イベント検索(ガイド3.22)。既定値は実機の初期応答(EDGE / POS / CHAN1 / GRE)
_SEARCH_CHANNELS = tuple(f"CHANnel{n}" for n in range(1, 5))
_SEARCH_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("enabled", "STATe", "bool", False),
    ("mode", "MODE", ("EDGE", "PULSe"), "EDGE"),
)
_SEARCH_EDGE_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("source", "SOURce", _SEARCH_CHANNELS, "CHAN1"),
    ("slope", "SLOPe", ("POSitive", "NEGative", "EITHer"), "POS"),
    ("threshold", "THReshold", "nr3", 0.0),
)
_SEARCH_PULSE_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("source", "SOURce", _SEARCH_CHANNELS, "CHAN1"),
    ("polarity", "POLarity", ("POSitive", "NEGative"), "POS"),
    ("when", "QUALifier", ("GREater", "LESS", "GLESs"), "GRE"),
    ("upper", "UWIDth", "nr3", 2.0e-6),
    ("lower", "LWIDth", "nr3", 1.0e-6),
    ("threshold", "THReshold", "nr3", 0.0),
)
#: Pass/Fail(マスク)試験(ガイド3.15)。既定値は実機の初期応答(X/Y は 2.4 / 4.8)
_MASK_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("enabled", "ENABle", "bool", False),
    ("source", "SOURce", tuple(f"CHANnel{n}" for n in range(1, 5)), "CHAN1"),
    ("x", "X", "nr3", 2.4),
    ("y", "Y", "nr3", 4.8),
    ("operate", "OPERate", ("RUN", "STOP"), "STOP"),
)
_HISTOGRAM_TYPES = ("HORizontal", "VERTical")
#: 測定の前提設定(ガイド3.17)。既定値はガイドの Default 欄に従う。
_MEASURE_SOURCES = tuple(f"CHANnel{n}" for n in range(1, 5)) + tuple(
    f"D{n}" for n in range(16)
)
_MEASURE_SETUP_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("source", "SOURce", _MEASURE_SOURCES, "CHAN1"),
    (
        "threshold_source",
        "THReshold:SOURce",
        tuple(f"CHANnel{n}" for n in range(1, 5)),
        "CHAN1",
    ),
    ("threshold_type", "THReshold:TYPE", ("PERCent", "ABSolute"), "PERC"),
    ("threshold_max", "SETup:MAX", "nr3", 90.0),
    ("threshold_mid", "SETup:MID", "nr3", 50.0),
    ("threshold_min", "SETup:MIN", "nr3", 10.0),
    ("area", "AREA", ("MAIN", "ZOOM", "CURSor"), "MAIN"),
    ("region_ax", "CREGion:CAX", "nr3", -2.0e-4),
    ("region_bx", "CREGion:CBX", "nr3", 2.0e-4),
    ("region_linked", "CREGion:CABX", "bool", False),
    ("amp_type", "AMP:TYPE", ("AUTO", "MANual"), "MAN"),
    ("amp_top", "AMP:MANual:TOP", ("HISTogram", "MAXMin"), "HIST"),
    ("amp_base", "AMP:MANual:BASE", ("HISTogram", "MAXMin"), "HIST"),
    ("statistics_enabled", "STATistic:DISPlay", "bool", False),
    ("statistics_count", "STATistic:COUNt", ("int", 2, 100_000), 1000),
    ("histogram_enabled", "HISTogram:ENABle", "bool", False),
)
#: 測定ヒストグラムの統計(3.17.32)。実機実測の応答(CH1 の Vpp)
_MEASURE_HISTOGRAM_RESULT = (
    '[["92","1","0","Vpp","0","43hits","8hits","327.3mV","323mV","4.296mV",'
    '"324.7mV","324.5mV","324.2mV","32.3uV","1.11mV","3.23mV"]]'
)
#: `:MEASure:STATistic:ITEM? <type>,<item>` の応答。実機は科学表記の単一値を返す
#: (ガイド3.17.8 の Example)。種別ごとに固定の係数を掛けて区別できるようにする。
_STATISTIC_TYPE_FACTORS: dict[str, float] = {
    "MAXIMUM": 1.02,
    "MINIMUM": 0.98,
    "CURRENT": 1.0,
    "AVERAGES": 1.0,
    "DEVIATION": 0.001,
    "CNT": 1.0,
}

_HISTOGRAM_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("enable", "ENABle", "bool", False),
    ("type", "TYPE", _HISTOGRAM_TYPES, "HOR"),
    ("source", "SOURce", tuple(f"CHANnel{n}" for n in range(1, 5)), "CHAN1"),
    ("height", "HEIGht", ("int", 1, 4), 2),
    ("left", "RANGe:LEFT", "nr3", -2.0e-4),
    ("right", "RANGe:RIGHt", "nr3", 2.0e-4),
    ("top", "RANGe:TOP", "nr3", 1.0),
    ("bottom", "RANGe:BOTTom", "nr3", -1.0),
)
#: `:HISTogram:STATistics:RESult?` の返却項目。**M2実機実測**(MHO98 fw 00.01.00、
#: source CH2 / VERTical)の書式そのまま — 機器自身がラベルを持ち、値はSI接頭辞
#: 付き、末尾3項目は単位なし。ヒット数の2項目だけ状態(RESetで0)に連動させる。
_HISTOGRAM_RESULT_ITEMS: tuple[tuple[str, str], ...] = (
    ("Sum", "{hits}hits"),
    ("Peaks", "{peak}hits"),
    ("Max", "1.562V"),
    ("Min", "-999.9mV"),
    ("Pk_Pk", "2.562V"),
    ("Mean", "265.1mV"),
    ("Median", "281.2mV"),
    ("Mode", "1.421V"),
    ("Bin width", "15.62mV"),
    ("Sigma", "6.159mV"),
    ("meanPlusSigma", "0.581421"),
    ("meanPlus2Sigma", "1.000000"),
    ("meanPlus3Sigma", "1.000000"),
)
_HISTOGRAM_HITS = (374, 38)

# ---------------------------------------------------------------------------
# リファレンス波形(:REFerence / ガイド3.20章)
# ---------------------------------------------------------------------------
#
# **他のサブシステムと違い、枠番号はニモニックではなくコマンド引数**で渡す
# (`:REFerence:VSCale <ref>,<scale>` / 問い合わせは `:REFerence:VSCale? <ref>`)。
# そのため属性表は共通の形((内部キー, ニモニック仕様, 型, 既定値))のままで、
# 展開だけ `_reference_entries` が専用に行う。

#: リファレンス波形の枠数(ガイド3.20: <ref> = 1〜10)
REF_COUNT = 10

#: リファレンスのソース(ガイド3.20.2)。REF は自身を取れない
_REFERENCE_SOURCES = (
    tuple(f"D{n}" for n in range(16))
    + tuple(f"CHANnel{n}" for n in range(1, 5))
    + tuple(f"MATH{n}" for n in range(1, MATH_COUNT + 1))
)
#: 表示色(ガイド3.20.7)。**緑の綴りだけガイドと実機が食い違う**: ガイドの
#: Return Format欄は `GRE` だが、実機(firmware 00.01.00)が返すのは `GREE`。
#: 綴りを `GREEn` にしておくと短形が `GREE` になり、`GREen` / `GREEN` を書いても
#: 実機と同じ `GREE` を返す。他の4色は実機の返却値と短形が一致する
_REFERENCE_COLORS = ("GRAY", "GREEn", "BLUE", "RED", "ORANge")

#: 工場出荷時の色は枠1から ORAN / RED / BLUE / GREE / GRAY の5色を巡回する
#: (枠nは (n-1) mod 5 番目。枠4と枠9が緑 = `GREE`)。実測値
_REFERENCE_COLOR_CYCLE = ("ORAN", "RED", "BLUE", "GREE", "GRAY")

#: 枠ごとの属性。既定値は**実測**(firmware 00.01.00 の工場出荷状態)であり、
#: ガイドのDefault欄ではない(VSCale / VOFFset の同欄は設定依存の動的値、
#: COLor と LABel:CONTent には同欄自体が無い)。色とラベルは枠ごとに違うので
#: ここの値は代表値として置き、`__init__` が枠ごとに上書きする
_REFERENCE_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("source", "SOURce", _REFERENCE_SOURCES, "CHAN1"),
    ("vscale", "VSCale", "nr3", 0.05),
    ("voffset", "VOFFset", "nr3", 0.0),
    ("color", "COLor", _REFERENCE_COLORS, _REFERENCE_COLOR_CYCLE[0]),
    ("label", "LABel:CONTent", "str", ""),
)
#: `:REFerence:RESet <ref>` が既定へ戻す項目(ガイド3.20.9: 垂直スケールと位置)
_REFERENCE_RESET_KEYS = ("vscale", "voffset")

#: 全枠共通の属性(枠引数を取らない。ガイド3.20.6)
_REFERENCE_GLOBAL_PROPS: tuple[tuple[str, str, object, object], ...] = (
    ("label_display", "LABel:ENABle", "bool", False),
)

_REF_SLOT = r"(10|[1-9])"


class FakeScope:
    """MHO98方言のフェイク機器(SCPIコマンド1件単位で応答する)。"""

    def __init__(
        self,
        stale_error_queue: bool = False,
        snap_to_125: bool = False,
        options: dict[str, bool] | None = None,
    ) -> None:
        self.snap_to_125 = snap_to_125
        # オプションのライセンス状態(`<type>` トークン → 導入済みか)。
        # 既定は全導入済み。明示した場合、挙げなかったトークンは未導入とする。
        supplied = {t.strip().upper(): bool(v) for t, v in (options or {}).items()}
        self.options: dict[str, bool] = {
            token: supplied.get(token, options is None) for token in _OPTION_TYPES
        }
        self.error_queue: deque[str] = deque()
        if stale_error_queue:
            # 前セッションの残留(phase0実測: 接続直後に -222 が残っていた)
            self.error_queue.append(OUT_OF_RANGE)
        self.command_log: list[str] = []

        self.channels: dict[int, dict] = {
            n: {
                "display": n == 1,
                # probe=10 の既定状態。Query応答は指数1桁の `1.000000E+1`。
                "scale": 10.0,
                "offset": 0.0,
                "coupling": "DC",
                "probe": 10.0,
                "bwlimit": "OFF",
                "impedance": "OMEG",
            }
            for n in range(1, 5)
        }
        self.channel_extras: dict[int, dict] = {
            n: {
                key: (f"CH{n}" if key == "label" else default)
                for key, _, _, default in _CHANNEL_EXTRA_PROPS
            }
            for n in range(1, 5)
        }
        # デコードバス(4本)。モード切替では各プロトコルの設定を消さない
        # (実機でも設定は保持される)。
        self.buses: dict[int, dict] = {
            n: {
                "mode": "PAR",
                "display": False,
                "format": "HEX",
                "event": False,
                "label": True,
                "position": 0,
                # キーは照会時の正規化(短形)に揃える
                "thresholds": {
                    _normalize(token, _THRESHOLD_TYPES): 0.0 for token in _THRESHOLD_TYPES
                },
                **{
                    protocol: {key: default for key, _, _, default in props}
                    for protocol, props in _BUS_PROTOCOL_PROPS.items()
                },
            }
            for n in range(1, BUS_COUNT + 1)
        }
        for state in self.buses.values():
            # パラレルのビット別ソースは「`:BITX` で選び `:SOURce` で割り当てる」
            # 対の状態で、1キー=1ニモニックの props 表に収まらないので別に持つ
            # (ビット番号 → ソース。未割り当てのビットは query 側が既定を返す)
            state["PARallel"]["sources"] = {}
        # 信号発生(2ch)。既定はガイドの初期値 = 実機プローブの実測値
        self.afg: dict[int, dict] = {
            n: {
                **{key: default for key, _, _, default in _AFG_PROPS},
                "mod_state": False,
                "mod_type": "AM",
                "am": dict(_AFG_MOD_DEFAULTS["am"]),
                "fm": dict(_AFG_MOD_DEFAULTS["fm"]),
                "pm": dict(_AFG_MOD_DEFAULTS["pm"]),
                "arb_path": "",
            }
            for n in range(1, AFG_COUNT + 1)
        }
        # MATH演算(4ch)。既定はガイド3.16章の初期値
        self.math: dict[int, dict] = {
            n: {key: default for key, _, _, default in _MATH_PROPS}
            for n in range(1, MATH_COUNT + 1)
        }
        # カーソル(ガイド3.8)。MANual / TRACk はそれぞれ独立した位置を持つ
        self.cursor: dict = {
            "mode": "OFF",
            "manual": {key: default for key, _, _, default in _CURSOR_MANUAL_PROPS},
            "track": {key: default for key, _, _, default in _CURSOR_TRACK_PROPS},
        }
        # 周波数カウンタ(3.7)/ 電圧計(3.10)/ ヒストグラム(3.11)
        self.counter: dict = {key: default for key, _, _, default in _COUNTER_PROPS}
        self.counter["total"] = _COUNTER_TOTAL
        self.dvm: dict = {key: default for key, _, _, default in _DVM_PROPS}
        self.acquire: dict = {key: default for key, _, _, default in _ACQUIRE_PROPS}
        self.memory_depth = int(float(MDEPTH))
        self.search: dict = {key: default for key, _, _, default in _SEARCH_PROPS}
        self.search_edge: dict = {k: d for k, _, _, d in _SEARCH_EDGE_PROPS}
        self.search_pulse: dict = {k: d for k, _, _, d in _SEARCH_PULSE_PROPS}
        self.mask: dict = {key: default for key, _, _, default in _MASK_PROPS}
        #: マスク試験の (総数, 合格, 不合格)。`:MASK:CREate` / `:RESet` で0に戻る
        self.mask_counts: tuple[int, int, int] = (0, 0, 0)
        #: 検索で見つかるイベントの時刻(秒)。検索が有効なときだけ数えられる
        self.search_events: list[float] = []
        self.measure_setup: dict = {
            key: default for key, _, _, default in _MEASURE_SETUP_PROPS
        }
        #: 統計を有効化した測定項目(`:MEASure:STATistic:ITEM <item>` で追加)
        self.statistic_items: list[str] = []
        self.histogram: dict = {key: default for key, _, _, default in _HISTOGRAM_PROPS}
        self.histogram["hits"], self.histogram["peak_hits"] = _HISTOGRAM_HITS
        # リファレンス波形(10枠、3.20)。`saved` は `:REFerence:SAVE` の観測点で、
        # 機器側に対応するクエリは無い(保存済みかどうかは照会できない)
        self.reference: dict[int, dict] = {
            n: {
                **{key: default for key, _, _, default in _REFERENCE_PROPS},
                "color": _REFERENCE_COLOR_CYCLE[(n - 1) % len(_REFERENCE_COLOR_CYCLE)],
                "label": f"REF{n}",
                "saved": False,
            }
            for n in range(1, REF_COUNT + 1)
        }
        #: ラベル表示は全枠共通(枠引数を取らない)ので枠の外に持つ
        self.reference_global: dict = {
            key: default for key, _, _, default in _REFERENCE_GLOBAL_PROPS
        }
        # Resultビューの有効化済み測定項目(:MEASure:ITEM? でも追加される — issue #16)
        self.measurement_items: list[str] = []
        self.timebase: dict[str, float] = {"scale": 2.0e-4, "offset": 0.0}
        self.timebase_mode = "MAIN"
        self.timebase_extras: dict = {k: d for k, _, _, d in _TIMEBASE_EXTRA_PROPS}

        self.autoset_options: dict = {k: d for k, _, _, d in _AUTOSET_OPTION_PROPS}
        #: 表示の設定(:DISPlay。issue #101)。値はガイドの既定値(輝度は実機の初期応答)
        self.display: dict = {
            "persistence": "MIN", "wave_brightness": 100, "grid": "FULL", "grid_brightness": 50,
            "cursor_brightness": 80, "rulers": True, "ruler_tracking": False, "color_grade": False,
            "freeze": False,
        }
        #: ブザー(:SYSTem:BEEPer。issue #104)。実機の初期応答は OFF
        self.beeper = False
        #: ボード線図(:BODeplot。issue #102)
        self.bode: dict = {key: default for key, _, _, default in _BODE_PROPS}
        self.bode["amplitude"] = 0.2
        #: 波形の録画・再生(:RECord。issue #97)。値は実機の初期応答
        self.recording: dict = {
            "enabled": False, "frames": 1000, "interval": 1e-8, "prompt": True,
            "recorded": 0, "current": 0, "running": False, "remaining": 0,
            "selected": False,  # 録ったフレームを選んでいるか(:WAVeform:DATA? の中身が変わる)
        }
        #: 録画を始めてから `OPERate?` が RUN を返す回数(0 なら即座に録り終える)
        self.recording_polls = 0
        #: True のあいだ `:BUS<n>:DATA?` に応答せず -200 を積む(issue #92)
        self.bus_data_refused = False
        # ロジックアナライザ(:LA。issue #86)。ポッド・chの有効は「下地の状態」を
        # 持ち、LA が無効のあいだは 0 と読める(実機実測)
        self.la: dict = {
            "enabled": False,
            "active": "D0",
            "autosort": "D15D0",
            "size": "MED",
            "pods": {1: {"display": False, "threshold": 0.0}, 2: {"display": False, "threshold": 0.0}},
            "channels": {n: {"enabled": False, "label": f"D{n}"} for n in range(16)},
        }
        self.trigger: dict[str, object] = {
            "mode": "EDGE",
            "sweep": "AUTO",
            "holdoff": 8.0e-9,
            "position": 0.0,
            "coupling": "DC",
            "noise_reject": False,
        }
        #: 種別ごとのサブツリー状態(ニモニック → 属性辞書)
        self.trigger_subtrees: dict[str, dict] = {
            name: {key: default for key, _, _, default in props}
            for name, props in _TRIGGER_SUBTREE_PROPS.items()
        }
        self.acquisition = "RUN"
        #: AUTO機能の状態(`:AUToset:ENAble?` / `:LOCK?`)
        self.autoset_enabled = True
        self.autoset_locked = False
        #: 機器の時計。None ならホストのローカル時刻に同期しているものとして扱う
        self.clock: datetime | None = None
        self.waveform: dict[str, object] = {
            "source": "CHAN1",
            "mode": "NORM",
            "format": "BYTE",
            "start": 1,
            "stop": WAVEFORM_POINTS,
        }

        self._waveform_payload = _build_waveform()
        self._screenshot_png = _build_png()
        self._table = self._build_table()

    # -- 公開API ----------------------------------------------------------

    def _setup_bytes(self) -> bytes:
        """設定一式(時間軸とチャンネル)を実機と同じヘッダで包んだもの。

        実機実測: 先頭4バイトが9バイト目以降の CRC32(LE)、次の4バイトが全体長−8。
        """
        payload = json.dumps({"timebase": self.timebase, "channels": self.channels}).encode()
        return (
            zlib.crc32(payload).to_bytes(4, "little")
            + len(payload).to_bytes(4, "little")
            + payload
        )

    def handle_block(self, command: str, payload: bytes) -> None:
        """バイナリブロックの書き込み(`:SYSTem:SETup #N...`)。"""
        self.command_log.append(f"{command} #{len(str(len(payload)))}{len(payload)}<binary>")
        if re.fullmatch(rf":?{_mn('SYSTem')}:{_mn('SETup')}", command.strip(), re.IGNORECASE) is None:
            raise self._silent(COMMAND_ERROR)
        if len(payload) <= 8 or zlib.crc32(payload[8:]) != int.from_bytes(payload[:4], "little"):
            self.error_queue.append(EXECUTE_ERROR)
            return None
        state = json.loads(payload[8:])
        self.timebase.update(state["timebase"])
        for number, channel in state["channels"].items():
            self.channels[int(number)].update(channel)
        return None

    def handle(self, command: str) -> bytes | None:
        """SCPIコマンド1件を処理する。

        Queryは応答バイト列(改行なし)、書き込みは None を返す。
        未知・不正なコマンドはエラーキューを汚染して `SilentTimeout` を送出する。
        """
        self.command_log.append(command)
        text = command.strip()
        for pattern, handler in self._table:
            match = pattern.fullmatch(text)
            if match is not None:
                return handler(match)
        raise self._silent(COMMAND_ERROR)

    # -- 内部: エラー -----------------------------------------------------

    def _silent(self, error: str) -> SilentTimeout:
        self.error_queue.append(error)
        return SilentTimeout(error)

    def _float(self, token: str) -> float:
        try:
            return float(token)
        except ValueError:
            raise self._silent(OUT_OF_RANGE) from None

    def _int(self, token: str) -> int:
        try:
            return int(token)
        except ValueError:
            raise self._silent(OUT_OF_RANGE) from None

    def _enum(self, token: str, specs: tuple[str, ...]) -> str:
        value = _normalize(token, specs)
        if value is None:
            raise self._silent(OUT_OF_RANGE)
        return value

    # -- 内部: ディスパッチテーブル ---------------------------------------

    def _build_table(self) -> tuple[tuple[re.Pattern[str], Callable], ...]:
        entries: list[tuple[str, Callable]] = [
            (r"\*IDN\?", lambda m: IDN.encode("ascii")),
            (r"\*OPC\?", lambda m: b"1"),
            (rf":?{_mn('SYSTem')}:{_mn('ERRor')}\?", self._system_error),
            # 実アナログch数とAUTO機能の可否(3.24.8 / 3.2.6-7。実機は 4 / 1 / 0)
            (rf":?{_mn('SYSTem')}:{_mn('RAMount')}\?", lambda m: b"4"),
            (rf":?{_mn('AUToset')}:{_mn('ENAble')}\?", lambda m: b"1" if self.autoset_enabled else b"0"),
            (rf":?{_mn('AUToset')}:{_mn('LOCK')}\?", lambda m: b"1" if self.autoset_locked else b"0"),
            # 機器の時計(3.24.4-5)。実機実測: DATE? はカンマ、TIME? はコロン区切り
            (rf":?{_mn('SYSTem')}:{_mn('DATE')}\?", lambda m: self._now().strftime("%Y,%m,%d").encode("ascii")),
            (rf":?{_mn('SYSTem')}:{_mn('TIME')}\?", lambda m: self._now().strftime("%H:%M:%S").encode("ascii")),
            (rf":?{_mn('SYSTem')}:{_mn('DATE')}\s+(\d+),(\d+),(\d+)", lambda m: self._set_clock(date=m.groups())),
            (rf":?{_mn('SYSTem')}:{_mn('TIME')}\s+(\d+),(\d+),(\d+)", lambda m: self._set_clock(time=m.groups())),
            # オプション照会。`:STATus?`(推奨)と `:VALid?`(後方互換)は同一応答。
            # `*OPT?` は実装しない(Rigol全シリーズで未定義ヘッダ = 沈黙)。
            (
                rf":?{_mn('SYSTem')}:{_mn('OPTion')}:"
                rf"(?:{_mn('STATus')}|{_mn('VALid')})\?\s+{_VALUE}",
                self._option_status,
            ),
        ]

        for key, spec in _CHANNEL_PROPS:
            entries.append(
                (
                    rf":?{_CHANNEL}:{_mn(spec)}\?",
                    lambda m, k=key: self._channel_query(k, int(m.group(1))),
                )
            )
            entries.append(
                (
                    rf":?{_CHANNEL}:{_mn(spec)}\s+{_VALUE}",
                    lambda m, k=key: self._channel_write(
                        k, int(m.group(1)), m.group(2)
                    ),
                )
            )

        for n in range(1, 5):
            entries += self._prop_entries(
                rf":?{_mn('CHANnel')}{n}", _CHANNEL_EXTRA_PROPS, self.channel_extras[n]
            )

        entries += self._prop_entries(
            rf":?{_mn('TIMebase')}", _TIMEBASE_EXTRA_PROPS, self.timebase_extras
        )
        entries += [
            (rf":?{_mn('TIMebase')}:{_mn('MODE')}\?", lambda m: self.timebase_mode.encode("ascii")),
            (rf":?{_mn('TIMebase')}:{_mn('MODE')}\s+{_VALUE}", lambda m: self._timebase_mode_write(m.group(1))),
        ]

        entries += self._prop_entries(
            rf":?{_mn('AUToset')}", _AUTOSET_OPTION_PROPS, self.autoset_options
        )
        entries += self._la_entries()
        entries += self._recording_entries()
        entries += self._prop_entries(rf":?{_mn('DISPlay')}", _DISPLAY_PROPS, self.display)
        entries.append((rf":?{_mn('DISPlay')}:{_mn('CLEar')}", lambda m: None))
        entries += [
            (rf":?{_mn('SYSTem')}:{_mn('BEEPer')}\?", lambda m: b"1" if self.beeper else b"0"),
            (rf":?{_mn('SYSTem')}:{_mn('BEEPer')}\s+{_VALUE}", lambda m: setattr(self, "beeper", self._on_off(m.group(1)))),
        ]
        bode = rf":?{_mn('BODeplot')}"
        entries += [
            (rf"{bode}:{_mn('VOLTage')}\?\s+ALL", lambda m: f"{self.bode['amplitude']:.6E}".encode()),
            (rf"{bode}:{_mn('VOLTage')}\s+ALL,{_VALUE}", lambda m: self.bode.update(amplitude=self._float(m.group(1)))),
        ]
        # 書き込みは制約つき(_bode_write)。先に一致させて汎用の書き込みを隠す
        entries += [
            (
                rf"{bode}:{':'.join(_mn_indexed(part) for part in spec.split(':'))}\s+{_VALUE}",
                lambda m, k=key, t=kind: self._bode_write(k, t, m.group(1)),
            )
            for key, spec, kind, _ in _BODE_PROPS
        ]
        entries += self._prop_entries(bode, _BODE_PROPS, self.bode)
        timebase = rf":?{_mn('TIMebase')}:{_mn('MAIN')}"
        trigger = rf":?{_mn('TRIGger')}"
        edge = rf"{trigger}:{_mn('EDGE')}"
        waveform = rf":?{_mn('WAVeform')}"

        entries += [
            # 水平軸
            (rf"{timebase}:{_mn('SCALe')}\?", self._timebase_scale_query),
            (rf"{timebase}:{_mn('SCALe')}\s+{_VALUE}", self._timebase_scale_write),
            (
                rf"{timebase}:{_mn('OFFSet')}\?",
                lambda m: _nr3(self.timebase["offset"]).encode("ascii"),
            ),
            (
                rf"{timebase}:{_mn('OFFSet')}\s+{_VALUE}",
                lambda m: self._set_timebase("offset", self._float(m.group(1))),
            ),
            (rf":?{_mn('ACQuire')}:{_mn('SRATe')}\?", lambda m: SRATE.encode("ascii")),
            (
                rf":?{_mn('ACQuire')}:{_mn('MDEPth')}\?",
                lambda m: f"{self.memory_depth:.4E}".encode("ascii"),
            ),
            (
                rf":?{_mn('ACQuire')}:{_mn('MDEPth')}\s+{_VALUE}",
                lambda m: self._memory_depth_write(m.group(1)),
            ),
            # トリガ(共通)。種別ごとのサブツリーは _trigger_entries() が持つ
            (
                rf"{trigger}:{_mn('MODE')}\?",
                lambda m: str(self.trigger["mode"]).encode("ascii"),
            ),
            (
                rf"{trigger}:{_mn('MODE')}\s+{_VALUE}",
                lambda m: self._set_trigger(
                    "mode", self._enum(m.group(1), _TRIGGER_MODES)
                ),
            ),
            (
                rf"{trigger}:{_mn('SWEep')}\?",
                lambda m: str(self.trigger["sweep"]).encode("ascii"),
            ),
            (
                rf"{trigger}:{_mn('SWEep')}\s+{_VALUE}",
                lambda m: self._set_trigger("sweep", self._enum(m.group(1), _SWEEPS)),
            ),
            (rf"{trigger}:{_mn('COUPling')}\?", lambda m: str(self.trigger["coupling"]).encode()),
            (
                rf"{trigger}:{_mn('COUPling')}\s+{_VALUE}",
                lambda m: self._set_trigger(
                    "coupling", self._enum(m.group(1), ("AC", "DC", "LFReject", "HFReject"))
                ),
            ),
            (rf"{trigger}:{_mn('NREJect')}\?", lambda m: b"1" if self.trigger["noise_reject"] else b"0"),
            (
                rf"{trigger}:{_mn('NREJect')}\s+{_VALUE}",
                lambda m: self._set_trigger("noise_reject", self._on_off(m.group(1))),
            ),
            (
                rf"{trigger}:{_mn('HOLDoff')}\?",
                lambda m: _nr3(float(self.trigger["holdoff"])).encode("ascii"),
            ),
            (
                rf"{trigger}:{_mn('HOLDoff')}\s+{_VALUE}",
                lambda m: self._set_trigger("holdoff", self._float(m.group(1))),
            ),
            (
                rf"{trigger}:{_mn('POSition')}\?",
                lambda m: _nr3(float(self.trigger["position"])).encode("ascii"),
            ),
            (
                rf"{trigger}:{_mn('STATus')}\?",
                lambda m: _TRIGGER_STATUS[self.acquisition].encode("ascii"),
            ),
            # Acquisition
            (r":?RUN", lambda m: self._set_acquisition("RUN")),
            (r":?STOP", lambda m: self._set_acquisition("STOP")),
            (rf":?{_mn('SINGle')}", lambda m: self._set_acquisition("SINGLE")),
            # 強制トリガ: トリガ待ちのシングルを完了させる(実機実測: WAIT → STOP)。
            # 連続取り込み中は1回取り込むだけで状態は変わらない
            (rf":?{_mn('TFORce')}", lambda m: self._force_trigger()),
            # 実機の正式ニモニックは :AUToset(:AUToscale は未定義ヘッダ=沈黙)
            (rf":?{_mn('AUToset')}", lambda m: self._set_acquisition("RUN")),
            # 測定
            (
                rf":?{_mn('MEASure')}:{_mn('ITEM')}\?\s+(\w+)\s*,\s*([^\s,]+)"
                rf"(?:\s*,\s*([^\s,]+))?",
                self._measure_item,
            ),
            # 実機仕様: 有効化済みの全測定項目をResultビューから消す(引数なし)。
            # ニモニックはファミリで分岐する(MHO900: DELete / DHO800系: CLEar)
            (
                rf":?{_mn('MEASure')}:(?:{_mn('DELete')}|{_mn('CLEar')})",
                self._measure_delete,
            ),
            # 波形
            (
                rf"{waveform}:{_mn('SOURce')}\?",
                lambda m: str(self.waveform["source"]).encode("ascii"),
            ),
            (
                rf"{waveform}:{_mn('SOURce')}\s+{_VALUE}",
                lambda m: self._set_waveform(
                    "source", self._waveform_source_token(m.group(1))
                ),
            ),
            (
                rf"{waveform}:{_mn('MODE')}\?",
                lambda m: str(self.waveform["mode"]).encode("ascii"),
            ),
            (
                rf"{waveform}:{_mn('MODE')}\s+{_VALUE}",
                lambda m: self._set_waveform(
                    "mode", self._enum(m.group(1), _WAVEFORM_MODES)
                ),
            ),
            (
                rf"{waveform}:{_mn('FORMat')}\?",
                lambda m: str(self.waveform["format"]).encode("ascii"),
            ),
            (
                rf"{waveform}:{_mn('FORMat')}\s+{_VALUE}",
                lambda m: self._set_waveform(
                    "format", self._enum(m.group(1), _WAVEFORM_FORMATS)
                ),
            ),
            (
                rf"{waveform}:{_mn('STARt')}\?",
                lambda m: str(self.waveform["start"]).encode("ascii"),
            ),
            (
                rf"{waveform}:{_mn('STARt')}\s+{_VALUE}",
                lambda m: self._set_waveform("start", self._int(m.group(1))),
            ),
            (
                rf"{waveform}:STOP\?",
                lambda m: str(self.waveform["stop"]).encode("ascii"),
            ),
            (
                rf"{waveform}:STOP\s+{_VALUE}",
                lambda m: self._set_waveform("stop", self._int(m.group(1))),
            ),
            (
                rf"{waveform}:{_mn('PREamble')}\?",
                lambda m: self._preamble(),
            ),
            (
                rf"{waveform}:{_mn('DATA')}\?",
                lambda m: _block(self._frame_payload()),
            ),
            # 設定一式(3.24.20)。実機は CRC32 + 長さのヘッダつきバイナリ
            (rf":?{_mn('SYSTem')}:{_mn('SETup')}\?", lambda m: _block(self._setup_bytes())),
            # スクリーンショット。DHO800/900は形式引数を取る(既定BMP、ガイド3.9.7)
            (
                rf":?{_mn('DISPlay')}:{_mn('DATA')}\?(?:\s+(?:BMP|PNG|JPG))?",
                lambda m: _block(self._screenshot_png),
            ),
        ]
        entries += self._bus_entries()
        entries += self._afg_entries()
        entries += self._afg_mod_entries()
        entries += self._math_entries()
        entries += self._cursor_entries()
        entries += self._meter_entries()
        entries += self._trigger_entries()
        entries += self._measure_setup_entries()
        entries += self._prop_entries(rf":?{_mn('ACQuire')}", _ACQUIRE_PROPS, self.acquire)
        entries += self._search_entries()
        entries += self._mask_entries()
        entries += self._histogram_entries()
        entries += self._reference_entries()
        return tuple(
            (re.compile(pattern, re.IGNORECASE), handler)
            for pattern, handler in entries
        )

    def _bus_entries(self) -> list[tuple[str, Callable]]:
        """デコードバスのディスパッチ表。

        `:BUS5` や未実装のプロトコル配下(IIS / FLEXray / M1553)は
        どのパターンにも一致せず、実機同様に沈黙する。
        """
        bus = rf":?{_mn('BUS')}([1-{BUS_COUNT}])"
        entries: list[tuple[str, Callable]] = [
            (rf"{bus}:{_mn('MODE')}\?", lambda m: self._bus(m)["mode"].encode("ascii")),
            (
                rf"{bus}:{_mn('MODE')}\s+{_VALUE}",
                lambda m: self._bus_set(m, "mode", self._enum(m.group(2), _BUS_MODES)),
            ),
            (
                rf"{bus}:{_mn('FORMat')}\?",
                lambda m: self._bus(m)["format"].encode("ascii"),
            ),
            (
                rf"{bus}:{_mn('FORMat')}\s+{_VALUE}",
                lambda m: self._bus_set(
                    m, "format", self._enum(m.group(2), _BUS_FORMATS)
                ),
            ),
            (
                rf"{bus}:{_mn('LABel')}\?",
                lambda m: b"1" if self._bus(m)["label"] else b"0",
            ),
            (
                rf"{bus}:{_mn('POSition')}\?",
                lambda m: str(self._bus(m)["position"]).encode("ascii"),
            ),
            (
                rf"{bus}:{_mn('POSition')}\s+{_VALUE}",
                lambda m: self._bus_set(m, "position", self._int(m.group(2))),
            ),
            (
                rf"{bus}:{_mn('DISPlay')}\?",
                lambda m: b"1" if self._bus(m)["display"] else b"0",
            ),
            (
                rf"{bus}:{_mn('DISPlay')}\s+{_VALUE}",
                lambda m: self._bus_set(m, "display", self._on_off(m.group(2))),
            ),
            (rf"{bus}:{_mn('EVENt')}\?", lambda m: b"1" if self._bus(m)["event"] else b"0"),
            (rf"{bus}:{_mn('EVENt')}\s+{_VALUE}", self._bus_event_write),
            (rf"{bus}:{_mn('DATA')}\?", self._bus_data),
            # `:PARallel:SOURce` は選択中ビット(`:BITX`)のソースなので props 表の
            # 「1キー=1値」に収まらない。専用ハンドラで対として扱う
            (
                rf"{bus}:{_mn('PARallel')}:{_mn('SOURce')}\?",
                self._bus_parallel_source_query,
            ),
            (
                rf"{bus}:{_mn('PARallel')}:{_mn('SOURce')}\s+{_VALUE}",
                self._bus_parallel_source_write,
            ),
            (rf"{bus}:{_mn('THReshold')}\?\s+{_VALUE}", self._bus_threshold_query),
            (
                rf"{bus}:{_mn('THReshold')}\s+(\S+)\s*,\s*(\S+)",
                self._bus_threshold_write,
            ),
        ]

        for protocol, props in _BUS_PROTOCOL_PROPS.items():
            head = rf"{bus}:{_mn(protocol)}"
            for key, spec, kind, _default in props:
                path = ":".join(_mn(part) for part in spec.split(":"))
                entries.append(
                    (
                        rf"{head}:{path}\?",
                        lambda m, p=protocol, k=key, t=kind: self._bus_prop_query(
                            m, p, k, t
                        ),
                    )
                )
                entries.append(
                    (
                        rf"{head}:{path}\s+{_VALUE}",
                        lambda m, p=protocol, k=key, t=kind: self._bus_prop_write(
                            m, p, k, t, m.group(2)
                        ),
                    )
                )
        return entries

    def _afg_entries(self) -> list[tuple[str, Callable]]:
        """信号発生のディスパッチ表(`:SOURce1` / `:SOURce2` のみ)。

        `:SOURce3` はどのパターンにも一致せず、実機同様に沈黙する
        (docs/verification/mho98-afg.md 1章)。
        """
        source = rf":?{_mn('SOURce')}([1-{AFG_COUNT}])"
        entries: list[tuple[str, Callable]] = []
        for key, spec, kind, _default in _AFG_PROPS:
            path = ":".join(_mn(part) for part in spec.split(":"))
            entries.append(
                (
                    rf"{source}:{path}\?",
                    lambda m, k=key, t=kind: self._afg_query(m, k, t),
                )
            )
            entries.append(
                (
                    rf"{source}:{path}\s+{_VALUE}",
                    lambda m, k=key, t=kind: self._afg_write(m, k, t, m.group(2)),
                )
            )
        return entries

    def _afg_mod_entries(self) -> list[tuple[str, Callable]]:
        """変調(`:SOURce<n>:MOD:*`)+ ARB選択 + 位相同期のディスパッチ表。

        `:SOURce3` 配下と同様、`:SOURce<n>` の範囲外は既存の `_afg_entries` 同様
        どのパターンにも一致せず沈黙する。
        """
        source = rf":?{_mn('SOURce')}([1-{AFG_COUNT}])"
        mod = rf"{source}:{_mn('MOD')}"
        entries: list[tuple[str, Callable]] = [
            (
                rf"{mod}:{_mn('STATe')}\?",
                lambda m: b"1" if self._afg(m)["mod_state"] else b"0",
            ),
            (rf"{mod}:{_mn('STATe')}\s+{_VALUE}", self._afg_mod_state_write),
            (
                rf"{mod}:{_mn('TYPe')}\?",
                lambda m: str(self._afg(m)["mod_type"]).encode("ascii"),
            ),
            (rf"{mod}:{_mn('TYPe')}\s+{_VALUE}", self._afg_mod_type_write),
        ]
        for token in ("AM", "FM", "PM"):
            low = token.lower()
            depth_key, depth_spec = _AFG_MOD_DEPTH_PATHS[token]
            entries += [
                (
                    rf"{mod}:{token}:{_mn(depth_spec)}\?",
                    lambda m, t=low, k=depth_key: _nr3_single_digit_exponent(
                        self._afg(m)[t][k]
                    ).encode("ascii"),
                ),
                (
                    rf"{mod}:{token}:{_mn(depth_spec)}\s+{_VALUE}",
                    lambda m, t=low, k=depth_key: self._afg_mod_set(
                        m, t, k, self._float(m.group(2))
                    ),
                ),
                (
                    rf"{mod}:{token}:{_mn('INTernal')}:{_mn('FREQuency')}\?",
                    lambda m, t=low: _nr3_single_digit_exponent(
                        self._afg(m)[t]["freq"]
                    ).encode("ascii"),
                ),
                (
                    rf"{mod}:{token}:{_mn('INTernal')}:{_mn('FREQuency')}\s+{_VALUE}",
                    lambda m, t=low: self._afg_mod_set(
                        m, t, "freq", self._float(m.group(2))
                    ),
                ),
                (
                    rf"{mod}:{token}:{_mn('INTernal')}:{_mn('FUNCtion')}\?",
                    lambda m, t=low: str(self._afg(m)[t]["func"]).encode("ascii"),
                ),
                (
                    rf"{mod}:{token}:{_mn('INTernal')}:{_mn('FUNCtion')}\s+{_VALUE}",
                    lambda m, t=low: self._afg_mod_set(
                        m, t, "func", self._enum(m.group(2), _AFG_MOD_WAVEFORMS)
                    ),
                ),
            ]
        entries += [
            (
                rf"{source}:{_mn('LOAD')}:{_mn('ARBitrary')}\?",
                lambda m: str(self._afg(m)["arb_path"]).encode("ascii"),
            ),
            (
                rf"{source}:{_mn('LOAD')}:{_mn('ARBitrary')}\s+{_VALUE}",
                self._afg_arb_write,
            ),
            # 引数無し・応答無しのwrite-only命令。状態は変えない(no-opで十分)。
            (rf"{source}:{_mn('PHASe')}:{_mn('SYNChronize')}", lambda m: None),
        ]
        return entries

    def _math_entries(self) -> list[tuple[str, Callable]]:
        """MATH演算のディスパッチ表(`:MATH1`〜`:MATH4` のみ)。

        `:MATH5` は `[1-4]` に一致せず、実機同様に沈黙する。スコープ外のサブツリー
        (GRID / EXPand / RESet / WAVetype / SENSitivity / DISTance / THReshold /
        WINDow:TITLe? / LABel:SHOW / DISMode / FFT:HSCale / FFT:HCENter)も同様。
        """
        math = rf":?{_MATH_SOURCE}"
        entries: list[tuple[str, Callable]] = []
        for key, spec, kind, _default in _MATH_PROPS:
            path = ":".join(_mn_indexed(part) for part in spec.split(":"))
            entries.append(
                (
                    rf"{math}:{path}\?",
                    lambda m, k=key, t=kind: self._math_query(m, k, t),
                )
            )
            entries.append(
                (
                    rf"{math}:{path}\s+{_VALUE}",
                    lambda m, k=key, t=kind: self._math_write(m, k, t, m.group(2)),
                )
            )
        entries.append((rf"{math}:{_mn('FFT')}:{_mn('SEARch')}:RES\?", self._math_peaks))
        return entries

    def _recording_entries(self) -> list[tuple[str, Callable]]:
        """波形の録画・再生(ガイド3.19)。実機で確かめた挙動をなぞる。"""
        rec = rf":?{_mn('RECord')}"
        state = self.recording
        max_frames = 31744  # メモリ深さ 10k のときの実機の値

        def enable(token: str) -> None:
            value = self._on_off(token)
            if value and not state["enabled"]:
                state.update(recorded=0, current=0)  # 有効に戻すと録ったフレームは消える
            state["enabled"] = value

        def finish(recorded: int) -> None:
            # 実機は録り終える(止める)と取り込みが STOP になる
            state.update(recorded=recorded, current=recorded, running=False)
            self.acquisition = "STOP"

        def operate(token: str) -> None:
            if token.upper().startswith("RUN"):
                if not state["enabled"]:
                    self.error_queue.append(EXECUTE_ERROR)
                    return
                if self.recording_polls <= 0:
                    finish(state["frames"])
                else:
                    state.update(running=True, remaining=self.recording_polls, recorded=0)
            elif state["running"]:
                finish(max(1, state["frames"] // 2))  # 途中で止めると途中までが残る

        def operate_query() -> bytes:
            if state["running"]:
                state["remaining"] -= 1
                if state["remaining"] <= 0:
                    finish(state["frames"])
            return b"RUN" if state["running"] else b"STOP"

        def frames(token: str) -> None:
            value = self._int(token)
            if not 1 <= value <= max_frames:
                self.error_queue.append(OUT_OF_RANGE)
                return
            state["frames"] = value

        def interval(token: str) -> None:
            value = self._float(token)
            if not 1e-8 <= value <= 1.0:
                self.error_queue.append(OUT_OF_RANGE)
                return
            state["interval"] = value

        def current(token: str) -> None:
            value = self._int(token)
            if not 1 <= value <= state["recorded"]:
                self.error_queue.append(OUT_OF_RANGE)
                return
            state["current"] = value
            state["selected"] = True

        def stamp() -> bytes:
            # 実機の書式(`0.0000s` / `205.99ms` / `1.6474s`)。間隔は設定より約3%長い
            if not state["current"]:
                return b"0.0000s"
            seconds = (state["current"] - 1) * state["interval"] * 1.03
            return (f"{seconds * 1e3:.2f}ms" if 0 < seconds < 1 else f"{seconds:.4f}s").encode()

        w, wr = f"{rec}:{_mn('WRECord')}", f"{rec}:{_mn('WREPlay')}"
        return [
            (rf"{w}:{_mn('ENABle')}\?", lambda m: b"1" if state["enabled"] else b"0"),
            (rf"{w}:{_mn('ENABle')}\s+{_VALUE}", lambda m: enable(m.group(1))),
            (rf"{w}:{_mn('OPERate')}\?", lambda m: operate_query()),
            (rf"{w}:{_mn('OPERate')}\s+{_VALUE}", lambda m: operate(m.group(1))),
            (rf"{w}:{_mn('FRAMes')}:MAX", lambda m: state.update(frames=max_frames)),
            (rf"{w}:{_mn('FRAMes')}\?", lambda m: str(state["frames"]).encode()),
            (rf"{w}:{_mn('FRAMes')}\s+{_VALUE}", lambda m: frames(m.group(1))),
            (rf"{w}:FMAX\?", lambda m: str(max_frames).encode()),
            (rf"{w}:{_mn('FINTerval')}\?", lambda m: f"{state['interval']:.6E}".encode()),
            (rf"{w}:{_mn('PROMpt')}\?", lambda m: b"1" if state["prompt"] else b"0"),
            (rf"{w}:{_mn('PROMpt')}\s+{_VALUE}", lambda m: state.update(prompt=self._on_off(m.group(1)))),
            (rf"{w}:{_mn('FINTerval')}\s+{_VALUE}", lambda m: interval(m.group(1))),
            (rf"{wr}:FMAX\?", lambda m: str(state["recorded"]).encode()),
            (rf"{wr}:{_mn('FCURrent')}:{_mn('TIME')}\?", lambda m: stamp()),
            (rf"{wr}:{_mn('FCURrent')}\?", lambda m: str(state["current"]).encode()),
            (rf"{wr}:{_mn('FCURrent')}\s+{_VALUE}", lambda m: current(m.group(1))),
        ]

    def _la_entries(self) -> list[tuple[str, Callable]]:
        """ロジックアナライザ(ガイド3.13)。実機で確かめた連動をなぞる。"""
        la = rf":?{_mn('LA')}"
        digital = r"D(\d{1,2})"
        state = self.la

        def on(value: bool) -> bytes:
            return b"1" if value else b"0"

        def pod_write(n: int, token: str) -> None:
            value = self._on_off(token)
            state["pods"][n]["display"] = value
            for ch in range(8 * (n - 1), 8 * n):  # ポッドの8chが揃って切り替わる
                state["channels"][ch]["enabled"] = value

        def channel(m: re.Match) -> dict:
            n = int(m.group(1))
            if n >= 16:
                raise self._silent(OUT_OF_RANGE)
            return state["channels"][n]

        def size_write(token: str) -> None:
            value = self._enum(token, ("SMALl", "MEDium", "LARGe"))
            enabled = sum(1 for c in state["channels"].values() if c["enabled"])
            if value == "LARG" and enabled > 8:
                self.error_queue.append(OUT_OF_RANGE)  # 沈黙しない(実機実測)
                return
            state["size"] = value

        def active_write(m: re.Match) -> None:
            channel(m)  # D16 以上は値域外
            state["active"] = f"D{int(m.group(1))}"

        def label_write(m: re.Match) -> None:
            channel(m)["label"] = m.group(2)

        return [
            (rf"{la}:{_mn('ENABle')}\?", lambda m: on(state["enabled"])),
            (rf"{la}:{_mn('ENABle')}\s+{_VALUE}", lambda m: state.update(enabled=self._on_off(m.group(1)))),
            (rf"{la}:{_mn('ACTive')}\?", lambda m: state["active"].encode("ascii")),
            (rf"{la}:{_mn('ACTive')}\s+{digital}", active_write),
            (rf"{la}:{_mn('AUTosort')}\?", lambda m: state["autosort"].encode("ascii")),
            (rf"{la}:{_mn('AUTosort')}\s+(D0D15|D15D0)", lambda m: state.update(autosort=m.group(1).upper())),
            (rf"{la}:{_mn('SIZE')}\?", lambda m: state["size"].encode("ascii")),
            (rf"{la}:{_mn('SIZE')}\s+{_VALUE}", lambda m: size_write(m.group(1))),
            (rf"{la}:POD([12]):{_mn('DISPlay')}\?", lambda m: on(state["enabled"] and state["pods"][int(m.group(1))]["display"])),
            (rf"{la}:POD([12]):{_mn('DISPlay')}\s+{_VALUE}", lambda m: pod_write(int(m.group(1)), m.group(2))),
            (rf"{la}:POD([12]):{_mn('THReshold')}\?", lambda m: f"{state['pods'][int(m.group(1))]['threshold']:.6f}E0".encode("ascii")),
            (rf"{la}:POD([12]):{_mn('THReshold')}\s+{_VALUE}", lambda m: state["pods"][int(m.group(1))].update(threshold=self._float(m.group(2)))),
            (rf"{la}:{_mn('DIGital')}:{_mn('ENABle')}\?\s+{digital}", lambda m: on(state["enabled"] and channel(m)["enabled"])),
            (rf"{la}:{_mn('DIGital')}:{_mn('ENABle')}\s+{digital}\s*,\s*{_VALUE}", lambda m: channel(m).update(enabled=self._on_off(m.group(2)))),
            (rf"{la}:{_mn('DIGital')}:{_mn('LABel')}\?\s+{digital}", lambda m: channel(m)["label"].encode("ascii")),
            (rf"{la}:{_mn('DIGital')}:{_mn('LABel')}\s+{digital}\s*,\s*(\S+)", label_write),
        ]

    def _prop_entries(
        self, head: str, props: tuple[tuple[str, str, object, object], ...], state: dict
    ) -> list[tuple[str, Callable]]:
        """番号を持たないサブシステムの属性表を読み書き両方のパターンへ展開する。

        状態辞書は参照で束縛する(再代入しない限り生き続ける)。
        """
        entries: list[tuple[str, Callable]] = []
        for key, spec, kind, _default in props:
            path = ":".join(_mn_indexed(part) for part in spec.split(":"))
            entries.append(
                (
                    rf"{head}:{path}\?",
                    lambda m, s=state, k=key, t=kind: self._prop_query(s, k, t),
                )
            )
            entries.append(
                (
                    rf"{head}:{path}\s+{_VALUE}",
                    lambda m, s=state, k=key, t=kind: self._prop_write(
                        s, k, t, m.group(1)
                    ),
                )
            )
        return entries

    def _cursor_entries(self) -> list[tuple[str, Callable]]:
        """カーソルのディスパッチ表(`:CURSor:MODE` + MANual/TRACk サブツリー)。

        `:CURSor:XY:*` / `TUNit` / `VUNit` / `MEASure:INDicator` は未実装
        (M2スコープ外)。どのパターンにも一致せず実機同様に沈黙する。
        """
        cursor = rf":?{_mn('CURSor')}"
        entries: list[tuple[str, Callable]] = [
            (
                rf"{cursor}:{_mn('MODE')}\?",
                lambda m: str(self.cursor["mode"]).encode("ascii"),
            ),
            (
                rf"{cursor}:{_mn('MODE')}\s+{_VALUE}",
                lambda m: self._cursor_mode_write(m.group(1)),
            ),
        ]
        for subtree, spec, props in (
            ("manual", "MANual", _CURSOR_MANUAL_PROPS),
            ("track", "TRACk", _CURSOR_TRACK_PROPS),
        ):
            state = self.cursor[subtree]
            head = rf"{cursor}:{_mn(spec)}"
            entries += self._prop_entries(head, props, state)
            entries += [
                (
                    rf"{head}:{_mn(query)}\?",
                    lambda m, s=state, k=key: _nr3_single_digit_exponent(
                        float(s[k])
                    ).encode("ascii"),
                )
                for query, key in _CURSOR_READOUTS
            ]
            entries += [
                (
                    rf"{head}:{_mn('XDELta')}\?",
                    lambda m, s=state: self._cursor_delta(s, "cbx", "cax"),
                ),
                (
                    rf"{head}:{_mn('YDELta')}\?",
                    lambda m, s=state: self._cursor_delta(s, "cby", "cay"),
                ),
                (
                    rf"{head}:{_mn('IXDelta')}\?",
                    lambda m, s=state: self._cursor_inverse_delta(s),
                ),
            ]
        return entries

    def _meter_entries(self) -> list[tuple[str, Callable]]:
        """周波数カウンタ(3.7)と電圧計(3.10)のディスパッチ表。

        `:COUNter:VALue?` は存在しない(現在値は `:COUNter:CURRent?`)ため
        未実装のまま = 沈黙する。
        """
        counter = rf":?{_mn('COUNter')}"
        dvm = rf":?{_mn('DVM')}"
        entries = self._prop_entries(counter, _COUNTER_PROPS, self.counter)
        entries += self._prop_entries(dvm, _DVM_PROPS, self.dvm)
        entries += [
            (rf"{counter}:{_mn('CURRent')}\?", lambda m: self._counter_current()),
            # 引数なし・応答なしの動作コマンド(Totalize時のみ有効 — 機器側判定)
            (
                rf"{counter}:{_mn('TOTalize')}:{_mn('CLEar')}",
                lambda m: self._counter_clear(),
            ),
            (rf"{dvm}:{_mn('CURRent')}\?", lambda m: self._dvm_current()),
        ]
        return entries

    def _trigger_entries(self) -> list[tuple[str, Callable]]:
        """トリガ種別ごとのサブツリー(ガイド3.27.8-3.27.19)。

        表から機械生成する。手書きで足すと種別の数だけ線形に増えるため、
        バス側(`_BUS_PROTOCOL_PROPS`)と同じ方式にしている。

        表に無いサブツリーはどのパターンにも一致せず、実機同様に沈黙する。
        ビデオ(`:TRIGger:VIDeo`。issue #100)は表に載せ、行番号の丸め(規格の上限へ
        黙って丸める実機の挙動)だけ専用のハンドラで先に受ける。
        """
        trigger = rf":?{_mn('TRIGger')}"
        entries: list[tuple[str, Callable]] = []
        # ビデオ: 範囲外の行番号や規格の変更は、黙って規格の上限へ丸める(実機実測)
        video = self.trigger_subtrees["VIDeo"]

        def video_limit() -> int:
            standard = str(video["standard"])
            if standard.startswith("1080"):
                return 1125
            if standard.startswith("720"):
                return 750
            return 625 if standard in ("PALS", "576P") else 525

        def video_line(token: str) -> None:
            video["line"] = max(1, min(self._int(token), video_limit()))

        def video_standard(token: str) -> None:
            video["standard"] = self._enum(token, _TRIGGER_SUBTREE_PROPS["VIDeo"][4][2])
            video["line"] = min(int(video["line"]), video_limit())

        video_head = rf"{trigger}:{_mn('VIDeo')}"
        entries += [
            (rf"{video_head}:{_mn('LINE')}\s+{_VALUE}", lambda m: video_line(m.group(1))),
            (rf"{video_head}:{_mn('STANdard')}\s+{_VALUE}", lambda m: video_standard(m.group(1))),
        ]
        for name, props in _TRIGGER_SUBTREE_PROPS.items():
            head = rf"{trigger}:{_mn(name)}"
            entries += self._prop_entries(head, props, self.trigger_subtrees[name])
        return entries

    def _measure_setup_entries(self) -> list[tuple[str, Callable]]:
        """測定の前提設定と統計のディスパッチ表(ガイド3.17)。

        `:MEASure:TYPE` / `:CATegory` / `:AMSource` / `:INDicator` は画面の分類・
        表示のみでスコープ外のため未実装 = 沈黙(実機の未定義ヘッダと同じ扱い)。
        """
        measure = rf":?{_mn('MEASure')}"
        entries = self._prop_entries(measure, _MEASURE_SETUP_PROPS, self.measure_setup)
        stat = rf"{measure}:{_mn('STATistic')}"
        entries += [
            (
                rf"{measure}:{_mn('THReshold')}:{_mn('DEFault')}",
                lambda m: self._measure_threshold_default(),
            ),
            (rf"{stat}:{_mn('RESet')}", lambda m: self.statistic_items.clear()),
            (
                rf"{measure}:{_mn('HISTogram')}:{_mn('STATistics')}:{_mn('RESult')}\?",
                lambda m: _MEASURE_HISTOGRAM_RESULT.encode("ascii"),
            ),
            (
                rf"{stat}:{_mn('ITEM')}\?\s+(\w+)\s*,\s*(\w+)"
                rf"(?:\s*,\s*[^\s,]+)?(?:\s*,\s*[^\s,]+)?",
                self._statistic_item_query,
            ),
            (
                rf"{stat}:{_mn('ITEM')}\s+(\w+)"
                rf"(?:\s*,\s*[^\s,]+)?(?:\s*,\s*[^\s,]+)?",
                self._statistic_item_enable,
            ),
        ]
        return entries

    def _search_entries(self) -> list[tuple[str, Callable]]:
        """イベント検索(ガイド3.22)。`:EVENt` / `:NAVigate` は未実装 = 沈黙。"""
        search = rf":?{_mn('SEARch')}"
        entries = self._prop_entries(search, _SEARCH_PROPS, self.search)
        entries += self._prop_entries(rf"{search}:{_mn('EDGE')}", _SEARCH_EDGE_PROPS, self.search_edge)
        entries += self._prop_entries(rf"{search}:{_mn('PULSe')}", _SEARCH_PULSE_PROPS, self.search_pulse)
        entries += [
            (rf"{search}:{_mn('COUNt')}\?", lambda m: str(self._search_count()).encode("ascii")),
            (rf"{search}:{_mn('VALue')}\?\s+(\d+)", lambda m: self._search_value(int(m.group(1)))),
        ]
        return entries

    def _mask_entries(self) -> list[tuple[str, Callable]]:
        """マスク試験(ガイド3.15)。`:MASK:OUTPut:*` は未実装 = 沈黙。"""
        mask = rf":?{_mn('MASK')}"
        entries = self._prop_entries(mask, _MASK_PROPS, self.mask)
        for index, name in enumerate(("TOTal", "PASSed", "FAILed")):
            entries.append(
                (rf"{mask}:{_mn(name)}\?", lambda m, i=index: str(self.mask_counts[i]).encode("ascii"))
            )
        entries += [
            (rf"{mask}:{_mn('CREate')}", lambda m: self._mask_create()),
            (rf"{mask}:{_mn('RESet')}", lambda m: self._mask_reset()),
        ]
        return entries

    def _mask_create(self) -> None:
        """**実機実測**: 試験が無効だと -200(沈黙しない)。カウンタも0に戻る。"""
        if not self.mask["enabled"]:
            self.error_queue.append(EXECUTE_ERROR)
            return None
        return self._mask_reset()

    def _mask_reset(self) -> None:
        self.mask_counts = (0, 0, 0)

    def _search_count(self) -> int:
        return len(self.search_events) if self.search["enabled"] else 0

    def _search_value(self, index: int) -> bytes:
        """**実機実測**: 範囲外(0件時の 0 など)は `-200` を積んで沈黙する。"""
        if not 1 <= index <= self._search_count():
            raise self._silent(EXECUTE_ERROR)
        return f"{self.search_events[index - 1]:.6E}".encode("ascii")

    def _measure_threshold_default(self) -> None:
        """ガイド3.17.18: しきい値を既定へ戻す(パーセント既定 90/50/10)。"""
        self.measure_setup["threshold_max"] = 90.0
        self.measure_setup["threshold_mid"] = 50.0
        self.measure_setup["threshold_min"] = 10.0

    def _statistic_item_enable(self, match: re.Match[str]) -> None:
        item = match.group(1).strip().upper()
        if item not in _MEASURE_VALUES:
            raise self._silent(OUT_OF_RANGE)
        if item not in self.statistic_items:
            self.statistic_items.append(item)

    def _statistic_item_query(self, match: re.Match[str]) -> bytes:
        kind = match.group(1).strip().upper()
        item = match.group(2).strip().upper()
        factor = None
        for name, value in _STATISTIC_TYPE_FACTORS.items():
            if len(kind) >= 3 and name.startswith(kind):
                factor = value
                break
        base = _MEASURE_VALUES.get(item)
        if factor is None or base is None:
            raise self._silent(OUT_OF_RANGE)
        return _nr3(float(base) * factor).encode("ascii")

    def _histogram_entries(self) -> list[tuple[str, Callable]]:
        """ヒストグラムのディスパッチ表(`:HISTogram:SAVE:CSV` はスコープ外)。"""
        histogram = rf":?{_mn('HISTogram')}"
        entries = self._prop_entries(histogram, _HISTOGRAM_PROPS, self.histogram)
        entries += [
            (
                rf"{histogram}:{_mn('STATistics')}:{_mn('RESult')}\?",
                lambda m: self._histogram_result(),
            ),
            (rf"{histogram}:{_mn('RESet')}", lambda m: self._histogram_reset()),
        ]
        return entries

    def _reference_entries(self) -> list[tuple[str, Callable]]:
        """リファレンス波形のディスパッチ表(枠番号は**引数**で受ける)。

        `:REFerence:VSCale 3,0.5` / `:REFerence:VSCale? 3` の形。枠番号を省いた形
        (`:REFerence:VSCale?`)や範囲外の枠(`11`)はどのパターンにも一致せず、
        実機同様に沈黙する。`:REFerence:CURRent`(前面パネルの選択状態)はM3
        スコープ外のため未実装 = 沈黙。
        """
        reference = rf":?{_mn('REFerence')}"
        entries: list[tuple[str, Callable]] = []
        for key, spec, kind, _default in _REFERENCE_PROPS:
            path = ":".join(_mn(part) for part in spec.split(":"))
            entries.append(
                (
                    rf"{reference}:{path}\?\s+{_REF_SLOT}",
                    lambda m, k=key, t=kind: self._prop_query(
                        self.reference[int(m.group(1))], k, t
                    ),
                )
            )
            entries.append(
                (
                    rf"{reference}:{path}\s+{_REF_SLOT}\s*,\s*{_VALUE}",
                    lambda m, k=key, t=kind: self._prop_write(
                        self.reference[int(m.group(1))], k, t, m.group(2)
                    ),
                )
            )
        # 全枠共通のラベル表示(枠引数なし)は共通の属性表展開に載る
        entries += self._prop_entries(
            reference, _REFERENCE_GLOBAL_PROPS, self.reference_global
        )
        # 引数1つ・応答なしの書き込み専用命令(クエリ形は存在しない)
        entries += [
            (
                rf"{reference}:{_mn('SAVE')}\s+{_REF_SLOT}",
                lambda m: self._reference_save(int(m.group(1))),
            ),
            (
                rf"{reference}:{_mn('RESet')}\s+{_REF_SLOT}",
                lambda m: self._reference_reset(int(m.group(1))),
            ),
        ]
        return entries

    # -- 内部: ハンドラ ---------------------------------------------------

    def _system_error(self, match: re.Match[str]) -> bytes:
        error = self.error_queue.popleft() if self.error_queue else NO_ERROR
        return error.encode("ascii")

    def _option_status(self, match: re.Match[str]) -> bytes:
        installed = self.options.get(match.group(1).strip().upper())
        if installed is None:
            # 実機実測: リスト外トークン(例 AUTOA)でもSCPIサーバーが沈黙する
            raise self._silent(OUT_OF_RANGE)
        return b"1" if installed else b"0"

    def _channel_token(self, token: str) -> str:
        """`CHANnel2` / `chan2` → `CHAN2`(短形式)。"""
        match = re.fullmatch(_CHANNEL, token.strip(), re.IGNORECASE)
        if match is None:
            raise self._silent(OUT_OF_RANGE)
        return f"CHAN{match.group(1)}"

    def _waveform_source_token(self, token: str) -> str:
        """波形ソースは `{CHANnel1-4|MATH1-4}` を受理する(ガイド3.28.1)。

        トリガソースや測定ソースは MATH を取らないため、`_channel_token` 自体は
        広げない。
        """
        match = re.fullmatch(_MATH_SOURCE, token.strip(), re.IGNORECASE)
        if match is not None:
            return f"MATH{match.group(1)}"
        return self._channel_token(token)

    def _channel_query(self, key: str, number: int) -> bytes:
        state = self.channels[number]
        if key == "display":
            return b"1" if state["display"] else b"0"
        if key == "scale":
            # phase0で観測した指数1桁形式(既定 probe=10 では `1.000000E+1`)
            return _nr3_single_digit_exponent(state["scale"]).encode("ascii")
        if key in ("offset", "probe"):
            return _nr3(state[key]).encode("ascii")
        return str(state[key]).encode("ascii")

    def _channel_write(self, key: str, number: int, token: str) -> None:
        state = self.channels[number]
        if key == "display":
            value = _normalize(token, ("ON", "OFF"))
            if value is None:
                if token.strip() not in ("0", "1"):
                    raise self._silent(OUT_OF_RANGE)
                value = "ON" if token.strip() == "1" else "OFF"
            state["display"] = value == "ON"
        elif key == "scale":
            scale = self._float(token)
            state["scale"] = _snap_125(scale) if self.snap_to_125 else scale
        elif key in ("offset", "probe"):
            state[key] = self._float(token)
        elif key == "coupling":
            state["coupling"] = self._enum(token, _COUPLINGS)
        elif key == "bwlimit":
            state["bwlimit"] = self._enum(token, _BWLIMITS)
        elif key == "impedance":
            state["impedance"] = self._enum(token, _IMPEDANCES)
        return None

    def _preamble(self) -> bytes:
        """プリアンブルを組み立てる。yorigin は波形ソースのoffset依存。

        yorigin は「垂直リファレンス位置からのずれ」を生カウントで表した動的値で、
        `offset / yincrement` に等しい(実機実測: offset -0.064 V → yorigin -9.0)。
        生波形データ自体は offset を変えても変化しない。

        MATHソースでは垂直状態をMATHチャンネル側から取る(yincrement はアナログch
        と同じ定数のまま — FFTトレースのプリアンブル解釈は要実機検証)。
        """
        source = str(self.waveform["source"])
        if source.startswith("MATH"):
            offset = float(self.math[int(source.removeprefix("MATH"))]["offset"])
        else:
            offset = float(self.channels[int(source.removeprefix("CHAN"))]["offset"])
        yorigin = round(offset / YINCREMENT)
        return f"{PREAMBLE_HEAD},{yorigin},{YREFERENCE}".encode("ascii")

    def _timebase_scale_query(self, match: re.Match[str]) -> bytes:
        return _nr3(self.timebase["scale"]).encode("ascii")

    def _timebase_scale_write(self, match: re.Match[str]) -> None:
        scale = self._float(match.group(1))
        if self.snap_to_125:
            scale = _snap_125(scale)
        return self._set_timebase("scale", scale)

    def _timebase_mode_write(self, token: str) -> None:
        """**実機実測**: XY はエラーなしで無視(MAIN のまま)。ROLL は 50ms/div にする。"""
        mode = self._enum(token, ("MAIN", "XY", "ROLL"))
        if mode == "ROLL":
            self.timebase_mode = "ROLL"
            self.timebase["scale"] = 0.05
        elif mode == "MAIN":
            self.timebase_mode = "MAIN"
        return None

    def _set_timebase(self, key: str, value: float) -> None:
        self.timebase[key] = value
        return None

    def _set_trigger(self, key: str, value: object) -> None:
        self.trigger[key] = value
        return None

    def _set_waveform(self, key: str, value: object) -> None:
        self.waveform[key] = value
        return None

    def _now(self) -> datetime:
        return self.clock if self.clock is not None else datetime.now()

    def _set_clock(self, date: tuple | None = None, time: tuple | None = None) -> None:
        """`:SYSTem:DATE y,m,d` / `:TIME h,m,s`(ガイド3.24.4-5)。値は固定の時計として持つ。"""
        now = self._now()
        try:
            if date is not None:
                y, mo, d = (int(x) for x in date)
                now = now.replace(year=y, month=mo, day=d)
            if time is not None:
                h, mi, s = (int(x) for x in time)
                now = now.replace(hour=h, minute=mi, second=s)
        except ValueError:
            self.error_queue.append(OUT_OF_RANGE)
            return None
        self.clock = now.replace(microsecond=0)
        return None

    def _memory_depth_write(self, token: str) -> None:
        """**実機実測**: AUTO は実際の深さ(ここでは 20k)になる。表示ch数で決まる
        上限を超える値はエラーなしで丸める。一覧外は -222(沈黙しない)。"""
        text = token.strip().upper()
        if text == "AUTO":
            self.memory_depth = 20_000
            return None
        # ガイド3.3.2 の短縮表記(1k / 1M)も実機は受理する
        multiplier = {"K": 1_000, "M": 1_000_000}.get(text[-1:], 1)
        try:
            value = int(float(text[:-1] if multiplier != 1 else text) * multiplier)
        except ValueError:
            value = -1
        if value not in _MEMORY_DEPTHS:
            self.error_queue.append(OUT_OF_RANGE)
            return None
        self.memory_depth = min(value, self._memory_depth_limit())
        return None

    def _memory_depth_limit(self) -> int:
        """表示中のch数で決まる上限(ガイド3.3.2: 1ch 500M / 2ch 250M / 3-4ch 125M)。"""
        shown = sum(1 for state in self.channels.values() if state["display"])
        return {1: 500_000_000, 2: 250_000_000}.get(shown, 125_000_000)

    def _force_trigger(self) -> None:
        if self.acquisition == "SINGLE":
            self.acquisition = "STOP"

    def _set_acquisition(self, state: str) -> None:
        self.acquisition = state
        if state != "STOP":
            self.recording["selected"] = False  # 取り込みを再開したらライブ波形に戻る
        return None

    def _frame_payload(self) -> bytes:
        """`:WAVeform:DATA?` の中身。録ったフレームを選んでいれば、そのフレームの波形
        (フェイクではフレーム番号ぶん値をずらす。実機は選んだフレームを返す。V-1)。"""
        if not self.recording["selected"]:
            return self._waveform_payload
        shift = self.recording["current"]
        return bytes(min(255, b + shift) for b in self._waveform_payload)

    # -- 内部: デコードバス -----------------------------------------------

    def _bus(self, match: re.Match[str]) -> dict:
        return self.buses[int(match.group(1))]

    def _bus_set(self, match: re.Match[str], key: str, value: object) -> None:
        self._bus(match)[key] = value
        return None

    def _on_off(self, token: str) -> bool:
        value = _normalize(token, ("ON", "OFF"))
        if value is None:
            if token.strip() not in ("0", "1"):
                raise self._silent(OUT_OF_RANGE)
            value = "ON" if token.strip() == "1" else "OFF"
        return value == "ON"

    def _bus_event_write(self, match: re.Match[str]) -> None:
        """イベントテーブルはバスの表示がONでなければ有効化できない(ガイド)。"""
        enabled = self._on_off(match.group(2))
        bus = self._bus(match)
        if enabled and not bus["display"]:
            raise self._silent(OUT_OF_RANGE)
        bus["event"] = enabled
        return None

    def _threshold_type(self, token: str) -> str:
        value = _normalize(token, _THRESHOLD_TYPES)
        if value is None:
            raise self._silent(OUT_OF_RANGE)
        return value

    def _bus_data(self, match: re.Match[str]) -> bytes | None:
        """イベントテーブルをTMCブロックで返す。

        表示・イベントテーブルが無効なときの実機挙動は未確認(要実機検証)。
        ここでは空ペイロードを返す(ドライバは送信前に早期returnする)。
        """
        if self.bus_data_refused:
            # 実機実測(issue #92): RS232 で機器が何も返さず -200 を積むことがある
            self.error_queue.append(EXECUTE_ERROR)
            return None
        bus = self._bus(match)
        if not (bus["display"] and bus["event"]):
            return _block(b"")
        mode = bus["mode"]
        header, rows = _BUS_DATA_TABLES.get(mode, _BUS_DATA_DEFAULT)
        lines = [_BUS_DATA_TOKENS.get(mode, mode), header, *rows]
        return _block(("\n".join(lines) + "\n").encode("ascii"))

    def _bus_threshold_query(self, match: re.Match[str]) -> bytes:
        thresholds = self._bus(match)["thresholds"]
        # 実機実測: `:BUS1:THReshold? TX` → `0.000000`(NR3ではなく小数6桁)
        return f"{thresholds[self._threshold_type(match.group(2))]:.6f}".encode("ascii")

    def _bus_threshold_write(self, match: re.Match[str]) -> None:
        value = self._float(match.group(2))
        self._bus(match)["thresholds"][self._threshold_type(match.group(3))] = value
        return None

    def _bus_prop_query(
        self, match: re.Match[str], protocol: str, key: str, kind: object
    ) -> bytes:
        value = self._bus(match)[protocol][key]
        if kind == "bool":
            return b"1" if value else b"0"
        if kind == "float":
            return _nr3(float(value)).encode("ascii")
        return str(value).encode("ascii")

    def _bus_prop_write(
        self, match: re.Match[str], protocol: str, key: str, kind: object, token: str
    ) -> None:
        if protocol == "PARallel" and key in _PARALLEL_USER_ONLY:
            if self._bus_parallel_user(match) is None:
                return None
        if kind == "bool":
            value: object = self._on_off(token)
        elif kind == "int":
            value = self._int(token)
        elif kind == "float":
            value = self._float(token)
        elif kind == "src":
            value = self._enum(token, _SOURCES)
        else:
            value = self._enum(token, kind)  # 列挙(仕様タプル)
        self._bus(match)[protocol][key] = value
        return None

    def _bus_parallel_user(self, match: re.Match[str]) -> dict | None:
        """データソースが USER のときだけパラレル状態を返す。

        実機実測(firmware 00.01.00、mho98-phase4.md 5章): USER 以外では
        `:WIDTh` / `:BITX` / `:SOURce` の書き込みが `-200,"Command execute failed"`
        で拒否される。**沈黙はせず**エラーキューに積むだけなので、ここでも
        `SilentTimeout` は投げずに値を据え置く。
        """
        parallel = self._bus(match)["PARallel"]
        if parallel["bus"] != "USER":
            self.error_queue.append(EXECUTE_ERROR)
            return None
        return parallel

    def _bus_parallel_source_query(self, match: re.Match[str]) -> bytes:
        """選択中ビットのソースを返す(問い合わせはUSER以外でも拒否しない)。

        書き込みと違い、問い合わせが拒否されるかは実機未確認。`:WIDTh?` は
        USER 以外でも問題なく返るのが実測なので、ここでも拒否しない。
        既定値はガイドの "Related to the selected bit" を「ビット i → D i」と
        解釈した(要実機検証)。
        """
        parallel = self._bus(match)["PARallel"]
        bit = parallel["bitx"]
        return str(parallel["sources"].get(bit, f"D{bit}")).encode("ascii")

    def _bus_parallel_source_write(self, match: re.Match[str]) -> None:
        parallel = self._bus_parallel_user(match)
        if parallel is not None:
            parallel["sources"][parallel["bitx"]] = self._enum(
                match.group(2), _PARALLEL_BIT_SOURCES
            )
        return None

    # -- 内部: 信号発生 ---------------------------------------------------

    def _afg(self, match: re.Match[str]) -> dict:
        return self.afg[int(match.group(1))]

    def _afg_query(self, match: re.Match[str], key: str, kind: object) -> bytes:
        value = self._afg(match)[key]
        if kind == "bool":
            return b"1" if value else b"0"
        if kind == "nr3":
            return _nr3_single_digit_exponent(float(value)).encode("ascii")
        if kind == "dec6":
            return f"{float(value):.6f}".encode("ascii")
        return _AFG_RESPONSE_FORMS.get(str(value), str(value)).encode("ascii")

    def _afg_write(
        self, match: re.Match[str], key: str, kind: object, token: str
    ) -> None:
        if kind == "bool":
            value: object = self._on_off(token)
        elif kind in ("nr3", "dec6"):
            value = self._float(token)
        else:
            value = self._enum(token, kind)  # 列挙(仕様タプル)
        self._afg(match)[key] = value
        return None

    def _afg_mod_state_write(self, match: re.Match[str]) -> None:
        self._afg(match)["mod_state"] = self._on_off(match.group(2))
        return None

    def _afg_mod_type_write(self, match: re.Match[str]) -> None:
        self._afg(match)["mod_type"] = self._enum(match.group(2), _AFG_MOD_TYPES)
        return None

    def _afg_mod_set(
        self, match: re.Match[str], mod_type: str, key: str, value: object
    ) -> None:
        # 実機quirk(2026-08-27実測): MOD:STATe OFF中のパラメータ書き込みは
        # エラーなしで無視される(表示OFFチャンネルへの書き込み無視と同族)
        if not self._afg(match)["mod_state"]:
            return None
        self._afg(match)[mod_type][key] = value
        return None

    def _afg_arb_write(self, match: re.Match[str]) -> None:
        """ARBファイルパスを裸文字列のまま保存する(引用符無し・往復のみ)。"""
        self._afg(match)["arb_path"] = match.group(2)
        return None

    # -- 内部: MATH演算 ---------------------------------------------------

    def _math(self, match: re.Match[str]) -> dict:
        return self.math[int(match.group(1))]

    def _math_query(self, match: re.Match[str], key: str, kind: object) -> bytes:
        return self._prop_query(self._math(match), key, kind)

    def _math_write(
        self, match: re.Match[str], key: str, kind: object, token: str
    ) -> None:
        return self._prop_write(self._math(match), key, kind, token)

    def _math_peaks(self, match: re.Match[str]) -> bytes:
        """ピーク探索結果テーブル(ガイド3.16.30 / 実機実測の書式)。

        実機MHO98(fw 00.01.00)は行を改行で区切り、**末尾に終端の空行を1本**
        足して返す。探索が無効なときは空行1本だけ(行ゼロ)。
        """
        if not self._math(match)["fft_search"]:
            return b"\n"
        return ("\n".join(_MATH_FFT_PEAKS) + "\n\n").encode("ascii")

    # -- 内部: 属性表の共通ハンドラ ---------------------------------------

    def _prop_query(self, state: dict, key: str, kind: object) -> bytes:
        value = state[key]
        if kind == "bool":
            return b"1" if value else b"0"
        if kind == "nr3":
            return _nr3_single_digit_exponent(float(value)).encode("ascii")
        return str(value).encode("ascii")

    def _prop_write(self, state: dict, key: str, kind: object, token: str) -> None:
        if kind == "bool":
            value: object = self._on_off(token)
        elif kind == "nr3":
            value = self._float(token)
        elif kind == "int":
            value = self._int(token)
        elif kind == "str":  # 文字列属性(:REFerence:LABel:CONTent)は素通し
            value = token
        elif kind == "csv":
            # ch別のカンマ区切り(:TRIGger:PATTern:PATTern / :DURation:TYPE)。
            # **実機は書いた分だけ先頭を差し替え、残りは保持する**
            parts = [p.strip().upper() for p in token.split(",") if p.strip()]
            current = str(state[key]).split(",")
            value = ",".join(parts + current[len(parts):])
        elif kind == "bitmask":
            # :TRIGger:LIN:DATA は整数で書き、2進マスクで読み戻る(実機実測)
            value = format(self._int(token), "08b")
        elif isinstance(kind, tuple) and kind[0] == "pow2":
            _, low, high = kind
            value = self._int(token)
            if not low <= value <= high or value & (value - 1):
                self.error_queue.append(EXECUTE_ERROR)  # 沈黙しない(実機実測)
                return None
        elif isinstance(kind, tuple) and kind[0] == "hres":
            if state["mode"] != "HRES":
                self.error_queue.append(EXECUTE_ERROR)  # 沈黙しない(実機実測)
                return None
            value = self._enum(token, kind[1])
        elif isinstance(kind, tuple) and kind[0] == "int":
            _, low, high = kind
            value = self._int(token)
            if not low <= value <= high:  # 値域外は -222(実機同様、値は変わらない)
                raise self._silent(OUT_OF_RANGE)
        else:
            value = self._enum(token, kind)  # 列挙(仕様タプル)
        state[key] = value
        return None

    def _bode_write(self, key: str, kind: object, token: str) -> None:
        """ボード線図の書き込み。実機実測: 入力と出力が同じchになる書き込みは -222、
        開始は終了の1/10へ・終了は開始の10倍へエラーなしで丸める。掃引中の曲線の
        切り替えは拒否する(ガイド3.5.10-11。エラー番号は未確認)。"""
        state = self.bode
        before = dict(state)
        self._prop_write(state, key, kind, token)
        if key in ("gain", "phase") and before["running"]:
            state.update(before)
            self.error_queue.append(EXECUTE_ERROR)
        elif state["ref_in"] == state["ref_out"]:
            state.update(before)
            self.error_queue.append(OUT_OF_RANGE)
        elif key == "start":
            state["start"] = min(state["start"], state["stop"] / 10)
        elif key == "stop":
            state["stop"] = max(state["stop"], state["start"] * 10)
        return None

    # -- 内部: カーソル ---------------------------------------------------

    def _cursor_mode_write(self, token: str) -> None:
        self.cursor["mode"] = self._enum(token, _CURSOR_MODES)
        return None

    def _cursor_delta(self, state: dict, high: str, low: str) -> bytes:
        return _nr3_single_digit_exponent(
            float(state[high]) - float(state[low])
        ).encode("ascii")

    def _cursor_inverse_delta(self, state: dict) -> bytes:
        """1/ΔX。ΔX=0 では測定不能の番兵値を返す(実機の挙動は要検証)。"""
        delta = float(state["cbx"]) - float(state["cax"])
        value = INVALID_VALUE if delta == 0 else 1.0 / delta
        return _nr3_single_digit_exponent(value).encode("ascii")

    # -- 内部: 周波数カウンタ・ヒストグラム -------------------------------

    def _dvm_current(self) -> bytes:
        """M2実機実測: 電圧計が無効なら**空応答**(数値ではない)。

        `:COUNter:CURRent?` は無効でも数値を返す(実機は `0`)ので、この癖は
        電圧計だけのもの。空応答は「値が無い」であって機器故障ではない。
        """
        if not self.dvm["enable"]:
            return b""
        return _nr3_single_digit_exponent(
            _DVM_VALUES[str(self.dvm["mode"])]
        ).encode("ascii")

    def _counter_current(self) -> bytes:
        mode = str(self.counter["mode"])
        value = _COUNTER_VALUES.get(mode, float(self.counter["total"]))
        return _nr3_single_digit_exponent(value).encode("ascii")

    def _counter_clear(self) -> None:
        self.counter["total"] = 0.0
        return None

    def _histogram_result(self) -> bytes:
        """統計表(M2実機実測の `[Label:Value, ...]` を1行で返す)。

        FFTピーク表と違い**終端の空行は無い**(改行1本で終わる)。`query_lines`
        で読もうとすると実機は空行待ちで固まるため、ここも空行を付けない。

        M2実機実測: ヒストグラムが無効だと `[]` を返し、**同時に
        `-200,"Command execute failed"` をエラーキューへ積む**。沈黙しないので
        呼び出し側は気付けず、汚染は次の書き込みの `:SYSTem:ERRor?` に化けて出る。
        """
        if not self.histogram["enable"]:
            self.error_queue.append(EXECUTE_ERROR)
            return b"[]\n"
        entries = ", ".join(
            "{}:{}".format(
                label,
                value.format(
                    hits=self.histogram["hits"], peak=self.histogram["peak_hits"]
                ),
            )
            for label, value in _HISTOGRAM_RESULT_ITEMS
        )
        return f"[{entries}]\n".encode("ascii")

    # -- 内部: リファレンス波形 -------------------------------------------

    def _reference_save(self, ref: int) -> None:
        """指定枠へ現在の波形を保存する(**不可逆**。元の内容は戻せない)。"""
        self.reference[ref]["saved"] = True
        return None

    def _reference_reset(self, ref: int) -> None:
        """垂直スケールと位置だけを既定へ戻す(色・ラベル・ソースは残る)。

        **実機は保存済み波形の無い枠では何も戻さなかった**(実測: `VSCale 1,0.5`
        / `VOFFset 1,0.2` を書いてから `:RESet 1` を送ってもエラーは出ず、値も
        既定の 5.000000E-2 / 0.000000 に戻らなかった。その枠は一度も
        `:REFerence:SAVE` していない)。保存の有無が条件なのか別の条件なのかは
        1件の観測からは決められないため、**この無反応はフェイクでは模さない**。
        規則が判明するまでフェイクは常に既定へ戻す側に倒しておく。
        """
        defaults = {key: default for key, _, _, default in _REFERENCE_PROPS}
        for key in _REFERENCE_RESET_KEYS:
            self.reference[ref][key] = defaults[key]
        return None

    def _histogram_reset(self) -> None:
        self.histogram["hits"] = 0
        self.histogram["peak_hits"] = 0
        return None

    def _measure_item(self, match: re.Match[str]) -> bytes:
        item = match.group(1).strip().upper()
        self._channel_token(match.group(2))
        # 遅延・位相は第2ソースを取る(ガイド3.17.2 の <item>[,<src>[,<src>]])
        if match.group(3) is not None:
            self._channel_token(match.group(3))
        value = _MEASURE_VALUES.get(item)
        if value is None:
            # phase0実測: VAVerage は受理されず -222 が積まれる
            raise self._silent(OUT_OF_RANGE)
        # 実機仕様: クエリ形でも項目がResultビューへ追加される(issue #16)
        self.measurement_items.append(item)
        return value.encode("ascii")

    def _measure_delete(self, match: re.Match[str]) -> None:
        self.measurement_items.clear()
        return None
