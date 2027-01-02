"""Fusion API calls. Executed on the main thread by SolidCraftLink."""

import json
import math
import re

import adsk.core as C
import adsk.fusion as F


def require(ok, message):
    if not ok:
        raise RuntimeError(message)
    return ok


def design(doc):
    return require(
        F.Design.cast(doc.products.itemByProductType("DesignProductType")),
        "Fusion のデザインを開いてください。",
    )


def hub_for(app, p):
    data = app.data
    return require(
        data.dataHubs.itemById(p["hub"]) if p.get("hub") else data.activeHub,
        "ハブにアクセスできません。",
    )


def folder_for(app, p, hub=None):
    hub = hub or hub_for(app, p)
    proj = require(
        hub.dataProjects.itemById(p["project"]), "プロジェクトにアクセスできません。"
    )
    root = proj.rootFolder
    if not p.get("folder"):
        return root
    if p.get("parents"):
        for item in p["parents"]:
            root = next((f for f in root.dataFolders if f.id == item), None)
            require(root, "フォルダが移動または削除されました。")
        require(root.id == p["folder"], "フォルダが異なります。")
        return root
    return require(app.data.findFolderById(p["folder"]), "フォルダがありません。")


def catalog(app, p):
    # Reuse child handles only during the same read-only walk, scoped to
    # this account, hub, project and complete path. No hub switch.
    cache = globals().get("walk_cache", {})
    if "folder" not in p:
        hub = hub_for(app, p)
        projects = []
        for x in hub.dataProjects:
            projects.append(dict(name=x.name, id=x.id))
            if p.get("walk"):
                cache[(p["walk"], p["hub"], x.id, ())] = x
        return dict(hub=hub.name, hub_id=hub.id, projects=projects)
    parents = tuple(p.get("parents", []))
    key = (p.get("walk"), p["hub"], p["project"], parents)
    item = cache.pop(key, None)
    if item and item.isValid and (not parents or item.id == p["folder"]):
        folder = item if parents else item.rootFolder
    else:
        folder = folder_for(app, p)
    folders = []
    for x in folder.dataFolders:
        folders.append(dict(name=x.name, id=x.id))
        if p.get("walk"):
            cache[key[:3] + (parents + (x.id,),)] = x
    return dict(
        name=folder.name,
        id=folder.id,
        hub_id=p["hub"],
        folders=folders,
        files=[
            dict(name=x.name, id=x.versionId, v=x.versionNumber, linked=None)
            for x in folder.dataFiles
            if x.fileExtension.lower() == "f3d"
        ],
    )


def dispatch(app, base, p):
    action = p["action"]
    if action == "version_hub":
        require(
            app.userInterface.activeCommand in ("SelectCommand", ""),
            "Fusion で実行中のコマンドを終了してください。",
        )
        return version_hub(app, base, p)
    if action == "quit_owned":
        import os

        require(
            p.get("owner") and p["owner"] == os.environ.get("SOLIDCRAFT_LINK_SESSION"),
            "Link の起動した Fusion ではありません。",
        )
        if (
            app.hasActiveJobs
            or app.userInterface.activeCommand not in ("SelectCommand", "")
            or any(d.isModified or d.isSaved for d in app.documents)
        ):
            return False
        if p.get("check_only"):
            return app.documents.count <= 1 and not any(base.glob("*.req"))
        app.userInterface.commandDefinitions.itemById(
            "ExitApplicationCommand"
        ).execute()
        return True
    if action in (
        "remote_list",
        "remote_history",
        "remote_create",
        "remote_upload",
        "remote_receive",
        "remote_version",
        "remote_version_status",
    ):
        require(
            app.userInterface.activeCommand in ("SelectCommand", ""),
            "Fusion のコマンドを完了してください。",
        )
        return remote_transfer(app, base, p)
    if action == "inventory":
        return cloud_read(app, p)
    if action == "state":
        if p.get("owners"):
            return [
                [
                    d.isSaved,
                    d.isVisible,
                    d.isModified,
                    d.dataFile.versionId if d.isSaved else None,
                    d == app.activeDocument,
                    d.name,
                ]
                for d in app.documents
            ]
        return dict(
            exit=[
                (x.id, x.name)
                for x in app.userInterface.commandDefinitions
                if "exit" in x.id.lower() or "quit" in x.id.lower()
            ],
            docs=[
                (doc.isModified, doc.isSaved, doc.isVisible) for doc in app.documents
            ],
        )
    if action == "describe":
        f = require(app.data.findFileById(p["version"]), "設計が見つかりません。")
        return dict(
            v=f.versionNumber,
            latestId=f.latestVersion.versionId,
            latest=f.latestVersionNumber,
            version=f.versionId,
            linked=f.hasChildReferences,
            children=[(x.name, x.versionNumber, x.versionId) for x in f.childReferences]
            if f.hasChildReferences
            else [],
        )
    if action == "thumbnail":
        import time

        import adsk

        f = require(app.data.findFileById(p["version"]), "設計が見つかりません。")
        future = f.thumbnail
        end = time.monotonic() + 10
        while (
            future.state == C.FutureStates.ProcessingFutureState
            and time.monotonic() < end
        ):
            adsk.doEvents()
            time.sleep(0.04)
        if future.state != C.FutureStates.FinishedFutureState or not future.dataObject:
            return None
        return future.dataObject.getAsBase64String()
    if action == "hubs":
        return dict(
            active=app.data.activeHub.id,
            hubs=[dict(name=h.name, id=h.id) for h in app.data.dataHubs],
        )
    if action == "catalog":
        return catalog(app, p)
    if action == "status":
        return dict(command=app.userInterface.activeCommand, docs=app.documents.count)
    require(
        app.userInterface.activeCommand in ("SelectCommand", ""),
        "Fusion で実行中のコマンドを終了してから再試行してください。",
    )
    require(re.fullmatch("[a-f0-9]{32}", p["project"]), "作業 ID が無効です。")
    folder = base / "projects" / p["project"]
    require(folder.is_dir(), "作業フォルダがありません。")
    if action == "release_receive":
        pending = globals().get("pending_closes", {})
        if folder.name not in pending:
            return True
        try:
            close_dependencies(app, pending[folder.name])
        except RuntimeError as err:
            if "InternalValidationError : session" in str(err):
                return False
            raise
        del pending[folder.name]
        return True
    if action == "verify_received_assembly":
        return verify_received_assembly(app, folder, p)
    if action == "rehearse_independent":
        return rehearse_independent(app, folder, p)
    if action == "sample_pair":
        return sample_pair(app, folder)
    if action == "discover":
        return discover(app, folder, p)
    if action == "open_design":
        return open_design(app, folder, p)
    if action == "linked_document":
        return linked_document(app, folder, p)
    if action == "rebuild_linked":
        return rebuild_linked(app, folder, p)
    if action == "rebuild_tree":
        return rebuild_tree(app, folder, p)
    if action == "standalone_source":
        try:
            return standalone_source(app, folder, p)
        except ReceiveCancelled:
            return False
    if action == "operation_frames":
        return operation_frames(app, folder, p)
    if action in ("operation_scan", "operation_copy"):
        return operation_copy(app, folder, p)
    if action == "edit_part":
        return edit_part(app, folder, p)
    if action == "native_edit":
        return change_native(app, folder, p)
    if action == "geometry":
        try:
            return geometry_index(app, folder, p)
        except ReceiveCancelled:
            return dict(cancelled=True)
    if action == "inspect_copy":
        return inspect_copy(app, folder, p)
    if action == "resolve":
        return resolve_occ(app, folder, p)
    if action == "reopen_candidate":
        return reopen_candidate(app, folder, p)
    if action == "revise_assembly":
        return revise_assembly(app, folder, p)
    if action == "part_dimensions":
        doc = load_archive(app, folder / "base.f3d")
        try:
            d = design(doc)
            expand(d)
            dump(folder / "dimensions.json", dimensions(d))
            if p.get("withHistory"):
                require(
                    not doc.isSaved and not doc.documentReferences.count,
                    "独立した F3D が必要です。",
                )
                dump(folder / "original.json", audit(d))
            return stats(d)
        finally:
            doc.close(False)
    if action == "solid_parts":
        return solid_parts(app, folder, p)
    if action == "build_wheels":
        return build_wheels(app, folder, p)
    if action == "panel_four":
        return panel_four(app, folder, p)
    if action == "replay_four":
        return replay_four(app, folder, p)
    if action == "survey":
        return survey(app, folder, p)
    if action == "snapshot":
        return snapshot(app, folder, p)
    if action == "archive":
        return archive(app, folder, p)
    if action == "pull":
        prior = list(app.documents)
        doc = app.activeDocument
        if p.get("version"):
            f = require(
                app.data.findFileById(p["version"]), "選択した版が見つかりません。"
            )
            doc = require(app.documents.open(f, False), "Fusion で設計を開けません。")
            require(
                doc.dataFile
                and doc.dataFile.versionId == p["version"]
                and not doc.isModified,
                "別の版または未保存の変更があります。開いている設計を確認してください。",
            )
        elif p.get("local"):
            doc = load_archive(app, folder / "input.f3d")
        try:
            return pull(app, doc, folder)
        finally:
            if p.get("local") or (
                p.get("version")
                and doc not in prior
                and not doc.isVisible
                and not doc.isModified
            ):
                doc.close(False)
    if action == "patch":
        return patch(app, folder, p)
    if action == "rebuild":
        return rebuild(app, folder, p)
    if action == "publish":
        return publish(app, folder, p)
    raise ValueError(action)


def blank(app):
    doc = app.documents.add(C.DocumentTypes.FusionDesignDocumentType)
    d = design(doc)
    d.designType = F.DesignTypes.DirectDesignType
    return doc, d


def export(d, path, archive=False, component=None):
    require(
        not path.exists(),
        "出力済みのファイルがあります。新しい作業を作成してください。",
    )
    m = d.exportManager
    opt = (
        m.createFusionArchiveExportOptions(str(path))
        if archive
        else m.createSTEPExportOptions(str(path), component)
    )
    require(
        m.execute(opt) and path.is_file() and path.stat().st_size > 0,
        "書き出し失敗 " + path.name,
    )


def load_archive(app, path):
    im = app.importManager
    doc = require(
        im.importToNewDocument(im.createFusionArchiveImportOptions(str(path))),
        "F3D の読み込みに失敗しました。",
    )
    require(not doc.isSaved, "コピーを作成できません。")
    return doc


def motion_info(j):
    m = j.jointMotion
    kind = ["rigid", "revolute", "slider", "cylindrical", "pin_slot", "planar", "ball"][
        m.jointType
    ]
    values = []
    if kind in ("revolute", "slider", "cylindrical"):
        for prop, factor in [("rotation", 180 / math.pi), ("slide", 10)]:
            if not hasattr(m, prop + "Value"):
                continue
            lim = getattr(m, prop + "Limits")
            bounds = [
                getattr(lim, key + "Value") * factor
                if getattr(lim, "is" + key.title() + "ValueEnabled")
                else None
                for key in ("minimum", "maximum")
            ]
            values.append(
                dict(
                    prop=prop,
                    factor=factor,
                    base=getattr(m, prop + "Value") * factor,
                    limits=bounds,
                )
            )
    return kind, values


def all_joints(root):
    for attr in ["joints", "asBuiltJoints"]:
        for j in getattr(root, attr):
            yield attr, j


def history_count(d):
    if d.designType == F.DesignTypes.DirectDesignType:
        return 0
    return d.timeline.count


def user_parameters(d):
    return () if d.designType == F.DesignTypes.DirectDesignType else d.userParameters


def stats(d):
    r = d.rootComponent
    return dict(
        timeline=history_count(d),
        joints=len(r.allJoints),
        asBuilt=len(r.allAsBuiltJoints),
        occurrences=r.allOccurrences.count,
        bodies=r.bRepBodies.count + sum(o.bRepBodies.count for o in r.allOccurrences),
    )


def check_result(app, doc, d, path, validate=None):
    extra = {}
    require(d.computeAll(), "Fusion 再計算に失敗しました。")
    if d.snapshots.hasPendingSnapshot:
        d.snapshots.add()
    before = stats(d)
    export(d, path, True)
    probe = load_archive(app, path)
    try:
        reloaded = design(probe)
        if validate:
            extra["checked"] = validate(reloaded)
        for x, y in zip(d.userParameters, reloaded.userParameters):
            z = reloaded.userParameters.itemByName(x.name)
            require(
                z and (x.unit == "Text" or abs(x.value - z.value) < 1e-6),
                "変数の再読込エラー " + x.name,
            )
        require(
            d.userParameters.count == reloaded.userParameters.count,
            "再読込後に変数の数が異なります。",
        )
        if d.rootComponent.attributes.itemByName("SolidCraftLink", "meta"):
            require(
                extract(reloaded.rootComponent, path.parent)
                and (path.parent / "embedded.sc").read_bytes()
                == (path.parent / "source.sc").read_bytes(),
                "SC データの検証失敗",
            )
            (path.parent / "embedded.sc").unlink()
        for o in d.rootComponent.occurrences:
            twin = next(
                (x for x in reloaded.rootComponent.occurrences if x.name == o.name),
                None,
            )
            require(
                twin
                and all(abs(a - b) < 1e-4 for a, b in zip(matrix(o), matrix(twin))),
                "再読込後の配置が異なります " + o.name,
            )
        require(
            stats(reloaded) == before, "再読込後の部品またはジョイント数が異なります。"
        )
        for (a, x), (b, y) in zip(
            all_joints(d.rootComponent), all_joints(reloaded.rootComponent)
        ):
            tx, vx = motion_info(x)
            ty, vy = motion_info(y)
            require(
                (a, x.name, tx) == (b, y.name, ty),
                "再読込後のジョイントが一致しません。",
            )
            if tx in ("slider", "revolute", "cylindrical"):
                axis = (
                    "slideDirectionVector" if tx == "slider" else "rotationAxisVector"
                )
                require(
                    getattr(x.jointMotion, axis).isEqualTo(
                        getattr(y.jointMotion, axis)
                    ),
                    "再読込後の軸が異なります " + x.name,
                )
            for u, v in zip(vx, vy):
                for l, r in zip([u["base"]] + u["limits"], [v["base"]] + v["limits"]):
                    require(
                        l == r or (None not in (l, r) and abs(l - r) < 1e-4),
                        "再読込後の駆動値が異なります " + x.name,
                    )
    finally:
        probe.close(False)
        doc.activate()
    import os

    if os.environ.get("SOLIDCRAFT_LINK_SESSION") and not doc.isSaved:
        doc.close(False)
    return dict(**before, verified=True, file=path.name, **extra)


def copy_bodies(doc, dest, expected):
    d = design(doc)
    r = d.rootComponent
    mgr = F.TemporaryBRepManager.get()
    bodies = [mgr.copy(b) for b in r.bRepBodies]
    for o in r.allOccurrences:
        for b in o.component.bRepBodies:
            body = mgr.copy(b)
            require(mgr.transform(body, o.transform2), "部品配置エラー")
            bodies.append(body)
    require(len(bodies) == expected, "STEP と SolidCraft でボディ数が一致しません。")
    doc.close(False)
    for body in bodies:
        require(dest.bRepBodies.add(body), "ボディを追加できません。")


def set_limits(j, limits):
    m = j.jointMotion
    _, values = motion_info(j)
    for v, pair in zip(values, limits):
        # Toggling unchanged limits deletes their model parameters and creates
        # new IDs, breaking references whenever only the drive value changed.
        if (
            pair
            and len(pair) == len(v["limits"])
            and all(
                a == b or (a is not None and b is not None and abs(a - b) < 1e-9)
                for a, b in zip(pair, v["limits"])
            )
        ):
            continue
        lim = getattr(m, v["prop"] + "Limits")
        lim.isMinimumValueEnabled = False
        lim.isMaximumValueEnabled = False
        if pair:
            for side, bound in zip(("minimum", "maximum"), pair):
                if bound is not None:
                    setattr(lim, side + "Value", bound / v["factor"])
                    setattr(lim, "is" + side.title() + "ValueEnabled", True)


def make_joint(root, occs, item):
    # SolidCraft drives B relative to A. Fusion moves occurrenceOne relative to occurrenceTwo.
    one, two = occs[item["b"]], occs[item["a"]]
    typ = item["type"]
    g = None
    if typ != "rigid":
        sk = root.sketches.add(root.xYConstructionPlane)
        sk.name = "Axis - " + item["name"]
        pt = C.Point3D.create(*(x / 10 for x in item["point"]))
        end = C.Point3D.create(*(x + y for x, y in zip(pt.asArray(), item["axis"])))
        line = sk.sketchCurves.sketchLines.addByTwoPoints(pt, end)
        line.isConstruction = True
        g = F.JointGeometry.createByPoint(line.startSketchPoint)
        if item.get("curve_axis"):
            g = F.JointGeometry.createByCurve(line, F.JointKeyPointTypes.StartKeyPoint)
        sk.isLightBulbOn = False
    ab = root.asBuiltJoints
    ji = ab.createInput(one, two, g)
    if typ == "rigid":
        require(ji.setAsRigidJointMotion(), "剛性ジョイント作成失敗")
    else:
        func = {
            "revolute": ji.setAsRevoluteJointMotion,
            "slider": ji.setAsSliderJointMotion,
            "cylindrical": ji.setAsCylindricalJointMotion,
        }[typ]
        directions = F.JointDirections
        principal = next(
            (
                t
                for i, t in enumerate(
                    (
                        directions.XAxisJointDirection,
                        directions.YAxisJointDirection,
                        directions.ZAxisJointDirection,
                    )
                )
                if abs(item["axis"][i] - 1) < 1e-10
            ),
            None,
        )
        require(
            func(directions.ZAxisJointDirection)
            if item.get("curve_axis")
            else func(principal)
            if principal is not None
            else func(directions.CustomJointDirection, line),
            "軸を設定できません。",
        )
    j = require(ab.add(ji), "ジョイント作成失敗 " + item["name"])
    j.name = item["name"]
    if typ != "rigid":
        m = j.jointMotion
        actual = (
            m.slideDirectionVector if typ == "slider" else m.rotationAxisVector
        ).asArray()
        require(
            max(abs(x - y) for x, y in zip(actual, item["axis"])) < 1e-5,
            "軸方向を再現できません " + j.name + str(actual),
        )
    set_limits(j, item["limits"])
    return j


def rebuild(app, folder, p):
    build = folder / pick_id(p["build"])
    spec = json.loads((build / "model.json").read_text(encoding="utf8"))
    doc, d = blank(app)
    try:
        if spec.get("history"):
            return history(app, doc, d, spec, build, p)
        root = d.rootComponent
        occs = {}
        for idx, part in enumerate(spec["parts"]):
            occ = root.occurrences.addNewComponent(C.Matrix3D.create())
            occ.component.name = part["name"]
            occs[part["id"]] = occ
            im = app.importManager
            step = im.createSTEPImportOptions(str(build / ("%d.step" % idx)))
            tmp = require(
                im.importToNewDocument(step), "STEP 読み込み失敗 " + part["name"]
            )
            copy_bodies(tmp, occ.component, part["count"])
            occ.isGrounded = part["grounded"]
        if spec.get("anchor"):
            anchor = root.occurrences.addNewComponent(C.Matrix3D.create())
            anchor.component.name = "World"
            anchor.isGrounded = True
        d.designType = F.DesignTypes.ParametricDesignType
        root = d.rootComponent
        occs = {
            part["id"]: root.occurrences.item(i) for i, part in enumerate(spec["parts"])
        }
        if spec.get("anchor"):
            occs[0] = root.occurrences.item(len(spec["parts"]))
        for j in spec["joints"]:
            make_joint(root, occs, j)
        for v in spec.get("params", []):
            require(
                d.userParameters.add(
                    v["name"],
                    C.ValueInput.createByString(str(v["value"]) + " " + v["unit"]),
                    v["unit"],
                    "SolidCraft",
                ),
                v["name"],
            )
        if p.get("embed"):
            embed(root, build / "source.sc")
        result = check_result(app, doc, d, build / "design.f3d")
        require(
            result["asBuilt"] == len(spec["joints"]), "ジョイント数が一致しません。"
        )
        return result
    except Exception:
        if doc.isValid and not doc.isSaved:
            doc.close(False)
        raise


def pick_id(s):
    require(re.fullmatch("[a-f0-9]{32}", s), "ID エラー")
    return s


def embed(root, path):
    import base64
    import hashlib

    buf = path.read_bytes()
    import zlib

    meta = []
    if len(buf) >= 64 * 1024**2:
        require(len(buf) <= 512 * 1024**2, "SC が 512 MiB を超えています。")
        meta = ["deflate", len(buf)]
        buf = zlib.compress(buf, 3)
    require(len(buf) < 64 * 1024**2, "圧縮後の埋め込みが 64 MiB 以上です。")
    a = root.attributes
    chunks = [buf[k : k + 512000] for k in range(0, len(buf), 512000)]
    for i, chunk in enumerate(chunks):
        require(
            a.add("SolidCraftLink", str(i), base64.b64encode(chunk).decode("ascii")),
            "SC 埋め込み失敗",
        )
    a.add(
        "SolidCraftLink",
        "meta",
        json.dumps([len(chunks), hashlib.sha256(buf).hexdigest(), *meta]),
    )


def extract(root, folder):
    import base64
    import hashlib

    a = root.attributes
    meta = a.itemByName("SolidCraftLink", "meta")
    if not meta:
        return False
    n, sha, *codec = json.loads(meta.value)
    require(0 < n <= 132, "埋め込みデータが大きすぎます。")
    buf = b"".join(
        base64.b64decode(a.itemByName("SolidCraftLink", str(i)).value, validate=True)
        for i in range(n)
    )
    require(hashlib.sha256(buf).hexdigest() == sha, "埋め込みファイルの検証失敗")
    if codec:
        import zlib

        require(
            len(codec) == 2
            and codec[0] == "deflate"
            and type(codec[1]) is int
            and 0 < codec[1] <= 512 * 1024**2,
            "埋め込み形式が異なります。",
        )
        reader = zlib.decompressobj()
        buf = reader.decompress(buf, codec[1] + 1)
        require(
            reader.eof and not reader.unused_data and len(buf) == codec[1],
            "埋め込みデータを展開できません。",
        )
    (folder / "embedded.sc").write_bytes(buf)
    return True


def matrix(o):
    m = o.transform2
    return [m.getCell(r, c) * (10 if c == 3 else 1) for r in range(3) for c in range(4)]


def pull(app, doc, folder, activate=True):
    require(doc, "デザインがありません。")
    if activate:
        doc.activate()
    d = design(doc)
    r = d.rootComponent
    warnings = []
    info = dict(
        name=doc.name, parts=[], joints=[], params=[], stats=stats(d), warnings=warnings
    )
    if doc.isSaved:
        f = doc.dataFile
        info.update(
            name=f.name,
            version=f.versionId,
            revision=f.versionNumber,
            parent=f.parentFolder.id,
            modified=doc.isModified,
        )
    if doc.documentReferences.count:
        warnings.append(
            "外部参照あり。リンクを保つため元設計への反映を無効化しました。"
        )
        info["native"] = False
    else:
        export(d, folder / "base.f3d", True)
        info["native"] = True
    info["embedded"] = extract(r, folder)
    if r.bRepBodies.count:
        # Export only bodies owned directly by root; avoid duplicating subassemblies.
        if r.occurrences.count:
            mgr = F.TemporaryBRepManager.get()
            copies = [mgr.copy(b) for b in r.bRepBodies]
            tmp, td = blank(app)
            try:
                for b in copies:
                    require(
                        td.rootComponent.bRepBodies.add(b),
                        "ルートのボディをコピーできません。",
                    )
                export(td, folder / "root.step")
            finally:
                tmp.close(False)
                doc.activate()
        else:
            export(d, folder / "root.step")
        info["parts"].append(dict(name="Root", step="root.step", key="", grounded=True))
    paths = {""}
    seen = {}
    for i, o in enumerate(r.occurrences):
        c = o.component
        key = o.fullPathName
        if not (c.bRepBodies.count or c.occurrences.count):
            warnings.append("形状なし " + key)
            continue
        if c.occurrences.count:
            warnings.append("下位アセンブリを一体化 " + key)
        if c.id not in seen:
            seen[c.id] = str(i) + ".step"
            export(d, folder / seen[c.id], False, c)
        paths.add(key)
        info["parts"].append(
            dict(
                name=c.name,
                step=seen[c.id],
                key=key,
                grounded=o.isGrounded or o.isGroundToParent,
                matrix=matrix(o),
            )
        )
    require(info["parts"], "変換できるソリッドがありません。")
    if r.rigidGroups.count:
        warnings.append("剛性グループは元の F3D にのみ保持します。")
    for attr, j in all_joints(r):
        try:
            kind, values = motion_info(j)
            a = j.occurrenceTwo.fullPathName if j.occurrenceTwo else ""
            b = j.occurrenceOne.fullPathName if j.occurrenceOne else ""
            require(a in paths and b in paths and a != b, "階層または参照先")
            require(
                kind in ("rigid", "revolute", "slider", "cylindrical"), "未対応 " + kind
            )
            require(
                not j.isSuppressed and not getattr(j, "isLocked", False),
                "抑制またはロック中",
            )
            item = dict(name=j.name, group=attr, type=kind, a=a, b=b, values=values)
            if kind != "rigid":
                tr = j.transform if attr == "asBuiltJoints" else j.geometryOneTransform
                m = j.jointMotion
                axis = (
                    m.slideDirectionVector if kind == "slider" else m.rotationAxisVector
                )
                item.update(
                    point=[v * 10 for v in tr.translation.asArray()],
                    axis=list(axis.asArray()),
                )
            info["joints"].append(item)
        except Exception as e:
            warnings.append(j.name + " を SC で省略 " + str(e))
    if r.motionLinks.count:
        warnings.append("モーションリンクは元の F3D にのみ保持します。")
    for v in user_parameters(d):
        unit = v.unit
        if unit in ("mm", "cm", "m", "in", "ft"):
            scale, out = 10.0, "mm"
        elif unit in ("rad", "deg"):
            scale, out = 180 / math.pi, "deg"
        elif not unit:
            scale, out = 1.0, "unitless"
        else:
            warnings.append("未対応単位 " + v.name + " " + str(unit))
            continue
        info["params"].append(
            dict(
                name=v.name,
                unit=out,
                scale=scale,
                value=v.value * scale,
                expr=v.expression,
            )
        )
    return info


def patch(app, folder, p):
    info = json.loads((folder / "fusion.json").read_text(encoding="utf8"))
    require(info["native"], "外部参照のある設計です。")
    build = folder / pick_id(p["build"])
    changes = json.loads((build / "changes.json").read_text(encoding="utf8"))
    doc = load_archive(app, folder / "base.f3d")
    try:
        d = design(doc)
        r = d.rootComponent
        require(
            all(stats(d)[k] == v for k, v in info["stats"].items()),
            "部品またはジョイントの構成が異なります。",
        )
        for v in changes["params"]:
            param = require(d.userParameters.itemByName(v["name"]), v["name"])
            param.value = v["value"] / v["scale"]
        require(d.computeAll(), "パラメータを再計算できません。")
        for item in changes["joints"]:
            j = require(
                getattr(r, item["group"]).itemByName(item["name"]), item["name"]
            )
            require(motion_info(j)[0] == item["type"], "ジョイント形式が異なります。")
            set_limits(j, item["limits"])
        for item in changes["joints"]:
            j = getattr(r, item["group"]).itemByName(item["name"])
            for u in item["values"]:
                setattr(j.jointMotion, u["prop"] + "Value", u["target"] / u["factor"])
                if d.snapshots.hasPendingSnapshot:
                    d.snapshots.add()
        require(d.computeAll(), "ジョイントを再計算できません。")
        for item in changes["joints"]:
            j = getattr(r, item["group"]).itemByName(item["name"])
            for v, w in zip(motion_info(j)[1], item["values"]):
                require(
                    abs(v["base"] - w["target"]) < 1e-4,
                    "指定した駆動値になりません " + j.name + str(v),
                )
        for v in changes["params"]:
            require(
                abs(
                    d.userParameters.itemByName(v["name"]).value * v["scale"]
                    - v["value"]
                )
                < 1e-5,
                v["name"],
            )
        for old in r.attributes.itemsByGroup("SolidCraftLink"):
            old.deleteMe()
        if p.get("embed"):
            embed(r, build / "source.sc")
        return check_result(app, doc, d, build / "design.f3d")
    except Exception:
        if doc.isValid and not doc.isSaved:
            doc.close(False)
        raise


def publish(app, folder, p):
    build = folder / pick_id(p["build"])
    target = app.data.findFolderById(p["folder"])
    name = p["name"].strip()
    require(
        not app.isOffLine and target and name,
        "保存先またはオンライン状態を確認してください。",
    )
    require((build / "verified.json").is_file(), "検証済みのファイルが見つかりません。")
    require(
        not any(f.name.casefold() == name.casefold() for f in target.dataFiles),
        "同名の設計があります。別の名前を指定してください。",
    )
    doc = load_archive(app, build / "design.f3d")
    require(
        doc.saveAs(name, target, "SolidCraft Link", ""),
        "クラウドへの別名保存に失敗しました。",
    )
    return dict(submitted=True, name=name)


def point(coords):
    return C.Point3D.create(*(float(x) / 10 for x in coords))


