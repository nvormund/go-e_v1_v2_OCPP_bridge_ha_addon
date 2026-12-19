from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


class _NoRawProtocolLogs(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # The libraries emit raw Authorization headers and OCPP frames.
        # The bridge's own diagnostic transport replaces them with summaries.
        return not any(
            record.name == prefix or record.name.startswith(prefix + ".")
            for prefix in ("ocpp", "websockets")
        )


def setup_logging(level: str = "INFO", log_file: str | Path | None = None, debug_mode: bool = False) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        file_path = Path(log_file)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(
            file_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        ))
    for handler in handlers:
        handler.addFilter(_NoRawProtocolLogs())

    logging.basicConfig(
        level=logging.DEBUG if debug_mode else getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    logging.getLogger("goe_ocpp_bridge.diagnostics").setLevel(
        logging.DEBUG if debug_mode else max(logging.INFO, getattr(logging, level.upper(), logging.INFO))
    )
    # Discard sensitive third-party messages at source too where possible.
    logging.getLogger("ocpp").setLevel(logging.CRITICAL + 1)
    logging.getLogger("websockets").setLevel(logging.CRITICAL + 1)
