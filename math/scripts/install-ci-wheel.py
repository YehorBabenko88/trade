"""Install exactly the candidate wheel and record its digest in the CI log."""

import hashlib
from pathlib import Path
import subprocess
import sys


if __name__ == "__main__":
    wheels = sorted(Path("dist").glob("math_sdk-*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"Expected exactly one Math wheel, found {len(wheels)}")

    wheel = wheels[0]
    with wheel.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()

    print(f"SHA256 {digest} {wheel.name}", flush=True)
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-deps", "--no-index", str(wheel)],
        check=True,
    )
    subprocess.run([sys.executable, "-m", "pip", "check"], check=True)
