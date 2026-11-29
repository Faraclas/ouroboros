"""The measured context carried from Main fit to a settled physical attempt.

This data record is independent of the usage ledger and of context assembly.
"""
from __future__ import annotations

from dataclasses import InitVar, dataclass
from typing import Literal, Optional, Tuple


@dataclass(frozen=True)
class PhysicalAttemptContext:
    profile: Literal["owner_max", "owner_low", "owner_nano", "task_local_low", "task_local_nano"]
    rendered_mode: Literal["max", "low", "nano"]
    measurement_basis: Literal["fresh_route_usage", "fresh_model_usage", "cold_estimate"]
    route_fp: str
    round_id: str
    target_total_tokens: Optional[int]
    capacity_total_tokens: Optional[int]
    context_target_miss: bool
    automatic_pass_used: bool
    # Main's calibration (real tokens per estimated token) of the measurement above;
    # the send finalizer sizes the reply with it. None on rows written before it existed.
    measurement_density: Optional[float] = None
    view_kind: str = ""  # the captured memory view; old producers stay unclassified
    response_reserve_tokens: int = 0
    window_witness_bound: bool = False
    window_observation_fp: str = ""  # Main account scope, separate from capability/density route_fp
    target_input_tokens: Optional[int] = None  # additive: absent historical rows keep their total-target meaning
    # The capture's prompt-file witness (``ContextCore.base_prompt_source``), unverified until the send seam matches
    # it against the leading system content (``model_send_seal``). Carried beside the record, never in it: it is no
    # field, so no ``asdict`` of a ledger row, receipt, capture or checkpoint holds it; ``replace`` keeps it.
    base_prompt_source: InitVar[Optional[Tuple[str, str, int, str]]] = None

    def __post_init__(self, base_prompt_source: Optional[Tuple[str, str, int, str]]) -> None:
        # Only a witness is kept on the instance: without one, ``vars`` holds just the record's fields, and ``replace``
        # reads the class's None back (it reads every InitVar with ``getattr``).
        if base_prompt_source is not None:
            object.__setattr__(self, "base_prompt_source", tuple(base_prompt_source))
