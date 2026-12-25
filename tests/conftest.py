"""Keep the whole test suite away from the user's real config, keys and data."""

import os
import tempfile

PROVIDER_KEYS = ("SARVAM_API_KEY",)


def pytest_configure(config):
    home = tempfile.mkdtemp(prefix="incanta-tests-")
    os.environ["INCANTA_NO_DOTENV"] = "1"
    os.environ.pop("INCANTA_CONFIG", None)
    for var, sub in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"),
                     ("XDG_CACHE_HOME", "cache"), ("XDG_STATE_HOME", "state")):
        os.environ[var] = os.path.join(home, sub)
    for key in PROVIDER_KEYS:
        os.environ.pop(key, None)
    for key in [k for k in os.environ if k.startswith("INCANTA__")]:
        os.environ.pop(key)
