
"""Simulator DAS: behaves like a real logger.

- samples each analyser every poll (internal, not exposed)
- publishes one 1-minute value per channel at each minute boundary
- publishes one 15-minute value per channel at each block boundary,
  computed from its own 1-minute values with the state's block rule
Only the 1-minute and 15-minute values are exposed over Modbus."""
from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional

from common import register_map as rm
from common.config import STATUS_FAULT, STATUS_VALID, PlantConfig
from common.state_rules import StateRules
from das_simulator.simulator import RawSample

log = logging.getLogger("das")


@dataclass
class _Sample:
    value: Optional[float]
    status: str


class DasEngine:
    def __init__(self, plant: PlantConfig, rules: StateRules, write: Callable[[int, list], None]):
        self.plant = plant
        self.rules = rules
        self.channels = plant.channels
        self._write = write

        self.samples = {ch.index: [] for ch in self.channels}        # poll samples in the current minute
        self.minute_hist = {ch.index: [] for ch in self.channels}    # 1-min values in the current block
        self.current_minute: Optional[datetime] = None
        self.minute_seq = 0
        self.heartbeat = 0

        self.o2_channel = {}   # station ID -> channel index of its O2 analyser
        for ch in self.channels:
            if ch.param.name == "O2" and ch.station.monitoring_type == "STACK":
                self.o2_channel[ch.station.station_id] = ch.index

        self._write(rm.CHANNEL_COUNT_REG, [len(self.channels)])
        for ch in self.channels:
            text = ch.param.unit[:rm.UNIT_CHARS].ljust(rm.UNIT_CHARS)
            self._write_text(rm.unit_addr(ch.index), text)
            # Nothing published yet: faulty, no value, no start time
            self._publish(ch, rm.MIN_VAL, rm.MIN_STATUS, rm.MIN_TS, None, STATUS_FAULT, None)
            self._publish(ch, rm.BLK_VAL, rm.BLK_STATUS, rm.BLK_TS, None, STATUS_FAULT, None)

    # ---- called every poll ---------------------------------------------------

    def process_poll(self, raw: dict, now: datetime) -> None:
        self.heartbeat = (self.heartbeat + 1) & 0xFFFF
        self._write(rm.HEARTBEAT_REG, [self.heartbeat])

        minute = now.replace(second=0, microsecond=0)
        if self.current_minute is None:
            self.current_minute = minute
        if minute > self.current_minute:
            self._close_minute(self.current_minute)
            self.current_minute = minute

        for ch in self.channels:
            self.samples[ch.index].append(self._condition(ch, raw[ch.index], raw))

    def _condition(self, ch, s: RawSample, raw: dict) -> _Sample:
        if s.value is None or s.hint == STATUS_FAULT:
            return _Sample(None, STATUS_FAULT)
        if s.hint != STATUS_VALID:
            return _Sample(s.value, s.hint)

        value = s.value
        if ch.param.o2_correct and ch.station.ref_o2 is not None:
            o2_idx = self.o2_channel.get(ch.station.station_id)
            o2 = raw[o2_idx] if o2_idx is not None else None
            if (o2 is None or o2.value is None or o2.hint != STATUS_VALID
                    or o2.value >= self.rules.o2_fault_limit):
                return _Sample(None, STATUS_FAULT)
            value = value * (21.0 - ch.station.ref_o2) / (21.0 - o2.value)
        return _Sample(value, STATUS_VALID)

    # ---- 1-minute values -------------------------------------------------------

    def _minute_average(self, samples: list) -> _Sample:
        if not samples:
            return _Sample(None, STATUS_FAULT)
        valid = [s.value for s in samples if s.status == STATUS_VALID and s.value is not None]
        if len(valid) / len(samples) >= self.rules.minute_min_valid_fraction:
            return _Sample(sum(valid) / len(valid), STATUS_VALID)
        counts = Counter(s.status for s in samples if s.status != STATUS_VALID)
        status = counts.most_common(1)[0][0] if counts else STATUS_FAULT
        return _Sample(None, status)

    def _close_minute(self, minute_ts: datetime) -> None:
        for ch in self.channels:
            avg = self._minute_average(self.samples[ch.index])
            self.samples[ch.index] = []
            self._publish(ch, rm.MIN_VAL, rm.MIN_STATUS, rm.MIN_TS, avg.value, avg.status, minute_ts)
            self.minute_hist[ch.index].append(avg)

        self.minute_seq = (self.minute_seq + 1) & 0xFFFF
        self._write(rm.MINUTE_SEQ_REG, [self.minute_seq])
        log.info("1-min values published: %s", minute_ts.strftime("%H:%M"))

        # Last minute of a block: publish the 15-minute values
        if (minute_ts.minute + 1) % self.rules.block_minutes == 0:
            block_start = minute_ts - timedelta(minutes=self.rules.block_minutes - 1)
            for ch in self.channels:
                blk = self._block_average(self.minute_hist[ch.index])
                self.minute_hist[ch.index] = []
                self._publish(ch, rm.BLK_VAL, rm.BLK_STATUS, rm.BLK_TS, blk.value, blk.status, block_start)
            log.info("15-min values published: block starting %s", block_start.strftime("%H:%M"))

    # ---- 15-minute values --------------------------------------------------------

    def _block_average(self, hist: list) -> _Sample:
        valid = [s.value for s in hist if s.status == STATUS_VALID and s.value is not None]
        if len(valid) >= self.rules.block_min_valid_count:
            return _Sample(sum(valid) / len(valid), STATUS_VALID)
        counts = Counter(s.status for s in hist if s.status != STATUS_VALID)
        status = counts.most_common(1)[0][0] if counts else STATUS_FAULT
        return _Sample(None, status)

    # ---- register publishing ---------------------------------------------------

    def _publish(self, ch, val_off: int, status_off: int, ts_off: int,
                 value: Optional[float], status: str, start: Optional[datetime]) -> None:
        base = rm.ch_base(ch.index)
        hi, lo = rm.float_to_regs(value)
        self._write(base + val_off, [hi, lo])
        self._write(base + status_off, [rm.STATUS_TO_CODE[status]])
        t = int(start.timestamp()) if start is not None else 0
        self._write(base + ts_off, list(rm.uint32_to_regs(t)))

    def _write_text(self, addr: int, text: str) -> None:
        data = text.encode("ascii")
        if len(data) % 2:
            data += b" "
        regs = [(data[i] << 8) | data[i + 1] for i in range(0, len(data), 2)]
        self._write(addr, regs)