"""Run only via smoke.sh with a temporary HOME and an isolated X server."""

from pathlib import Path
from unittest.mock import patch
import time
import contextlib
import subprocess
import json

assert (Path.home() / "service-calls").is_file()
import ribbon
import library_model as model
from solid import cli

assert cli().is_file()


def execute(command, **kwargs):
    return json.loads(
        subprocess.check_output(
            [cli(), "--keep-plugin-approvals", "exec", command, json.dumps(kwargs)]
        )
    )


plugin = str(Path.home() / ".local/share/solidcraft/plugins/fusion-library")
inspection = execute("plugin.inspect", path=plugin)
execute("plugin.run", path=plugin, entry="browse", approval=inspection["approval"])
request = model.button_request()
assert request and request["task"] == "browse" and not model.button_request()


def fake_rpc(action, **kw):
    if action == "hubs":
        return {"hubs": [dict(id="h", name="テストハブ")]}
    assert action == "catalog"
    if "project" not in kw:
        return {"projects": [dict(id="p", name="プロジェクト")]}
    if not kw["parents"]:
        return dict(id="top", folders=[dict(id="sub", name="部品")], files=[])
    return dict(
        id="sub", folders=[], files=[dict(id="example?version=2", name="サンプル", v=2)]
    )


def wait(window):
    until = time.monotonic() + 12
    while window.busy and time.monotonic() < until:
        while ribbon.G.events_pending():
            ribbon.G.main_iteration_do(False)
        time.sleep(0.01)
    assert not window.busy


with (
    patch("cloud_library.fusion_running", return_value=False),
    patch("live_sync.fusion", return_value=contextlib.nullcontext()) as connect,
    patch("library.rpc", side_effect=fake_rpc),
    patch.object(ribbon.Library, "alert") as alert,
):
    w = ribbon.Library(request, background=True)
    wait(w)
    assert not w.locations and w.refresh.get_sensitive()
    assert w.welcome.get_visible() and not w.body.get_visible()
    assert w.refresh.get_label() == "クラウドに接続"
    w.refresh.clicked()
    connect.assert_not_called()
    alert.assert_called_once()
    alert.reset_mock()
    w.launch.set_active(True)
    w.refresh.clicked()
    wait(w)
    connect.assert_called_once_with(require_cloud=True, allow_start=True)
    alert.assert_not_called()
    assert w.refresh.get_label() == "全ハブを更新"
    assert not w.welcome.get_visible() and w.body.get_visible()
    assert len(w.locations) == 2 and len(w.rows) == 1
    w.visit_folder("テストハブ/プロジェクト/部品")
    assert w.rows[0].revision == 2 and len(w.store) == 1
    assert len(model.catalogue()[0]) == 1
    assert w.source.get_visible()
    assert not w.fusion_open.get_visible() and not hasattr(w, "fresh_history")
    assert w.open_button.get_label() == "受け取る"
    assert w.fusion_open.get_label() == "Fusion で開く…"
    with patch.object(w, "run_requests") as launch:
        w.open_button.clicked()
        assert launch.call_args.args[0][0][1] == "receive"
    with patch.object(ribbon.G.FileChooserNative, "new") as chooser:
        chooser.return_value.run.return_value = ribbon.G.ResponseType.CANCEL
        w.source.clicked()
        chooser.assert_called_once()
        assert not w.busy
        connect.assert_called_once()
    assert w.refresh.get_label() == "一覧を更新"
    w.visit_folder("テストハブ")
    assert w.refresh.get_label() == "ハブを更新"
    sample = dict(
        operations=[
            dict(
                index=0,
                name="Move",
                type="MoveFeature",
                dimensions=[],
                links=[],
                features=[],
                suppressed=False,
            )
        ],
        unassigned=[],
        canUpgrade=True,
    )

    def answer(dialog):
        button = dialog.get_widget_for_response(1002)
        assert (
            button and button.get_sensitive() and button.get_label() == "組立全体で編集"
        )
        return 1002

    with patch.object(ribbon.G.Dialog, "run", answer):
        assert w.operation_dialog("Assembly", sample, False, True) == "upgrade"
    w.destroy()
