"""Optional Dutchman 0.6.5 installer for this Linux x86-64 workstation."""

import hashlib
import subprocess
import tempfile
from pathlib import Path

from link import LIB


def download(directory, name, expected):
    path = directory / name
    url = "https://github.com/dutchman-cad/dutchman/releases/download/v0.6.5/" + name
    subprocess.run(
        [
            "curl",
            "--progress-bar",
            "--connect-timeout",
            "15",
            "--speed-time",
            "60",
            "--speed-limit",
            "1024",
            "--retry",
            "1",
            "-fL",
            url,
            "-o",
            path,
        ],
        check=True,
    )
    with path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != expected:
            raise RuntimeError("配布アーカイブのハッシュが一致しません。")
    return path


def install():
    LIB.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        if not (LIB / "dutchman").exists():
            prefix = "dutchman-0.6.5-x86_64-unknown-linux-gnu"
            archive = download(
                directory,
                prefix + ".tar.gz",
                "eb5141815879fccb7c6d0e1596472e88b5859e774d4faa970cb92a2e91d12795",
            )
            subprocess.run(
                ["tar", "-xzf", archive, "--strip-components=1", "-C", LIB]
                + [prefix + "/" + f for f in ("dutchman", "NOTICE", "README.md")],
                check=True,
            )


if __name__ == "__main__":
    install()
