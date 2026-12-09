import logging
import tomllib
from pathlib import Path

logger = logging.getLogger(__name__)

# pyproject.toml is the only place the version is written; it must ship next to the app.
PYPROJECT_PATH = Path(__file__).resolve().parent.parent / "pyproject.toml"
UNKNOWN_VERSION = "unknown"


def read_version() -> str:
    try:
        with PYPROJECT_PATH.open("rb") as file:
            return str(tomllib.load(file)["project"]["version"])
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError) as error:
        # A missing version must not stop the app; /health then reports "unknown".
        logger.warning("Cannot read the version from %s: %r", PYPROJECT_PATH, error)
        return UNKNOWN_VERSION


__version__ = read_version()