def literal(expr):
    try:
        return (
            "%g mm" % float(expr)
            if float(expr).is_integer()
            else str(float(expr)) + " mm"
        )
    except ValueError:
        return str(expr)


def val(expr):
    return C.ValueInput.createByString(literal(expr))


def sketch_at(comp, z):
    plane = comp.xYConstructionPlane
    if abs(z) > 1e-8:
        planes = comp.constructionPlanes
        opt = planes.createInput()
        opt.setByOffset(plane, val(z))
        plane = planes.add(opt)
        plane.isLightBulbOn = False
    return comp.sketches.add(plane)


def replay_relation(sk, curves, pts, c):
    """SC indices refer to the curve sequence, including construction curves."""
    gc = sk.geometricConstraints
    kind = c["type"]
    fn = {
        "perpendicular": "addPerpendicular2",
        "parallel": "addParallel",
        "collinear": "addCollinear",
        "concentric": "addConcentric",
        "tangent": "addTangent",
        "equal": "addEqual",
    }.get(kind)
    if fn:
        require(
            getattr(gc, fn)(curves[c["a"]], curves[c["b"]]),
            "幾何拘束を適用できません。",
        )
    elif kind in ("coincident", "horizontal_points", "vertical_points"):
        fn = {
            "coincident": "addCoincident",
            "horizontal_points": "addHorizontalPoints",
            "vertical_points": "addVerticalPoints",
        }[kind]
        require(getattr(gc, fn)(pts[c["p"]], pts[c["q"]]), "点の拘束を適用できません。")
    elif kind == "midpoint":
        require(gc.addMidPoint(pts[c["p"]], curves[c["l"]]), "中点を拘束できません。")
    elif kind == "point_on_curve":
        require(
            gc.addCoincident(pts[c["p"]], curves[c["c"]]), "曲線上に拘束できません。"
        )
    elif kind in ("symmetric", "symmetric_lines"):
        pair = (
            (pts[c["p"]], pts[c["q"]])
            if kind == "symmetric"
            else (curves[c["a"]], curves[c["b"]])
        )
        require(gc.addSymmetry(*pair, curves[c["l"]]), "対称拘束を適用できません。")
    else:
        raise ValueError("スケッチ拘束未対応 " + kind)


def curve_points(sk, raw, curves):
    points = {0: sk.originPoint}
    for c, obj in zip(raw["curves"], curves):
        for key, attr in (
            ("a", "startSketchPoint"),
            ("b", "endSketchPoint"),
            ("c", "centerSketchPoint"),
        ):
            if key in c:
                points[c[key]] = getattr(obj, attr)
    return points


def profile_sketch(comp, f, d, sketches):
    def length(x):
        return d.fusionUnitsManager.evaluateExpression(literal(x), "mm") * 10

    if f["type"] == "cylinder":
        axis = f["axis"]
        require(
            all(abs(v) < 1e-9 or abs(abs(v) - 1) < 1e-9 for v in axis),
            "円柱軸に未対応です。",
        )
        xaxis = [1, 0, 0] if not axis[0] else [0, 1, 0]
        yaxis = (
            C.Vector3D.create(*axis).crossProduct(C.Vector3D.create(*xaxis)).asArray()
        )
        sk, local = local_sketch(
            comp, [distance_mm(d, v) for v in f["base"]], xaxis, list(yaxis)
        )
        center = local([0, 0])
        x, y = center.x * 10, center.y * 10
        circle = sk.sketchCurves.sketchCircles.addByCenterRadius(
            center, length(f["radius"]) / 10
        )
        circle.centerSketchPoint.isFixed = True
        sk.sketchDimensions.addRadialDimension(
            circle, point([x + length(f["radius"]) + 5, y + 6, 0])
        ).parameter.expression = literal(f["radius"])
    elif f["type"] == "box":
        x, y, z = [distance_mm(d, v) for v in f["corner"]]
        w, h = length(f["length"]), length(f["width"])
        if f.get("centred"):
            x, y, z = x - w / 2, y - h / 2, z - length(f["height"]) / 2
        sk = sketch_at(comp, z)
        lines = sk.sketchCurves.sketchLines.addTwoPointRectangle(
            point([x, y, 0]), point([x + w, y + h, 0])
        )
        lines.item(0).startSketchPoint.isFixed = True
        for i in (0, 1):
            line = lines.item(i)
            a, b = line.startSketchPoint, line.endSketchPoint
            horizontal = abs(a.geometry.x - b.geometry.x) > 1e-7
            dim = sk.sketchDimensions.addDistanceDimension(
                a,
                b,
                1 if horizontal else 2,
                point(
                    [x + w / 2, y - 6, 0] if horizontal else [x + w + 6, y + h / 2, 0]
                ),
            )
            dim.parameter.expression = literal(f["length" if horizontal else "width"])
    else:
        plane = f["plane"]
        if plane.get("type") == "custom":
            pl = plane["plane"]
            sk, local = local_sketch(
                comp,
                [distance_mm(d, x) for x in pl["origin"]],
                pl["x_dir"],
                pl["y_dir"],
            )
        else:
            x, y = {
                "XY": ([1, 0, 0], [0, 1, 0]),
                "XZ": ([1, 0, 0], [0, 0, 1]),
                "YZ": ([0, 1, 0], [0, 0, 1]),
            }[plane["name"]]
            sk, local = local_sketch(comp, [0, 0, 0], x, y)
        raw = f["sketch"]
        pts = [local(p["pos"]) for p in raw["points"]]
        circles = []
        made = {}
        ordered = []
        for curve in raw["curves"]:
            if curve["type"] == "line":
                a, b = curve["a"], curve["b"]
                obj = sk.sketchCurves.sketchLines.addByTwoPoints(
                    made.get(a, pts[a]), made.get(b, pts[b])
                )
                made[a], made[b] = obj.startSketchPoint, obj.endSketchPoint
            elif curve["type"] == "circle":
                obj = sk.sketchCurves.sketchCircles.addByCenterRadius(
                    pts[curve["c"]], curve["r"] / 10
                )
                circles.append(obj)
                made[curve["c"]] = obj.centerSketchPoint
            else:
                raise ValueError("スケッチ曲線未対応 " + curve["type"])
            ordered.append(obj)
            sketches[("curve", f["id"], curve["id"])] = obj
            obj.isConstruction = curve.get("construction", False)
        for c in raw.get("constraints", []):
            if c["type"] in ("horizontal", "vertical"):
                op = (
                    sk.geometricConstraints.addHorizontal
                    if c["type"] == "horizontal"
                    else sk.geometricConstraints.addVertical
                )
                op(ordered[c["l"]])
            elif c["type"] in ("diameter", "radius"):
                circ = circles[c["c"]]
                pt = circ.centerSketchPoint.geometry.copy()
                pt.x += circ.radius + 0.5
                pt.y += 0.5
                fn = (
                    sk.sketchDimensions.addDiameterDimension
                    if c["type"] == "diameter"
                    else sk.sketchDimensions.addRadialDimension
                )
                dim = fn(circ, pt)
                dim.parameter.expression = literal(
                    f.get("expressions", {}).get(c.get("param"), c["value"])
                )
            elif c["type"] == "coincident" and 0 in (c["p"], c["q"]):
                made[max(c["p"], c["q"])].isFixed = True
            else:
                replay_relation(sk, ordered, curve_points(sk, raw, ordered), c)
    sk.name = f["name"] if f["type"] == "sketch" else f["name"] + " profile"
    return sk


def replay(comp, f, d, sketches):
    kind = f["type"]
    if kind == "sketch" and f.get("importFace"):
        hit = point(f["importFace"])
        matches = []
        for body in comp.bRepBodies:
            for candidate in body.faces:
                if not C.Plane.cast(candidate.geometry):
                    continue
                ok, uv = candidate.evaluator.getParameterAtPoint(hit)
                if ok and candidate.evaluator.isParameterOnFace(uv):
                    ok, pt = candidate.evaluator.getPointAtParameter(uv)
                    if ok and pt.distanceTo(hit) < 1e-5:
                        matches.append(candidate)
        require(len(matches) == 1, "押し出しの基準面を特定できません。")
        sketches[f["id"]] = matches[0]
        return
    if kind == "sketch":
        sketches[f["id"]] = profile_sketch(comp, f, d, sketches)
        return
    if kind == "extrude" and f.get("importProfile"):
        face = sketches[f["sketch"]]
        extent = f["extent"]
        require(
            extent["direction"] == "positive" and not extent.get("taper"),
            "押し出し方向を確認してください。",
        )
        op = {"join": 0, "cut": 1}[f["operation"]]
        feat = comp.features.extrudeFeatures.addSimple(
            face, val(extent["distance"]), op
        )
    elif kind in ("box", "cylinder", "extrude"):
        if kind == "extrude":
            sk = sketches[f["sketch"]]
            extent = f["extent"]
            require(
                extent["direction"] in ("positive", "negative", "symmetric")
                and f["profiles"]["type"] == "all",
                "未対応の押し出し範囲です。",
            )
            height = extent["distance"]
        else:
            sk = profile_sketch(comp, f, d, sketches)
            height = f["height"]
        require(sk.profiles.count == 1, "単一プロファイルのみ対応")
        op = {"new_body": 3, "join": 0, "cut": 1, "intersect": 2}[f["operation"]]
        tool = comp.features.extrudeFeatures
        if kind == "extrude" and (
            extent["direction"] != "positive" or extent.get("taper")
        ):
            inp = tool.createInput(sk.profiles.item(0), op)
            taper = angle_input(extent["taper"]) if extent.get("taper") else None
            if extent["direction"] == "symmetric":
                require(
                    inp.setSymmetricExtent(
                        val(height), extent.get("convention") == "total_distance", taper
                    ),
                    "対称押し出し失敗",
                )
            else:
                direction = (
                    F.ExtentDirections.PositiveExtentDirection
                    if extent["direction"] == "positive"
                    else F.ExtentDirections.NegativeExtentDirection
                )
                require(
                    inp.setOneSideExtent(
                        F.DistanceExtentDefinition.create(val(height)), direction, taper
                    ),
                    "押し出し範囲エラー",
                )
            feat = tool.add(inp)
        else:
            feat = tool.addSimple(sk.profiles.item(0), val(height), op)
        sk.isLightBulbOn = False
        if op == 3:
            feat.bodies.item(0).name = f["body_names"][0]
            if kind == "box" and "id" in f:
                sketches[("box", f["id"])] = feat.bodies.item(0).name
    elif kind in ("fillet", "chamfer"):
        edges = C.ObjectCollection.create()
        for i, xyz in enumerate(f["edges"]):
            # SC keeps pick points at the original size. Re-resolve two named
            # box faces on the resized body, then require a single edge hit.
            names = f.get("edge_names") or []
            match = (
                re.fullmatch(r"F(\d+):([+-])([xyz])\|F\1:([+-])([xyz])", names[i] or "")
                if i < len(names)
                else None
            )
            body_name = sketches.get(("box", int(match[1]))) if match else None
            if body_name and match[3] != match[5]:
                candidates = [b for b in comp.bRepBodies if b.name == body_name]
                require(len(candidates) == 1, "エッジの元のボディを特定できません。")
                box = candidates[0].preciseBoundingBox
                lo, hi = box.minPoint.asArray(), box.maxPoint.asArray()
                xyz = [5 * (u + v) for u, v in zip(lo, hi)]
                for sign, axis in [(match[2], match[3]), (match[4], match[5])]:
                    idx = "xyz".index(axis)
                    xyz[idx] = 10 * (hi if sign == "+" else lo)[idx]
            pt = point(xyz)
            matches = []
            for body in comp.bRepBodies:
                for edge in body.edges:
                    ok, t = edge.evaluator.getParameterAtPoint(pt)
                    if not ok:
                        continue
                    ok, nearest = edge.evaluator.getPointAtParameter(t)
                    if ok and pt.distanceTo(nearest) < 1e-5:
                        matches.append(edge)
            require(len(matches) == 1, "フィレットのエッジが一意に決まりません。")
            edges.add(matches[0])
        if kind == "chamfer":
            chamfers = comp.features.chamferFeatures
            inp = chamfers.createInput2()
            inp.chamferEdgeSets.addEqualDistanceChamferEdgeSet(
                edges, val(f["distance"]), False
            )
            feat = chamfers.add(inp)
        else:
            fillets = comp.features.filletFeatures
            inp = fillets.createInput()
            inp.edgeSetInputs.addConstantRadiusEdgeSet(edges, val(f["radius"]), False)
            feat = fillets.add(inp)
    elif kind == "hole":
        require(
            f["hole"]["type"] == "simple" and f["direction"][2] < -0.999999,
            "下向き貫通穴のみ対応",
        )
        pt = point(f["position"])
        faces = [
            face
            for b in comp.bRepBodies
            for face in b.faces
            if C.Plane.cast(face.geometry)
            and abs(face.pointOnFace.z - pt.z) < 1e-5
            and abs(face.geometry.normal.z) > 0.999999
        ]
        require(len(faces) == 1, "穴を開ける面が一意に決まりません。")
        holes = comp.features.holeFeatures
        inp = holes.createSimpleInput(val(f["diameter"]))
        holes_sketch = comp.sketches.add(faces[0])
        hole_pt = holes_sketch.sketchPoints.add(holes_sketch.modelToSketchSpace(pt))
        require(inp.setPositionBySketchPoint(hole_pt), "穴位置エラー")
        if f.get("depth"):
            inp.tipAngle = val("180 deg")
            require(inp.setDistanceExtent(val(f["depth"])), "穴深さを設定できません。")
        else:
            inp.setAllExtent(F.ExtentDirections.PositiveExtentDirection)
        inp.participantBodies = [faces[0].body]
        feat = holes.add(inp)
        holes_sketch.isLightBulbOn = False
    else:
        feat = operations(comp, f, d, sketches)
    feat.name = f["name"]
    sketches[("feature", f["id"])] = feat
    require(feat.healthState == 0, "加工に警告があります。" + f["name"])


def history(app, doc, d, spec, build, p):
    if spec.get("seed"):
        options = app.importManager.createSTEPImportOptions(str(build / "seed.step"))
        source = require(
            app.importManager.importToNewDocument(options),
            "基準ボディを取り込めません。",
        )
        try:
            copy_bodies(source, d.rootComponent, 1)
        finally:
            if source.isValid and not source.isSaved:
                source.close(False)
        d.rootComponent.bRepBodies.item(0).name = spec["seed"]
    d.designType = F.DesignTypes.ParametricDesignType
    r = d.rootComponent
    occs = {}
    comps = {}
    sketches = {}
    for v in spec.get("params", []):
        require(
            d.userParameters.add(
                v["name"],
                C.ValueInput.createByString(str(v["value"]) + " " + v["unit"]),
                v["unit"],
                "SolidCraft",
            ),
            v["name"],
        )
    for part in spec["parts"]:
        if spec.get("seed") and part["component"] == 0:
            comps[0] = r
            continue
        m = C.Matrix3D.create()
        if part["transform"]:
            for a, row in enumerate(part["transform"]):
                for b, x in enumerate(row):
                    m.setCell(b, a, x / 10 if a == 3 and b < 3 else x)
        o = r.occurrences.addNewComponent(m)
        o.component.name = part["name"]
        o.isGrounded = part["grounded"]
        occs[part["id"]] = o
        comps[part["component"]] = o.component
    if spec.get("anchor"):
        occs[0] = r.occurrences.addNewComponent(C.Matrix3D.create())
        occs[0].component.name = "World"
        occs[0].isGrounded = True
    for f in spec["features"]:
        try:
            replay(comps[f.get("component", 0)], f, d, sketches)
        except Exception as exc:
            raise RuntimeError(f["name"] + " / " + str(exc)) from exc
    for j in spec["joints"]:
        created = make_joint(r, occs, j)
        if j["type"] == "slider" and j["limits"] and j["limits"][0]:
            precise_slide_limits(d, created, j["limits"][0])
    require(d.computeAll(), "再計算失敗")

    sequence = audit(d)["history"] if spec.get("seed") else None

    def validate(design):
        if sequence is not None:
            require(
                audit(design)["history"] == sequence, "再読込した履歴が変わりました。"
            )
        verify_solids(design, spec["measure"])
        return dict(bodies=len(spec["measure"]), features=len(spec["features"]))

    validate(d)
    if p.get("embed"):
        embed(r, build / "source.sc")
    return check_result(app, doc, d, build / "design.f3d", validate)


def document_inventory(d):
    r = d.rootComponent
    return dict(
        stats=stats(d),
        sketches=sum(c.sketches.count for c in d.allComponents),
        components=d.allComponents.count,
        roots=r.occurrences.count,
        params=d.userParameters.count,
        types=[
            j.jointMotion.jointType
            for j in [*r.allJoints, *r.allAsBuiltJoints]
            if j.jointMotion
        ],
        rootjoints=r.joints.count + r.asBuiltJoints.count,
    )


def cloud_read(app, p):
    f = require(app.data.findFileById(p["version"]), "この版を取得できません。")
    require(f.versionId == p["version"], "設計の版が異なります。")
    prior = list(app.documents)
    doc = require(app.documents.open(f, False), "設計を開けません。")
    try:
        require(
            not doc.isModified and doc.dataFile.versionId == p["version"],
            "未保存の変更または版の相違があります。",
        )
        d = design(doc)
        return dict(
            name=f.name,
            version=f.versionId,
            v=f.versionNumber,
            latestId=f.latestVersion.versionId,
            linked=doc.documentReferences.count,
            top=[
                (
                    o.name,
                    o.component.occurrences.count,
                    o.component.joints.count,
                    o.isReferencedComponent,
                )
                for o in list(d.rootComponent.occurrences)[:8]
            ],
            **document_inventory(d),
        )
    finally:
        if doc not in prior and not doc.isVisible and not doc.isModified:
            doc.close(False)


def safe_attr(obj, field, default=None):
    try:
        return getattr(obj, field)
    except Exception:
        return default


def joint_path(j):
    ac = safe_attr(j, "assemblyContext")
    return ac.fullPathName if ac else ""


def endpoint(j, attr):
    key = safe_attr(safe_attr(j, attr), "fullPathName")
    if not key:
        key = safe_attr(safe_attr(safe_attr(j, "nativeObject"), attr), "fullPathName")
        if key and joint_path(j) and not key.startswith(joint_path(j) + "+"):
            key = joint_path(j) + "+" + key
    return key or ""


def origin(j):
    frame = safe_attr(j, "geometryOneTransform") or safe_attr(j, "transform")
    v = safe_attr(frame, "translation") or safe_attr(safe_attr(j, "geometry"), "origin")
    return [x * 10 for x in v.asArray()] if v else None


def separate_names(root):
    # Externally linked designs may give distinct occurrences the exact
    # same fullPathName. Match component identities, never traversal order.
    from collections import defaultdict

    by_path = defaultdict(list)
    for occ in root.allOccurrences:
        by_path[occ.fullPathName].append(occ)
    aliases = {}
    for path, group in by_path.items():
        if len(group) == 1:
            continue
        ids = sorted(o.component.id for o in group)
        require(len(set(ids)) == len(ids), "同じ配置と部品 ID が重複 " + path)
        aliases[path] = {
            ident: path + " [" + str(n) + "]" for n, ident in enumerate(ids, 1)
        }
        require(
            not any(k in by_path for k in aliases[path].values()),
            "配置名が衝突 " + path,
        )
    return aliases


def named(key, occ, aliases):
    if key not in aliases:
        return key
    require(occ, "配置の参照がありません " + key)
    return require(aliases[key].get(occ.component.id), "配置の ID が異なります " + key)


def recover_rigid_ends(root, motion, aliases):
    """Resolve one missing side only when two occurrence proxies agree on the joint."""
    unresolved = [
        row
        for row in motion
        if row["group"] == "joints"
        and row["type"] == "rigid"
        and row["path"]
        and bool(row["a"]) != bool(row["b"])
    ]
    if not unresolved:
        return
    from collections import Counter, defaultdict

    identities = Counter(
        (x["path"], x["name"]) for x in motion if x["group"] == "joints"
    )
    by_joint = defaultdict(set)
    owners = {row["path"] for row in unresolved}
    for occ in root.allOccurrences:
        if not any(occ.fullPathName.startswith(p + "+") for p in owners):
            continue
        for joint in safe_attr(occ, "joints") or []:
            owner = joint_path(joint)
            if owner in owners:
                by_joint[owner, joint.name].add(named(occ.fullPathName, occ, aliases))
    for row in unresolved:
        ends = by_joint[row["path"], row["name"]]
        known = row["a"] or row["b"]
        if (
            identities[row["path"], row["name"]] == 1
            and row["path"] not in aliases
            and len(ends) == 2
            and known in ends
        ):
            row["a" if not row["a"] else "b"] = next(iter(ends - {known}))


def audit(d, aliases=None, *, checkpoint=lambda msg: None):
    r = d.rootComponent
    aliases = aliases or {}

    def target(j, attr):
        key = endpoint(j, attr)
        if key not in aliases:
            return key
        occ = safe_attr(j, attr) or safe_attr(safe_attr(j, "nativeObject"), attr)
        return named(key, occ, aliases)

    motion = []
    for group, items in [
        ("joints", r.allJoints),
        ("asBuiltJoints", r.allAsBuiltJoints),
    ]:
        for i, j in enumerate(items):
            if i % 32 == 0:
                checkpoint(f"ジョイントを確認中（{len(motion):,} 件確認済み）")
            try:
                kind, values = motion_info(j)
                m = j.jointMotion
                axis = safe_attr(
                    m,
                    "slideDirectionVector"
                    if kind == "slider"
                    else "rotationAxisVector",
                )
                axis = list(axis.asArray()) if axis else None
            except Exception:
                kind, values, axis = "unknown", [], None
            motion.append(
                dict(
                    group=group,
                    path=joint_path(j),
                    name=j.name,
                    a=target(j, "occurrenceTwo"),
                    b=target(j, "occurrenceOne"),
                    point=origin(j) if kind != "rigid" else None,
                    type=kind,
                    values=values,
                    axis=axis,
                    suppressed=safe_attr(j, "isSuppressed"),
                    locked=safe_attr(j, "isLocked"),
                    health=safe_attr(j, "healthState"),
                )
            )
    recover_rigid_ends(r, motion, aliases)
    history = []
    total = history_count(d)
    for i in range(total):
        if i % 64 == 0:
            checkpoint(f"加工履歴を確認中（{i:,} / {total:,} 件）")
        o = d.timeline.item(i)
        history.append(
            [
                o.name,
                safe_attr(safe_attr(o, "entity"), "objectType", ""),
                safe_attr(o, "isSuppressed"),
                safe_attr(o, "healthState"),
            ]
        )
    groups = [
        dict(
            name=g.name,
            suppressed=safe_attr(g, "isSuppressed"),
            members=sorted(named(o.fullPathName, o, aliases) for o in g.occurrences),
        )
        for g in r.allRigidGroups
    ]
    return dict(
        stats=stats(d),
        history=history,
        joints=motion,
        groups=groups,
        params=[[v.name, v.expression, v.unit] for v in user_parameters(d)],
        occ={
            named(o.fullPathName, o, aliases): [o.component.bRepBodies.count, matrix(o)]
            for o in r.allOccurrences
        },
        sketchCount=sum(c.sketches.count for c in d.allComponents),
        components=d.allComponents.count,
    )


def dump(file, raw):
    file.write_text(
        json.dumps(raw, ensure_ascii=False, allow_nan=False), encoding="utf8"
    )


class ReceiveCancelled(Exception):
    pass


def receive_checkpoint(folder, p, message=None):
    if not p.get("watchReceive"):
        return
    if (folder / "receive.stop").exists():
        raise ReceiveCancelled()
    if message:
        try:
            temp = folder / "receive.tmp"
            dump(temp, message)
            temp.replace(folder / "receive.json")
        except OSError:
            pass  # A progress display must not interrupt a read.


def snapshot(app, folder, p):
    try:
        return read_snapshot(app, folder, p)
    except ReceiveCancelled:
        return {"cancelled": True}


def read_snapshot(app, folder, p):
    import os

    f = require(app.data.findFileById(p["version"]), "ファイルがありません。")
    require(f.versionId == p["version"], "別の版です。")
    receive_checkpoint(folder, p, "Fusion で設計と参照先を読み込み中")
    prior = list(app.documents)
    doc = require(app.documents.open(f, False), "設計を開けません。")
    # Fusion may surface read-only children even for a hidden open. Only
    # track documents created synchronously by our own open operation.
    children = []
    if (p.get("part") or p.get("sourceOnly")) and os.getenv("SOLIDCRAFT_LINK_SESSION"):
        children = [x for x in app.documents if x not in prior and x != doc]
    try:
        require(
            not doc.isModified and doc.dataFile.versionId == p["version"],
            "未保存の変更または版の相違があります。",
        )
        if p.get("sourceOnly"):
            refs = [
                ref.dataFile.versionId
                for ref in doc.documentReferences
                if safe_attr(ref, "dataFile")
            ]
            return dict(
                version=f.versionId,
                parent=f.parentFolder.id,
                refs=refs,
                linked=doc.documentReferences.count,
            )
        receive_checkpoint(folder, p, "配置とジョイントを確認中")
        d = design(doc)
        aliases = separate_names(d.rootComponent) if p.get("part") else {}
        source = audit(
            d, aliases, checkpoint=lambda msg: receive_checkpoint(folder, p, msg)
        )
        receive_checkpoint(folder, p, "履歴と形状を記録中")
        if aliases:
            dump(folder / "aliases.json", aliases)
        if p.get("compare"):
            dump(folder / "cloud-audit.json", source)
            return source["stats"]
        dump(folder / "original.json", source)
        if source["history"]:
            capture_operations(d, folder, aliases)
        if p.get("operationsOnly") and doc.documentReferences.count:
            # Resolve each document boundary in its own design. An occurrence
            # proxy higher in the tree may have no documentReference at all.
            placements = {}
            for occ in d.rootComponent.allOccurrences:
                if not occ.isReferencedComponent:
                    continue
                ref = safe_attr(occ, "documentReference")
                version = safe_attr(safe_attr(ref, "dataFile"), "versionId")
                if version:
                    placements.setdefault(version, []).append(
                        named(occ.fullPathName, occ, aliases)
                    )
            dump(
                folder / "references.json",
                [
                    dict(
                        name=r.dataFile.name,
                        version=r.dataFile.versionId,
                        paths=placements.get(r.dataFile.versionId, []),
                    )
                    for r in doc.documentReferences
                    if safe_attr(r, "dataFile")
                ],
            )
        if p.get("operationsOnly"):
            if p.get("exportSingle") and not doc.documentReferences.count:
                require(
                    not (folder / "input.f3d").exists(), "複製先にファイルがあります。"
                )
                export(d, folder / "input.f3d", True)
            return dict(
                version=f.versionId,
                parent=f.parentFolder.id,
                linked=doc.documentReferences.count,
                nested=bool(
                    doc.documentReferences.count
                    and any(
                        o.isReferencedComponent
                        and (o.nativeObject or o).sourceComponent.parentDesign != d
                        for o in d.rootComponent.allOccurrences
                    )
                ),
            )
        part = None
        if (
            p.get("part")
            and not doc.documentReferences.count
            and not source["occ"]
            and source["stats"]["bodies"]
        ):
            part = pull(app, doc, folder, activate=False)
        elif not doc.documentReferences.count:
            export(d, folder / "base.f3d", True)
        if p.get("part") and doc.documentReferences.count:
            dump(
                folder / "references.json",
                [
                    dict(name=r.dataFile.name, version=r.dataFile.versionId)
                    for r in doc.documentReferences
                    if safe_attr(r, "dataFile")
                ],
            )
            if p.get("precise"):
                dump(
                    folder / "source-stage.json",
                    dict(
                        version=f.versionId,
                        linked=doc.documentReferences.count,
                        parent=f.parentFolder.id,
                    ),
                )
            geometry_index(app, folder, p, opened=doc)
        return dict(
            part=part,
            name=f.name,
            revision=f.versionNumber,
            version=f.versionId,
            parent=f.parentFolder.id,
            linked=doc.documentReferences.count,
            stats=source["stats"],
            native=(folder / "base.f3d").exists(),
        )
    finally:
        if doc not in prior and not doc.isVisible and not doc.isModified:
            doc.close(False)
        # A cold download can expose a child whose parent session is still
        # being released. Give Fusion a full event turn before closing it.
        # Keep handles in-process, never identify a user document by its name.
        release_children(app, folder, p, children)


def opened_dependencies(app, prior, doc):
    import os

    if not os.getenv("SOLIDCRAFT_LINK_SESSION"):
        return []
    return [x for x in app.documents if x not in prior and x != doc]


def release_children(app, folder, p, children):
    deferred = globals().get("pending_closes")
    if children and p.get("watchReceive") and deferred is not None:
        dump(folder / "receive-close.json", True)
        deferred[folder.name] = children
    else:
        close_dependencies(app, children)


def close_dependencies(app, children):
    # Closing one dependency can invalidate several other Fusion wrappers.
    for child in reversed(children):
        if not safe_attr(child, "isValid", False) or child not in list(app.documents):
            continue
        if child != app.activeDocument and child.isSaved and not child.isModified:
            child.close(False)


