"""Install the bundled SolidCraft buttons. They can only query document.list."""

import json
from pathlib import Path
import subprocess
from solid import cli


def install():
    archive = Path(__file__).resolve().parent / "plugin/FusionCloud.zip"

    def run(**args):
        return json.loads(
            subprocess.check_output(
                [
                    cli(),
                    "--keep-plugin-approvals",
                    "exec",
                    "plugin.install",
                    json.dumps(dict(path=str(archive), **args)),
                ]
            )
        )

    check = run(dry_run=True, replace=True)
    if (
        check["id"] != "fusion-library"
        or check["commands"] != ["document.list"]
        or any(check["permissions"].values())
        or set(check["capabilities"]) != {"commands@0.2", "user-storage@0.1"}
    ):
        raise ValueError("プラグインの権限が想定と異なります。")
    installed = run(
        replace=True,
        archive=check["archive"],
        approval=check["approval"],
        approve=dict(command_groups=[], folders=[]),
    )
    print(installed["id"], installed["installed"])


if __name__ == "__main__":
    install()
