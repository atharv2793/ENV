"""Industry and process metadata, published next to the 1-minute and 15-minute values.

Registers (ASCII, two characters per register, high byte first):
  8000            industry name       32 registers (64 characters)
  8100 + 60*i     per channel i:
    +0            station ID          10 registers (20 characters)
    +10           process name        40 registers (80 characters)
    +50           station type         4 registers  (8 characters)

Text longer than its field is cut off. Shorter text is padded with spaces.
"""
from typing import Callable, Iterable

INDUSTRY_BASE = 8000
INDUSTRY_REGS = 32

CH_META_BASE = 8100
CH_META_STRIDE = 60
STATION_OFF, STATION_REGS = 0, 10
PROCESS_OFF, PROCESS_REGS = 10, 40
TYPE_OFF, TYPE_REGS = 50, 4

SPARE = 100


def ch_meta_base(index: int) -> int:
    return CH_META_BASE + index * CH_META_STRIDE


def total_register_count(n_channels: int) -> int:
    return CH_META_BASE + n_channels * CH_META_STRIDE + SPARE


def text_to_regs(text: str, n_regs: int) -> list:
    data = text.encode("ascii", errors="replace")[: n_regs * 2].ljust(n_regs * 2, b" ")
    return [(data[i] << 8) | data[i + 1] for i in range(0, len(data), 2)]


def regs_to_text(regs: Iterable[int]) -> str:
    raw = b"".join(int(r).to_bytes(2, "big") for r in regs)
    return raw.decode("ascii", errors="replace").strip()


def write_metadata(write: Callable[[int, list], None], industry_name: str, channels: list) -> None:
    """channels: list of (channel index, station ID, station type, process name)."""
    write(INDUSTRY_BASE, text_to_regs(industry_name, INDUSTRY_REGS))
    for index, station, stype, process in channels:
        base = ch_meta_base(index)
        write(base + STATION_OFF, text_to_regs(station, STATION_REGS))
        write(base + PROCESS_OFF, text_to_regs(process, PROCESS_REGS))
        write(base + TYPE_OFF, text_to_regs(stype, TYPE_REGS))