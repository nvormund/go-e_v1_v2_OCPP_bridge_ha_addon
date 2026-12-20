from __future__ import annotations

import argparse
import asyncio
import logging
import platform
import os

from . import archive
import time
from importlib.metadata import version
from pathlib import Path

from .config import AppConfig, load_config
from .diagnostics import elapsed_ms, endpoint_summary, log_failure
from .goe_client import GoeClient, normalize_host
from .goe_v1 import GoeV1Client
from .goe_v2 import GoeV2Client
from .logging_setup import setup_logging
from .ocpp_bridge import run_bridge
from .state import StateStore

from . import __version__

LOGGER = logging.getLogger(__name__)
DIAG = logging.getLogger("goe_ocpp_bridge.diagnostics")


async def async_main() -> None:
    parser = argparse.ArgumentParser(description="go-eCharger to OCPP 1.6 bridge")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    args = parser.parse_args()

    try:
        config = load_config(args.config)
        log_file = _resolve_optional_path(config, config.bridge.log_file)
        setup_logging(config.bridge.log_level, log_file, config.bridge.debug_mode)
    except Exception as exc:
        setup_logging()
        log_failure(LOGGER, "Failed to load configuration or initialize logging", exc)
        raise SystemExit(1) from None

    LOGGER.info("Starting go-e OCPP bridge %s; debug_mode=%s", __version__, config.bridge.debug_mode)
    DIAG.debug(
        "Runtime Python=%s aiohttp=%s ocpp=%s websockets=%s",
        platform.python_version(), version("aiohttp"), version("ocpp"), version("websockets"),
    )
    DIAG.debug("go-e endpoint %s API=%s HTTP timeout=%ss",
               endpoint_summary(normalize_host(config.goe.host)), config.goe.api_version, config.goe.timeout_seconds)
    DIAG.debug(
        "OCPP endpoint %s auth_enabled=%s connector_id=%s",
        endpoint_summary(config.ocpp.backend_url, config.ocpp.charge_point_id),
        bool(config.ocpp.basic_auth_user), config.ocpp.connector_id,
    )
    DIAG.debug(
        "Intervals: meter/poll=%ss heartbeat_fallback=%ss reconnect=%ss websocket_ping=%ss "
        "websocket_ping_timeout=%ss; goe_poll_interval=%ss (reserved, not used)",
        config.bridge.meter_interval_seconds, config.bridge.heartbeat_interval_seconds,
        config.bridge.reconnect_interval_seconds, config.bridge.websocket_ping_interval_seconds,
        config.bridge.websocket_ping_timeout_seconds, config.goe.poll_interval_seconds,
    )
    LOGGER.info("MeterValues mode=%s energy_only=%s integer_wh=%s",
                config.bridge.meter_values_mode, config.bridge.meter_values_energy_only,
                config.bridge.meter_values_integer_wh)
    LOGGER.info(
        "Modes: dry_run=%s read_only=%s allow_remote_start=%s allow_remote_stop=%s",
        config.bridge.dry_run,
        config.bridge.read_only,
        config.bridge.allow_remote_start,
        config.bridge.allow_remote_stop,
    )

    state_path = _resolve_path(config, config.bridge.state_file)
    state_store = StateStore(state_path)

    if directory := os.getenv("GOE_ARCHIVE_DIR"):
        try:
            await archive.start(directory)
        except Exception as exc:
            LOGGER.error("History startup failed (%s); bridge remains operational", type(exc).__name__)

    attempt = 0
    while True:
        attempt += 1
        started = time.monotonic()
        LOGGER.info("Session attempt %s", attempt)
        try:
            goe_client = await create_goe_client(config)
            await run_bridge(config, goe_client, state_store)
            archive.record("disconnected")
            LOGGER.warning(
                "OCPP connection ended. Reconnecting in %.1f seconds",
                config.bridge.reconnect_interval_seconds,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            archive.record("connection_error")
            log_failure(LOGGER, f"Bridge session {attempt} failed after {elapsed_ms(started):.1f}ms; reconnecting in {config.bridge.reconnect_interval_seconds}s", exc)
        await asyncio.sleep(config.bridge.reconnect_interval_seconds)


async def create_goe_client(config: AppConfig) -> GoeClient:
    if config.goe.api_version == "v1":
        LOGGER.info("Using configured go-e API v1 (no auto probe)")
        return GoeV1Client(config.goe)
    if config.goe.api_version == "v2":
        LOGGER.info("Using configured go-e API v2 (no auto probe)")
        return GoeV2Client(config.goe)

    LOGGER.info("Probing go-e API v2 at /api/status")
    v2 = GoeV2Client(config.goe)
    try:
        await v2.get_snapshot()
        LOGGER.info("Detected go-e API v2")
        return v2
    except asyncio.CancelledError:
        await v2.close()
        raise
    except Exception as exc:
        await v2.close()
        log_failure(LOGGER, "go-e API v2 probe failed; falling back to v1 (not yet verified)", exc, level=logging.INFO)
        return GoeV1Client(config.goe)


def _resolve_path(config: AppConfig, path_value: str) -> Path:
    path = Path(path_value).expanduser()
    if path.is_absolute():
        return path
    return config.base_dir / path


def _resolve_optional_path(config: AppConfig, path_value: str) -> Path | None:
    if not path_value:
        return None
    return _resolve_path(config, path_value)


def main() -> None:
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
