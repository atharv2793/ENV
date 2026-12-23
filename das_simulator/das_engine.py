
"""Simulator DAS: behaves like a real logger.

- samples each analyser every poll (internal, not exposed)
- publishes one 1-minute value per channel at each minute boundary
- publishes one 15-minute value per channel at each block boundary,
  computed from its own 1-minute values with the state's block rule
Only the 1-minute and 15-minute values are exposed over Modbus (default mode).
Other modes (common/register_map.py): instant, period_15m, period_1h, period_n (averages
every N minutes, valid with 75 % of their minutes, in the 15-minute registers); status as
codes or bits.
The averaging rules are shared with the collector (common/averaging.py).

If minutes are skipped (the computer slept, the process paused) and the next minute is
in a later block, the unfinished block is published under its own start with the minutes
it has, and the next block starts empty: minutes are never carried into another block."""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional

from common import register_map as rm
from common.averaging import block_average, hour_average, minute_average
from common.config import STATUS_FAULT, STATUS_VALID, PlantConfig
from common.state_rules import StateRules
from das_simulator.simulator import RawSample

log = logging.getLogger("das")


@dataclass
class _Sample:
    value: Optional[float]
    status: str


MODES = ("das_averages", "instant", "period_15m", "period_1h", "period_n")


class DasEngine:
    def __init__(self, plant: PlantConfig, rules: StateRules, write: Callable[[int, list], None],
                 mode: str = "das_averages", status_encoding: str = "code",
                 period_minutes: int = 0):
        if mode not in MODES:
            raise ValueError(f"das mode must be one of {MODES}, got {mode!r}")
        if mode == "period_n" and (period_minutes <= 0 or 60 % period_minutes):
            raise ValueError(f"period_n needs period_minutes that divides 60, got {period_minutes!r}")
        self.period_minutes = int(period_minutes) if mode == "period_n" else 0
        self.period_hist = {ch.index: [] for ch in plant.channels}   # period_n: minutes this period
        self.hist_period: Optional[datetime] = None
        if status_encoding not in ("code", "bits"):
            raise ValueError(f"status encoding must be code or bits, got {status_encoding!r}")
        self.plant = plant
        self.rules = rules
        self.mode = mode
        self.status_encoding = status_encoding
        self.block_hist = {ch.index: [] for ch in plant.channels}   # period_1h: blocks this hour
        self.hist_hour: Optional[datetime] = None
        self.channels = plant.channels
        self._write = write

        self.samples = {ch.index: [] for ch in self.channels}        # poll samples in the current minute
        self.minute_hist = {ch.index: [] for ch in self.channels}    # 1-min values in the current block
        self.hist_block: Optional[datetime] = None                    # start of the block minute_hist is for
        self.current_minute: Optional[datetime] = None
        self.minute_seq = 0
        self.heartbeat = 0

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
            sample = self._condition(raw[ch.index])
            self.samples[ch.index].append(sample)
            if self.mode == "instant":
                self._publish(ch, rm.MIN_VAL, rm.MIN_STATUS, rm.MIN_TS, sample.value,
                              sample.status, None)

    @staticmethod
    def _condition(s: RawSample) -> _Sample:
        """The analyser value as it is (no O2 correction: the DAS passes values on)."""
        if s.value is None or s.hint == STATUS_FAULT:
            return _Sample(None, STATUS_FAULT)
        if s.hint != STATUS_VALID:
            return _Sample(s.value, s.hint)
        return _Sample(s.value, STATUS_VALID)

    # ---- 1-minute values -------------------------------------------------------

    def _minute_average(self, samples: list) -> _Sample:
        value, status = minute_average([(s.value, s.status) for s in samples],
                                       self.rules.minute_min_valid_fraction)
        return _Sample(value, status)

    def _block_of(self, minute_ts: datetime) -> datetime:
        size = self.rules.block_minutes
        return minute_ts.replace(minute=(minute_ts.minute // size) * size, second=0, microsecond=0)

    def _publish_blocks(self, block_start: datetime) -> None:
        hour = block_start.replace(minute=0)
        if self.mode == "period_1h" and self.hist_hour is not None and self.hist_hour != hour:
            self._publish_hours(self.hist_hour)        # blocks were skipped into a later hour
        for ch in self.channels:
            blk = self._block_average(self.minute_hist[ch.index])
            self.minute_hist[ch.index] = []
            if self.mode in ("das_averages", "period_15m"):
                self._publish(ch, rm.BLK_VAL, rm.BLK_STATUS, rm.BLK_TS, blk.value, blk.status,
                              block_start)
            elif self.mode == "period_1h":
                self.block_hist[ch.index].append((blk.value, blk.status))
        self.hist_block = None
        if self.mode == "period_1h":
            self.hist_hour = hour
            if (block_start.minute + self.rules.block_minutes) % 60 == 0:
                self._publish_hours(hour)

    def _publish_hours(self, hour_start: datetime) -> None:
        """period_1h: the hour's value (3 of 4 blocks) in the 15-minute registers."""
        for ch in self.channels:
            value, status, _ = hour_average(self.block_hist[ch.index],
                                            self.rules.hour_min_valid_blocks)
            self.block_hist[ch.index] = []
            self._publish(ch, rm.BLK_VAL, rm.BLK_STATUS, rm.BLK_TS, value, status, hour_start)
        self.hist_hour = None
        log.info("1-hour values published: hour starting %s", hour_start.strftime("%H:%M"))

    def _close_minute(self, minute_ts: datetime) -> None:
        block = self._block_of(minute_ts)
        if self.hist_block is not None and self.hist_block != block:
            # Minutes were skipped into a later block: close the unfinished one first.
            unfinished = self.hist_block
            self._publish_blocks(unfinished)
            log.warning("15-min values published early: block starting %s was unfinished",
                        unfinished.strftime("%H:%M"))
        self.hist_block = block
        for ch in self.channels:
            avg = self._minute_average(self.samples[ch.index])
            self.samples[ch.index] = []
            if self.mode == "das_averages":
                self._publish(ch, rm.MIN_VAL, rm.MIN_STATUS, rm.MIN_TS, avg.value, avg.status,
                              minute_ts)
            self.minute_hist[ch.index].append(avg)
            if self.period_minutes:
                self.period_hist[ch.index].append(avg)
        if self.period_minutes:
            self._period_minute_done(minute_ts)

        self.minute_seq = (self.minute_seq + 1) & 0xFFFF
        self._write(rm.MINUTE_SEQ_REG, [self.minute_seq])
        log.info("1-min values published: %s", minute_ts.strftime("%H:%M"))

        # Last minute of a block: publish the 15-minute values
        if (minute_ts.minute + 1) % self.rules.block_minutes == 0:
            block_start = minute_ts - timedelta(minutes=self.rules.block_minutes - 1)
            self._publish_blocks(block_start)
            log.info("15-min values published: block starting %s", block_start.strftime("%H:%M"))

    # ---- period_n: averages every N minutes -------------------------------------

    def _period_of(self, minute_ts: datetime) -> datetime:
        n = self.period_minutes
        day = minute_ts.replace(hour=0, minute=0, second=0, microsecond=0)
        elapsed = (minute_ts.hour * 60 + minute_ts.minute) // n * n
        return day + timedelta(minutes=elapsed)

    def _period_minute_done(self, minute_ts: datetime) -> None:
        """After a minute is added: publish the period when it was its last minute. A period
        left unfinished by skipped minutes is published under its own start, then reset."""
        n = self.period_minutes
        start = self._period_of(minute_ts)
        if self.hist_period is not None and self.hist_period != start:
            for ch in self.channels:           # the last minute belongs to the new period
                last = self.period_hist[ch.index].pop()
                self._publish_period(ch, self.hist_period)
                self.period_hist[ch.index] = [last]
            log.warning("%d-min values published early: period starting %s was unfinished",
                        n, self.hist_period.strftime("%H:%M"))
        self.hist_period = start
        if (minute_ts.hour * 60 + minute_ts.minute + 1) % n == 0:
            for ch in self.channels:
                self._publish_period(ch, start)
                self.period_hist[ch.index] = []
            self.hist_period = None
            log.info("%d-min values published: period starting %s", n, start.strftime("%H:%M"))

    def _publish_period(self, ch, start: datetime) -> None:
        need = math.ceil(round(self.rules.block_min_valid_fraction * self.period_minutes, 9))
        value, status = block_average([(s.value, s.status) for s in self.period_hist[ch.index]], need)
        self._publish(ch, rm.BLK_VAL, rm.BLK_STATUS, rm.BLK_TS, value, status, start)

    # ---- 15-minute values --------------------------------------------------------

    def _block_average(self, hist: list) -> _Sample:
        value, status = block_average([(s.value, s.status) for s in hist],
                                      self.rules.block_min_valid_count)
        return _Sample(value, status)

    # ---- register publishing ---------------------------------------------------

    def _publish(self, ch, val_off: int, status_off: int, ts_off: int,
                 value: Optional[float], status: str, start: Optional[datetime]) -> None:
        base = rm.ch_base(ch.index)
        hi, lo = rm.float_to_regs(value)
        self._write(base + val_off, [hi, lo])
        self._write(base + status_off, [rm.status_word(status, self.status_encoding)])
        t = int(start.timestamp()) if start is not None else 0
        self._write(base + ts_off, list(rm.uint32_to_regs(t)))

    def _write_text(self, addr: int, text: str) -> None:
        data = text.encode("ascii")
        if len(data) % 2:
            data += b" "
        regs = [(data[i] << 8) | data[i + 1] for i in range(0, len(data), 2)]
        self._write(addr, regs)