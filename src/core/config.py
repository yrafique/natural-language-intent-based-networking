"""Router settings, read from the environment or a .env file in the repo root."""
import os
from pathlib import Path

_env_path = Path(__file__).parent.parent.parent / ".env"

if _env_path.exists():
    for _line in _env_path.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _key, _, _value = _line.partition("=")
            os.environ.setdefault(_key.strip(), _value.strip())

ROUTER_MAP = {
    "PE1": os.getenv("ROUTER_PE1_IP", "172.20.20.10"),
    "PE2": os.getenv("ROUTER_PE2_IP", "172.20.20.11"),
}

ROUTER_USER = os.getenv("ROUTER_USER", "admin")
ROUTER_PASS = os.getenv("ROUTER_PASS", "")  # no default: set your own
SSH_TIMEOUT = int(os.getenv("PIPELINE_SSH_TIMEOUT", "25"))
