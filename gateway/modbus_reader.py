"""Reads DAS holding registers over Modbus TCP."""
from pymodbus.client import ModbusTcpClient


class ModbusReader:
    MAX_REGS_PER_READ = 120   # Modbus allows up to 125 per request

    def __init__(self, host: str, port: int, unit_id: int):
        self.unit_id = unit_id
        self.client = ModbusTcpClient(host, port=port, timeout=3)

    def ensure_connected(self) -> None:
        if not self.client.connected and not self.client.connect():
            raise ConnectionError("cannot connect to DAS")

    def close(self) -> None:
        self.client.close()

    def read(self, address: int, count: int) -> list:
        regs = []
        addr, remaining = address, count
        while remaining > 0:
            n = min(remaining, self.MAX_REGS_PER_READ)
            rr = self.client.read_holding_registers(addr, count=n, slave=self.unit_id)
            if rr.isError():
                raise IOError(f"Modbus error at register {addr}: {rr}")
            regs.extend(rr.registers)
            addr += n
            remaining -= n
        return regs

    def read_text(self, address: int, count: int) -> str:
        regs = self.read(address, count)
        raw = b"".join(r.to_bytes(2, "big") for r in regs)
        return raw.decode("ascii", errors="replace").split("\n", 1)[0]