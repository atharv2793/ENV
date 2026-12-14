# """DAS behaviour: O2 normalisation, status handling, 1-minute averages and register publishing."""
# from __future__ import annotations

# import logging
# from collections import Counter
# from dataclasses import dataclass
# from datetime import datetime
# from typing import Callable, Optional

# from common import register_map as rm
# from common.config import (
#     PlantConfig,
#     STATUS_FAULT,
#     STATUS_VALID,
# )
# from common.record_format import format_record
# from das_simulator.simulator import RawSample

# log = logging.getLogger("das")


# @dataclass
# class _Sample:
#     value: Optional[float]
#     status: str


# class DasEngine:
#     def __init__(self, plant: PlantConfig, write: Callable[[int, list], None]):
#         self.plant = plant
#         self.channels = plant.channels
#         self.validity = plant.validity
#         self._write = write

#         self.buffers = {ch.index: [] for ch in self.channels}
#         self.current_minute: Optional[datetime] = None
#         self.batch_seq = 0
#         self.record_seq = 14528
#         self.heartbeat = 0

#         # Station ID -> channel index of that stack's O2 analyser
#         self.o2_channel = {}
#         for ch in self.channels:
#             if ch.param.name == "O2" and ch.station.monitoring_type == "STACK":
#                 self.o2_channel[ch.station.station_id] = ch.index

#         self._write(rm.CHANNEL_COUNT_REG, [len(self.channels)])

#     # ---- called every poll (10 s) -----------------------------------------

#     def process_poll(self, raw: dict, now: datetime) -> None:
#         self.heartbeat = (self.heartbeat + 1) & 0xFFFF
#         minute = now.replace(second=0, microsecond=0)

#         if self.current_minute is None:
#             self.current_minute = minute
#         if minute > self.current_minute:
#             self._flush_minute(self.current_minute)
#             self.current_minute = minute

#         conditioned = {ch.index: self._condition(ch, raw[ch.index], raw) for ch in self.channels}

#         for ch in self.channels:
#             s = conditioned[ch.index]
#             self._publish_live(ch, s)
#             self.buffers[ch.index].append(s)

#         self._write(rm.HEARTBEAT_REG, [self.heartbeat])

#     def _condition(self, ch, s: RawSample, raw: dict) -> _Sample:
#         if s.value is None or s.hint == STATUS_FAULT:
#             return _Sample(None, STATUS_FAULT)
#         if s.hint != STATUS_VALID:
#             # Calibration or recovery: keep the flag, never average it as valid
#             return _Sample(s.value, s.hint)

#         value = s.value
#         if ch.param.o2_correct and ch.station.ref_o2 is not None:
#             o2_idx = self.o2_channel.get(ch.station.station_id)
#             o2 = raw[o2_idx] if o2_idx is not None else None
#             if (o2 is None or o2.value is None or o2.hint != STATUS_VALID
#                     or o2.value >= self.validity.fault_o2_limit):
#                 return _Sample(None, STATUS_FAULT)
#             value = value * (21.0 - ch.station.ref_o2) / (21.0 - o2.value)
#         return _Sample(value, STATUS_VALID)

#     def _publish_live(self, ch, s: _Sample) -> None:
#         hi, lo = rm.float_to_regs(s.value)
#         self._write(rm.live_addr(ch.index), [hi, lo, rm.STATUS_TO_CODE[s.status], 0])

#     # ---- 1-minute rollup ----------------------------------------------------

#     def _minute_average(self, samples: list) -> _Sample:
#         if not samples:
#             return _Sample(None, STATUS_FAULT)
#         valid = [s.value for s in samples if s.status == STATUS_VALID and s.value is not None]
#         if len(valid) / len(samples) >= self.validity.minute_min_valid_fraction:
#             return _Sample(sum(valid) / len(valid), STATUS_VALID)
#         counts = Counter(s.status for s in samples if s.status != STATUS_VALID)
#         status = counts.most_common(1)[0][0] if counts else STATUS_FAULT
#         return _Sample(None, status)   # blank, never zero

#     def _flush_minute(self, minute_ts: datetime) -> None:
#         self.batch_seq = (self.batch_seq + 1) & 0xFFFF
#         log.info("1-min rollup batch #%d @ %s", self.batch_seq, minute_ts.isoformat())

#         for ch in self.channels:
#             avg = self._minute_average(self.buffers[ch.index])
#             self.buffers[ch.index] = []
#             self.record_seq += 1
#             line = format_record(
#                 seq_id=self.record_seq,
#                 channel_no=ch.channel_no,
#                 param_name=ch.param.name,
#                 value=avg.value,
#                 status=avg.status,
#                 ts=minute_ts,
#                 monitoring_type=ch.station.monitoring_type,
#                 station_id=ch.station.station_id,
#                 param_id=ch.param.param_id,
#                 analyser_id=ch.param.analyser_id,
#             )
#             self._write_text(rm.record_addr(ch.index), line + "\n")

#         # Batch counter is written last, so readers can detect a complete batch
#         self._write(rm.BATCH_SEQ_REG, [self.batch_seq])

#     def _write_text(self, addr: int, text: str) -> None:
#         data = text.encode("ascii")
#         if len(data) % 2:
#             data += b" "
#         regs = [(data[i] << 8) | data[i + 1] for i in range(0, len(data), 2)]
#         if len(regs) > rm.RECORD_STRIDE:
#             raise ValueError("record does not fit in its register block")
#         self._write(addr, regs)