def insert_copy(app, root, source, pin, children):
    import os

    before = list(app.documents)
    try:
        return require(
            root.occurrences.addByInsert(source, C.Matrix3D.create(), pin), "挿入失敗"
        )
    finally:
        if os.getenv("SOLIDCRAFT_LINK_SESSION"):
            children.extend(x for x in app.documents if x not in before)


def component_mesh(c, sub, full):
    import array
    import hashlib
    import struct

    rows = []
    for body in c.bRepBodies:
        calc = body.meshManager.createMeshCalculator()
        calc.surfaceTolerance = 0.065 if full else 0.034
        calc.maxNormalDeviation = 0.6 if full else 0.40
        mesh = require(calc.calculate(), c.name + " / " + body.name)
        coords = array.array("d", (v * 10 for v in mesh.nodeCoordinatesAsDouble))
        indices = array.array("I", mesh.nodeIndices)
        raw = (
            struct.pack("<8sQQ", b"SCMESH01", len(coords), len(indices))
            + coords.tobytes()
            + indices.tobytes()
        )
        digest = hashlib.sha256(raw).hexdigest() + ".mesh"
        (sub / digest).write_bytes(raw)
        rows.append(dict(name=body.name, blob=digest))
    return rows


def export_definition(app, d, c, dest):
    """Export in definition coordinates, never insert into or edit the source."""
    if not c.occurrences.count and all(body.isVisible for body in c.bRepBodies):
        export(d, dest, component=None if c == d.rootComponent else c)
        return
    # A normal STEP export may omit hidden bodies or duplicate child bodies.
    # Work only in a disposable document, never toggle source visibility.
    mgr = F.TemporaryBRepManager.get()
    copies = [mgr.copy(b) for b in c.bRepBodies]
    temp, target = blank(app)
    try:
        for n, copy in enumerate(copies):
            body = require(
                target.rootComponent.bRepBodies.add(copy), "ボディを複製できません。"
            )
            body.name = f"Body_{n + 1}"
            body.isLightBulbOn = True
        export(target, dest)
    finally:
        temp.close(False)


def geometry_index(app, folder, p, opened=None):
    children = []
    prior = list(app.documents)
    if opened is not None:
        doc = opened
    elif (folder / "base.f3d").is_file():
        doc = load_archive(app, folder / "base.f3d")
    else:
        f = require(app.data.findFileById(p["version"]), "取得に失敗")
        require(f.versionId == p["version"], "別の版です。")
        doc = app.documents.open(f, False)
        if p.get("editableOnly") or p.get("allDefinitions"):
            children = opened_dependencies(app, prior, doc)
        require(
            not doc.isModified and doc.dataFile.versionId == p["version"],
            "未保存または版が異なります。",
        )
    try:
        d = design(doc)
        root = d.rootComponent
        if p.get("full"):
            details = []
            for body in root.bRepBodies:
                details.append(
                    dict(
                        name=body.name,
                        volume=body.volume * 1000,
                        box=[
                            pt.asArray()
                            for pt in [
                                body.preciseBoundingBox.minPoint,
                                body.preciseBoundingBox.maxPoint,
                            ]
                        ],
                        edges=body.edges.count,
                        faces=body.faces.count,
                    )
                )
            dump(folder / "rootBodies.json", details)
            dump(
                folder / "poses.json",
                [
                    [o.fullPathName, matrix(o), o.component.id]
                    for o in root.allOccurrences
                ],
            )
        seen = set()
        items = {}
        nodes = []
        sub = folder / "meshes"
        sub.mkdir(exist_ok=True)

        aliases_path = folder / "aliases.json"
        aliases = (
            json.loads(aliases_path.read_text(encoding="utf8"))
            if aliases_path.is_file()
            else {}
        )

        active = None
        if p.get("editableOnly") or (
            p.get("hybrid")
            and any(not b.isSolid for c in d.allComponents for b in c.bRepBodies)
        ):
            # Get definition-local BRep operands for all feature-bearing components.
            # A surface elsewhere must not downgrade the entire assembly to a mesh.
            expand(d)
            active = set()
            for i in range(history_count(d)):
                obj = safe_attr(d.timeline.item(i), "entity")
                kind = safe_attr(obj, "objectType", "").split("::")[-1]
                if (
                    kind == "Sketch"
                    or kind.endswith("Feature")
                    and kind != "BaseFeature"
                ):
                    owner = safe_attr(obj, "parentComponent")
                    if owner:
                        active.add(owner.id)
        precise = {}
        skipped = {}

        # A Save As can preserve a component GUID in a *different* file.
        # Compare live Fusion objects within each document boundary before
        # reusing the mesh or STEP data of a previous occurrence.
        definitions = {}

        def definition(c, scope):
            group = definitions.setdefault(c.id, [])
            for ordinal, (pin, obj) in enumerate(group):
                if pin == scope and obj == c:
                    break
            else:
                ordinal = len(group)
                group.append((scope, c))
            return c.id if ordinal == 0 else f"{c.id}/{ordinal}"

        def visit(c, key, raw="", scope=None):
            ident = definition(c, scope)
            if len(nodes) % 32 == 0:
                receive_checkpoint(
                    folder, p, f"形状を取得中（配置 {len(nodes):,} 件処理済み）"
                )
            if ident not in items:
                rows = []
                items[ident] = rows
                rows.extend(component_mesh(c, sub, p.get("full")))
                if p.get("precise") and rows and (active is None or c.id in active):
                    receive_checkpoint(
                        folder, p, f"精密形状を取得中（部品定義 {len(items)} 件）"
                    )
                    try:
                        path = folder / f"definition-{len(items)}.step"
                        export_definition(app, d, c, path)
                        precise[ident] = dict(
                            file=path.name,
                            bodies=[
                                dict(
                                    volume=b.getPhysicalProperties(
                                        F.CalculationAccuracy.VeryHighCalculationAccuracy
                                    ).volume
                                    * 1000
                                    if b.isSolid
                                    else 0,
                                    solid=b.isSolid,
                                )
                                for b in c.bRepBodies
                            ],
                        )
                    except Exception as exc:
                        skipped[ident] = str(exc)[:200]
            for o in c.occurrences:
                original = (raw + "+" if raw else "") + o.name
                path = (
                    named(original, o, aliases)
                    if aliases
                    else (key + "+" if key else "") + o.name
                )
                require(
                    not aliases or not key or path.startswith(key + "+"),
                    "下位の配置名が曖昧です " + path,
                )
                label = path
                if p.get("full"):
                    k = 2
                    while path in seen:
                        path = label + " [" + str(k) + "]"
                        k += 1
                    seen.add(path)
                ref = (
                    safe_attr(o, "documentReference")
                    if o.isReferencedComponent
                    else None
                )
                ref_version = safe_attr(safe_attr(ref, "dataFile"), "versionId")
                nodes.append(
                    dict(
                        key=path,
                        reference=ref_version,
                        parent=key,
                        transform=matrix(o),
                        grounded=bool(
                            safe_attr(o, "isGrounded", False)
                            or safe_attr(o, "isGroundToParent", False)
                        ),
                        type=definition(o.component, ref_version or scope),
                        name=o.component.name,
                    )
                )
                visit(o.component, path, original, ref_version or scope)

        visit(root, "")
        dump(
            folder / "mesh-index.json",
            dict(
                root=root.id, items=items, nodes=nodes, precise=precise, skipped=skipped
            ),
        )
        if not (folder / "original.json").exists():
            dump(folder / "original.json", audit(d))
        return dict(parts=len(nodes), definitions=len(items))
    finally:
        if (
            opened is None
            and doc not in prior
            and (not doc.isSaved or (not doc.isVisible and not doc.isModified))
        ):
            doc.close(False)
        release_children(app, folder, p, children)


def archive(app, folder, p):
    build = folder / pick_id(p["build"])
    changes = json.loads((build / "changes.json").read_text(encoding="utf8"))
    doc = load_archive(app, folder / "base.f3d")
    try:
        d = design(doc)
        r = d.rootComponent
        if (folder / "parts.json").is_file():
            expand(d)
        dump(build / "before.json", audit(d))
        for change in changes:
            target = require(
                r.joints.itemByName(change["old"]), "ジョイント名が一致しません。"
            )
            require(
                not r.joints.itemByName(change["new"]), "ジョイント名が重複します。"
            )
            change["timeline"] = target.timelineObject.index
            target.name = change["new"]
            require(target.name == change["new"], "改名できません。")
        dump(build / "applied.json", changes)
        for old in r.attributes.itemsByGroup("SolidCraftLink"):
            old.deleteMe()
        if p["embed"]:
            embed(r, build / "source.sc")
        export(d, build / "design.f3d", True)
    finally:
        doc.close(False)
    probe = load_archive(app, build / "design.f3d")
    try:
        d = design(probe)
        if (folder / "parts.json").is_file():
            expand(d)
        result = audit(d)
        dump(build / "returned.json", result)
        if p["embed"]:
            require(
                extract(d.rootComponent, build)
                and (build / "embedded.sc").read_bytes()
                == (build / "source.sc").read_bytes(),
                "SC 原本の復元に失敗しました。",
            )
        return result["stats"]
    finally:
        probe.close(False)


def dimensions(d):
    result = []
    for p in d.allParameters:
        obj = safe_attr(p, "createdBy")
        if not obj:
            continue
        result.append(
            dict(
                name=p.name,
                unit=p.unit,
                role=safe_attr(p, "role"),
                value=safe_attr(p, "value"),
                expr=safe_attr(p, "expression"),
                component=safe_attr(safe_attr(p, "component"), "name"),
                feature=safe_attr(obj, "name"),
                type=obj.objectType,
                index=safe_attr(safe_attr(obj, "timelineObject"), "index"),
            )
        )
    return result


def preflight(d, folder):
    dump(folder / "dimensions.json", dimensions(d))
    dump(folder / "original.json", audit(d))
    export(d, folder / "base.f3d", True)
    return stats(d)


