#!/usr/bin/env python3
"""Root compatibility entrypoint for the Liquidation Terminal (:3057)."""
from __future__ import annotations

from liquidation_terminal.start_live_terminal import (
    P3_PURE_SETUPS,
    acquire_instance_lock,
    build_parser,
    ensure_ui_built,
    main,
    run_engine_loop,
)

__all__ = [
    "P3_PURE_SETUPS",
    "acquire_instance_lock",
    "build_parser",
    "ensure_ui_built",
    "main",
    "run_engine_loop",
]

if __name__ == "__main__":
    raise SystemExit(main())
