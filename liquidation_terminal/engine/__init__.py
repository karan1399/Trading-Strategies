"""In-House Liquidation Level & Footprint Terminal (:3057) Package."""

import threading

# LightGBM's C++ Booster.predict / OpenMP state is not thread-safe across HTTP workers + ThreadPoolExecutor + engine threads.
LGB_PREDICT_LOCK = threading.RLock()
