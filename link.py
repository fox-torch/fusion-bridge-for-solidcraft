import json
import sys
import time
import uuid
from pathlib import Path

HOME = Path.home()
BASE = (
    HOME
    / ".autodesk_fusion/proton_wayland/pfx/drive_c/users/steamuser/AppData/Roaming/Autodesk/Autodesk Fusion 360/API/SolidCraftLinkData"
)
LIB = HOME / ".local/share/solidcraft-link"
PROJECTS = BASE / "projects"
HERE = Path(__file__).resolve().parent


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def write(path, data):
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8"
    )
    temp.replace(path)


def rpc(action, timeout=600, *, on_wait=None, **params):
    job = BASE / (uuid.uuid4().hex + ".req")
    result = job.with_suffix(".res")
    write(job, dict(action=action, time=time.time(), **params))
    start = time.monotonic()
    while not result.exists():
        elapsed = time.monotonic() - start
        if elapsed > min(35, timeout) and job.exists():
            try:
                job.unlink()
            except FileNotFoundError:
                continue
            raise RuntimeError(
                "Fusion から応答がありません。起動とログインを確認し、アドイン SolidCraftLink を実行してください。"
            )
        if elapsed > timeout:
            raise RuntimeError(
                "Fusion 側で処理中の可能性があります。再実行前に Fusion を確認してください。"
            )
        if on_wait is not None:
            on_wait()
        time.sleep(0.15)
    response = read(result)
    result.unlink()
    if "error" in response:
        write(BASE / "last-error.json", response)
        raise RuntimeError(response["error"] or response["detail"][-400:])
    return response["result"]


def new_project():
    dest = PROJECTS / uuid.uuid4().hex
    dest.mkdir(parents=True, mode=0o700)
    return dest


if __name__ == "__main__":
    print(
        json.dumps(
            rpc(sys.argv[1], **(json.loads(sys.argv[2]) if len(sys.argv) > 2 else {})),
            ensure_ascii=False,
        )[:300]
    )
