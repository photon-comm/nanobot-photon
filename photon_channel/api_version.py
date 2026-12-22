"""Check the starter's pin before nanobot can skip a misconfigured channel."""

import json
import os
import sys
from pathlib import Path

from photon_api import DEFAULT_API_VERSION


def configured_api_version(value: str) -> str:
    version = os.environ.get("PHOTON_API_VERSION", value)
    if not version or version != DEFAULT_API_VERSION:
        raise ValueError(
            f"Set channels.photon.apiVersion or PHOTON_API_VERSION to the installed SDK date ({DEFAULT_API_VERSION})"
        )
    return version


if __name__ == "__main__":
    try:
        config = json.loads(Path(sys.argv[1]).read_text())
        configured_api_version(config["channels"]["photon"].get("apiVersion", ""))
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError):
        sys.exit("nanobot-photon: check the channels.photon section of config.json")
    except ValueError as exc:
        sys.exit(f"nanobot-photon: {exc}")
