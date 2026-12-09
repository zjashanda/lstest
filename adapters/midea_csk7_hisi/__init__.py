"""Midea CSK7 + HiSi/WS63 project adapter.

This package is intentionally outside the shared lstest/burner frameworks:
it supplies project data, parsing and assertions while the frameworks retain
ownership of transport and execution.
"""

from .adapter import (
    AdapterError,
    classify_ota,
    parse_burn_output,
    parse_hisi_optlog,
    validate_profile,
    validate_role_map,
)

__all__ = ["AdapterError", "classify_ota", "parse_burn_output", "parse_hisi_optlog", "validate_profile", "validate_role_map"]
