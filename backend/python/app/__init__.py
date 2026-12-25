import warnings

from app.utils.process_hardening import (
    disable_vendor_telemetry,
    use_bundled_tiktoken_encodings,
)

from app.utils.process_hardening import use_bundled_litellm_price_map  # isort: skip
from app.utils.outbound_proxy import configure_outbound
from app.utils.store_umbrella import apply_store_umbrella

# Every service imports this package before any dependency that can load onnxruntime.
disable_vendor_telemetry()
use_bundled_tiktoken_encodings()
use_bundled_litellm_price_map()

# PIPESHUB_STORE=postgres fills in the per-store settings before anything reads them.
apply_store_umbrella()

# After the store settings, so their hosts are exempt from the proxy, and before any TLS context exists.
configure_outbound()

# PyJWT ≥ 2.6 warns when an HS256 key is shorter than 32 bytes. Legacy
# secrets generated before the key length was increased still work —
# HMAC-SHA256 is secure at any key length, the RFC recommendation is about
# entropy not correctness. New secrets are ≥ 48 chars; this silences the
# noise for existing deployments whose stored secret was already generated.
warnings.filterwarnings(
    "ignore", message=".*HMAC key.*below.*minimum recommended"
)

# snowflake-connector-python bundles its own copy of requests, whose import-time
# check does not accept the chardet this project pins; it warns and carries on, and
# the copy uses chardet only to guess a text encoding. Scoped to the bundled copy by
# module, so the same notice from the real `requests` package is still shown.
warnings.filterwarnings(
    "ignore",
    message=".*doesn't match a supported version",
    module=r"snowflake\.connector\.vendored\.requests$",
)
