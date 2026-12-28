"""Generate the deployment wheel allowlist from the reviewed version pins."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]


def locked(pin):
    name, version = pin.split(";")[0].split("==")
    with urlopen(
        f"https://pypi.org/pypi/{name}/{version}/json", timeout=20
    ) as response:
        files = json.load(response)["urls"]
    hashes = sorted(
        {
            item["digests"]["sha256"]
            for item in files
            if not item["yanked"]
            and item["packagetype"] == "bdist_wheel"
            and re.search(r"-(?:any|.*manylinux.*)\.whl$", item["filename"])
        }
    )
    if not hashes or not all(re.fullmatch("[a-f0-9]{64}", digest) for digest in hashes):
        raise ValueError(f"No valid wheel hashes for {pin}")
    return (" " + chr(92) + "\n    ").join(
        [pin] + ["--hash=sha256:" + digest for digest in hashes]
    )


if __name__ == "__main__":
    pins = (ROOT / "requirements.txt").read_text().splitlines()
    with ThreadPoolExecutor(max_workers=4) as pool:
        output = "\n".join(pool.map(locked, pins))
    (ROOT / "deploy/requirements.lock").write_text(
        "# Generated with python deploy/lock.py for Linux deployments.\n"
        + output
        + "\n"
    )