"""DAS behaviour: O2 normalisation, status handling, 1-minute averages and register publishing."""
from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

from common import register_map as rm
from common.config import (
    PlantConfig,
    STATUS_FAULT,
    STATUS_VALID,
)
from common.record_format import format_record
from das_simulator.simulator import RawSample

log = logging.getLogger("das")


@dataclass
class _Sample:
    value: Optional[float]
    status: str


class DasEngine:
    def __init__(self, plant: PlantConfig, write: Callable[[int, list], None]):
        self.plant = plant
        self.channels = plant.channels
        self.validity = plant.validity
        self._write = write

        self.buffers = {ch.index: [] for ch in self.channels}
        self.current_minute: Optional[datetime] = None
        self.batch_seq = 0
        self.record_seq = 14528
        self.heartbeat = 0

        # Station ID -> channel index of that stack's O2 analyser
        self.o2_channel = {}
        for ch in self.channels:
            if ch.param.name == "O2" and ch.station.monitoring_type == "STACK":
                self.o2_channel[ch.station.station_id] = ch.index

        self._write(rm.CHANNEL_COUNT_REG, [len(self.channels)])

        # Publish each channel's unit once, as 8 ASCII characters (space padded)
        for ch in self.channels:
            text = ch.param.unit[:rm.UNIT_CHARS].ljust(rm.UNIT_CHARS)
            self._write_text(rm.unit_addr(ch.index), text)

    # ---- called every poll (10 s) -----------------------------------------

    def process_poll(self, raw: dict, now: datetime) -> None:
        self.heartbeat = (self.heartbeat + 1) & 0xFFFF
        minute = now.replace(second=0, microsecond=0)

        if self.current_minute is None:
            self.current_minute = minute
        if minute > self.current_minute:
            self._flush_minute(self.current_minute)
            self.current_minute = minute

        conditioned = {ch.index: self._condition(ch, raw[ch.index], raw) for ch in self.channels}

        for ch in self.channels:
            s = conditioned[ch.index]
            self._publish_live(ch, s)
            self.buffers[ch.index].append(s)

        self._write(rm.HEARTBEAT_REG, [self.heartbeat])

    def _condition(self, ch, s: RawSample, raw: dict) -> _Sample:
        if s.value is None or s.hint == STATUS_FAULT:
            return _Sample(None, STATUS_FAULT)
        if s.hint != STATUS_VALID:
            # Calibration or recovery: keep the flag, never average it as valid
            return _Sample(s.value, s.hint)

        value = s.value
        if ch.param.o2_correct and ch.station.ref_o2 is not None:
            o2_idx = self.o2_channel.get(ch.station.station_id)
            o2 = raw[o2_idx] if o2_idx is not None else None
            if (o2 is None or o2.value is None or o2.hint != STATUS_VALID
                    or o2.value >= self.validity.fault_o2_limit):
                return _Sample(None, STATUS_FAULT)
            value = value * (21.0 - ch.station.ref_o2) / (21.0 - o2.value)
        return _Sample(value, STATUS_VALID)

    def _publish_live(self, ch, s: _Sample) -> None:
        hi, lo = rm.float_to_regs(s.value)
        self._write(rm.live_addr(ch.index), [hi, lo, rm.STATUS_TO_CODE[s.status], 0])

    # ---- 1-minute rollup ----------------------------------------------------

    def _minute_average(self, samples: list) -> _Sample:
        if not samples:
            return _Sample(None, STATUS_FAULT)
        valid = [s.value for s in samples if s.status == STATUS_VALID and s.value is not None]
        if len(valid) / len(samples) >= self.validity.minute_min_valid_fraction:
            return _Sample(sum(valid) / len(valid), STATUS_VALID)
        counts = Counter(s.status for s in samples if s.status != STATUS_VALID)
        status = counts.most_common(1)[0][0] if counts else STATUS_FAULT
        return _Sample(None, status)   # blank, never zero

    def _flush_minute(self, minute_ts: datetime) -> None:
        self.batch_seq = (self.batch_seq + 1) & 0xFFFF
        log.info("1-min rollup batch #%d @ %s", self.batch_seq, minute_ts.isoformat())

        for ch in self.channels:
            avg = self._minute_average(self.buffers[ch.index])
            self.buffers[ch.index] = []
            self.record_seq += 1
            line = format_record(
                seq_id=self.record_seq,
                channel_no=ch.channel_no,
                param_name=ch.param.name,
                value=avg.value,
                status=avg.status,
                ts=minute_ts,
                monitoring_type=ch.station.monitoring_type,
                station_id=ch.station.station_id,
                param_id=ch.param.param_id,
                analyser_id=ch.param.analyser_id,
            )
            self._write_text(rm.record_addr(ch.index), line + "\n")

        # Batch counter is written last, so readers can detect a complete batch
        self._write(rm.BATCH_SEQ_REG, [self.batch_seq])

    def _write_text(self, addr: int, text: str) -> None:
        data = text.encode("ascii")
        if len(data) % 2:
            data += b" "
        regs = [(data[i] << 8) | data[i + 1] for i in range(0, len(data), 2)]
        if len(regs) > rm.RECORD_STRIDE:
            raise ValueError("record does not fit in its register block")
        self._write(addr, regs)