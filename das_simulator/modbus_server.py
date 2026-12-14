"""Modbus TCP server that exposes the DAS holding registers."""
from pymodbus.datastore import ModbusSequentialDataBlock, ModbusServerContext, ModbusSlaveContext
from pymodbus.server import StartAsyncTcpServer


class ModbusDatastore:
    def __init__(self, size: int):
        self.slave = ModbusSlaveContext(
            di=ModbusSequentialDataBlock(0, [0] * 16),
            co=ModbusSequentialDataBlock(0, [0] * 16),
            ir=ModbusSequentialDataBlock(0, [0] * 16),
            hr=ModbusSequentialDataBlock(0, [0] * size),
            zero_mode=True,   # register addresses are 0-based, as in the Go simulator
        )
        self.context = ModbusServerContext(slaves=self.slave, single=True)

    def write(self, address: int, values: list) -> None:
        self.slave.setValues(3, address, values)   # function code 3 = holding registers


async def run_server(datastore: ModbusDatastore, host: str, port: int) -> None:
    await StartAsyncTcpServer(context=datastore.context, address=(host, port))