# """Gateway settings from environment variables, with local defaults."""
# import os
# from dataclasses import dataclass


# @dataclass(frozen=True)
# class GatewaySettings:
#     das_host: str = os.getenv("DAS_HOST", "127.0.0.1")
#     das_port: int = int(os.getenv("DAS_PORT", "5020"))
#     das_unit_id: int = int(os.getenv("DAS_UNIT_ID", "1"))
#     plant_config: str = os.getenv("PLANT_CONFIG", "config/plant_config.yaml")
#     db_dsn: str = os.getenv("DB_DSN", "postgresql://ocems:ocems@localhost:5432/ocems")
#     poll_seconds: float = float(os.getenv("GATEWAY_POLL_SECONDS", "5"))


"""Gateway settings from environment variables, with local defaults."""
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    db_dsn: str = os.getenv("DB_DSN", "postgresql://ocems:ocems@localhost:5432/ocems")
    minute_lookback_min: int = int(os.getenv("MINUTE_LOOKBACK_MIN", "30"))
    block_lookback_hours: int = int(os.getenv("BLOCK_LOOKBACK_HOURS", "2"))