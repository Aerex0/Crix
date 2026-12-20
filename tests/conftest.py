"""Keep the whole test suite away from the user's real config, keys and data."""

import os
import tempfile

PROVIDER_KEYS = (
    "OPENCODE_API_KEY", "OPENROUTER_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "MISTRAL_API_KEY", "TAVILY_API_KEY",
)


def pytest_configure(config):
    home = tempfile.mkdtemp(prefix="crix-tests-")
    os.environ["CRIX_NO_DOTENV"] = "1"
    os.environ.pop("CRIX_CONFIG", None)
    for var, sub in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"),
                     ("XDG_CACHE_HOME", "cache"), ("XDG_STATE_HOME", "state")):
        os.environ[var] = os.path.join(home, sub)
    for key in PROVIDER_KEYS:
        os.environ.pop(key, None)
    for key in [k for k in os.environ if k.startswith("CRIX__")]:
        os.environ.pop(key)