def sample_pair(app, folder):
    recipe = json.loads((folder / "pair.json").read_text(encoding="utf8"))
    doc = app.documents.add(C.DocumentTypes.FusionDesignDocumentType)
    try:
        d = design(doc)
        root = d.rootComponent
        d.designType = F.DesignTypes.ParametricDesignType
        occs = {}
        for end, row in recipe["parts"].items():
            src = require(
                app.data.findFileById(row["version"]), "部品が見つかりません。"
            )
            require(
                src.versionId == row["version"] and not src.hasChildReferences,
                "参照先が異なります。",
            )
            m = C.Matrix3D.create()
            for i, v in enumerate(row["transform"]):
                m.setCell(i // 4, i % 4, v / 10 if i % 4 == 3 else v)
            o = require(root.occurrences.addByInsert(src, m, False), "部品の挿入失敗")
            occs[end] = o
            if end == "a":
                o.isGrounded = True
        require(not doc.documentReferences.count, "外部参照が残っています。")
        make_joint(root, occs, recipe["joint"])
        d.computeAll()
        return preflight(d, folder)
    finally:
        doc.close(False)


def discover(app, folder, p):
    doc = load_archive(app, folder / "base.f3d")
    try:
        d = design(doc)
        expand(d)
        r = d.rootComponent
        require(
            0 < r.occurrences.count <= 16
            and r.occurrences.count == r.allOccurrences.count
            and not r.bRepBodies.count
            and len(r.allRigidGroups) == 0,
            "単層・16部品以内の単独アセンブリを選んでください。",
        )
        info = native_read(d)
        require(
            all(o.component.bRepBodies.count == 1 for o in r.occurrences),
            "各部品にソリッド1個が必要です。",
        )
        require(
            len({o.component.id for o in r.occurrences}) == r.occurrences.count,
            "共有部品の加工には対応していません。",
        )
        dump(folder / "expanded.json", audit(d))
        rows = []
        for n, o in enumerate(r.occurrences):
            comp = o.component
            row = dict(
                key=o.fullPathName,
                name=comp.name,
                grounded=o.isGrounded,
                volume=info["bodies"][o.fullPathName][0]["volume"],
            )
            rows.append(row)
            ex = comp.features.extrudeFeatures
            e = ex.item(ex.count - 1) if ex.count else None
            if (
                e
                and e.operation == 1
                and not e.isSuppressed
                and not e.hasTwoExtents
                and F.DistanceExtentDefinition.cast(e.extentOne)
            ):
                m = e.extentOne.distance
                idx = e.timelineObject.index
                valid = not m.dependencyParameters.count and m.value < 0
                cut = dict(
                    index=idx,
                    distance=m.name,
                    old=m.value * 10,
                    occurrence=o.fullPathName,
                )
                if valid:
                    try:
                        e.timelineObject.rollTo(True)
                        prof = e.profile
                        profiles = (
                            list(prof) if C.ObjectCollection.cast(prof) else [prof]
                        )
                        circles = []
                        for pr in profiles:
                            if not F.Profile.cast(pr) or pr.profileLoops.count != 1:
                                break
                            curves = pr.profileLoops.item(0).profileCurves
                            geom = F.SketchCircle.cast(curves.item(0).sketchEntity)
                            sk = pr.parentSketch
                            if (
                                curves.count != 1
                                or not geom
                                or sk.xDirection.crossProduct(sk.yDirection).z
                                < 0.999999
                            ):
                                break
                            coords = [
                                v * 10
                                for v in geom.centerSketchPoint.worldGeometry.asArray()
                            ]
                            circles.append([coords, geom.radius * 10])
                        if (
                            circles
                            and len(circles) == len(profiles)
                            and all(
                                abs(c[0][2] - circles[0][0][2]) < 1e-6 for c in circles
                            )
                        ):
                            export(d, folder / ("part%d.step" % n), False, comp)
                            row.update(cut=cut, circles=circles)
                    finally:
                        d.timeline.moveToEnd()
            if "cut" not in row:
                export(d, folder / ("part%d.step" % n), False, comp)
        for j, ab in zip(
            [x for x in info["joints"] if x["group"] == "asBuiltJoints"],
            r.allAsBuiltJoints,
        ):
            if j["type"] != "rigid" and not j["point"]:
                j["point"] = [v * 10 for v in ab.transform.translation.asArray()]
        dump(folder / "parts.json", dict(rows=rows, joints=info["joints"]))
        return info["stats"]
    finally:
        doc.close(False)


def expand(d):
    for g in d.timeline.timelineGroups:
        g.isCollapsed = False


def bodies(d):
    out = {}
    for o in [None, *d.rootComponent.allOccurrences]:
        bs = (o.component if o else d.rootComponent).bRepBodies
        if bs.count:
            out[o.fullPathName if o else ""] = [
                dict(
                    volume=b.getPhysicalProperties(
                        F.CalculationAccuracy.HighCalculationAccuracy
                    ).volume
                    * 1000,
                    box=[
                        [t * 10 for t in pt.asArray()]
                        for pt in (
                            b.preciseBoundingBox.minPoint,
                            b.preciseBoundingBox.maxPoint,
                        )
                    ],
                )
                for b in bs
            ]
    return out


def native_read(d):
    expand(d)
    result = audit(d)
    result["bodies"] = bodies(d)
    result["offsets"] = {
        j.name: j.offset.value * 10
        for j in d.rootComponent.joints
        if safe_attr(j, "offset")
    }
    result["offsetNames"] = {
        j.name: j.offset.name for j in d.rootComponent.joints if safe_attr(j, "offset")
    }
    result["circles"] = (
        {
            o.fullPathName: [
                [*(v.origin.asArray()), v.radius * 10]
                for b in o.component.bRepBodies
                for face in b.faces
                if (v := C.Cylinder.cast(face.geometry))
            ]
            for o in d.rootComponent.allOccurrences
        }
        if d.rootComponent.allOccurrences.count < 20
        else {}
    )
    result["lengths"] = {
        p.name: p.value * 10 for p in d.allParameters if p.unit == "mm"
    }
    result["snapshotLengths"] = {
        x["name"]: x["index"]
        for x in dimensions(d)
        if x["type"] == "adsk::fusion::Snapshot"
        and x["unit"] == "mm"
        and x["role"] in ("TranslateAlongX", "TranslateAlongY", "TranslateAlongZ")
    }
    return result


def driving_line(curve):
    """Only a dimension attached to both endpoints can drive this length."""
    if not F.SketchLine.cast(curve):
        return None
    a, b = curve.startSketchPoint, curve.endSketchPoint
    dimensions = []
    for candidate in safe_attr(a, "sketchDimensions") or []:
        dim = F.SketchLinearDimension.cast(candidate)
        if not dim or not dim.isDriving:
            continue
        if not (
            (dim.entityOne == a and dim.entityTwo == b)
            or (dim.entityOne == b and dim.entityTwo == a)
        ):
            continue
        dimensions.append(dim)
    return dimensions[0] if len(dimensions) == 1 else None


def line_value(row, orientation):
    dx, dy = [v - u for u, v in zip(row["a"], row["b"])]
    return (math.hypot(dx, dy), abs(dx), abs(dy))[orientation]


def drive_length(curve, old, new):
    dim = driving_line(curve)
    if not dim:
        return
    current, target = [line_value(row, dim.orientation) for row in (old, new)]
    if math.isclose(current, target, rel_tol=0, abs_tol=1e-6):
        return
    p = dim.parameter
    require(
        p.unit == "mm"
        and not p.dependencyParameters.count
        and abs(p.value * 10 - current) < 1e-5
        and re.fullmatch(
            r"\s*[+]?\d+(?:\.\d*)?(?:[Ee][+-]?\d+)?\s*(?:mm)?\s*", p.expression
        ),
        "長さ寸法の式、単位または参照先を確認してください。",
    )
    p.expression = f"{target:.12f} mm"
    require(abs(p.value * 10 - target) < 1e-5, "長さ寸法が反映されません。")
    return p.name, current, target


def inline_sketches(d, plan, *, offset=0, apply=False, build=None):
    """Check all original and final curves. Never detach external or projected geometry."""
    driven = {}
    rows = (plan or {}).get("sketches", [])
    if not rows:
        return
    require(not d.parentDocument.isSaved, "未保存の組立が必要です。")
    fields = {"a": "startSketchPoint", "b": "endSketchPoint", "c": "centerSketchPoint"}
    kinds = {"line": "SketchLine", "arc": "SketchArc", "circle": "SketchCircle"}

    def verify(curves, expected):
        require(len(curves) == len(expected), "スケッチの曲線数が変わりました。")
        for ordinal, (curve, row) in enumerate(zip(curves, expected), 1):
            require(
                curve.objectType.split("::")[-1] == kinds[row["kind"]]
                and curve.isConstruction == row["construction"],
                "スケッチの曲線の種類が異なります。",
            )
            for key, attr in fields.items():
                if key not in row:
                    continue
                pt = getattr(curve, attr).geometry.asArray()
                require(
                    all(abs(10 * v - u) < 1e-5 for v, u in zip(pt, [*row[key], 0])),
                    f"曲線 {ordinal} の位置が一致しません。スケッチの拘束と駆動寸法を確認してください。",
                )
            if "radius" in row:
                require(
                    abs(curve.radius * 10 - row["radius"]) < 1e-5,
                    "円の半径が一致しません。",
                )

    for row in rows:
        sk = require(
            F.Sketch.cast(d.timeline.item(row["index"] + offset).entity),
            "スケッチの履歴が異なります。",
        )
        sk = sk.nativeObject or sk
        require(
            sk.parentComponent.parentDesign == d, "外部参照のスケッチを変更できません。"
        )
        # Compare actual constraint operands and driving modes across recompute
        # or archive reimport. Constraint enumeration order is not an identity.
        relations = dict(
            geometry=sorted(
                json.dumps(v, sort_keys=True) for v in sketch_relations(sk)
            ),
            dimensions=sorted(
                [x.objectType, bool(x.isDriving)] for x in sk.sketchDimensions
            ),
        )
        record = build / f"sketch-{row['index']}-constraints.json"
        if apply:
            dump(record, relations)
        else:
            require(
                json.loads(record.read_text(encoding="utf8")) == relations,
                "再計算後にスケッチの拘束または駆動状態が変化しました。",
            )
        curves = list(sk.sketchCurves)
        verify(curves, row["base" if apply else "target"])
        if not apply:
            continue
        for curve, old, new in zip(curves, row["base"], row["target"]):
            if old == new:
                continue
            require(
                not curve.isReference and not curve.isFixed,
                "投影または固定された曲線は変更できません。",
            )
            if old["kind"] == "line":
                edited = drive_length(curve, old, new)
                if edited:
                    name, base, target = edited
                    require(name not in driven, "長さ寸法の対応が重複しています。")
                    driven[name] = [base, target]
            for key, attr in fields.items():
                if old.get(key) == new.get(key):
                    continue
                pt = getattr(curve, attr)
                pos = pt.geometry
                dx, dy = new[key][0] / 10 - pos.x, new[key][1] / 10 - pos.y
                if max(abs(dx), abs(dy)) < 1e-7:
                    continue
                require(
                    not pt.isFixed
                    and not pt.isReference
                    and pt.move(C.Vector3D.create(dx, dy, 0)),
                    "拘束されたスケッチ点を移動できません。",
                )
            if old.get("radius") != new.get("radius"):
                require(
                    not any(
                        (
                            F.SketchRadialDimension.cast(v)
                            or F.SketchDiameterDimension.cast(v)
                        )
                        and v.entity == curve
                        and v.isDriving
                        for v in sk.sketchDimensions
                    ),
                    "駆動寸法付きの円は直径寸法から変更してください。",
                )
                curve.radius = new["radius"] / 10
        verify(list(sk.sketchCurves), row["target"])
    if apply:
        require(d.computeAll(), "スケッチを再計算できません。")
        if build and driven:
            dump(build / "inline-sketch-lengths.json", driven)


def inline_circles(d, plan, build, apply=False, *, pinned=None):
    rows = (plan or {}).get("circles", [])
    if not rows:
        return
    require(
        not d.parentDocument.isSaved
        and (
            not d.parentDocument.documentReferences.count
            or pinned is not None
            and pinned.parentDesign == d
        ),
        "独立したコピーが必要です。",
    )
    root = pinned or d.rootComponent
    occ = {o.fullPathName: o.component for o in root.allOccurrences}
    changes = {}
    for row in rows:
        sk = require(
            F.Sketch.cast(
                d.timeline.item(row["index"] + int(pinned is not None)).entity
            ),
            "スケッチの位置が異なります。",
        )
        sk = sk.nativeObject or sk
        owners = [occ[k] for k in row["owners"]] or [root]
        require(
            sk.parentComponent.parentDesign == d
            and all(x == sk.parentComponent for x in owners)
            and sk.sketchCurves.count == sk.sketchCurves.sketchCircles.count == 1,
            "円の所属または輪郭が異なります。",
        )
        circle = sk.sketchCurves.sketchCircles.item(0)
        require(
            abs(circle.radius * 20 - row["base" if apply else "target"]) < 1e-5,
            "円の直径が一致しません。",
        )
        if not apply:
            continue
        dims = [
            v
            for v in sk.sketchDimensions
            if (F.SketchRadialDimension.cast(v) or F.SketchDiameterDimension.cast(v))
            and v.entity == circle
            and v.isDriving
        ]
        require(len(dims) <= 1, "円の拘束が曖昧です。")
        if dims:
            param = dims[0].parameter
            factor = 2 if F.SketchRadialDimension.cast(dims[0]) else 1
            require(
                not param.dependencyParameters.count
                and param.unit == "mm"
                and abs(param.value * 10 * factor - row["base"]) < 1e-5,
                "式付きの円寸法は変更できません。",
            )
            changes[row["index"]] = [param.name, factor]
            param.value = row["target"] / 10 / factor
        else:
            changes[row["index"]] = None
            circle.radius = row["target"] / 20
        require(
            abs(circle.radius * 20 - row["target"]) < 1e-5,
            "円の寸法が拘束されています。",
        )
    if apply:
        require(d.computeAll(), "円の再計算に失敗しました。")
        dump(build / "inline-circles.json", changes)


def inline_fillets(d, plan, build, apply):
    rows = (plan or {}).get("fillets", [])
    if not rows:
        return
    require(
        not d.parentDocument.isSaved and not d.parentDocument.documentReferences.count,
        "独立したコピーが必要です。",
    )
    root = d.rootComponent
    occ = {o.fullPathName: o.component for o in root.allOccurrences}
    names = {}
    for row in rows:
        ft = require(
            F.FilletFeature.cast(d.timeline.item(row["index"]).entity),
            "フィレットがありません。",
        )
        ft = ft.nativeObject or ft
        owners = [occ[k] for k in row["owners"]] or [root]
        require(
            all(x == ft.parentComponent for x in owners)
            and ft.edgeSets.count == row.get("edgeSetCount", 1)
            and 0 <= row.get("edgeSet", 0) < ft.edgeSets.count,
            "フィレットの対応が異なります。",
        )
        param = F.ConstantRadiusFilletEdgeSet.cast(
            ft.edgeSets.item(row.get("edgeSet", 0))
        ).radius
        require(
            param.unit == "mm"
            and not param.dependencyParameters.count
            and abs(param.value * 10 - row["base" if apply else "target"]) < 1e-5,
            "半径または式が変化しています。",
        )
        names[row["index"]] = param.name
        if apply:
            param.value = row["target"] / 10
    if apply:
        dump(build / "inline-radii.json", names)
        require(d.computeAll(), "フィレットを計算できません。")


def inline_extrusions(d, plan, build, apply=False):
    rows = (plan or {}).get("extrusions", [])
    if not rows:
        return
    require(
        not d.parentDocument.isSaved and not d.parentDocument.documentReferences.count,
        "独立したコピーが必要です。",
    )
    r = d.rootComponent
    occ = {o.fullPathName: o.component for o in r.allOccurrences}
    changes = {}
    for row in rows:
        ft = require(
            F.ExtrudeFeature.cast(d.timeline.item(row["index"]).entity),
            "押し出しの履歴が異なります。",
        )
        ft = ft.nativeObject or ft
        owners = [occ[k] for k in row["owners"]] or [r]
        require(
            all(c == ft.parentComponent for c in owners)
            and ft.operation == row.get("operation", 3)
            and not ft.extentTwo,
            "押し出しの部品か範囲が異なります。",
        )
        param = ft.extentOne.distance
        require(
            param.unit == "mm"
            and not param.dependencyParameters.count
            and abs(param.value * 10 - row["base" if apply else "target"]) < 1e-5,
            "押し出し寸法または式が異なります。",
        )
        changes[row["index"]] = param.name
        if apply:
            param.value = row["target"] / 10
    if apply:
        require(d.computeAll(), "押し出しの再計算失敗")
        dump(build / "inline-lengths.json", changes)


def world_move(pose, local):
    def multiply(a, b):
        return [
            sum(a[4 * i + k] * b[4 * k + j] for k in range(4))
            for i in range(4)
            for j in range(4)
        ]

    inverse = pose.copy()
    require(inverse.invert(), "部品の座標系を変換できません。")
    return multiply(multiply(pose.asArray(), local), inverse.asArray())


def inline_moves(d, plan, mapping=None, apply=False, *, pinned=None):
    if not plan:
        return
    if apply:
        require(
            not d.parentDocument.isSaved
            and (
                not d.parentDocument.documentReferences.count
                or pinned is not None
                and pinned.parentDesign == d
                and mapping is None
            ),
            "独立した未保存のコピーが必要です。",
        )
    r = pinned or d.rootComponent

    def matches(feature, expected):
        definition = F.MoveFeatureFreeMoveDefinition.cast(feature.definition)
        require(
            definition
            and len(expected) == 16
            and all(
                abs(a - b) < 1e-6
                for a, b in zip(definition.transform.asArray(), expected)
            ),
            "移動の行列が一致しません。"
            + str((definition.transform.asArray() if definition else None, expected)),
        )

    if not apply and plan.get("root"):
        for index, row in enumerate(plan["root"][2:]):
            matches(r.features.moveFeatures.item(index), plan["rootMatrices"][index])
        box = r.bRepBodies.item(0).preciseBoundingBox
        for key, pt in [("min", box.minPoint), ("max", box.maxPoint)]:
            require(
                all(
                    abs(a * 10 - b) < 0.01
                    for a, b in zip(pt.asArray(), plan["bbox"][key])
                ),
                "ルートの外形が異なります。",
            )
    if not plan.get("moves"):
        return
    occ = {o.fullPathName: o.component for o in r.allOccurrences}
    targets = {}
    for row in plan["moves"]:
        owners = (
            [occ[mapping[k] if mapping is not None else k] for k in row["owners"]]
            if row["owners"]
            else [r]
        )
        for comp in owners:
            if mapping is None:
                ft = require(
                    F.MoveFeature.cast(
                        d.timeline.item(row["index"] + int(pinned is not None)).entity
                    ),
                    "移動の履歴を確認できません。",
                )
                ft = ft.nativeObject or ft
                require(
                    ft.parentComponent == comp and ft.parentComponent.parentDesign == d,
                    "移動の部品が異なります。",
                )
            else:
                ft = require(
                    comp.features.moveFeatures.item(row["order"]),
                    "部品の移動履歴がありません。",
                )
            key = ft.timelineObject.index
            require(
                key not in targets or targets[key][1]["target"] == row["target"],
                "同一部品の移動が競合しています。",
            )
            targets[key] = ft, row
            matches(ft, row["base" if apply else "target"])
    if apply:
        for key, (ft, row) in sorted(targets.items()):
            # Fusion returns the stored definition-local transform, but a free
            # move redefinition can take assembly coordinates at the marker.
            # Resolve the frame there, before later joint solves or snapshots.
            require(ft.timelineObject.rollTo(True), "移動の直前に戻せません。")
            try:
                candidates = [row["target"]]
                if mapping is None and row["owners"]:
                    for occ in r.allOccurrences:
                        if occ.fullPathName in row["owners"]:
                            candidates.append(world_move(occ.transform2, row["target"]))
            finally:
                d.timeline.moveToEnd()
            for values in candidates:
                ft = F.MoveFeature.cast(d.timeline.item(key).entity)
                ft = ft.nativeObject or ft
                require(
                    ft.parentComponent.parentDesign == d,
                    "参照先の部品を変更できません。",
                )
                mat = C.Matrix3D.create()
                for j, v in enumerate(values):
                    mat.setCell(j // 4, j % 4, v)
                require(ft.timelineObject.rollTo(True), "移動の直前に戻せません。")
                try:
                    require(ft.redefineAsFreeMove(mat), "移動を再定義できません。")
                finally:
                    d.timeline.moveToEnd()
                current = F.MoveFeature.cast(d.timeline.item(key).entity)
                if all(
                    abs(a - b) < 1e-6
                    for a, b in zip(
                        current.definition.transform.asArray(), row["target"]
                    )
                ):
                    break
            matches(current, row["target"])
        require(d.computeAll(), "移動の再計算失敗")


def align_rigid_frames(d, changes, build):
    """Translate fixed SC as-built frames into face-relative Fusion offsets.

    Only an axial residual on a plain rigid joint attached to an edited body
    is representable. Never adjust a user-specified joint, formula or source.
    """
    root = d.rootComponent
    touched = {
        k for move in changes.get("inline", {}).get("moves", []) for k in move["owners"]
    }
    if (
        not touched
        or changes.get("motion")
        or changes.get("offsets")
        or changes.get("names")
    ):
        return
    require(
        not d.parentDocument.isSaved and not d.parentDocument.documentReferences.count,
        "独立コピーが必要です。",
    )
    poses = changes["poses"]

    def error(key):
        now = matrix(next(o for o in root.allOccurrences if o.fullPathName == key))
        target = poses[key]
        require(
            all(abs(now[i] - target[i]) < 1e-5 for i in range(12) if i % 4 != 3),
            "剛性拘束が回転しました。",
        )
        return [now[i] - target[i] for i in (3, 7, 11)]

    def gap(a, b):
        return [v - w for v, w in zip(error(a), error(b))]

    plans = []
    for j in root.joints:
        a = endpoint(j, "occurrenceOne")
        b = endpoint(j, "occurrenceTwo")
        if not (a in touched or b in touched) or not (a in poses and b in poses):
            continue
        diff = gap(a, b)
        length = math.sqrt(sum(x * x for x in diff))
        if length < 1e-5:
            continue
        axis = j.geometryOneTransform.asArray()[2:11:4]
        require(
            motion_info(j)[0] == "rigid"
            and not j.isSuppressed
            and not j.offset.dependencyParameters.count
            and abs(abs(sum(u * v for u, v in zip(axis, diff))) - length) < 1e-6,
            "ジョイントの取付位置を維持できません。",
        )
        plans.append((j, a, b, j.offset.value, length))
    adjustments = []
    for j, a, b, base, length in plans:
        for sign in (1, -1):
            j.offset.value = base + sign * length / 10
            require(d.computeAll(), "取付位置を解けません。")
            if max(abs(v) for v in gap(a, b)) < 1e-5:
                adjustments.append(dict(name=j.name, delta=length * sign))
                break
        else:
            raise ValueError("取付面に追従するジョイントを一致させられません。")
    if adjustments:
        dump(build / "attachment-offsets.json", adjustments)


def change_native(app, folder, p):
    build = folder / pick_id(p["build"])
    changes = json.loads((build / "changes.json").read_text(encoding="utf8"))
    doc = load_archive(app, folder / "base.f3d")
    try:
        d = design(doc)
        expand(d)
        r = d.rootComponent
        dump(build / "before.json", native_read(d))
        inline_circles(d, changes.get("inline"), build, True)
        inline_sketches(d, changes.get("inline"), apply=True, build=build)
        inline_extrusions(d, changes.get("inline"), build, True)
        inline_fillets(d, changes.get("inline"), build, True)
        inline_moves(d, changes.get("inline"), apply=True)
        for item in changes["cuts"]:
            t = d.timeline.item(item["index"])
            e = F.ExtrudeFeature.cast(t.entity)
            require(
                e
                and e.operation == 1
                and e.extentOne.distance.name == item["distance"],
                "切り取りの対応を確認できません。",
            )
            e = e.nativeObject or e
            if item.get("circles"):
                e.timelineObject.rollTo(True)
                profiles = e.profile
                refs = (
                    [pr for pr in profiles]
                    if C.ObjectCollection.cast(profiles)
                    else [profiles]
                )
                edits = []
                for change in item["circles"]:
                    pr = refs[change["profile"]]
                    geom = pr.profileLoops.item(0).profileCurves.item(0).sketchEntity
                    require(
                        F.SketchCircle.cast(geom)
                        and abs(geom.radius * 10 - change["old"]) < 1e-5,
                        "円の対応が異なります。",
                    )
                    edits.append((geom, change["radius"]))
                for geom, radius in edits:
                    geom.radius = radius / 10
                    require(
                        abs(geom.radius * 10 - radius) < 1e-5,
                        "円の寸法が拘束されています。",
                    )
                d.timeline.moveToEnd()
            if item.get("depth") is not None:
                m = d.allParameters.itemByName(item["distance"])
                require(
                    m and m.unit == "mm" and abs(m.value * 10 - item["old"]) < 1e-5,
                    "押し出し寸法が異なります。",
                )
                m.value = item["depth"] / 10
        if changes["cuts"]:
            require(d.computeAll(), "Fusion 再計算失敗")
        for v in changes.get("offsets", []):
            j = require(r.joints.itemByName(v["name"]), "ジョイントがありません。")
            require(
                motion_info(j)[0] == "rigid"
                and not j.offset.dependencyParameters.count,
                "式付きの位置は変更できません。",
            )
            j.offset.value += v["delta"] / 10
        for v in changes["motion"]:
            occ = r.allOccurrences.itemByName(v["path"]) if v.get("path") else None
            require(not v.get("path") or occ, "部品を特定できません。")
            j = require(
                getattr(occ.component if occ else r, v["group"]).itemByName(v["name"]),
                "対象ジョイントがありません。",
            )
            require(motion_info(j)[0] == v["type"], "ジョイント形式が異なります。")
            set_limits(j, v["limits"])
            if v["type"] == "slider" and v["limits"] and v["limits"][0]:
                precise_slide_limits(d, j, v["limits"][0])
            for x in v["values"]:
                setattr(j.jointMotion, x["prop"] + "Value", x["target"] / x["factor"])
            if d.snapshots.hasPendingSnapshot:
                d.snapshots.add()
        for v in changes.get("names", []):
            j = require(
                getattr(r, v["group"]).itemByName(v["old"]), "ジョイントがありません。"
            )
            j.name = v["new"]
        if changes["motion"] or changes["cuts"]:
            require(d.computeAll(), "ジョイント再計算失敗")
        if changes.get("offsets") or (
            changes.get("inline")
            and any(
                any(
                    abs(v - w) > 1e-5
                    for v, w in zip(matrix(o), changes["poses"][o.fullPathName])
                )
                for o in r.allOccurrences
            )
        ):
            occs = list(r.allOccurrences)
            targets = []
            for o in occs:
                m = C.Matrix3D.create()
                for k, v in enumerate(changes["poses"][o.fullPathName]):
                    m.setCell(k // 4, k % 4, v / 10 if k % 4 == 3 else v)
                targets.append(m)
            require(
                r.transformOccurrences(occs, targets, False),
                "配置の再計算に失敗しました。",
            )
            if d.snapshots.hasPendingSnapshot:
                d.snapshots.add()
        align_rigid_frames(d, changes, build)
        dump(build / "applied.json", native_read(d))
        for attr in r.attributes.itemsByGroup("SolidCraftLink"):
            attr.deleteMe()
        if p.get("embed"):
            embed(r, build / "source.sc")
        export(d, build / "design.f3d", True)
    finally:
        doc.close(False)
    doc = load_archive(app, build / "design.f3d")
    try:
        d = design(doc)
        expand(d)
        inline_circles(d, changes.get("inline"), build)
        inline_sketches(d, changes.get("inline"), apply=False, build=build)
        inline_extrusions(d, changes.get("inline"), build)
        inline_fillets(d, changes.get("inline"), build, False)
        inline_moves(d, changes.get("inline"))
        dump(build / "returned.json", native_read(d))
        if p.get("embed"):
            require(extract(d.rootComponent, build), "SC 未検出")
        return stats(d)
    finally:
        doc.close(False)


def survey(app, folder, p):
    f = app.data.findFileById(p["version"])
    require(f and f.versionId == p["version"], "版が一致しません。")
    prior = list(app.documents)
    doc = require(app.documents.open(f, False), "読み込み失敗")
    try:
        require(
            not doc.isModified and doc.dataFile.versionId == p["version"],
            "未保存または異なる版です。",
        )
        d = design(doc)
        a = audit(d)
        dump(folder / "original.json", a)
        r = d.rootComponent
        rows = []
        links = []
        for o in r.allOccurrences:
            if o.isReferencedComponent:
                dr = safe_attr(o, "documentReference")
                dr = dr or safe_attr(safe_attr(o, "nativeObject"), "documentReference")
                df = safe_attr(dr, "dataFile")
                if df:
                    links.append([o.fullPathName, df.name, df.versionId])
        dump(folder / "links.json", links)
        for c in [r, *[x for x in d.allComponents if x != r]]:
            fs = []
            for v in c.features:
                typ = v.objectType.split("::")[-1]
                fs.append(
                    [
                        typ,
                        safe_attr(v, "name"),
                        safe_attr(safe_attr(v, "timelineObject"), "index"),
                    ]
                )
            if fs or c.sketches.count:
                rows.append(
                    dict(
                        name=c.name,
                        id=c.id,
                        features=fs,
                        sketches=c.sketches.count,
                        bodies=c.bRepBodies.count,
                    )
                )
        dump(folder / "structure.json", rows)
        dump(folder / "dimensions.json", dimensions(d))
        return dict(
            name=f.name,
            version=f.versionId,
            revision=f.versionNumber,
            stats=a["stats"],
            native=not doc.documentReferences.count,
            linked=doc.documentReferences.count,
        )
    finally:
        if doc not in prior and not doc.isVisible and not doc.isModified:
            doc.close(False)


def cover_joint(comp):
    hits = [
        j
        for j in comp.joints
        if safe_attr(safe_attr(j, "occurrenceOne"), "name") == "カバー２:1"
        and safe_attr(safe_attr(j, "occurrenceTwo"), "name") == "SK-HFSP5-2020-500 v1:1"
    ]
    require(len(hits) == 1, "カバー２とフレームのジョイントを特定できません。")
    return hits[0]


def inspect_copy(app, folder, p):
    f = require(app.data.findFileById(p["version"]), "元の版が見つかりません。")
    require(f.versionId == p["version"], "異なる版")
    children = []
    doc = app.documents.add(C.DocumentTypes.FusionDesignDocumentType)
    try:
        d = design(doc)
        r = d.rootComponent
        occ = insert_copy(app, r, f, False, children)
        expand(d)
        comp = occ.component
        a = audit(d)
        dump(folder / "insert-audit.json", a)
        params = dimensions(d)
        dump(folder / "insert-dims.json", params)
        links = [
            [x.dataFile.name, x.dataFile.versionId] for x in doc.documentReferences
        ]
        j = cover_joint(comp)
        result = dict(
            occ=occ.name,
            stats=a["stats"],
            refs=links,
            rootBodies=comp.bRepBodies.count,
            joints=comp.joints.count,
            frame=j.geometryOneTransform.asArray() if j else [],
            offset=j.offset.value if j else None,
            extrudes=[
                (
                    e.name,
                    e.extentOne.distance.name,
                    e.extentOne.distance.value,
                    e.operation,
                )
                for e in comp.features.extrudeFeatures
            ],
        )
        dump(folder / "insert-test.json", result)
        return result
    finally:
        doc.close(False)
        close_dependencies(app, children)


def unique_context(d):
    import collections

    r = d.rootComponent
    dirs = {}
    by_id = {}
    dupes = []
    counts = collections.Counter()
    for o in r.allOccurrences:
        path = o.fullPathName
        counts[path] += 1
        key = path if counts[path] == 1 else path + " [%d]" % counts[path]
        if key != path:
            dupes.append(path)
        dirs[key] = o
        by_id[(path, o.component.id)] = key

    def key(o):
        if not o:
            return None
        return by_id.get((o.fullPathName, o.component.id), o.fullPathName)

    a = audit(d)
    for x, j in zip(a["joints"], [*r.allJoints, *r.allAsBuiltJoints]):
        for edge, attr in [("a", "occurrenceTwo"), ("b", "occurrenceOne")]:
            if x[edge] in dupes:
                x[edge] = require(key(safe_attr(j, attr)), "同名部品の接続先が不明")
    for x, g in zip(a["groups"], r.allRigidGroups):
        x["members"] = sorted(key(o) for o in g.occurrences)
    a["occ"] = {k: [o.component.bRepBodies.count, matrix(o)] for k, o in dirs.items()}
    return a, dirs


def resolve_occ(app, folder, p):
    f = app.data.findFileById(p["version"])
    prior = list(app.documents)
    doc = app.documents.open(f, False)
    import os

    children = (
        [x for x in app.documents if x not in prior and x != doc]
        if os.getenv("SOLIDCRAFT_LINK_SESSION")
        else []
    )
    try:
        require(
            doc and doc.dataFile.versionId == p["version"] and not doc.isModified,
            "別版です。",
        )
        d = design(doc)
        a, dirs = unique_context(d)
        if p.get("four"):
            r = d.rootComponent
            dump(folder / "dimensions.json", dimensions(d))
            dump(
                folder / "poses.json",
                [[key, matrix(occ), occ.component.id] for key, occ in dirs.items()],
            )
            dump(
                folder / "rootBodies.json",
                [
                    dict(
                        name=b.name,
                        volume=b.volume * 1000,
                        box=[
                            v.asArray()
                            for v in (
                                b.preciseBoundingBox.minPoint,
                                b.preciseBoundingBox.maxPoint,
                            )
                        ],
                        faces=b.faces.count,
                        edges=b.edges.count,
                    )
                    for b in r.bRepBodies
                ],
            )
            j = cover_joint(r)
            dump(
                folder / "joint.json",
                dict(
                    name=j.name,
                    frame=j.geometryOneTransform.asArray(),
                    offset=j.offset.value,
                    index=j.timelineObject.index,
                ),
            )
        dump(folder / "resolved.json", a)
        return a["stats"]
    finally:
        if doc and doc not in prior and not doc.isVisible and not doc.isModified:
            doc.close(False)
        close_dependencies(app, children)


def cut_pattern(comp, v):
    cx, cy = -100.0, 200.0
    z = -102.0
    diam, count, pitch, depth = (
        v["SweepDiameter"],
        int(v["PatternCount"]),
        v["PitchRadius"],
        v["SweepLength"],
    )
    prof = sketch_at(comp, z)
    prof.name = "SC_Profile"
    x = cx + pitch
    circle = prof.sketchCurves.sketchCircles.addByCenterRadius(
        point([x, cy, 0]), diam / 20
    )
    prof.sketchDimensions.addDiameterDimension(circle, point([x + 12, cy + 12, 0]))
    path = comp.sketches.add(comp.xYConstructionPlane)
    path.name = "SC_Path"
    lines = path.sketchCurves.sketchLines
    axis = lines.addByTwoPoints(point([cx, cy, z]), point([cx, cy, z - depth]))
    axis.isConstruction = True
    edge = lines.addByTwoPoints(point([x, cy, z]), point([x, cy, z - depth]))
    sweeps = comp.features.sweepFeatures
    inp = sweeps.createInput(
        prof.profiles.item(0),
        comp.features.createPath(edge, False),
        F.FeatureOperations.CutFeatureOperation,
    )
    inp.participantBodies = [comp.bRepBodies.item(0)]
    sw = require(sweeps.add(inp), "スイープ失敗")
    sw.name = "SC_Sweep"
    path.isLightBulbOn = prof.isLightBulbOn = False
    if count == 1:
        return
    items = C.ObjectCollection.create()
    items.add(sw)
    patterns = comp.features.circularPatternFeatures
    inp = patterns.createInput(items, axis)
    inp.quantity = C.ValueInput.createByReal(count)
    inp.totalAngle = C.ValueInput.createByString("360 deg")
    inp.isSymmetric = False
    pattern = require(patterns.add(inp), "円形パターン失敗")
    pattern.name = "SC_Circular"
    path.isLightBulbOn = prof.isLightBulbOn = False
    require(
        sw.healthState == 0 and pattern.healthState == 0, "追加履歴に警告があります。"
    )


def capture_four(folder, path, dirs, prefix):
    # Rebuild only local child shapes. Never tessellate over the editable floor.
    original = json.loads((folder / "mesh-index.json").read_text(encoding="utf8"))
    candidates = json.loads((folder / "structure.json").read_text(encoding="utf8"))
    if isinstance(candidates, dict):
        # Inserted snapshots have different component IDs. Match by instance path.
        candidates = []
        seen = set()
        for item in original["nodes"]:
            if item["type"] in seen:
                continue
            seen.add(item["type"])
            comp = dirs[prefix + item["key"]].component
            features = [
                [
                    v.objectType.split("::")[-1],
                    v.name,
                    safe_attr(safe_attr(v, "timelineObject"), "index", -1),
                ]
                for v in comp.features
            ]
            candidates.append(dict(id=item["type"], features=features))
    ids = {
        c["id"]
        for c in candidates
        if any(
            x[0] in ("ExtrudeFeature", "FilletFeature") and (x[2] or -1) >= 1436
            for x in c["features"]
        )
    }
    rows = {}
    sub = path / "meshes"
    sub.mkdir(exist_ok=False)
    for item in original["nodes"]:
        uid = item["type"]
        if uid not in ids or uid in rows:
            continue
        o = dirs[prefix + item["key"]]
        require(
            o.component.name == item["name"], "部品定義が異なります。" + item["key"]
        )
        rows[uid] = component_mesh(o.component, sub, True)
        require(len(rows[uid]) == len(original["items"][uid]), "ボディ数が異なります。")
    dump(path / "updated.json", rows)


def four_restore(r, dirs, prefix, changes, override=False):
    occs = []
    poses = []
    for path, t in changes.items():
        o = require(dirs.get(prefix + path), "配置 ID 不明 " + path)
        m = C.Matrix3D.create()
        for i, v in enumerate(t):
            m.setCell(i // 4, i % 4, v / 10 if i % 4 == 3 else v)
        occs.append(o)
        poses.append(m)
    require(
        r.transformOccurrences(occs, poses, override),
        "拘束下での位置復元に失敗しました。",
    )


def four_record(d, comp, doc, folder, tag, driven=False):
    a, dirs = unique_context(d)
    a["driven"] = driven
    a["references"] = sorted(x.dataFile.versionId for x in doc.documentReferences)
    b = comp.bRepBodies.item(0)
    a["plate"] = dict(
        volume=b.volume * 1000,
        thickness=comp.features.extrudeFeatures.item(0).extentOne.distance.value * 10,
        offset=cover_joint(comp).offset.value * 10,
        faces=b.faces.count,
        holes=sorted(
            [v.radius * 20 for face in b.faces if (v := C.Cylinder.cast(face.geometry))]
        ),
        pattern=comp.features.circularPatternFeatures.count,
        sweep=comp.features.sweepFeatures.count,
    )
    a["dimensions"] = dimensions(d)
    a["plate"]["centers"] = [
        list(v.origin.asArray())[:2]
        for face in b.faces
        if (v := C.Cylinder.cast(face.geometry))
    ]
    a["plate"]["length"] = (
        comp.sketches.itemByName("SC_Path").sketchCurves.sketchLines.item(1).length * 10
        if a["plate"]["sweep"]
        else 0
    )
    dump(folder / (tag + ".json"), a)
    return a["stats"]


def replay_four(app, folder, p):
    path = folder / pick_id(p["build"])
    job = json.loads((path / "edit.json").read_text(encoding="utf8"))
    f = require(app.data.findFileById(job["version"]), "対象が見つかりません。")
    require(f.versionId == job["version"], "バージョン不一致")
    children = []
    doc = app.documents.add(C.DocumentTypes.FusionDesignDocumentType)
    retain = False
    try:
        d = design(doc)
        r = d.rootComponent
        occ = pinned_component(app, doc, f, children)
        expand(d)
        comp = occ.component
        prefix = occ.fullPathName + "+"
        values = job["values"]
        a, dirs = unique_context(d)
        dump(path / "before.json", a)
        require(len(dirs) == len(job["poses"]) + 1, "部品数が不一致")
        ex = comp.features.extrudeFeatures.item(0)
        require(
            ex.extentOne.distance.name == "d102"
            and comp.bRepBodies.item(0).name == "yuka",
            "床板が異なります。",
        )
        allowed = {
            x["name"]: x
            for x in json.loads((folder / "dimensions.json").read_text(encoding="utf8"))
        }
        for name, target in job.get("dimensions", {}).items():
            source = allowed[name]
            param = require(d.allParameters.itemByName(name), "パラメータなし " + name)
            obj = param.createdBy
            require(
                obj.objectType == source["type"]
                and obj.timelineObject.index == source["index"] + 1
                and param.role == source["role"]
                and abs(param.value - source["value"]) < 1e-7
                and param.unit == source["unit"]
                and obj.objectType.split("::")[-1]
                in ("ExtrudeFeature", "Sketch", "FilletFeature", "ConstructionPlane"),
                "異なる寸法 " + name,
            )
            param.value = target
        ex.extentOne.distance.value = -values["DeckThickness"] / 10
        j = cover_joint(comp)
        j.offset.value = job["offset"] / 10
        count = job.get("holes", values["PatternCount"])
        if count:
            cut_pattern(comp, dict(values, PatternCount=count))
        # Referenced mechanisms stay at their pinned pose during the shape solve.
        pose_targets = dict(job["poses"])
        pose_targets.update(job.get("fixed_poses", {}))
        four_restore(r, dirs, prefix, pose_targets)
        for i in range(3):
            changes = {
                k: t
                for k, t in pose_targets.items()
                if any(abs(u - v) > 1e-5 for u, v in zip(t, matrix(dirs[prefix + k])))
            }
            dump(path / ("err%d.json" % i), list(changes))
            if not changes:
                break
            four_restore(r, dirs, prefix, changes, True)
        if d.snapshots.hasPendingSnapshot:
            d.snapshots.add()
        if job.get("slides"):
            ref = json.loads((folder / "cloud-audit.json").read_text(encoding="utf8"))
            proxies = {
                endpoint(j, "occurrenceOne"): j
                for j in r.allJoints
                if safe_attr(safe_attr(j, "jointMotion"), "slideDirectionVector")
            }
            for index, delta in job["slides"].items():
                src = ref["joints"][int(index)]
                joint = proxies[prefix + src["b"]]
                require(
                    not doc.isSaved
                    and joint.assemblyContext
                    and endpoint(joint, "occurrenceTwo") == prefix + src["a"],
                    "スライダの参照先が異なります。",
                )
                joint.jointMotion.slideValue = (src["values"][0]["base"] + delta) / 10
            if d.snapshots.hasPendingSnapshot:
                d.snapshots.add()
        result = four_record(d, comp, doc, path, "linked", bool(job.get("slides")))
        if p.get("collect"):
            return collect_breps(d, doc, path, dirs, prefix)
        if p.get("capture"):
            capture_four(folder, path, dirs, prefix)
        if p.get("preview"):
            retain = True
        return result
    finally:
        if not retain:
            doc.close(False)
            close_dependencies(app, children)


def panel_four(app, folder, p):
    path = folder / pick_id(p["build"])
    job = json.loads((path / "edit.json").read_text(encoding="utf8"))
    lo, hi = json.loads((folder / "rootBodies.json").read_text(encoding="utf8"))[0][
        "box"
    ]
    values = job["values"]
    count = job.get("holes", values["PatternCount"])
    doc = app.documents.add(C.DocumentTypes.FusionDesignDocumentType)
    try:
        d = design(doc)
        r = d.rootComponent
        d.designType = F.DesignTypes.ParametricDesignType
        s = sketch_at(r, hi[2] * 10)
        s.name = "yuka"
        s.sketchCurves.sketchLines.addTwoPointRectangle(
            point([lo[0] * 10, lo[1] * 10, 0]), point([hi[0] * 10, hi[1] * 10, 0])
        )
        ex = r.features.extrudeFeatures.addSimple(
            s.profiles.item(0),
            val(-values["DeckThickness"]),
            F.FeatureOperations.NewBodyFeatureOperation,
        )
        ex.name = "yuka"
        r.bRepBodies.item(0).name = "yuka"
        if count:
            cut_pattern(r, dict(values, PatternCount=count))
        export(d, path / "floor.f3d", True)
    finally:
        doc.close(False)
    probe = load_archive(app, path / "floor.f3d")
    try:
        d = design(probe)
        expand(d)
        r = d.rootComponent
        b = r.bRepBodies.item(0)
        result = audit(d)
        holes = [
            v.radius * 20 for face in b.faces if (v := C.Cylinder.cast(face.geometry))
        ]
        require(
            len(holes) == count
            and all(abs(x - values["SweepDiameter"]) < 1e-6 for x in holes)
            and abs(b.volume * 1000 - job["volume"]) < 0.01
            and abs(
                r.features.extrudeFeatures.item(0).extentOne.distance.value * 10
                + values["DeckThickness"]
            )
            < 1e-6
            and all(h[3] == 0 for h in result["history"]),
            "床板の形状または履歴が異なります。",
        )
        result.update(holes=holes, volume=b.volume * 1000)
        dump(path / "floor.json", result)
        return result["stats"]
    finally:
        probe.close(False)


def collect_breps(d, doc, path, dirs, prefix):
    require(not doc.isSaved, "未保存のコピーが必要です。")
    mgr = F.TemporaryBRepManager.get()
    parts = {}
    tree = {}
    for key, o in dirs.items():
        if not key.startswith(prefix):
            continue
        k = key[len(prefix) :]
        c = o.component
        if c.id not in parts:
            bodies = []
            for i, body in enumerate(c.bRepBodies):
                fn = "solid%04d-%03d.smt" % (len(parts), i)
                require(mgr.exportToFile([body], str(path / fn)), c.name)
                volume = safe_attr(body, "volume")
                bodies.append(
                    [
                        body.name,
                        volume * 1000 if volume is not None else None,
                        fn,
                        body.faces.count,
                        body.edges.count,
                    ]
                )
            parts[c.id] = dict(
                name=c.name, bodies=bodies, leaf=capture_leaf(d, c, path, len(parts))
            )
        tree[k] = c.id
    require(len(tree) == len(dirs) - 1, "部品数が異なります。")
    dump(path / "wheel.json", dict(tree=tree, parts=parts))
    return dict(definitions=len(parts), placements=len(tree))


def wheel_matrix(pose, base=None):
    m = C.Matrix3D.create()
    if base is None:
        base = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0]
    for i in range(3):
        for j in range(4):
            local = sum(
                base[4 * k + i] * (pose[4 * k + j] - (base[4 * k + 3] if j == 3 else 0))
                for k in range(3)
            )
            m.setCell(i, j, local / 10 if j == 3 else local)
    return m


def build_wheels(app, folder, p):
    path = folder / pick_id(p["build"])
    out = path / pick_id(p["run"])
    model = json.loads((path / "wheel.json").read_text(encoding="utf8"))
    ref = json.loads((folder / "cloud-audit.json").read_text(encoding="utf8"))
    job = json.loads((path / "edit.json").read_text(encoding="utf8"))
    poses = job["poses"]
    tree = model["tree"]
    mgr = F.TemporaryBRepManager.get()
    doc, d = blank(app)
    try:
        r = d.rootComponent
        nodes = {}
        ids = {}
        mapping = {}
        parents = {k.rpartition("+")[0] for k in tree}
        deferred = []
        for k in sorted(tree, key=lambda x: x.count("+")):
            parent = k.rpartition("+")[0]
            c = nodes[parent].component if parent else r
            mat = wheel_matrix(poses[k], poses.get(parent))
            rec = model["parts"][tree[k]]
            if k not in parents and (rec.get("leaf") or {}).get("archive"):
                deferred.append(k)
                continue
            group = (parent, tree[k])
            if k not in parents and group in ids:
                node = c.occurrences.addExistingComponent(ids[group], mat)
            else:
                node = c.occurrences.addNewComponent(mat)
                dest = node.component
                dest.name = rec["name"]
                if k not in parents:
                    ids[group] = dest
                for label, vol, filename, faces, edges in rec["bodies"]:
                    bodies = mgr.createFromFile(str(path / filename))
                    require(bodies.count == 1, k)
                    new = dest.bRepBodies.add(bodies.item(0))
                    new.name = label
                    volume = safe_attr(new, "volume")
                    if vol is None or volume is None:
                        require(
                            new.faces.count == faces and new.edges.count == edges,
                            "トポロジー差 " + k,
                        )
                    else:
                        require(
                            abs(volume * 1000 - vol) < max(0.01, abs(vol) * 1e-5),
                            "体積差 " + k,
                        )
            if len(mapping) % 100 == 0:
                dump(out / "progress.json", len(mapping))
            nodes[k] = node.createForAssemblyContext(nodes[parent]) if parent else node
            mapping[k] = nodes[k].fullPathName
        require(
            len(set(mapping.values())) + len(deferred) == len(tree),
            "同名部品を識別できません。",
        )
        dump(out / "map.json", mapping)
        for depth in range(1, 7):
            delta = {k: poses[k] for k in nodes if k.count("+") == depth}
            if delta:
                four_restore(r, nodes, "", delta, True)
        dump(
            out / "direct.json",
            dict(
                occ={
                    o.fullPathName: [o.component.bRepBodies.count, matrix(o)]
                    for o in r.allOccurrences
                },
                groups=[],
                joints=[],
                stats={},
            ),
        )
        d.designType = F.DesignTypes.ParametricDesignType
        r = d.rootComponent
        if deferred:
            insert_leaves(app, d, path, model, poses, mapping, deferred, out)
        actual = {x.fullPathName: x for x in r.allOccurrences}
        occs = {k: actual[key] for k, key in mapping.items()}
        moved = {
            k: poses[k]
            for k, o in occs.items()
            if max(abs(a - b) for a, b in zip(matrix(o), poses[k])) > 1e-5
        }
        dump(out / "moved.json", list(moved))
        for depth in range(0, 7):
            delta = {k: poses[k] for k, o in occs.items() if k.count("+") == depth}
            if delta:
                four_restore(r, occs, "", delta, True)
        for iteration in range(4):
            mismatch = {
                k: poses[k]
                for k, o in occs.items()
                if max(abs(a - b) for a, b in zip(matrix(o), poses[k])) > 1e-5
            }
            dump(out / ("res%d.json" % iteration), list(mismatch))
            if not mismatch:
                break
            four_restore(r, occs, "", mismatch, True)
        if d.snapshots.hasPendingSnapshot:
            d.snapshots.add()
        lo, hi = json.loads((folder / "rootBodies.json").read_text(encoding="utf8"))[0][
            "box"
        ]
        values = job["values"]
        count = job.get("holes", values["PatternCount"])
        plan = job.get("inline")
        if plan and plan.get("root"):
            sketches = {}
            for row in plan["root"]:
                replay(r, row, d, sketches)
        else:
            s = sketch_at(r, hi[2] * 10)
            s.name = "yuka"
            s.sketchCurves.sketchLines.addTwoPointRectangle(
                point([lo[0] * 10, lo[1] * 10, 0]), point([hi[0] * 10, hi[1] * 10, 0])
            )
            ex = r.features.extrudeFeatures.addSimple(
                s.profiles.item(0),
                val(-values["DeckThickness"]),
                F.FeatureOperations.NewBodyFeatureOperation,
            )
            ex.name = "yuka"
            r.bRepBodies.item(0).name = "yuka"
        inline_moves(d, plan, mapping, True)
        if count:
            cut_pattern(r, dict(values, PatternCount=count))
        if job.get("carriers"):
            for i in (6, 50):
                guide = occs[ref["joints"][i]["a"]]
                guide.nativeObject.isGroundToParent = True
                require(guide.isGroundToParent, "親部品への固定に失敗しました。")
        if p.get("checkpoint"):
            # Exercise the native archive writer and verify the part set before
            # paying the cost of rebuilding the joint timeline on v41.
            export(d, out / "before-joints.f3d", True)
            probe = load_archive(app, out / "before-joints.f3d")
            try:
                current = stats(design(probe))
                dump(out / "checkpoint.json", current)
                require(
                    current["occurrences"] == len(tree)
                    and current["bodies"] == ref["stats"]["bodies"],
                    "ジョイント構築前のアセンブリが一致しません。",
                )
            finally:
                probe.close(False)
            doc.activate()
        dump(out / "prejoints.json", audit(d))
        for i, j in enumerate(ref["joints"]):
            if not j["a"] in tree or not j["b"] in tree:
                continue
            limits = [
                [
                    x - u["base"] - job.get("slides", {}).get(str(i), 0)
                    if x is not None
                    else None
                    for x in u["limits"]
                ]
                for u in j["values"]
            ]
            make_joint(
                r,
                occs,
                dict(j, limits=limits, name="SC%03d " % i + j["name"], curve_axis=True),
            )
        for i, g in enumerate(ref["groups"]):
            if not g["members"][0] in tree:
                continue
            items = C.ObjectCollection.create()
            for key in g["members"]:
                items.add(occs[key])
            group = require(
                r.rigidGroups.add(items, False), "剛性グループ " + g["name"]
            )
            group.name = "SC%03d " % i + g["name"]
        expand(d)
        if p.get("embed"):
            embed(r, out / "source.sc")
        import base64, zlib

        record = dict(
            history=ref["history"],
            jointSource=ref["joints"],
            mapping=mapping,
            values=job["values"],
            offset=job["offset"],
            dimensions=job.get("dimensions", {}),
            slides=job.get("slides", {}),
            local=job.get("local", {}),
            originalVersion=job["version"],
            external=json.loads((folder / "ref.json").read_text(encoding="utf8"))[
                "children"
            ],
            carrier=job.get("carriers", False),
        )
        compacted = base64.b64encode(
            zlib.compress(json.dumps(record, ensure_ascii=False).encode("utf8"))
        ).decode("ascii")
        require(
            r.attributes.add("SolidCraftLink", "OriginalHistory", compacted),
            "元履歴の格納エラー",
        )
        native_parameters(d, mapping, job.get("local", {}), True)
        stabilize(d, mapping, poses, out, ref, job.get("carriers", False))
        dump(out / "expected-history.json", compacted)
        full_record(d, out, "wheels")
        export(d, out / "wheels.f3d", True)
    finally:
        doc.close(False)
    doc = load_archive(app, out / "wheels.f3d")
    try:
        d = design(doc)
        expand(d)
        if p.get("embed"):
            require(extract(d.rootComponent, out), "SC がありません。")
        require(
            d.rootComponent.attributes.itemByName(
                "SolidCraftLink", "OriginalHistory"
            ).value
            == compacted,
            "元の履歴に差異があります。",
        )
        dump(
            out / "native-values.json",
            native_parameters(d, mapping, job.get("local", {}), False),
        )
        inline_moves(d, plan, mapping)
        a = full_record(d, out, "reopened")
        return a["stats"]
    finally:
        doc.close(False)


def full_record(d, out, tag):
    r = d.rootComponent
    a = audit(d)
    b = r.bRepBodies.item(0)
    a["floor"] = dict(
        volume=b.volume * 1000,
        holes=[
            v.radius * 20 for face in b.faces if (v := C.Cylinder.cast(face.geometry))
        ],
        depth=r.features.extrudeFeatures.item(0).extentOne.distance.value * 10,
        sweep=r.features.sweepFeatures.count,
        pattern=r.features.circularPatternFeatures.count,
    )
    a["floor"]["centers"] = [
        [x * 10 for x in v.origin.asArray()[:2]]
        for face in b.faces
        if (v := C.Cylinder.cast(face.geometry))
    ]
    a["floor"]["length"] = (
        r.sketches.itemByName("SC_Path").sketchCurves.sketchLines.item(1).length * 10
        if a["floor"]["sweep"]
        else 0
    )
    a["refs"] = d.parentDocument.documentReferences.count
    if tag == "reopened":
        metrics = {}
        shapes = {}
        native = {}
        anchored = []
        for occurrence in r.allOccurrences:
            c = occurrence.component
            if c.id not in metrics:
                rows = []
                for body in c.bRepBodies:
                    v = safe_attr(body, "volume")
                    rows.append(
                        [
                            v * 1000 if v is not None else None,
                            body.faces.count,
                            body.edges.count,
                        ]
                    )
                metrics[c.id] = rows
            if c.features.extrudeFeatures.count or c.sketches.count:
                native[occurrence.fullPathName] = dict(
                    features=[x.objectType.split("::")[-1] for x in c.features],
                    sketches=c.sketches.count,
                )
            if occurrence.isGroundToParent:
                anchored.append(occurrence.fullPathName)
            shapes[occurrence.fullPathName] = metrics[c.id]
        a["shapes"] = shapes
        a["native"] = native
        a["anchored"] = anchored
    dump(out / (tag + ".json"), a)
    return a


def capture_leaf(d, c, path, number):
    # Preserve native single-part timelines when this export is supported.
    if not c.bRepBodies.count or c.occurrences.count:
        return None
    features = [
        f.objectType.split("::")[-1]
        for f in c.features
        if not f.objectType.endswith("BaseFeature")
    ]
    if not features and not c.sketches.count:
        return None
    name = "leaf%04d.f3d" % number
    row = dict(features=features, sketches=c.sketches.count)
    try:
        opt = d.exportManager.createFusionArchiveExportOptions(str(path / name), c)
        row["exportStatus"] = d.exportManager.execute(opt)
        require((path / name).is_file() and (path / name).stat().st_size > 0, "export")
        row["archive"] = name
    except Exception as e:
        row["error"] = str(e)[:120]
    return row


def repair_projection(part):
    # An isolated copy has no external edge to project. Only detach the
    # missing projection of the known one-sketch plate, never a source design.
    if (
        part.name.split(" (")[0] != "オドメトリホイール＿取り付けプレート2"
        or part.sketches.count != 1
    ):
        return
    sk = part.sketches.item(0)
    if sk.healthState != 1:
        return
    message = sk.errorOrWarningMessage
    require("project" in message.lower() or "投影" in message, message)
    for entity in list(sk.sketchCurves) + list(sk.sketchPoints):
        if entity.isValid and entity.isReference:
            entity.isReference = False
    sk.redefine(sk.referencePlane)
    require(sk.healthState == 0, "取り付けプレートの投影を復元できません。")


def insert_leaves(app, d, path, model, poses, names, keys, out):
    """Insert history-bearing parts only after conversion to parametric design."""
    im = app.importManager
    r = d.rootComponent
    by_name = {o.fullPathName: o for o in r.allOccurrences}
    components = {}
    inserted = {}
    for key in keys:
        parent = key.rpartition("+")[0]
        c = by_name[names[parent]].component if parent else r
        uid = model["tree"][key]
        record = model["parts"][uid]
        filename = record["leaf"]["archive"]
        if uid not in components:
            old = c.occurrences.count
            im.importToTarget2(
                im.createFusionArchiveImportOptions(str(path / filename)), c
            )
            require(c.occurrences.count == old + 1, "部品の履歴の取り込みに失敗 " + key)
            node = c.occurrences.item(old)
            part = node.component
            part.name = record["name"]
            repair_projection(part)
            components[uid] = part
        else:
            part = components[uid]
            node = c.occurrences.addExistingComponent(
                part, wheel_matrix(poses[key], poses.get(parent))
            )
        require(
            part.bRepBodies.count == len(record["bodies"]),
            "部品のボディ数が異なります。" + key,
        )
        proxy = (
            node.createForAssemblyContext(by_name[names[parent]]) if parent else node
        )
        names[key] = proxy.fullPathName
        inserted[key] = dict(
            archive=filename,
            features=[x.objectType.split("::")[-1] for x in part.features],
            sketches=part.sketches.count,
        )
        dump(out / "inserted.json", inserted)
    expand(d)
    require(
        len(set(names.values())) == len(model["tree"]), "部品の名前が重複しました。"
    )
    dump(out / "map.json", names)


def restore_guides(d, occs, guide_keys, poses, out):
    # Changing the source occurrence also shifts subsequent copy/paste features.
    # Visit each related placement in creation order before solving the joints.
    rail_ids = {occs[key].component.id for key in guide_keys}
    steps = {
        o.nativeObject.timelineObject.index: key
        for key, o in occs.items()
        if o.component.id in rail_ids
    }
    timeline = d.timeline
    report = {}
    end = timeline.markerPosition
    timeline.markerPosition = min(steps) + 1
    require(timeline.markerPosition == min(steps) + 1, "レールの作成位置に戻れません。")
    for _ in range(timeline.count + 1):
        marker = timeline.markerPosition
        if marker % 5 == 0 or marker == min(steps) + 1:
            dump(
                out / "stage.json",
                "レールの位置を修正し、履歴を再計算中　%d / %d" % (marker, end),
            )
        if marker - 1 in steps:
            key = steps[marker - 1]
            current = timeline.item(marker - 1).entity
            if current.isGroundToParent:
                current.isGroundToParent = False
            # Fusion expects world coordinates on write and returns local coordinates.
            current.initialTransform = wheel_matrix(poses[key])
            if key in guide_keys:
                current.isGroundToParent = True
            report[key] = dict(
                index=marker - 1,
                local=current.initialTransform.asArray(),
                parentFixed=current.isGroundToParent,
            )
            dump(out / "guides.json", report)
        if marker == timeline.count:
            break
        timeline.movetoNextStep()
        if marker == timeline.markerPosition:
            break
    require(set(report) == set(steps.values()), "レールの配置履歴が不足しています。")


def stabilize(d, names, poses, out, ref, carriers):
    r = d.rootComponent
    objects = {o.fullPathName: o for o in r.allOccurrences}
    occs = {k: objects[name] for k, name in names.items()}

    def wrong():
        return {
            k: poses[k]
            for k, o in occs.items()
            if max(abs(x - y) for x, y in zip(matrix(o), poses[k])) > 1e-5
        }

    guide_keys = {ref["joints"][i]["a"] for i in (6, 50)} if carriers else set()
    # Restore accidental pins first. A change to a rail's initial position
    # invalidates occurrence handles, and can also move other instances.
    guides_restored = False
    for attempt in range(5):
        err = wrong()
        if not err:
            return
        dump(out / ("check%d.json" % attempt), list(err))
        if (
            guide_keys.intersection(err)
            and not guides_restored
            and (attempt or guide_keys.issuperset(err))
        ):
            restore_guides(d, occs, guide_keys, poses, out)
            guides_restored = True
            r = d.rootComponent
            objects = {o.fullPathName: o for o in r.allOccurrences}
            require(
                objects.keys() == set(names.values()),
                "履歴を進めた後の部品構成が異なります。",
            )
            occs = {key: objects[name] for key, name in names.items()}
            for key in guide_keys:
                if not occs[key].isGroundToParent:
                    occs[key].nativeObject.isGroundToParent = True
            err = wrong()
            dump(out / "post-guides.json", list(err))
        for index, k in enumerate(err):
            if index % 5 == 0:
                dump(
                    out / "stage.json",
                    "親部品への自動固定を調整中　%d / %d 配置" % (index + 1, len(err)),
                )
            obj = occs[k]
            if obj.isGroundToParent and k not in guide_keys:
                native = obj.nativeObject or obj
                native.isGroundToParent = False
        dump(out / "stage.json", "再計算して部品の位置と向きを照合中…")
        for depth in sorted({key.count("+") for key in err}):
            delta = {
                k: poses[k]
                for k in err
                if k.count("+") == depth and k not in guide_keys
            }
            if delta:
                four_restore(r, occs, "", delta, True)
        if d.snapshots.hasPendingSnapshot:
            d.snapshots.add()
        d.computeAll()
    require(not wrong(), "配置が安定しません。")


def native_parameters(d, mapping, changes, update, *, revision=None):
    """An open cloud document is writable only for an explicitly bound revision."""
    doc = d.parentDocument
    require(
        (not doc.isSaved or (revision and doc.dataFile.versionId == revision))
        and not doc.documentReferences.count,
        "独立した未保存文書が必要です。",
    )
    components = {o.fullPathName: o.component for o in d.rootComponent.allOccurrences}
    seen = {}
    for field, item in changes.items():
        comp = components[mapping[item["path"]]]
        candidates = [
            p
            for p in comp.modelParameters
            if p.name.split("_")[0] == item["key"]
            and p.role == item["role"]
            and p.unit == item["unit"]
        ]
        require(len(candidates) == 1, "寸法の対応が不明です " + field)
        p = candidates[0]
        if update:
            require(abs(p.value - item["base"]) < 1e-7, "元寸法が異なります " + field)
            p.value = item["target"]
        else:
            require(
                abs(p.value - item["target"]) < 1e-7,
                "再読込で寸法が一致しません " + field,
            )
            seen[field] = p.value
    if update and changes:
        d.computeAll()
    return seen


def revise_assembly(app, folder, p):
    path = folder / pick_id(p["build"])
    out = path / pick_id(p["run"])
    mapping = json.loads((out / "map.json").read_text(encoding="utf8"))
    job = json.loads((path / "edit.json").read_text(encoding="utf8"))
    changes = json.loads((out / "changes.json").read_text(encoding="utf8"))
    doc = load_archive(app, out / "template.f3d")
    try:
        d = design(doc)
        expand(d)
        require(
            not doc.isSaved and not doc.documentReferences.count,
            "独立したコピーが必要です。",
        )
        for component in d.allComponents:
            repair_projection(component)
        previous = out / "prior-values.json"
        prior = (
            json.loads(previous.read_text(encoding="utf8")) if previous.exists() else {}
        )
        updates = {
            name: dict(item, base=prior.get(name, item["base"]))
            for name, item in changes.items()
            if item["target"] != prior.get(name)
        }
        native_parameters(d, mapping, updates, True)
        native_parameters(d, mapping, changes, False)
        r = d.rootComponent
        embed(r, out / "source.sc")
        import base64, zlib

        raw = r.attributes.itemByName("SolidCraftLink", "OriginalHistory").value
        record = json.loads(zlib.decompress(base64.b64decode(raw)))
        require(
            record["originalVersion"] == job["version"]
            and record["mapping"] == mapping,
            "テンプレートの版か配置が異なります。",
        )
        record.update(dimensions=job["dimensions"], local=job.get("local", {}))
        packed = base64.b64encode(
            zlib.compress(json.dumps(record, ensure_ascii=False).encode("utf8"))
        ).decode("ascii")
        require(
            r.attributes.add("SolidCraftLink", "OriginalHistory", packed),
            "履歴を保存できません。",
        )
        dump(out / "expected-history.json", packed)
        full_record(d, out, "wheels")
        export(d, out / "wheels.f3d", True)
    finally:
        doc.close(False)
    doc = load_archive(app, out / "wheels.f3d")
    try:
        d = design(doc)
        expand(d)
        require(extract(d.rootComponent, out), "SC がありません。")
        require(
            d.rootComponent.attributes.itemByName(
                "SolidCraftLink", "OriginalHistory"
            ).value
            == packed,
            "履歴に差異があります。",
        )
        inline_moves(d, job.get("inline"), mapping)
        dump(out / "native-values.json", native_parameters(d, mapping, changes, False))
        return full_record(d, out, "reopened")["stats"]
    finally:
        doc.close(False)


def solid_parts(app, folder, p):
    path = folder / pick_id(p["build"])
    model = json.loads((path / "wheel.json").read_text(encoding="utf8"))
    out = path / "parts"
    out.mkdir(exist_ok=True)
    mgr = F.TemporaryBRepManager.get()
    doc, d = blank(app)
    errors = {}
    try:
        for i in p["rows"]:
            row = list(model["parts"].values())[i]
            bodies = row["bodies"]
            if not bodies:
                continue
            file = out / ("%04d.step" % i)
            if file.exists():
                continue
            try:
                node = d.rootComponent.occurrences.addNewComponent(C.Matrix3D.create())
                for name, vol, src, faces, edges in bodies:
                    require(re.fullmatch("solid[0-9]+-[0-9]+[.]smt", src), "不正な入力")
                    a = mgr.createFromFile(str(path / src))
                    b = node.component.bRepBodies.add(a.item(0))
                    b.name = name
                temp = out / ("%04d.tmp.step" % i)
                export(d, temp, False, node.component)
                temp.rename(file)
            except Exception as exc:
                errors[str(i)] = str(exc)[:140]
        return errors
    finally:
        doc.close(False)


def reopen_candidate(app, folder, p):
    path = folder / pick_id(p["build"])
    out = path / pick_id(p["run"])

    def get(name):
        return json.loads((out / name).read_text(encoding="utf8"))

    doc = load_archive(app, out / "candidate.f3d")
    try:
        d = design(doc)
        expand(d)
        r = d.rootComponent
        require(extract(r, out), "SC がありません。")
        require(
            r.attributes.itemByName("SolidCraftLink", "OriginalHistory").value
            == get("expected-history.json"),
            "元の履歴が一致しません。",
        )
        job = json.loads((path / "edit.json").read_text(encoding="utf8"))
        inline_moves(d, job.get("inline"), get("map.json"))
        changes = (
            get("changes.json")
            if (out / "changes.json").exists()
            else job.get("local", {})
        )
        dump(
            out / "native-values.json",
            native_parameters(d, get("map.json"), changes, False),
        )
        return full_record(d, out, "reopened")["stats"]
    finally:
        doc.close(False)


def verify_solids(d, expected):
    r = d.rootComponent
    bodies = list(r.bRepBodies) + [b for o in r.allOccurrences for b in o.bRepBodies]
    require(len(bodies) == len(expected), "ボディ数が一致しません。")
    for s in expected:

        def same(body):
            bb = body.preciseBoundingBox
            return (
                body.isSolid
                and math.isclose(
                    body.volume * 1000, s["volume"], rel_tol=1e-4, abs_tol=0.001
                )
                and all(
                    abs(a * 10 - b) < 0.01
                    for point, k in [(bb.minPoint, "min"), (bb.maxPoint, "max")]
                    for a, b in zip(point.asArray(), s["bbox"][k])
                )
            )

        i = next((i for i, b in enumerate(bodies) if same(b)), None)
        require(i is not None, "SolidCraft と体積または外形が異なります。")
        bodies.pop(i)


def pinned_component(app, doc, source, children):
    """Resolve one exact revision in a disposable design, including non-latest versions."""
    root = design(doc).rootComponent
    require(
        not doc.isSaved and not root.occurrences.count, "空の作業用コピーが必要です。"
    )
    pin = source.versionNumber != source.latestVersionNumber
    occ = insert_copy(app, root, source, pin, children)
    if pin:
        require(
            not doc.isSaved and occ.isReferencedComponent,
            "版指定の挿入に失敗しました。",
        )
        if occ.documentReference.dataFile.versionId != source.versionId:
            occ.documentReference.version = source.versionNumber
        occ = root.occurrences.item(0)
        require(
            occ.documentReference.dataFile.versionId == source.versionId,
            "指定した版を固定できません。",
        )
        require(occ.breakLink(), "指定版を作業用コピーにできません。")
        occ = root.occurrences.item(0)
    require(
        not doc.isSaved and not occ.isReferencedComponent,
        "作業用コピーを作成できません。",
    )
    return occ


def standalone_source(app, folder, p):
    """Internalize only occurrences owned by a new unsaved design, outermost first."""
    source = require(app.data.findFileById(p["version"]), "指定版を取得できません。")
    require(source.versionId == p["version"], "指定版と異なります。")
    dest = folder / "input.f3d"
    require(not dest.exists(), "複製先にファイルがあります。")
    children = []
    doc = app.documents.add(C.DocumentTypes.FusionDesignDocumentType)
    try:
        wrapper = pinned_component(app, doc, source, children)
        d = design(doc)
        root = wrapper.component
        limit = root.allOccurrences.count
        previous = limit + 1
        for _ in range(limit + 1):
            require(
                not doc.isSaved
                and wrapper.isValid
                and not wrapper.isReferencedComponent,
                "独立コピーを確認できません。",
            )
            pending = [
                o for o in d.rootComponent.allOccurrences if o.isReferencedComponent
            ]
            if not pending:
                break
            receive_checkpoint(
                folder, p, f"外部参照を独立化中（残り {len(pending)} 配置）"
            )
            require(len(pending) < previous, "参照が減らないため独立化を中止しました。")
            previous = len(pending)
            # Use the full assembly proxy for breakLink. The native occurrence
            # lacks the parent context and can fail even for a referenced root.
            occ = min(pending, key=lambda o: o.fullPathName.count("+"))
            target = occ.nativeObject or occ
            require(
                target.sourceComponent.parentDesign == d and occ.breakLink(),
                "参照の複製を独立化できません。",
            )
        require(
            not doc.isSaved and not doc.documentReferences.count, "参照が残っています。"
        )
        receive_checkpoint(folder, p, "独立化した組立を再計算中")
        require(d.computeAll(), "複製を再計算できません。")
        receive_checkpoint(folder, p, "独立した F3D を書き出し中")
        opts = d.exportManager.createFusionArchiveExportOptions(str(dest), root)
        require(d.exportManager.execute(opts), "独立版を書き出せません。")
        require(dest.is_file() and dest.stat().st_size > 0, "独立版を書き出せません。")
        return True
    finally:
        doc.close(False)
        release_children(app, folder, p, children)


def frame_poses(root):
    """Don't discard duplicate paths by overwriting an earlier component."""
    poses = {}
    for occ in root.allOccurrences:
        path = occ.fullPathName
        key = (path, occ.component.id)
        if key in poses:
            raise ValueError("配置を識別できません。")
        m = occ.transform2.asArray()
        poses[key] = [
            round(v * (10 if i % 4 == 3 else 1), 8) for i, v in enumerate(m[:12])
        ]
    return poses


def frame_delta(left, right):
    changes = []
    for key in sorted(left.keys() | right.keys()):
        a, b = left.get(key), right.get(key)
        if (
            a is not None
            and b is not None
            and max(abs(x - y) for x, y in zip(a, b)) < 1e-6
        ):
            continue
        changes.append(dict(path=key[0], component=key[1], before=a, after=b))
    return changes


def frame_details(entity, root, typ):
    data = {}
    parent = safe_attr(entity, "parentComponent")
    if typ == "ConstructionPlane":
        parent = safe_attr(entity, "component") or parent
        definition = safe_attr(entity, "definition")
        distance = safe_attr(safe_attr(definition, "offset"), "value")
        data.update(
            plane=list(entity.transform.asArray()),
            definition=safe_attr(definition, "objectType"),
            offset=distance,
        )

    if parent:
        data.update(
            component=parent.id,
            root=parent == root,
            owners=[]
            if parent == root
            else [
                o.fullPathName
                for o in root.allOccurrences
                if o.component.id == parent.id
            ],
        )
        data["bodies"] = [b.name for b in parent.bRepBodies]
    if typ == "Occurrence":
        data["path"] = safe_attr(entity, "fullPathName")
    elif typ in ("Joint", "AsBuiltJoint"):
        data.update(
            a=endpoint(entity, "occurrenceTwo"), b=endpoint(entity, "occurrenceOne")
        )
    elif typ == "Sketch":
        data.update(curves=entity.sketchCurves.count, points=entity.sketchPoints.count)
    elif typ == "MoveFeature":
        definition = safe_attr(entity, "definition")
        transform = safe_attr(definition, "transform")
        if transform:
            data["transform"] = list(transform.asArray())
    return data


def sketch_relations(sk):
    """Index the actual operands in the live sketch, never by coordinates."""
    fields = {
        "Horizontal": ("line",),
        "Vertical": ("line",),
        "Perpendicular": ("line", "curve"),
        "Parallel": ("lineOne", "lineTwo"),
        "Collinear": ("lineOne", "lineTwo"),
        "Tangent": ("curveOne", "curveTwo"),
        "Equal": ("curveOne", "curveTwo"),
        "Concentric": ("entityOne", "entityTwo"),
        "Coincident": ("point", "entity"),
        "MidPoint": ("point", "midPointCurve"),
        "Symmetry": ("entityOne", "entityTwo", "symmetryLine"),
        "HorizontalPoints": ("pointOne", "pointTwo"),
        "VerticalPoints": ("pointOne", "pointTwo"),
    }
    entities = []
    labels = []
    for i, c in enumerate(sk.sketchCurves):
        entities.append(c)
        labels.append([i, ""])
        for name, k in (
            ("startSketchPoint", "a"),
            ("endSketchPoint", "b"),
            ("centerSketchPoint", "c"),
        ):
            pt = safe_attr(c, name)
            if pt:
                entities.append(pt)
                labels.append([i, k])

    def index(obj):
        if not obj:
            return None
        try:
            return labels[entities.index(obj)]
        except ValueError:
            return None

    rows = []
    for rel in sk.geometricConstraints:
        kind = rel.objectType.split("::")[-1].removesuffix("Constraint")
        rows.append(
            dict(
                kind=kind,
                refs=[index(safe_attr(rel, key)) for key in fields.get(kind, ())],
            )
        )
    return rows


def frame_geometry(app, d, root, folder, i, entity, record, prefix):
    """Capture the operands while they are still live, before a later delete."""
    typ = record["type"]
    if typ == "Sketch":
        curves = []
        for c in entity.sketchCurves:
            kind = c.objectType.split("::")[-1]
            item = dict(
                type=kind,
                construction=c.isConstruction,
                projected=bool(safe_attr(c, "isReference")),
                fixed=bool(safe_attr(c, "isFixed")),
            )
            if kind == "SketchLine" and not item["projected"] and not item["fixed"]:
                for constraint in safe_attr(c, "geometricConstraints") or []:
                    name = constraint.objectType.split("::")[-1]
                    if name in ("VerticalConstraint", "HorizontalConstraint"):
                        item["direction"] = name.removesuffix("Constraint").lower()
                    elif name == "PerpendicularConstraint":
                        other = (
                            constraint.curve
                            if constraint.line == c
                            else constraint.line
                        )
                        if F.SketchLine.cast(other) and (
                            other.isReference or other.isFixed
                        ):
                            unit = other.startSketchPoint.geometry.vectorTo(
                                other.endSketchPoint.geometry
                            )
                            if not unit.normalize():
                                continue
                            if abs(unit.x) < 1e-9:
                                item["direction"] = "horizontal"
                            elif abs(unit.y) < 1e-9:
                                item["direction"] = "vertical"
                dim = driving_line(c)
                if (
                    dim
                    and dim.parameter.unit == "mm"
                    and not dim.parameter.dependencyParameters.count
                ):
                    item["lineDimension"] = dict(
                        orientation=dim.orientation, value=dim.parameter.value * 10
                    )
            for prop in ("startSketchPoint", "endSketchPoint", "centerSketchPoint"):
                pt = safe_attr(c, prop)
                if pt:
                    item[prop] = [10 * v for v in pt.geometry.asArray()]
                    if safe_attr(pt, "isFixed") or safe_attr(pt, "isReference"):
                        item.setdefault("lockedPoints", []).append(prop)
            if safe_attr(c, "radius") is not None:
                item["radius"] = 10 * c.radius
            if kind == "SketchArc":
                ev = c.geometry.evaluator
                ok, lo, hi = ev.getParameterExtents()
                if ok:
                    item["mid"] = [
                        10 * v
                        for v in ev.getPointAtParameter((lo + hi) / 2)[1].asArray()
                    ]
            curves.append(item)
        record.update(geometry=curves, plane=list(entity.transform.asArray()))
        try:
            record["relations"] = sketch_relations(entity)
        except Exception as exc:
            record["relationError"] = str(exc)[:140]
    if typ in ("Joint", "AsBuiltJoint"):
        record["kind"] = motion_info(entity)[0]
        for field in ("a", "b"):
            record[field] = record[field].removeprefix(prefix)
        record["ends"] = []
        for o in root.allOccurrences:
            if o.fullPathName in (record["a"], record["b"]):
                record["ends"].append(
                    dict(path=o.fullPathName, component=o.component.id, pose=matrix(o))
                )
                frame_step(app, d, o.component, folder, i, record, len(record["ends"]))
    if typ == "ExtrudeFeature":
        profile = safe_attr(entity, "profile")
        extent = safe_attr(entity, "extentOne")
        record.update(
            profile=safe_attr(profile, "objectType"),
            operation=safe_attr(entity, "operation"),
            distance=safe_attr(safe_attr(extent, "distance"), "value"),
            extent=safe_attr(extent, "objectType"),
        )
    # A feature unsupported by the native translator can still supply its
    # exact component state at this marker. Keep it labelled as imported.
    if typ.endswith("Feature") and record.get("bodies"):
        parent = entity.parentComponent
        frame_step(app, d, parent, folder, i, record, 0)


def frame_step(app, d, c, folder, i, record, slot):
    if not c.bRepBodies.count:
        return
    name = f"frame-{i}-{slot}.step"
    export_definition(app, d, c, folder / name)
    record.setdefault("steps", []).append(
        dict(
            file=name,
            component=c.id,
            slot=slot,
            bodies=[b.name for b in c.bRepBodies],
            volumes=[
                b.getPhysicalProperties(
                    F.CalculationAccuracy.HighCalculationAccuracy
                ).volume
                * 1000
                if b.isSolid
                else None
                for b in c.bRepBodies
            ],
        )
    )


def frame_input(app, d, folder, i, entity, record):
    """Fusion exposes Move inputs and extrusion profiles only before the feature."""
    if record["type"] == "FilletFeature":
        sets = entity.edgeSets
        groups = []
        for slot in range(sets.count):
            edge_set = require(
                F.ConstantRadiusFilletEdgeSet.cast(sets.item(slot)), "可変半径です。"
            )
            points = []
            for edge in edge_set.edges:
                local = safe_attr(edge, "nativeObject") or edge
                point = require(
                    safe_attr(local, "pointOnEdge"), "エッジを特定できません。"
                )
                points.append([x * 10 for x in point.asArray()])
            require(points, "丸めるエッジがありません。")
            groups.append(
                dict(
                    radius=edge_set.radius.value * 10,
                    tangent=edge_set.isTangentChain,
                    edges=points,
                )
            )
        if len(groups) == 1:
            record.update(groups[0])
        elif groups:
            record["edgeGroups"] = groups
    elif record["type"] == "MoveFeature":
        inputs = entity.inputEntities
        record["inputs"] = [[e.objectType, safe_attr(e, "name")] for e in inputs]
    else:
        profile = entity.profile
        record["inputType"] = profile.objectType
        record["inputOperation"] = safe_attr(entity, "operation")
        record["inputDistance"] = safe_attr(
            safe_attr(safe_attr(entity, "extentOne"), "distance"), "value"
        )
        selected = list(profile) if C.ObjectCollection.cast(profile) else [profile]
        if selected and all(F.Profile.cast(x) for x in selected):
            sketch = selected[0].parentSketch
            require(
                all(x.parentSketch == sketch for x in selected), "複数のスケッチです。"
            )
            record.update(
                sketchIndex=sketch.timelineObject.index,
                profileCount=sketch.profiles.count,
            )

            def local(item):
                return safe_attr(item, "nativeObject") or item

            # A single sketch curve can be split into several profile edges.
            # Region witnesses disambiguate faces with identical outer curves.
            def witness(profile):
                profile = local(profile)
                face = profile.face
                pt = face.pointOnFace
                box = profile.boundingBox
                candidates = [pt, profile.parentSketch.modelToSketchSpace(pt)]
                valid = [q for q in candidates if abs(q.z) < 1e-6 and box.contains(q)]
                require(valid, "スケッチ上の領域を特定できません。")
                require(
                    all(q.distanceTo(valid[0]) < 1e-6 for q in valid),
                    "領域の座標系が不明です。",
                )
                return [valid[0].x * 10, valid[0].y * 10]

            try:
                record["regionPoints"] = [witness(x) for x in selected]
            except Exception as exc:
                record["regionError"] = str(exc)[:120]
            curves = [local(x) for x in sketch.sketchCurves]
            loops = []

            def curve_index(c):
                obj = local(c.sketchEntity)
                if obj in curves:
                    return curves.index(obj)
                # Profile references can be occurrence proxies. Resolve their
                # token in this same design and require one native curve.
                candidates = d.findEntityByToken(obj.entityToken)
                indices = [
                    n
                    for n, x in enumerate(curves)
                    if any(x == local(y) for y in candidates)
                ]
                require(len(indices) == 1, "輪郭の曲線を特定できません。")
                return indices[0]

            try:
                for pr in selected:
                    (outer,) = [loop for loop in pr.profileLoops if loop.isOuter]
                    loops.append([curve_index(c) for c in outer.profileCurves])
                record["loops"] = loops
            except Exception as exc:
                record["loopError"] = str(exc)[:120]
        record["taper"] = safe_attr(safe_attr(entity, "taperAngle"), "value")
        record["twoSides"] = safe_attr(entity, "extentTwo") is not None
        if profile.objectType.endswith("::BRepFace"):
            # STEP is exported in the definition frame. A proxy pick is in
            # assembly coordinates, including every ancestor's placement.
            face = safe_attr(profile, "nativeObject") or profile
            record["face"] = [v * 10 for v in face.pointOnFace.asArray()]
    frame_step(app, d, entity.parentComponent, folder, i, record, 1)


def retired_parts(app, d, root, folder, i, record):
    keys = {
        (x["path"], x["component"]) for x in record["changes"] if x["after"] is None
    }
    seen = set()
    for occ in root.allOccurrences:
        c = occ.component
        if (occ.fullPathName, c.id) in keys and c.id not in seen:
            seen.add(c.id)
            frame_step(app, d, c, folder, i, record, len(seen))


def operation_frames(app, folder, p):
    """Roll ONLY an unsaved imported copy. Never activate the original document."""
    original = json.loads((folder / "original.json").read_text(encoding="utf8"))[
        "history"
    ]
    indices = sorted(set(p["indices"]))
    require(
        (indices or p.get("version"))
        and all(type(i) is int and 0 <= i < len(original) for i in indices),
        "履歴番号が不正です。",
    )
    children = []
    doc = None
    try:
        if p.get("version"):
            file = require(
                app.data.findFileById(p["version"]), "設計が見つかりません。"
            )
            require(file.versionId == p["version"], "バージョン不一致")
            doc = app.documents.add(C.DocumentTypes.FusionDesignDocumentType)
            wrapper = pinned_component(app, doc, file, children)
            root = wrapper.component
            prefix = wrapper.fullPathName + "+"
            offset = 1
        else:
            doc = load_archive(app, folder / "input.f3d")
            require(not doc.documentReferences.count, "独立した F3D が必要です。")
            root = design(doc).rootComponent
            prefix = ""
            offset = 0
        require(not doc.isSaved, "作業用コピーが必要です。")
        d = design(doc)
        expand(d)
        timeline = d.timeline
        require(
            timeline.count == len(original) + offset, "コピーの操作数が一致しません。"
        )
        for i, row in enumerate(original):
            item = timeline.item(i + offset)
            require(
                safe_attr(safe_attr(item, "entity"), "objectType", "") == row[1]
                and safe_attr(item, "isSuppressed") == row[2],
                f"コピーの操作 {i + 1} が一致しません。",
            )
        final_owners = {}
        for occ in root.allOccurrences:
            final_owners.setdefault(occ.component.id, []).append(occ.fullPathName)
        frames = {}
        if p.get("version"):
            dump(
                folder / "pinned-links.json",
                dict(
                    references=version_refs(doc),
                    offset=offset,
                    source=sorted(x.versionId for x in file.childReferences)
                    if file.hasChildReferences
                    else [],
                ),
            )
        poses = None
        last = None
        for n, i in enumerate(indices):
            receive_checkpoint(
                folder, p, f"過去の操作を照合中（{n + 1} / {len(indices)}）"
            )
            typ = original[i][1].split("::")[-1]
            index = i + offset
            record = dict(type=typ)
            try:
                if typ in ("MoveFeature", "ExtrudeFeature", "FilletFeature"):
                    timeline.markerPosition = index
                    require(
                        timeline.markerPosition == index, "操作の入力に戻れません。"
                    )
                    try:
                        frame_input(
                            app, d, folder, i, timeline.item(index).entity, record
                        )
                    except Exception as exc:
                        record["inputError"] = str(exc)[:140]
                compare = typ in ("Occurrence", "Snapshot")
                if compare and (last != index or poses is None):
                    timeline.markerPosition = index
                    require(
                        timeline.markerPosition == index, "操作の直前に戻れません。"
                    )
                    poses = frame_poses(root)
                timeline.markerPosition = index + 1
                require(
                    timeline.markerPosition == index + 1, "操作の直後に戻れません。"
                )
                entity = timeline.item(index).entity
                require(
                    entity and entity.objectType == original[i][1],
                    "操作の実体が一致しません。",
                )
                record.update(frame_details(entity, root, typ))
                if record.get("component") and not record.get("root"):
                    record["atMarker"] = record["owners"]
                    record["owners"] = final_owners.get(record["component"], [])

                try:
                    frame_geometry(app, d, root, folder, i, entity, record, prefix)
                except Exception as exc:
                    record["geometryError"] = str(exc)[:160]
                if record.get("sketchIndex") is not None:
                    record["sketchIndex"] -= offset
                if compare:
                    after = frame_poses(root)
                    record["changes"] = frame_delta(poses, after)
                    if typ == "Snapshot":
                        record["positions"] = [
                            [path, cid, pose] for (path, cid), pose in after.items()
                        ]
                    poses = after
                    if typ == "Occurrence" and any(
                        x["after"] is None for x in record["changes"]
                    ):
                        poses = None
                        try:
                            timeline.markerPosition = index
                            require(
                                timeline.markerPosition == index, "削除前に戻れません。"
                            )
                            retired_parts(app, d, root, folder, i, record)
                        except Exception as exc:
                            record["geometryError"] = str(exc)[:140]
                else:
                    poses = None
                last = index + 1
            except Exception as exc:
                poses = None
                record = dict(type=typ, error=str(exc)[:180])
            frames[str(i)] = record
        dump(folder / "frames.json", frames)
        return len(frames)
    except ReceiveCancelled:
        return 0
    finally:
        if doc:
            doc.close(False)
        close_dependencies(app, children)


def operation_targets(d, aliases=None):
    """Record structural entities in the same index space as the Fusion timeline."""
    result = {}
    paths = {}
    for occ in d.rootComponent.allOccurrences:
        key = occ.fullPathName
        paths.setdefault(occ.component.id, []).append(named(key, occ, aliases or {}))
    for i in range(history_count(d)):
        obj = safe_attr(d.timeline.item(i), "entity")
        typ = safe_attr(obj, "objectType", "").split("::")[-1]
        if typ == "Occurrence":
            path = safe_attr(obj, "fullPathName")
            if path:
                result[str(i)] = dict(path=named(path, obj, aliases or {}))
        elif typ in ("Joint", "AsBuiltJoint", "RigidGroup"):
            result[str(i)] = dict(name=safe_attr(obj, "name"))
            if typ != "RigidGroup":
                result[str(i)].update(
                    a=endpoint(obj, "occurrenceTwo"), b=endpoint(obj, "occurrenceOne")
                )
        elif typ == "BaseFeature":
            parent = safe_attr(obj, "parentComponent")
            if parent:
                result[str(i)] = dict(
                    owners=paths.get(parent.id, []), root=parent == d.rootComponent
                )
        elif typ == "Sketch":
            # The dimension's parameter name is stable within this archive.
            dims = safe_attr(obj, "sketchDimensions")
            if dims is not None:
                result[str(i)] = dict(
                    constraints=[
                        dict(
                            name=safe_attr(safe_attr(x, "parameter"), "name"),
                            type=x.objectType,
                            driven=safe_attr(x, "isDriving") is False,
                        )
                        for x in dims
                    ]
                )
    return result


def capture_operations(d, folder, aliases=None):
    for filename, collect in (
        ("dimensions", lambda: dimensions(d)),
        ("targets", lambda: operation_targets(d, aliases)),
    ):
        try:
            dump(folder / (filename + ".json"), collect())
        except Exception as exc:
            dump(folder / (filename + "-error.json"), type(exc).__name__)


def operation_copy(app, folder, p):
    """Apply expressions to a verified, unsaved local document. Never save to the hub."""
    doc = load_archive(app, folder / "input.f3d")
    try:
        require(
            not doc.documentReferences.count and not doc.isSaved,
            "独立した F3D が必要です。",
        )
        d = design(doc)
        expand(d)
        before = audit(d)
        if p["action"] == "operation_scan":
            dump(folder / "original.json", before)
            capture_operations(d, folder)
            return before["stats"]

        def load(name):
            return json.loads((folder / name).read_text(encoding="utf8"))

        require(
            before["history"] == load("original.json")["history"],
            "取得した加工順序が変わりました。",
        )
        edits = load("operation-edits.json")
        require(edits, "変更する項目がありません。")
        prior = {row["name"]: row for row in load("dimensions.json")}
        current = {row["name"]: row for row in dimensions(d)}
        params = {}
        for name, expr in edits.items():
            require(
                name in prior
                and name in current
                and all(
                    prior[name][k] == current[name][k]
                    for k in ("type", "index", "name", "role", "unit", "expr")
                ),
                "加工と寸法が一致しません。" + name,
            )
            require(
                isinstance(expr, str) and 0 < len(expr) <= 2048 and expr.isprintable(),
                "寸法式を確認してください。",
            )
            param = require(
                d.allParameters.itemByName(name), "変更する寸法が見つかりません。"
            )
            require(
                safe_attr(
                    safe_attr(safe_attr(param, "createdBy"), "timelineObject"), "index"
                )
                == prior[name]["index"]
                and param.expression == prior[name]["expr"],
                "加工の対応が変わりました。",
            )
            params[name] = param
        for name, param in params.items():
            param.expression = edits[name]
        require(d.computeAll(), "変更した設計を再計算できません。")
        changed = audit(d)
        require(
            changed["history"] == before["history"]
            and changed["stats"] == before["stats"],
            "加工順序、状態、配置数またはボディ数が変わりました。",
        )
        applied = {}
        for name, param in params.items():
            require(
                math.isfinite(param.value) and param.expression != prior[name]["expr"],
                "寸法式を変更できません。" + name,
            )
            applied[name] = dict(expr=param.expression, value=param.value)
        root = d.rootComponent
        # Never retain an embedded SC snapshot of the previous shape.
        for old in root.attributes.itemsByGroup("SolidCraftLink"):
            old.deleteMe()
        bodies = list(root.bRepBodies) + [
            b for o in root.allOccurrences for b in o.bRepBodies
        ]
        measured = []
        for b in bodies:
            require(b.isSolid, "ソリッド以外の形状が含まれます。")
            box = b.preciseBoundingBox
            measured.append(
                dict(
                    volume=b.volume * 1000,
                    bbox={
                        key: [v * 10 for v in pt.asArray()]
                        for key, pt in (("min", box.minPoint), ("max", box.maxPoint))
                    },
                )
            )
        require(measured, "ボディがありません。")

        def validate(reloaded):
            expand(reloaded)
            reopened = audit(reloaded)
            require(
                reopened["history"] == changed["history"]
                and reopened["stats"] == changed["stats"],
                "再読込後に履歴が変わりました。",
            )
            after = {v["name"]: v for v in dimensions(reloaded)}
            for name, expect in applied.items():
                row = after.get(name)
                require(
                    row
                    and all(
                        row[k] == prior[name][k]
                        for k in ("type", "index", "unit", "role")
                    )
                    and row["expr"] == expect["expr"]
                    and math.isclose(row["value"], expect["value"], abs_tol=1e-7),
                    "再読込後に寸法の対応が変わりました。" + name,
                )
            verify_solids(reloaded, measured)
            dump(folder / "after.json", reopened)
            dump(folder / "after-dimensions.json", list(after.values()))
            dump(folder / "after-shape.json", measured)
            return applied

        return check_result(app, doc, d, folder / "edited.f3d", validate)
    finally:
        if doc.isValid and not doc.isSaved and doc in list(app.documents):
            doc.close(False)


def edit_part(app, folder, p):
    build = folder / pick_id(p["build"])
    job = json.loads((build / "part.json").read_text(encoding="utf8"))
    doc = load_archive(app, folder / "input.f3d")
    try:
        d = design(doc)
        require(
            not doc.isSaved
            and not doc.documentReferences.count
            and (not d.rootComponent.allOccurrences.count or job.get("assembly")),
            "外部参照のない設計を選択してください。",
        )
        before = audit(d)
        require(before["history"], "元の履歴がありません。")
        verify_solids(d, job["before"])
        if job.get("history"):
            expected = job["history"]
            require(
                [item[1:] for item in expected]
                == [item[1:] for item in before["history"]],
                "元の加工順序または状態が異なります。",
            )
            for i, (a, b) in enumerate(zip(before["history"], expected)):
                if a[0] != b[0]:
                    # The archive reader can localize even default sketch names.
                    d.timeline.item(i).entity.name = b[0]
            before = audit(d)
            require(before["history"] == expected, "加工名を復元できません。")

        def parameter(design, name, info):
            v = require(
                design.allParameters.itemByName(name),
                "元の寸法が見つかりません。" + name,
            )
            require(
                (v.unit or "unitless") == info["unit"],
                "元の寸法の単位が異なります。" + name,
            )
            return v

        resolved = {}
        for name, info in job["changes"].items():
            if "feature" in info:
                feat = info["feature"]
                candidates = []
                for q in d.rootComponent.modelParameters:
                    if q.unit != info["unit"] or not math.isclose(
                        q.value, info["base"], abs_tol=1e-7
                    ):
                        continue
                    owner = safe_attr(q, "createdBy")
                    if (
                        owner
                        and owner.objectType == "adsk::fusion::" + feat["type"]
                        and (
                            safe_attr(safe_attr(owner, "timelineObject"), "index")
                            == feat["index"]
                            if "index" in feat
                            else safe_attr(owner, "name") == feat["name"]
                        )
                    ):
                        candidates.append(q.name)
                require(
                    len(candidates) == 1,
                    "元の加工寸法を特定できません。" + feat["name"],
                )
                name = candidates[0]
            require(name not in resolved, "重複する加工寸法です。")
            resolved[name] = info
        job["changes"] = resolved
        for name, info in job["changes"].items():
            v = parameter(d, name, info)
            require(
                math.isclose(v.value, info["base"], abs_tol=1e-7),
                "元寸法が異なります。" + name,
            )
        for name, info in job["changes"].items():
            param = parameter(d, name, info)
            if info.get("expression"):
                param.expression = info["expression"]
                info["applied"] = param.expression
            else:
                param.value = info["target"]
        require(d.computeAll(), "再計算に失敗しました。")

        if job.get("additions"):
            for item in job["newParams"]:
                unit = item["unit"] if item["unit"] != "unitless" else ""
                require(
                    not d.allParameters.itemByName(item["name"]),
                    "パラメータ名が重複しています。",
                )
                require(
                    d.userParameters.add(
                        item["name"],
                        C.ValueInput.createByString(str(item["value"]) + " " + unit),
                        unit,
                        "SolidCraft",
                    ),
                    "追加変数を作成できません。",
                )
            sketches = {}
            for feature in job["additions"]:
                replay(d.rootComponent, feature, d, sketches)
            require(d.computeAll(), "追加加工を計算できません。")
            current = audit(d)
            require(
                current["history"][: len(before["history"])] == before["history"],
                "元の加工順序が変わりました。",
            )
            before = current

        def validate(reloaded):
            a = audit(reloaded)
            for field in ("history", "stats", "sketchCount", "components"):
                require(a[field] == before[field], "加工履歴が変わりました。" + field)
            values = {}
            for name, info in job["changes"].items():
                v = parameter(reloaded, name, info)
                require(
                    math.isclose(v.value, info["target"], abs_tol=1e-7),
                    "再計算後に寸法が一致しません。" + name,
                )
                if info.get("applied"):
                    require(
                        v.expression == info["applied"], "寸法式が変わりました。" + name
                    )
                values[name] = v.value
            if job.get("assembly"):
                for field in ("joints", "groups", "occ"):
                    require(
                        a[field] == before[field], "組立の状態が変わりました。" + field
                    )
            verify_solids(reloaded, job["after"])
            return values

        validate(d)
        for old in d.rootComponent.attributes.itemsByGroup("SolidCraftLink"):
            old.deleteMe()
        embed(d.rootComponent, build / "source.sc")
        return check_result(app, doc, d, build / "design.f3d", validate)
    finally:
        if doc.isValid and not doc.isSaved and doc in list(app.documents):
            doc.close(False)


def open_design(app, folder, p):
    import hashlib

    src = folder / pick_id(p["build"]) / "design.f3d"
    require(
        src.is_file() and hashlib.sha256(src.read_bytes()).hexdigest() == p["sha256"],
        "照合後にファイルが変わりました。",
    )
    doc = load_archive(app, src)
    keep = False
    try:
        d = design(doc)
        require(
            not doc.documentReferences.count,
            "外部参照のある設計を単体ファイルから開けません。",
        )
        result = dict(history=history_count(d), refs=0, unsaved=not doc.isSaved)
        if p.get("leaveOpen"):
            require(doc.activate(), "コピーを表示できません。")
            keep = True
        return result
    finally:
        if not keep and doc.isValid and not doc.isSaved:
            doc.close(False)


def linked_document(app, folder, p):
    """Edit the local timeline of a new, unsaved parent. Never edit a linked definition."""
    build = folder / pick_id(p["build"])

    def read(path):
        return json.loads(path.read_text(encoding="utf8"))

    info = read(folder / "fusion.json")
    require(
        info["linkedTimeline"] and p["version"] == info["sourceVersion"],
        "設計の版が異なります。",
    )
    expected = read(folder / "pinned-links.json")
    original = read(folder / "original.json")
    changes = read(build / "changes.json")
    source = require(app.data.findFileById(p["version"]), "指定版が見つかりません。")
    require(source.versionId == p["version"], "別の版です。")
    children = []
    doc = app.documents.add(C.DocumentTypes.FusionDesignDocumentType)
    keep = False
    try:
        receive_checkpoint(build, p, "指定版と参照先を未保存の組立に挿入中")
        wrapper = pinned_component(app, doc, source, children)
        d = design(doc)
        expand(d)
        root = wrapper.component
        require(
            not doc.isSaved
            and root.parentDesign == d
            and not wrapper.isReferencedComponent,
            "書き込み先が複製ではありません。",
        )
        refs = version_refs(doc)
        require(
            refs and refs == expected["references"] == expected["source"],
            "参照版が受取時と異なります。",
        )
        require(
            d.timeline.count == len(original["history"]) + 1, "履歴数が異なります。"
        )

        def check_tree():
            require(
                version_refs(doc) == refs and not doc.isSaved,
                "外部参照に相違があります。",
            )
            require(
                root.allOccurrences.count == len(original["occ"]),
                "配置数が異なります。",
            )
            require(
                len(root.allJoints) + len(root.allAsBuiltJoints)
                == len(original["joints"]),
                "ジョイント数に相違があります。",
            )
            for i, (_, typ, sup, health) in enumerate(original["history"]):
                item = d.timeline.item(i + 1)
                require(
                    safe_attr(safe_attr(item, "entity"), "objectType", "") == typ
                    and safe_attr(item, "isSuppressed") == sup
                    and not (safe_attr(item, "healthState") == 2 and health != 2),
                    f"操作 {i + 1} に相違があります。",
                )

        check_tree()
        receive_checkpoint(build, p, "履歴の順序と編集先を確認中")
        inline = changes.get("inline", {})
        require(
            not any(
                inline.get(k)
                for k in set(inline)
                - {"circles", "moves", "planes", "extrusions", "fillets", "sketches"}
            )
            and not any(changes[k] for k in ("motion", "names", "cuts")),
            "再現できない編集を含みます。",
        )
        inline_circles(d, inline, build, True, pinned=root)
        inline_sketches(d, inline, offset=1, apply=True, build=build)
        checked = {}

        def assign(param, old, target):
            require(
                param and param.unit == "mm" and not param.dependencyParameters.count,
                "式または単位を確認してください。",
            )
            if param.name not in checked:
                require(abs(param.value * 10 - old) < 1e-5, "元の寸法が異なります。")
                param.expression = f"{target:.12f} mm"
                checked[param.name] = target
            require(
                abs(checked[param.name] - target) < 1e-6,
                "共有寸法の変更が競合しています。",
            )

        def dimension(kind, item):
            if kind == "planes":
                plane = F.ConstructionPlane.cast(
                    d.timeline.item(item["index"] + 1).entity
                )
                plane = safe_attr(plane, "nativeObject") or plane
                require(
                    plane and plane.component.parentDesign == d,
                    "参照先の作業平面は変更できません。",
                )
                definition = require(
                    F.ConstructionPlaneOffsetDefinition.cast(plane.definition),
                    "平面の種類が異なります。",
                )
                return definition.offset
            ft = d.timeline.item(item["index"] + 1).entity
            ft = safe_attr(ft, "nativeObject") or ft
            require(
                ft.parentComponent.parentDesign == d,
                "外部参照先の編集はできません。",
            )
            if kind == "extrusions":
                require(
                    F.ExtrudeFeature.cast(ft)
                    and ft.operation == item.get("operation", 3)
                    and not ft.extentTwo,
                    "押し出しの種類が異なります。",
                )
                param = ft.extentOne.distance
            else:
                require(
                    F.FilletFeature.cast(ft)
                    and ft.edgeSets.count == item.get("edgeSetCount", 1)
                    and 0 <= item.get("edgeSet", 0) < ft.edgeSets.count,
                    "フィレットの種類が異なります。",
                )
                param = require(
                    F.ConstantRadiusFilletEdgeSet.cast(
                        ft.edgeSets.item(item.get("edgeSet", 0))
                    ),
                    "一定半径のフィレットが必要です。",
                ).radius

            return param

        # A removed component can still own parameters on its timeline
        # even when those are absent from Design.allParameters.
        targets = []
        for kind in ("planes", "extrusions", "fillets"):
            for item in inline.get(kind, []):
                param = dimension(kind, item)
                assign(param, item["base"], item["target"])
                targets.append((kind, item, param.name))
        inline_moves(d, inline, apply=True, pinned=root)
        for change in changes["offsets"]:
            joint = require(
                root.joints.itemByName(change["name"]), "剛性ジョイントがありません。"
            )
            require(
                joint.parentComponent == root and motion_info(joint)[0] == "rigid",
                "別の接続です。",
            )
            value = joint.offset.value * 10
            assign(joint.offset, value, value + change["delta"])
            targets.append(("joint", change, joint.offset.name))
        receive_checkpoint(build, p, "複製を再計算し、全履歴・参照版を再照合中")
        require(d.computeAll(), "アセンブリの再計算に失敗しました。")
        check_tree()
        inline_sketches(d, inline, offset=1, build=build)
        inline_circles(d, inline, build, pinned=root)
        inline_moves(d, inline, pinned=root)
        if changes.get("seriesVolumes"):
            aliases = separate_names(root)
            owners = {
                named(o.fullPathName, o, aliases): o.component
                for o in root.allOccurrences
            }
            owners[""] = root
            for path, volume in changes["seriesVolumes"].items():
                owner = owners.get(path)
                require(
                    owner and owner.parentDesign == d and owner.bRepBodies.count == 1,
                    "変更した部品を一意に確認できません。",
                )
                body = owner.bRepBodies.item(0)
                require(
                    body.isSolid
                    and math.isclose(
                        body.getPhysicalProperties(
                            F.CalculationAccuracy.VeryHighCalculationAccuracy
                        ).volume
                        * 1000,
                        volume,
                        rel_tol=1e-4,
                        abs_tol=0.001,
                    ),
                    "スケッチまたは加工後の体積が一致しません。",
                )
        for kind, item, key in targets:
            param = (
                root.joints.itemByName(item["name"]).offset
                if kind == "joint"
                else dimension(kind, item)
            )
            require(
                param
                and param.name == key
                and abs(param.value * 10 - checked[key]) < 1e-5,
                "寸法に相違があります。",
            )
        result = dict(
            history=len(original["history"]),
            refs=len(refs),
            joints=len(original["joints"]),
            placements=len(original["occ"]),
            checked=checked,
            unsaved=not doc.isSaved,
        )
        dump(build / "linked-result.json", result)
        if p.get("leaveOpen"):
            require(doc.activate(), "未保存の設計を開けません。")
            keep = True
        return result
    finally:
        if not keep:
            if doc.isValid and not doc.isSaved:
                doc.close(False)
            release_children(app, folder, p, children)


def precise_slide_limits(d, joint, bounds):
    # JointLimits writes via the display precision. Override the generated
    # parameter expression in the new design, without changing user preferences.
    motion = joint.jointMotion
    for side, target in zip(("Minimum", "Maximum"), bounds):
        if target is None:
            continue
        value = getattr(motion.slideLimits, side.lower() + "Value")
        if abs(value * 10 - target) < 1e-7:
            continue
        candidates = [
            p
            for p in d.allParameters
            if safe_attr(p, "createdBy") == joint
            and p.unit == "mm"
            and str(safe_attr(p, "role", "")).endswith(side)
        ]
        require(len(candidates) == 1, "スライダの制限寸法を特定できません。")
        candidates[0].expression = f"{target:.12f} mm"
        require(
            abs(
                getattr(joint.jointMotion.slideLimits, side.lower() + "Value") * 10
                - target
            )
            < 1e-6,
            "スライダの制限寸法を再現できません。",
        )


def check_guide(sk, row):
    """Compare a rebuilt planar sketch in component coordinates, also after F3D import."""
    plane = row["plane"]["plane"]
    raw = row["sketch"]
    curves = list(sk.sketchCurves)
    require(len(curves) == len(raw["curves"]), "スケッチの曲線数が変わりました。")
    for obj, spec in zip(curves, raw["curves"]):
        kind = spec["type"]
        require(
            obj.objectType.split("::")[-1]
            == {"line": "SketchLine", "circle": "SketchCircle"}[kind]
            and obj.isConstruction == spec.get("construction", False)
            and (not spec.get("fixed") or obj.isFixed),
            "スケッチの種類または固定状態が一致しません。",
        )
        if kind == "circle":
            require(abs(obj.radius * 10 - spec["r"]) < 1e-5, "円の寸法が変わりました。")
        for key, attr in (
            ("a", "startSketchPoint"),
            ("b", "endSketchPoint"),
            ("c", "centerSketchPoint"),
        ):
            if key not in spec:
                continue
            item = raw["points"][spec[key]]
            a, b = item["pos"]
            want = point(
                [
                    float(v) + a * x + b * y
                    for v, x, y in zip(plane["origin"], plane["x_dir"], plane["y_dir"])
                ]
            )
            pt = getattr(obj, attr)
            require(
                sk.sketchToModelSpace(pt.geometry).distanceTo(want) < 1e-6,
                "スケッチの位置が一致しません。",
            )
            if item.get("fixed") and item["id"] != "origin":
                require(pt.isFixed or obj.isFixed, "固定点を照合できません。")

    for constraint in raw["constraints"]:
        if constraint["type"] == "length":
            dim = driving_line(curves[constraint["l"]])
            require(
                dim and abs(dim.parameter.value * 10 - constraint["value"]) < 1e-5,
                "スケッチの長さ寸法が一致しません。",
            )


def replay_guide(root, row, d):
    sketches = {}
    raw = row["sketch"]
    sketch = profile_sketch(
        root, dict(row, sketch=dict(raw, constraints=[])), d, sketches
    )
    lines = [sketches[("curve", row["id"], c["id"])] for c in raw["curves"]]
    for constraint in raw["constraints"]:
        kind = constraint["type"]
        if kind not in ("length", "vertical", "horizontal"):
            replay_relation(sketch, lines, curve_points(sketch, raw, lines), constraint)
            continue
        line = lines[constraint["l"]]
        a, b = line.startSketchPoint, line.endSketchPoint
        if kind == "length":
            label = b.geometry.copy()
            label.x += 0.5
            label.y += 0.5
            dim = sketch.sketchDimensions.addDistanceDimension(
                a, b, F.DimensionOrientations.AlignedDimensionOrientation, label
            )
            dim.parameter.expression = str(constraint["value"]) + " mm"
        elif abs(a.geometry.x - b.geometry.x) < 1e-7:
            sketch.geometricConstraints.addVertical(line)
        elif abs(a.geometry.y - b.geometry.y) < 1e-7:
            sketch.geometricConstraints.addHorizontal(line)
        else:
            raise ValueError("単体出力では傾いた軸の拘束を反映できません。")
    for c in raw["curves"]:
        obj = sketches[("curve", row["id"], c["id"])]
        if c.get("fixed"):
            obj.isFixed = True
        else:
            for key, attr in (
                ("a", "startSketchPoint"),
                ("b", "endSketchPoint"),
                ("c", "centerSketchPoint"),
            ):
                if key in c and raw["points"][c[key]].get("fixed"):
                    getattr(obj, attr).isFixed = True
    check_guide(sketch, row)
    require(
        sketch.attributes.add("SolidCraftLink", "guideId", str(row["id"])),
        "スケッチの対応を記録できません。",
    )


def verify_child_replay(comp, plan):
    require(
        comp.bRepBodies.count == 1 and comp.features.extrudeFeatures.count == 1,
        "子部品の押し出しが変わりました。",
    )
    ft = comp.features.extrudeFeatures.item(0)
    require(
        abs(ft.extentOne.distance.value * 10 - plan["distance"]) < 1e-5,
        "子部品の押し出し距離が異なります。",
    )
    props = comp.bRepBodies.item(0).getPhysicalProperties(
        F.CalculationAccuracy.HighCalculationAccuracy
    )
    require(
        math.isclose(props.volume * 1000, plan["volume"], rel_tol=1e-5, abs_tol=0.001),
        "子部品の押し出し後の体積が異なります。",
    )
    sk = comp.sketches.itemByName(plan["sketch"]["name"])
    require(sk, "子部品のスケッチがありません。")
    check_guide(sk, plan["sketch"])


def rebuild_linked(app, folder, p):
    """Independent, explicitly partial export. Only read from the pinned document."""
    build = folder / pick_id(p["build"])

    def get(path):
        return json.loads(path.read_text(encoding="utf8"))

    spec = get(build / "assembly.json")
    original = get(folder / "original.json")
    info = get(folder / "fusion.json")
    require(
        info.get("linkedTimeline")
        and info.get("sourceVersion")
        and info["sourceVersion"] == p["version"],
        "版を確認できません。",
    )
    ref = require(app.data.findFileById(p["version"]), "元の設計が見つかりません。")
    require(ref.versionId == p["version"], "指定版が異なります。")
    prior = list(app.documents)
    src = app.documents.open(ref, False)
    children = opened_dependencies(app, prior, src)
    doc = None
    try:
        require(
            src and not src.isModified and src.dataFile.versionId == p["version"],
            "指定版が異なります。",
        )
        original_design = design(src)
        source = original_design.rootComponent
        aliases = separate_names(source)
        actual = audit(original_design, aliases)
        require(
            actual["stats"] == original["stats"]
            and actual["history"] == original["history"]
            and actual["occ"] == original["occ"],
            "元の組立に相違があります。",
        )
        occs = {named(o.fullPathName, o, aliases): o for o in source.allOccurrences}
        require(
            len(occs) == len(spec["nodes"]) == len(original["occ"]),
            "配置数を確認できません。",
        )
        doc, d = blank(app)
        root = d.rootComponent
        mgr = F.TemporaryBRepManager.get()

        def clone(c, target):
            for b in c.bRepBodies:
                body = require(
                    target.bRepBodies.add(mgr.copy(b)), "基準形状の複製に失敗しました。"
                )
                body.name = b.name

        if not spec["root"]:
            clone(source, root)
        replays = spec.get("children", {})
        defs = {}
        objects = {"": root}
        current = {}
        for i, node in enumerate(spec["nodes"]):
            if not i % 64:
                receive_checkpoint(build, p, f"組立形状を複製中（{i} / {len(occs)}）")
            k, parent = node["key"], node["parent"]
            part = occs[k].component
            owner = objects[parent]
            key = (
                owner.id,
                part.id,
                node.get("definition"),
                k if node["branch"] or k in replays else None,
            )
            placement = C.Matrix3D.create()
            for row in range(3):
                for col in range(4):
                    placement.setCell(
                        row, col, node["local"][row][col] / (10 if col == 3 else 1)
                    )
            if key in defs:
                occ = owner.occurrences.addExistingComponent(defs[key], placement)
            else:
                occ = owner.occurrences.addNewComponent(placement)
                comp = occ.component
                comp.name = part.name
                if k not in replays:
                    clone(part, comp)
                defs[key] = comp
            objects[k] = occ.component
            current[k] = (
                occ.createForAssemblyContext(current[parent]) if parent else occ
            )
        require(
            not doc.isSaved and not doc.documentReferences.count,
            "独立した組立ではありません。",
        )
        desired = get(build / "changes.json")["poses"]

        def mismatches():
            return [
                key
                for key, o in current.items()
                if any(abs(x - y) > 1e-5 for x, y in zip(matrix(o), desired[key]))
            ]

        # addExistingComponent can compose the insertion transform with an
        # existing occurrence. Set absolute world poses on the proxies.
        drift = mismatches()
        if drift:
            receive_checkpoint(build, p, f"共有部品の配置を照合中（{len(drift)} 配置）")
            targets = []
            for k in drift:
                transform = C.Matrix3D.create()
                for i, v in enumerate(desired[k]):
                    transform.setCell(i // 4, i % 4, v / 10 if i % 4 == 3 else v)
                targets.append(transform)
            require(
                root.transformOccurrences([current[k] for k in drift], targets, False),
                "共有部品を配置できません。",
            )
            require(not mismatches(), "共有部品の配置が異なります。")
        d.designType = F.DesignTypes.ParametricDesignType
        receive_checkpoint(build, p, "ルートの加工履歴を再計算中")
        sketches = {}
        for row in spec["root"]:
            replay(root, row, d, sketches)
        for row in spec["guides"]:
            replay_guide(root, row, d)
        for path, plan in replays.items():
            target = objects[path]
            profiles = {}
            replay(target, plan["sketch"], d, profiles)
            replay(target, plan["extrude"], d, profiles)
            verify_child_replay(target, plan)
        for i, j in enumerate(spec["joints"]):
            if not i % 10:
                receive_checkpoint(
                    build, p, f"接続を復元中（{i} / {len(spec['joints'])}）"
                )
            j = dict(j, curve_axis=True)
            # As-built motion starts at zero in the current assembly pose.
            j["limits"] = [
                [
                    bound - v["base"] if bound is not None else None
                    for bound in v["limits"]
                ]
                for v in j["values"]
            ]
            created = make_joint(root, current, j)
            if j["type"] == "slider":
                precise_slide_limits(d, created, j["limits"][0])
        for group in spec["groups"]:
            collection = C.ObjectCollection.create()
            for k in group["members"]:
                collection.add(current[k])
            require(
                root.rigidGroups.add(collection, False),
                "剛性グループを作成できません。",
            )
        require(d.computeAll(), "複製を再計算できません。")
        if d.snapshots.hasPendingSnapshot:
            d.snapshots.add()
        mapping = {k: v.fullPathName for k, v in current.items()}
        require(len(set(mapping.values())) == len(mapping), "配置名が重複しています。")
        dump(build / "remap.json", mapping)
        dump(build / "applied.json", audit(d))
        receive_checkpoint(build, p, "独立 F3D を書き出し中")
        embed(root, build / "source.sc")
        export(d, build / "design.f3d", True)
    finally:
        if doc and doc.isValid and not doc.isSaved:
            doc.close(False)
        if (
            src
            and src not in prior
            and src.isValid
            and not src.isVisible
            and not src.isModified
        ):
            src.close(False)
        release_children(app, folder, p, children)
    receive_checkpoint(build, p, "独立 F3D を開き直して照合中")
    probe = load_archive(app, build / "design.f3d")
    try:
        d = design(probe)
        require(
            not probe.documentReferences.count, "独立 F3D に外部参照が残っています。"
        )
        if replays:
            by_path = {
                o.fullPathName: o.component for o in d.rootComponent.allOccurrences
            }
            for key, plan in replays.items():
                verify_child_replay(by_path[mapping[key]], plan)
        # Joint creation and snapshots can change timeline ordinals. Bind
        # only the tagged root sketches from this newly built archive.
        guides = {}
        for sk in d.rootComponent.sketches:
            tag = sk.attributes.itemByName("SolidCraftLink", "guideId")
            if tag:
                require(tag.value not in guides, "スケッチの対応が重複しています。")
                guides[tag.value] = sk
        require(
            set(guides) == {str(row["id"]) for row in spec["guides"]},
            "スケッチの対応が異なります。",
        )
        for row in spec["guides"]:
            check_guide(guides[str(row["id"])], row)
        dump(build / "returned.json", audit(d))
        dump(build / "returned-dimensions.json", dimensions(d))
        require(extract(d.rootComponent, build), "SC を再取得できません。")
        return stats(d)
    finally:
        probe.close(False)


def rebuild_tree(app, folder, p):
    build = folder / pick_id(p["build"])
    spec = json.loads((build / "model.json").read_text(encoding="utf8"))
    doc, d = blank(app)
    try:
        root = d.rootComponent
        definitions = {0: root}

        def solids(comp, cid):
            row = spec["parts"][str(cid)]
            if row["count"]:
                require(type(cid) == int and cid >= 0, "部品番号エラー")
                im = app.importManager
                tmp = im.importToNewDocument(
                    im.createSTEPImportOptions(str(build / (str(cid) + ".step")))
                )
                try:
                    copy_bodies(tmp, comp, row["count"])
                finally:
                    if (
                        tmp
                        and tmp.isValid
                        and not tmp.isSaved
                        and tmp in list(app.documents)
                    ):
                        tmp.close(False)

        solids(root, 0)
        todo = spec["nodes"][:]
        local = {}
        while todo:
            ready = [n for n in todo if n["parent"] in definitions]
            require(ready, "部品の親子関係が不正です。")
            for n in ready:
                parent = definitions[n["parent"]]
                cid = n["component"]
                mat = C.Matrix3D.create()
                for i, row in enumerate(n["transform"]):
                    for j, v in enumerate(row):
                        mat.setCell(j, i, v / 10 if i == 3 and j < 3 else v)
                if cid in definitions:
                    occ = parent.occurrences.addExistingComponent(definitions[cid], mat)
                else:
                    occ = parent.occurrences.addNewComponent(mat)
                    comp = occ.component
                    definitions[cid] = comp
                    comp.name = spec["parts"][str(cid)]["name"]
                    solids(comp, cid)
                if n["grounded"]:
                    occ.isGrounded = True
                local[n["id"]] = occ
                todo.remove(n)
        anchor = any(0 in (j["a"], j["b"]) for j in spec["joints"])
        if anchor:
            local[0] = root.occurrences.addNewComponent(C.Matrix3D.create())
            local[0].component.name = "World"
            local[0].isGrounded = True
        names = {}
        wanted = {j[k] for j in spec["joints"] for k in ("a", "b")}
        for id in wanted:
            choices = [
                o.fullPathName
                for o in root.allOccurrences
                if (o.nativeObject or o) == local[id]
            ]
            require(len(choices) == 1, "繰り返し部品内の接続先が一意ではありません。")
            names[id] = choices[0]
        expected = {o.fullPathName: matrix(o) for o in root.allOccurrences}
        require(len(expected) == root.allOccurrences.count, "部品名が重複しています。")
        d.designType = F.DesignTypes.ParametricDesignType
        root = d.rootComponent
        occs = {o.fullPathName: o for o in root.allOccurrences}
        for j in spec["joints"]:
            make_joint(root, {k: occs[name] for k, name in names.items()}, j)
        for v in spec["params"]:
            require(
                d.userParameters.add(
                    v["name"],
                    C.ValueInput.createByString(str(v["value"]) + " " + v["unit"]),
                    v["unit"],
                    "SolidCraft",
                ),
                v["name"],
            )
        require(d.computeAll(), "再計算に失敗しました。")

        def verify(reloaded):
            actual = {
                o.fullPathName: matrix(o) for o in reloaded.rootComponent.allOccurrences
            }
            require(
                expected.keys() == actual.keys()
                and all(
                    abs(a - b) < 1e-5
                    for name, t in expected.items()
                    for a, b in zip(t, actual[name])
                ),
                "再読込後の部品配置が異なります。",
            )
            require(
                reloaded.rootComponent.asBuiltJoints.count == len(spec["joints"]),
                "ジョイント数が異なります。",
            )
            verify_solids(reloaded, spec["measure"])
            return dict(
                placements=len(expected) - int(anchor), bodies=len(spec["measure"])
            )

        verify(d)
        embed(root, build / "source.sc")
        return check_result(app, doc, d, build / "design.f3d", verify)
    finally:
        if doc.isValid and not doc.isSaved and doc in list(app.documents):
            doc.close(False)


def checked_child(parent, fid):
    import adsk, time

    for attempt in range(4):
        folders = parent.dataFolders
        try:
            match = folders.itemById(fid)
        except (RuntimeError, AttributeError):
            match = None
        if not match:
            match = next((x for x in folders if x.id == fid), None)
        if (
            match
            and match.id == fid
            and match.parentFolder
            and match.parentFolder.id == parent.id
        ):
            return match
        if attempt < 3:
            for _ in range(6):
                adsk.doEvents()
                time.sleep(0.15)
    raise RuntimeError(
        "フォルダの読み込みが完了していないか、保存先が移動しました。再度一覧を更新してください。"
    )


def remote_folder(app, scope):
    require(
        not app.isOffLine and scope.get("hub") and scope.get("project"),
        "オンラインのハブを指定してください。",
    )
    hub = hub_for(app, scope)
    require(hub.id == scope["hub"], "ハブが一致しません。")
    project = require(
        hub.dataProjects.itemById(scope["project"]),
        "プロジェクトにアクセスできません。",
    )
    require(project.id == scope["project"], "プロジェクトが変更されました。")
    parent = project.rootFolder
    for fid in scope["parents"]:
        parent = checked_child(parent, fid)
    require(parent.id == scope["id"], "クラウドのフォルダが変わりました。")
    return parent


def remote_entry(file):
    return dict(
        name=file.name,
        version=file.versionId,
        lineage=file.id,
        revision=file.versionNumber,
        complete=file.isComplete,
        linked=file.hasChildReferences,
    )


def exact_head(app, parent, version):
    # A hub switch can leave dataFiles empty even after the folder becomes available.
    # Resolve an immutable ID and prove membership before returning its current head.
    import adsk, time

    for attempt in range(4):
        try:
            file = parent.dataFiles.itemById(version) or app.data.findFileById(version)
        except (RuntimeError, AttributeError):
            file = None
        if file:
            head = file.latestVersion
            if head:
                require(
                    head.id == file.id
                    and head.parentFolder.id == parent.id
                    and head.fileExtension.lower() == "f3d",
                    "クラウド側で設計が移動しました。",
                )
                return head
        if attempt != 3:
            for _ in range(6):
                adsk.doEvents()
                time.sleep(0.25)
    return None


def remote_transfer(app, base, p):
    import adsk, time, hashlib

    scope = p["scope"]
    op = p["action"]
    # save_version performs its own verified lookup inside the rejection guard.
    if op != "remote_version":
        parent = remote_folder(app, scope)
    if op == "remote_history":
        file = require(
            next(
                (
                    x
                    for x in parent.dataFiles
                    if x.versionId == p["version"] and x.fileExtension.lower() == "f3d"
                ),
                None,
            ),
            "一覧を更新してから履歴を開いてください。",
        )
        versions = {
            v.versionId: dict(
                name=v.name, version=v.versionId, revision=v.versionNumber
            )
            for v in file.versions
            if v.id == file.id
        }
        versions[file.versionId] = dict(
            name=file.name, version=file.versionId, revision=file.versionNumber
        )
        return dict(
            versions=sorted(versions.values(), key=lambda v: -v["revision"]),
            parents=[
                (x.name, x.versionNumber, x.versionId) for x in file.parentReferences
            ]
            if file.hasParentReferences
            else [],
            children=[
                (x.name, x.versionNumber, x.versionId) for x in file.childReferences
            ]
            if file.hasChildReferences
            else [],
        )
    if op == "remote_list":
        if p.get("expected"):
            found = exact_head(app, parent, p["expected"])
            return [remote_entry(found)] if found else []
        return [
            remote_entry(x)
            for x in parent.dataFiles
            if x.fileExtension.lower() == "f3d"
        ]
    if op == "remote_create":
        name = p["name"]
        require(re.fullmatch(r"SolidCraft-[0-9a-f]{12}", name), "無効な新規フォルダ名")
        require(
            not any(d.name.casefold() == name.casefold() for d in parent.dataFolders),
            "同名フォルダがあります。",
        )
        target = require(parent.dataFolders.add(name), "フォルダを作成できません。")
        return dict(id=target.id, name=target.name)
    stage = base / "projects" / pick_id(p["stage"])
    require(stage.is_dir(), "作業コピーが見つかりません。")
    if op == "remote_version_status":
        return saved_document_status(app, stage, p, parent)
    if op == "remote_version":
        try:
            return save_version(app, stage, p)
        except Exception:
            if not (stage / "submitted.json").exists():
                dump(stage / "rejected.json", dict(saved=False))
            raise
    if op == "remote_upload":
        name = p["name"]
        require(
            re.fullmatch(r"[^/\\:*?\"<>|\x00-\x1f]{1,84} SC-[0-9a-f]{12}", name),
            "ファイル名を確認してください。",
        )
        src = stage / (name + ".f3d")
        require(
            src.is_file()
            and hashlib.sha256(src.read_bytes()).hexdigest() == p["sha256"],
            "送信前に内容が変化しました。",
        )
        require(
            not any(x.name.casefold() == name.casefold() for x in parent.dataFiles),
            "同名の設計があります。二重送信を止めました。",
        )
        require(
            not (stage / "submitted.json").exists(),
            "送信済みの可能性があります。クラウドを再確認してください。",
        )
        dump(stage / "submitted.json", dict(name=name, folder=parent.id))
        future = require(parent.uploadFile(str(src)), "送信を開始できませんでした。")
        end = time.monotonic() + (18 if p.get("defer") else 180)
        refresh_at = time.monotonic() + 8
        while (
            future.uploadState == C.UploadStates.UploadProcessing
            and time.monotonic() < end
        ):
            adsk.doEvents()
            if time.monotonic() >= refresh_at:
                match = [x for x in parent.dataFiles if x.name == name]
                if (
                    len(match) == 1
                    and match[0].isComplete
                    and match[0].versionNumber == 1
                ):
                    return remote_entry(match[0])
                refresh_at = time.monotonic() + 6
            time.sleep(0.08)
        if p.get("defer") and future.uploadState == C.UploadStates.UploadProcessing:
            return dict(waiting=True)
        require(
            future.uploadState == C.UploadStates.UploadFinished,
            "アップロードの完了を確認できません。再送せず更新してください。",
        )
        file = require(future.dataFile, "送信したデータを確認できません。")
        require(
            file.parentFolder.id == parent.id and file.name == name,
            "クラウドでの保存先が一致しません。",
        )
        while not file.isComplete and time.monotonic() < end:
            adsk.doEvents()
            if time.monotonic() >= refresh_at:
                file = next((x for x in parent.dataFiles if x.id == file.id), file)
                refresh_at = time.monotonic() + 6
            time.sleep(0.1)
        return remote_entry(file)
    file = next(
        (x for x in parent.dataFiles if x.versionId == p["version"]), None
    ) or exact_head(app, parent, p["version"])
    require(
        file and file.versionId == p["version"],
        "版が更新されました。もう一度確認してください。",
    )
    require(file.isComplete, "Fusion が処理中です。しばらくしてから更新してください。")
    prior = list(app.documents)
    require(
        not any(
            doc.isSaved and doc.dataFile and doc.dataFile.id == file.id for doc in prior
        ),
        "対象は Fusion で開かれています。閉じてから更新してください。",
    )
    doc = require(app.documents.open(file, False), "クラウドの設計を開けません。")
    try:
        require(
            doc not in prior
            and doc.dataFile.versionId == p["version"]
            and not doc.isModified,
            "設計が一致しません。",
        )
        d = design(doc)
        root = d.rootComponent
        result = remote_entry(file)
        result.update(
            stats=stats(d),
            embedded=extract(root, stage),
            linked=bool(doc.documentReferences.count),
        )
        if result["embedded"]:
            result["sourceSHA256"] = hashlib.sha256(
                (stage / "embedded.sc").read_bytes()
            ).hexdigest()
        if not result["linked"]:
            export(d, stage / "received.f3d", True)
        if p.get("check"):
            check = stage / "check.json"
            record = json.loads(check.read_text(encoding="utf8"))
            require(
                result.get("sourceSHA256") == record["sourceSHA256"],
                "クラウドの SC と送信時の SC が一致しません。",
            )
            for k, v in result["stats"].items():
                if k in record:
                    require(v == record[k], "クラウド再読込で構成が変わりました。" + k)
            if record.get("assembly"):
                independent = independent_record(d, stage)
                meta = original_record(d)[1]
                require(
                    meta["external"] == record["assembly"]["references"]
                    and meta["originalVersion"] == record["assembly"]["version"],
                    "参照元の情報が一致しません。",
                )
                dump(stage / "assembly-proof.json", independent)
            if record.get("commit"):
                check_commit(base, doc, d, result, record["commit"])
            if record.get("measure"):
                verify_solids(d, record["measure"])
            result["verified"] = True
        return result
    finally:
        if (
            doc not in prior
            and doc.isValid
            and not doc.isModified
            and not doc.isVisible
        ):
            doc.close(False)


def distance_mm(d, expr):
    if isinstance(expr, (float, int)):
        return expr
    expression = literal(expr)
    require(
        d.fusionUnitsManager.isValidExpression(expression, "mm"),
        "長さの式を確認してください。" + expression,
    )
    return d.fusionUnitsManager.evaluateExpression(expression, "mm") * 10


def collect(values):
    result = C.ObjectCollection.create()
    for x in values:
        result.add(require(x, "対象が見つかりません。"))
    return require(result if result.count else None, "対象が空です。")


def support_line(comp, origin, direction):
    start = point(origin)
    end = point([v + 20 * a for v, a in zip(origin, direction)])
    sk = comp.sketches.add(comp.xYConstructionPlane)
    sk.name = "Pattern axis"
    axis = sk.sketchCurves.sketchLines.addByTwoPoints(start, end)
    axis.isConstruction = True
    sk.isLightBulbOn = False
    return axis


def local_sketch(comp, base, x, y):
    # Place the plane in component space; use the actual Fusion sketch frame.
    def world(pos):
        return point([v + pos[0] * i + pos[1] * j for v, i, j in zip(base, x, y)])

    if x == [1, 0, 0] and y == [0, 1, 0]:
        sk = sketch_at(comp, base[2])
    else:
        anchors = comp.sketches.add(comp.xYConstructionPlane)
        pts = [anchors.sketchPoints.add(world(q)) for q in [(0, 0), (20, 0), (0, 20)]]
        planes = comp.constructionPlanes
        args = planes.createInput()
        require(args.setByThreePoints(*pts), "作図平面を配置できません。")
        plane = planes.add(args)
        sk = comp.sketches.add(plane)
        anchors.isLightBulbOn = plane.isLightBulbOn = False
    return sk, lambda pos: sk.modelToSketchSpace(world(pos))


def angle_input(v):
    try:
        return C.ValueInput.createByReal(math.radians(float(v)))
    except (ValueError, TypeError):
        return C.ValueInput.createByString(str(v))


def operations(comp, f, d, sketches):
    kind = f["type"]

    def bodies(names):
        return [
            require(comp.bRepBodies.itemByName(n), "対象ボディなし " + n) for n in names
        ]

    def profile(field):
        sk = sketches[field["sketch"]]
        require(sk.profiles.count == 1, "断面を一意に確定できません。")
        sk.isLightBulbOn = False
        return sk.profiles.item(0)

    def xyz(v):
        return [distance_mm(d, n) for n in v]

    if kind == "sweep":
        path = sketches[f["path_sketch"]]
        edges = collect(sketches[("curve", f["path_sketch"], key)] for key in f["path"])
        chain = (
            comp.features.createPath(edges.item(0), False)
            if edges.count == 1
            else F.Path.create(edges, F.ChainedCurveOptions.noChainedCurves)
        )
        features = comp.features.sweepFeatures
        op = {"new_body": 3, "join": 0, "cut": 1, "intersect": 2}[f["operation"]]
        args = features.createInput(profile(f), chain, op)
        if f.get("targets"):
            args.participantBodies = bodies(f["targets"])
        feature = features.add(args)
        path.isLightBulbOn = False
    elif kind in ("pattern", "mirror"):
        targets = (
            collect(sketches[("feature", key)] for key in f["features"])
            if f.get("features")
            else collect(bodies(f["bodies"]))
        )
        if kind == "mirror":
            plane = {
                "XY": comp.xYConstructionPlane,
                "XZ": comp.xZConstructionPlane,
                "YZ": comp.yZConstructionPlane,
            }[f["plane"]["name"]]
            features = comp.features.mirrorFeatures
            args = features.createInput(targets, plane)
        else:
            spec = f["pattern"]
            unitless = lambda v: C.ValueInput.createByString(str(v))
            if spec["type"] == "circular":
                features = comp.features.circularPatternFeatures
                axis = support_line(comp, xyz(spec["origin"]), spec["axis"])
                args = features.createInput(targets, axis)
                args.quantity = unitless(spec["count"])
                args.totalAngle = angle_input(spec["angle"])
                args.isSymmetric = False
            elif spec["type"] == "rectangular":
                features = comp.features.rectangularPatternFeatures

                def direction(i):
                    return [
                        support_line(comp, [0, 0, 0], spec["dir" + i]),
                        unitless(spec["count" + i]),
                        val(spec["spacing" + i]),
                    ]

                args = features.createInput(
                    targets,
                    *direction("1"),
                    F.PatternDistanceType.SpacingPatternDistanceType,
                )
                if spec.get("dir2"):
                    require(
                        args.setDirectionTwo(*direction("2")),
                        "2方向目の設定に失敗しました。",
                    )
            else:
                raise ValueError("未対応のパターン " + spec["type"])
        feature = features.add(args)
    elif kind == "revolve":
        axis = f["axis"]
        require(
            axis["type"] == "world" and not f.get("angle2"), "回転軸を特定できません。"
        )
        ref = {
            "X": comp.xConstructionAxis,
            "Y": comp.yConstructionAxis,
            "Z": comp.zConstructionAxis,
        }[axis["axis"]]
        features = comp.features.revolveFeatures
        args = features.createInput(
            profile(f),
            ref,
            {"new_body": 3, "join": 0, "cut": 1, "intersect": 2}[f["operation"]],
        )
        require(
            args.setAngleExtent(bool(f.get("symmetric")), angle_input(f["angle"])),
            "回転角度エラー",
        )
        if f.get("targets"):
            args.participantBodies = bodies(f["targets"])
        feature = features.add(args)
    elif kind == "loft":
        features = comp.features.loftFeatures
        args = features.createInput(
            {"new_body": 3, "join": 0, "cut": 1, "intersect": 2}[f["operation"]]
        )
        for section in f["sections"]:
            args.loftSections.add(profile(section))
        feature = features.add(args)
    elif kind == "move":
        transform = C.Matrix3D.create()
        if f.get("rotate_axis"):
            angle = d.fusionUnitsManager.evaluateExpression(str(f["angle"]), "rad")
            require(
                transform.setToRotation(
                    angle,
                    C.Vector3D.create(*f["rotate_axis"]),
                    point(xyz(f.get("rotate_origin", [0, 0, 0]))),
                ),
                "回転を設定できません。",
            )
        transform.translation = C.Vector3D.create(
            *(v / 10 for v in xyz(f.get("translate", [0, 0, 0])))
        )
        features = comp.features.moveFeatures
        args = features.createInput2(collect(bodies(f["bodies"])))
        args.defineAsFreeMove(transform)
        feature = features.add(args)
    elif kind == "shell":
        faces = []
        for coord in f["faces"]:
            pt = point(xyz(coord))
            matches = []
            for body in comp.bRepBodies:
                for face in body.faces:
                    ok, u = face.evaluator.getParameterAtPoint(pt)
                    if ok and face.evaluator.isParameterOnFace(u):
                        ok, v = face.evaluator.getPointAtParameter(u)
                        if ok and v.distanceTo(pt) < 1e-5:
                            matches.append(face)
            require(len(matches) == 1, "シェルの対象面を特定できません。")
            faces.append(matches[0])
        features = comp.features.shellFeatures
        args = features.createInput(collect(faces), False)
        args.insideThickness = val(f["thickness"])
        feature = features.add(args)
    elif kind == "remove":
        for obj in bodies(f["bodies"]):
            feature = comp.features.removeFeatures.add(obj)
    else:
        raise ValueError(kind)
    feature = require(feature, "加工の作成に失敗しました。")
    if f.get("body_names") and feature.bodies.count == len(f["body_names"]):
        for i, name in enumerate(f["body_names"]):
            feature.bodies.item(i).name = name
    return feature


def version_model(d):
    a = audit(d)
    r = d.rootComponent
    solids = []
    for b in list(r.bRepBodies) + [b for o in r.allOccurrences for b in o.bRepBodies]:
        require(b.isSolid, "サーフェスを含む設計は別の設計として保存してください。")
        bb = b.preciseBoundingBox
        solids.append(
            dict(
                volume=b.volume * 1000,
                bbox={
                    k: [x * 10 for x in point.asArray()]
                    for k, point in [("min", bb.minPoint), ("max", bb.maxPoint)]
                },
            )
        )
    a["measure"] = solids
    a["parameters"] = {
        v.name: [v.unit, v.expression, v.value]
        for v in d.allParameters
        if v.unit != "Text"
        and "limit" not in str(safe_attr(v, "role", "")).lower()
        and not str(safe_attr(safe_attr(v, "createdBy"), "objectType", "")).endswith(
            "::AsBuiltJoint"
        )
    }
    return a


def check_version_model(d, expected, generated=False):
    actual = audit(d)

    def structure(a):
        return [
            (x[1], x[2], x[3]) for x in a["history"] if not x[1].endswith("::Snapshot")
        ]

    require(
        structure(actual) == structure(expected)
        and all(
            actual[k] == expected[k] for k in ("components", "sketchCount", "groups")
        ),
        "加工履歴が異なります。別の設計として保存してください。",
    )
    require(
        actual["occ"].keys() == expected["occ"].keys(),
        "コンポーネントの構成が異なります。",
    )
    for k, (n, t) in expected["occ"].items():
        m, u = actual["occ"][k]
        require(
            n == m and max(abs(x - y) for x, y in zip(t, u)) < 0.001,
            "配置が異なります。" + k,
        )
    require(
        len(actual["joints"]) == len(expected["joints"]), "ジョイント数が一致しません。"
    )
    for j, q in zip(actual["joints"], expected["joints"]):
        require(
            all(
                j[k] == q[k]
                for k in (
                    "group",
                    "path",
                    "a",
                    "b",
                    "type",
                    "name",
                    "suppressed",
                    "locked",
                    "health",
                )
            ),
            "ジョイントが異なります。" + j["name"],
        )
        for v, w in zip(j["values"], q["values"], strict=True):
            if not generated:
                require(
                    abs(v["base"] - w["base"]) < 1e-4,
                    "駆動値が異なります。" + j["name"],
                )
            for l, h in zip(v["limits"], w["limits"]):
                require(
                    l is None
                    and h is None
                    or l is not None
                    and h is not None
                    and abs((l - v["base"]) - (h - w["base"])) < 1e-4,
                    "可動範囲が異なります。" + j["name"],
                )
    for name, (unit, _, value) in expected["parameters"].items():
        param = d.allParameters.itemByName(name)
        require(
            param
            and param.unit == unit
            and math.isclose(param.value, value, abs_tol=1e-6),
            "再計算後の寸法が異なります。" + name,
        )
    verify_solids(d, expected["measure"])


def sc_positions(src):
    import zipfile

    with zipfile.ZipFile(src) as z:
        doc = json.loads(z.read("document.json"))
    return {
        x["name"]: x["values"] for x in (doc.get("assembly") or {}).get("joints", [])
    }


def apply_version(d, stage, wanted, mode):
    r = d.rootComponent
    generated = mode == "history"
    old = {}
    new = {}
    if generated and wanted["joints"]:
        require(extract(r, stage), "元の SC の駆動基準を確認できません。")
        old = sc_positions(stage / "embedded.sc")
        new = sc_positions(stage / "source.sc")
    actual = audit(d)
    require(
        actual["components"] == wanted["components"]
        and actual["occ"].keys() == wanted["occ"].keys(),
        "元の部品構成が異なります。",
    )
    require(
        {x[0] for x in actual["params"]} == {x[0] for x in wanted["params"]},
        "変数の追加や削除は別の設計として保存してください。",
    )
    for name, expr, unit in wanted["params"]:
        param = require(d.userParameters.itemByName(name), name)
        require(param.unit == unit, "変数の単位が異なります。")
        if param.expression != expr:
            param.expression = expr
    require(d.computeAll(), "変数を再計算できません。")
    for name, (unit, expr, value) in wanted["parameters"].items():
        param = d.allParameters.itemByName(name)
        if not param or param.unit != unit:
            raise RuntimeError("対応する寸法を確認できません。" + name)
        if param.expression != expr and not math.isclose(
            param.value, value, abs_tol=1e-8
        ):
            param.expression = expr
    require(d.computeAll(), "寸法を再計算できません。")
    require(
        len(wanted["joints"]) == len(actual["joints"]), "ジョイントの数が異なります。"
    )
    for j, prev in zip(wanted["joints"], actual["joints"]):
        require(
            all(prev[k] == j[k] for k in ("group", "path", "type", "a", "b")),
            "ジョイントの参照先が異なります。",
        )
        if j["path"]:
            continue
        target = require(
            getattr(r, j["group"]).itemByName(prev["name"]),
            "ジョイントが見つかりません。",
        )
        if j["name"] != prev["name"]:
            target.name = j["name"]
        vals = j["values"]
        if not vals:
            continue
        aims = [v["base"] for v in vals]
        if generated:
            key = j["name"]
            require(
                key in new and key in old, "SC のジョイントに対応がありません。" + key
            )
            aims = [
                v["base"] + (math.degrees(y - x) if v["prop"] == "rotation" else y - x)
                for v, x, y in zip(prev["values"], old[key], new[key], strict=True)
            ]
        limits = [
            [
                None if limit is None else limit + aim - v["base"]
                for limit in v["limits"]
            ]
            for v, aim in zip(vals, aims)
        ]
        if not generated and vals == prev["values"]:
            continue
        existing = motion_info(target)[1]
        if any(
            x != y and (x is None or y is None or abs(x - y) > 1e-6)
            for value, pair in zip(existing, limits)
            for x, y in zip(value["limits"], pair)
        ):
            set_limits(target, limits)
        for v, aim in zip(vals, aims):
            setattr(target.jointMotion, v["prop"] + "Value", aim / v["factor"])
    if d.snapshots.hasPendingSnapshot:
        d.snapshots.add()
    require(d.computeAll(), "ジョイントの再計算に失敗しました。")
    check_version_model(d, wanted, generated)


def version_file(app, scope, t):
    require(
        app.data.activeHub.id == scope["hub"],
        "対象のハブに切り替えてから保存してください。",
    )
    parent = remote_folder(app, scope)
    file = next((x for x in parent.dataFiles if x.id == t["lineage"]), None)
    if not file and hasattr(parent.dataFiles, "itemById"):
        file = exact_head(app, parent, t["version"])
    require(file and file.id == t["lineage"], "保存先が移動しました。")
    require(
        file.versionId == file.latestVersion.versionId == t["version"]
        and file.versionNumber == t["revision"]
        and file.name == t["name"]
        and file.fileExtension.lower() == "f3d",
        "クラウドに変更があります。最新版を受け取ってください。",
    )
    require(file.isComplete, "Fusion が対象の版を処理中です。")
    if file.isInUse:
        owners = list(file.inUseBy)
        only_self = bool(owners) and all(
            u.userId == app.currentUser.userId for u in owners
        )
        require(only_self, "他のユーザーが編集中か、編集者を確認できません。")
    require(
        not file.isReadOnly,
        "読み取り専用です。Fusion で編集権限と使用中のファイルを確認してください。",
    )
    return file


def original_record(d):
    import base64, zlib

    attr = require(
        d.rootComponent.attributes.itemByName("SolidCraftLink", "OriginalHistory"),
        "独立版の元履歴がありません。",
    )
    return attr.value, json.loads(zlib.decompress(base64.b64decode(attr.value)))


def independent_record(d, stage):
    packed, meta = original_record(d)
    require(
        not d.parentDocument.documentReferences.count, "独立版に外部参照があります。"
    )
    # Verify actual Fusion parameters as well as the embedded SC and metadata.
    doc = d.parentDocument
    measured = native_parameters(
        d,
        meta["mapping"],
        meta.get("local", {}),
        False,
        revision=doc.dataFile.versionId if doc.isSaved else None,
    )
    if doc.isSaved:
        dump(
            stage / "cloud-values.json",
            dict(version=doc.dataFile.versionId, values=measured),
        )
    else:
        dump(stage / "archive-values.json", measured)
    state = full_record(d, stage, "reopened")
    state["original"] = packed
    return state


def compare_independent(d, stage, expected):
    actual = independent_record(d, stage)

    def equal(a, b):
        if isinstance(a, dict):
            return (
                isinstance(b, dict)
                and a.keys() == b.keys()
                and all(equal(v, b[k]) for k, v in a.items())
            )
        if isinstance(a, list):
            return (
                isinstance(b, list)
                and len(a) == len(b)
                and all(equal(x, y) for x, y in zip(a, b))
            )
        if isinstance(a, float):
            return isinstance(b, (float, int)) and math.isclose(
                a, b, abs_tol=1e-5, rel_tol=1e-7
            )
        return a == b

    for key in expected:
        require(equal(expected[key], actual[key]), "独立版の照合に失敗しました。" + key)
    return actual


def apply_independent(d, stage, wanted, target):
    import hashlib, base64, zlib

    root = d.rootComponent
    require(
        not target.get("origin")
        and extract(root, stage)
        and hashlib.sha256((stage / "embedded.sc").read_bytes()).hexdigest()
        == target.get("priorSHA256"),
        "前回保存した作業コピーと一致しません。",
    )
    packed, old = original_record(d)
    new = json.loads(zlib.decompress(base64.b64decode(wanted["original"])))
    previous = old.pop("local", {})
    current = new.pop("local", {})
    require(
        old == new,
        "独立版の新版保存では部品寸法を変更できます。組立姿勢や床板を変更した場合は別名保存してください。",
    )
    changes = {}
    for name in set(previous) | set(current):
        x = previous.get(name, current.get(name))
        y = current.get(name, x)
        require(
            {k: v for k, v in x.items() if k != "target"}
            == {k: v for k, v in y.items() if k != "target"},
            "部品寸法の対応が異なります。",
        )
        initial = x["target"] if name in previous else x["base"]
        goal = y["target"] if name in current else y["base"]
        if goal != initial:
            changes[name] = dict(y, base=initial, target=goal)
    native_parameters(d, old["mapping"], changes, True, revision=target["version"])
    native_parameters(d, old["mapping"], changes, False, revision=target["version"])
    require(
        root.attributes.add("SolidCraftLink", "OriginalHistory", wanted["original"]),
        "元履歴を保存できません。",
    )
    compare_independent(d, stage, wanted)


def verify_received_assembly(app, stage, p):
    """Check the exported receipt in an unsaved document. No cloud operation."""
    import hashlib

    archive = stage / "received.f3d"
    require(
        hashlib.sha256(archive.read_bytes()).hexdigest() == p["archiveSHA256"],
        "照合用の F3D が変更されました。",
    )
    expected = json.loads((stage / "receipt-proof.json").read_text(encoding="utf8"))
    doc = load_archive(app, archive)
    try:
        d = design(doc)
        require(
            not doc.documentReferences.count
            and extract(d.rootComponent, stage)
            and hashlib.sha256((stage / "embedded.sc").read_bytes()).hexdigest()
            == p["sourceSHA256"],
            "再読込した SC が異なります。",
        )
        actual = compare_independent(d, stage, expected)
        return dict(
            stats=actual["stats"],
            references=actual["refs"],
            values=json.loads(
                (stage / "archive-values.json").read_text(encoding="utf8")
            ),
        )
    finally:
        doc.close(False)


def rehearse_independent(app, stage, p):
    """Apply the new dimensions to an unsaved copy, export it and open it again."""
    import hashlib

    for name in ["old.f3d", "verified.f3d", "source.sc"]:
        path = stage / name
        require(
            path.is_file()
            and hashlib.sha256(path.read_bytes()).hexdigest() == p["sha"][name],
            "試験対象が変更されています。",
        )
    doc = load_archive(app, stage / "verified.f3d")
    try:
        require(not doc.isSaved, "未保存の比較用文書が必要です。")
        d = design(doc)
        require(
            extract(d.rootComponent, stage)
            and (stage / "embedded.sc").read_bytes()
            == (stage / "source.sc").read_bytes(),
            "比較対象の SC が異なります。",
        )
        wanted = independent_record(d, stage)
        dump(stage / "wanted.json", wanted)
    finally:
        doc.close(False)
    doc = load_archive(app, stage / "old.f3d")
    try:
        require(
            not doc.isSaved and not doc.documentReferences.count,
            "未保存の独立版が必要です。",
        )
        d = design(doc)
        apply_independent(d, stage, wanted, dict(version=None, priorSHA256=p["prior"]))
        root = d.rootComponent
        for attr in list(root.attributes.itemsByGroup("SolidCraftLink")):
            if attr.name == "meta" or attr.name.isdigit():
                attr.deleteMe()
        embed(root, stage / "source.sc")
        export(d, stage / "rehearsal.f3d", True)
    finally:
        doc.close(False)
    doc = load_archive(app, stage / "rehearsal.f3d")
    try:
        d = design(doc)
        compare_independent(d, stage, wanted)
        require(
            extract(d.rootComponent, stage)
            and (stage / "embedded.sc").read_bytes()
            == (stage / "source.sc").read_bytes(),
            "新版の SC が異なります。",
        )
        return stats(d)
    finally:
        doc.close(False)


def save_version(app, stage, p):
    import hashlib

    scope = p["scope"]
    t = p["target"]
    mode = p["mode"]
    src = stage / "source.sc"
    require(
        hashlib.sha256(src.read_bytes()).hexdigest() == p["sha"],
        "保存対象の SC が変わりました。",
    )
    require(not (stage / "submitted.json").exists(), "保存済みの可能性があります。")
    file = version_file(app, scope, t)
    prior = list(app.documents)
    require(
        not any(
            doc.isSaved and doc.dataFile and doc.dataFile.id == file.id for doc in prior
        ),
        "Fusion で対象を閉じてから保存してください。",
    )
    linked = mode == "linked"
    require(linked == file.hasChildReferences, "外部参照の有無が一致しません。")
    if not linked:
        probe_path = stage / "verified.f3d"
        require(
            hashlib.sha256(probe_path.read_bytes()).hexdigest() == p["designSHA256"],
            "比較用 F3D が変わりました。",
        )
        probe = load_archive(app, probe_path)
        try:
            compare = design(probe)
            require(
                not probe.documentReferences.count
                and extract(compare.rootComponent, stage)
                and (stage / "embedded.sc").read_bytes() == src.read_bytes(),
                "比較用 F3D と SC が一致しません。",
            )
            wanted = (
                independent_record(compare, stage)
                if mode == "archive"
                else version_model(compare)
            )
        finally:
            probe.close(False)
    previous = app.activeDocument
    doc = require(app.documents.open(file, True), "クラウドの設計を開けません。")
    owned = doc not in prior and not doc.isModified
    delayed = False
    try:
        require(
            owned
            and doc == app.activeDocument
            and doc.isSaved
            and not doc.isModified
            and doc.dataFile.versionId == t["version"]
            and not getattr(doc, "isReadOnly", False),
            "編集中または読み取り専用です。",
        )
        d = design(doc)
        r = d.rootComponent
        if linked:
            apply_linked_version(doc, d, stage)
        else:
            require(not doc.documentReferences.count, "外部参照があります。")
            if mode == "archive":
                apply_independent(d, stage, wanted, t)
            else:
                apply_version(d, stage, wanted, mode)
        for attr in list(r.attributes.itemsByGroup("SolidCraftLink")):
            if attr.name == "meta" or attr.name.isdigit():
                attr.deleteMe()
        embed(r, src)
        require(
            r.attributes.add("SolidCraftVersion", "commit", stage.name),
            "送信識別子を保存できません。",
        )
        require(
            extract(r, stage)
            and (stage / "embedded.sc").read_bytes() == src.read_bytes(),
            "保存前の SC 照合に失敗しました。",
        )
        record = dict(stats=stats(d), linked=linked)
        if mode == "archive":
            record["independent"] = wanted
        elif not linked:
            record["model"] = version_model(d)
        else:
            record["refs"] = version_refs(doc)
            record["audit"] = unique_context(d)[0]
        dump(stage / "proof.json", record)
        version_file(app, scope, t)
        require(
            doc == app.activeDocument
            and doc.isModified
            and doc.dataFile.versionId == t["version"]
            and not app.isOffLine
            and app.userInterface.activeCommand in ("SelectCommand", ""),
            "保存直前に設計の状態が変わりました。",
        )
        dump(stage / "submitted.json", dict(target=t))
        require(
            doc.save("SolidCraft " + stage.name),
            "新版の保存を確認できません。再送は保留しました。",
        )
        # Fusion may only start uploading after the custom event returns.
        globals()["walk_cache"][("version", stage.name)] = (doc, previous)
        delayed = True
        dump(
            stage / "accepted.json",
            dict(modified=doc.isModified, revision=doc.dataFile.versionNumber),
        )
        return dict(accepted=True)
    finally:
        if not delayed and owned and doc.isValid and doc == app.activeDocument:
            doc.close(False)
            if previous and previous.isValid and previous in list(app.documents):
                previous.activate()


def saved_document_status(app, stage, p, parent):
    record = json.loads((stage / "submitted.json").read_text(encoding="utf8"))
    t = record["target"]
    current = next(
        (x for x in parent.dataFiles if x.id == t["lineage"]), None
    ) or exact_head(app, parent, t["version"])
    require(current and current.id == t["lineage"], "設計が移動しました。")
    state = remote_entry(current)
    key = ("version", stage.name)
    captured = globals()["walk_cache"].get(key)
    if captured:
        doc, previous = captured
        if doc.isValid and doc in list(app.documents):
            require(doc.dataFile.id == t["lineage"], "保存対象が変わりました。")
            state["modified"] = doc.isModified
            state["revisionInFusion"] = doc.dataFile.versionNumber
            state["activeJobs"] = app.hasActiveJobs
            dump(stage / "progress.json", state)
            if doc.isModified or app.hasActiveJobs:
                return dict(waiting=True)
            require(
                doc == app.activeDocument
                and design(doc)
                .rootComponent.attributes.itemByName("SolidCraftVersion", "commit")
                .value
                == stage.name,
                "対象の状態が変わりました。",
            )
            doc.close(False)
            if previous and previous.isValid and previous in list(app.documents):
                previous.activate()
        globals()["walk_cache"].pop(key, None)
    return state


def check_commit(base, doc, d, result, commit):
    attr = d.rootComponent.attributes.itemByName("SolidCraftVersion", "commit")
    require(attr and attr.value == commit, "保存した版の識別子が異なります。")
    proof = json.loads(
        (base / "projects" / pick_id(commit) / "proof.json").read_text(encoding="utf8")
    )
    require(
        result["stats"] == proof["stats"] and result["linked"] == proof["linked"],
        "保存後の設計構成が異なります。",
    )
    if proof["linked"]:
        require(version_refs(doc) == proof["refs"], "保存後の外部参照が異なります。")
        check_linked_version(d, proof["audit"])
    elif "independent" in proof:
        compare_independent(
            d, base / "projects" / pick_id(commit), proof["independent"]
        )
    else:
        check_version_model(d, proof["model"])
    result.update(commit=commit)


def version_refs(doc):
    return sorted(ref.dataFile.versionId for ref in doc.documentReferences)


def check_linked_version(d, expected):
    actual, _ = unique_context(d)
    require(
        all(
            actual[k] == expected[k]
            for k in ("history", "groups", "stats", "components", "sketchCount")
        ),
        "再読込後に構成が変わりました。",
    )
    require(actual["occ"].keys() == expected["occ"].keys(), "部品の一覧が異なります。")
    for name, (n, t) in expected["occ"].items():
        m, u = actual["occ"][name]
        require(
            n == m and max(abs(x - y) for x, y in zip(t, u)) < 1e-4,
            "再読込後の配置が異なります。" + name,
        )
    for j, q in zip(actual["joints"], expected["joints"], strict=True):
        require(
            all(
                j[k] == q[k]
                for k in ("name", "a", "b", "type", "health", "locked", "suppressed")
            ),
            "拘束の状態が異なります。",
        )
        for x, y in zip(j["values"], q["values"], strict=True):
            require(abs(x["base"] - y["base"]) < 1e-5, "再読込後の駆動値が異なります。")


def apply_linked_version(doc, d, stage):
    record = json.loads((stage / "assembly.json").read_text(encoding="utf8"))
    job = record["job"]
    require(
        not job.get("local") and version_refs(doc) == record["references"],
        "外部参照の変更は別設計として保存してください。",
    )
    r = d.rootComponent
    require(
        stats(d)["occurrences"] == record["stats"]["occurrences"]
        and r.bRepBodies.item(0).name == "yuka",
        "受け取り時の構成と異なります。",
    )
    before, _ = unique_context(d)
    dimensions = {item["name"]: item for item in record["dimensions"]}
    previous = record.get("previous") or {}
    for name in set(job["dimensions"]) | set(previous.get("dimensions", {})):
        src = dimensions[name]
        param = require(d.allParameters.itemByName(name), "寸法がありません。" + name)
        require(
            param.unit == src["unit"]
            and param.role == src["role"]
            and param.createdBy.objectType == src["type"]
            and param.createdBy.timelineObject.index == src["index"]
            and abs(
                param.value - previous.get("dimensions", {}).get(name, src["value"])
            )
            < 1e-7,
            "元の寸法が異なります。" + name,
        )
        param.value = job["dimensions"].get(name, src["value"])
    thick = r.features.extrudeFeatures.item(0).extentOne.distance
    require(thick.name == "d102", "床板を特定できません。")
    thick.value = -job["values"]["DeckThickness"] / 10
    cover_joint(r).offset.value = job["offset"] / 10
    if previous.get("holes"):
        require(
            previous["holes"] == job["holes"]
            and all(
                job["values"][k] == previous["values"][k]
                for k in ("SweepDiameter", "SweepLength", "PitchRadius")
            ),
            "追加済みのスイープまたはパターンを変更する場合は別設計として保存してください。",
        )
    elif job["holes"]:
        require(
            not r.features.sweepFeatures.itemByName("SC_Sweep"),
            "同じスイープがあります。",
        )
        cut_pattern(r, dict(job["values"], PatternCount=job["holes"]))
    require(d.computeAll(), "アセンブリの再計算に失敗しました。")
    for index in set(job["slides"]) | set(previous.get("slides", {})):
        src = record["joints"][int(index)]
        matches = [
            j
            for j in r.allJoints
            if endpoint(j, "occurrenceOne") == src["b"]
            and endpoint(j, "occurrenceTwo") == src["a"]
            and j.name == src["name"]
        ]
        require(
            len(matches) == 1
            and matches[0].assemblyContext
            and src["type"] == "slider",
            "参照ジョイントの対応が異なります。",
        )
        matches[0].jointMotion.slideValue = (
            src["values"][0]["base"] + job["slides"].get(index, 0)
        ) / 10
    if d.snapshots.hasPendingSnapshot:
        d.snapshots.add()
    require(
        d.computeAll() and version_refs(doc) == record["references"],
        "外部参照が変わりました。",
    )
    after, _ = unique_context(d)
    require(
        after["history"][: len(before["history"])] == before["history"]
        and after["groups"] == before["groups"]
        and after["stats"]["bodies"] == record["stats"]["bodies"],
        "元の履歴または構成が変わりました。",
    )
    require(after["occ"].keys() == job["poses"].keys(), "配置数が異なります。")
    for key, t in job["poses"].items():
        require(
            max(abs(x - y) for x, y in zip(t, after["occ"][key][1])) < 1e-4,
            "アセンブリの配置が一致しません。" + key,
        )
    require(
        math.isclose(r.bRepBodies.item(0).volume * 1000, job["volume"], rel_tol=1e-4),
        "床板形状が一致しません。",
    )


def version_hub(app, base, p):
    import os

    owner = os.environ.get("SOLIDCRAFT_LINK_SESSION", "")
    require(
        owner and p.get("owner") == owner,
        "別のハブへの新版保存には、作業中の Fusion を閉じてください。",
    )
    require(
        not app.hasActiveJobs
        and not any(doc.isSaved or doc.isModified for doc in app.documents),
        "Fusion に作業中の文書があります。ハブを変更できません。",
    )
    data = app.data
    require(data.activeHub.id == p["fromHub"], "アクティブなハブが変わりました。")
    target = require(data.dataHubs.itemById(p["toHub"]), "ハブが見つかりません。")
    data.activeHub = target
    require(data.activeHub.id == target.id, "ハブを切り替えられません。")
    return True
