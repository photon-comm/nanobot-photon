"""Check the starter's pin before nanobot can skip a misconfigured channel."""

import json
import logging
import os
import sys
from pathlib import Path

from photon_api import DEFAULT_API_VERSION


def configured_api_version(value: str) -> str:
    version = os.environ.get("PHOTON_API_VERSION") or value
    if not version:
        logging.getLogger(__name__).info("Using the installed SDK date %s", DEFAULT_API_VERSION)
        return DEFAULT_API_VERSION
    if version != DEFAULT_API_VERSION:
        raise ValueError(
            "channels.photon.apiVersion or its PHOTON_API_VERSION override "
            f"must match the installed SDK date ({DEFAULT_API_VERSION})"
        )
    return version


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="nanobot-photon: %(levelname)s %(message)s")
    try:
        config = json.loads(Path(sys.argv[1]).read_text())
        configured_api_version(config["channels"]["photon"].get("apiVersion", ""))
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError):
        sys.exit("nanobot-photon: check the channels.photon section of config.json")
    except ValueError as exc:
        sys.exit(f"nanobot-photon: {exc}")
