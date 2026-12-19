from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

DIAG = logging.getLogger("goe_ocpp_bridge.diagnostics")


@dataclass
class BridgeState:
    last_status: str | None = None
    active_transaction_id: int | None = None
    active_id_tag: str | None = None
    transaction_start_meter_wh: float | None = None
    transaction_start_session_wh: float | None = None
    last_meter_wh: float | None = None


class StateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> BridgeState:
        if not self.path.exists():
            DIAG.debug("State file not present; starting with empty bridge state")
            return BridgeState()
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"State file must contain a JSON object: {self.path}")
        state = BridgeState(**{k: data.get(k) for k in BridgeState.__dataclass_fields__})
        self._log_state("loaded", state)
        return state

    def save(self, state: BridgeState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(asdict(state), indent=2, sort_keys=True), encoding="utf-8")
        tmp_path.replace(self.path)
        self._log_state("saved", state)

    @staticmethod
    def _log_state(event: str, state: BridgeState) -> None:
        DIAG.debug("Bridge state %s: transaction_id=%s last_meter_wh=%s start_meter_wh=%s start_session_wh=%s",
                   event, state.active_transaction_id, state.last_meter_wh,
                   state.transaction_start_meter_wh, state.transaction_start_session_wh)
