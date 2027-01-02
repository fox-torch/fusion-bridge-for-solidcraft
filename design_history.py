"""Local snapshots, comparison, and read-only catalogue matching."""

from datetime import datetime
import math
import json
from pathlib import Path
import re
import shutil
import time
import zipfile

from auto_export import digest
from library import safe
from link import read
from solid import check


def clean(name):
    return re.sub(r" SC-[a-f0-9]{12}(?= v\d+|\.sc|（|$)", "", name)


def family(version):
    # Only for display and conflict warnings. Writes always require an exact version ID.
    return re.sub(r"\?version=\d+$", "", version or "")


def checkpoint(f, path, key, rec):
    if not f or not rec.get("last") or key == rec.get("last"):
        return
    archive = f / "saved-sc"
    archive.mkdir(mode=0o700, exist_ok=True)
    check(archive.resolve() == archive, "履歴の保存先を確認してください。")
    temp = archive / ".saving"
    try:
        shutil.copyfile(path, temp)
        check(digest(path) == digest(temp), "保存中にファイルが変わりました。")
        dest = archive / f"{time.time_ns()}-{digest(temp)}.sc"
        temp.replace(dest)
        # Bound automatic snapshots only. Model, builds and cloud receipts are separate.
        for expired in sorted(archive.glob("[0-9]*-*.sc"))[:-30]:
            expired.unlink()
    finally:
        temp.unlink(missing_ok=True)


def history(f, rec):
    if not f:
        return []
    result = []
    link = rec.get("cloud", {})

    def add(p, title, sha=None):
        if p.is_file() and p.resolve() == p:
            result.append((title, p, sha))

    def dt(t):
        return datetime.fromtimestamp(t).strftime("%m/%d %H:%M:%S")

    if link.get("snapshot"):
        add(
            Path(link["snapshot"]),
            f"照合済み  v{link.get('revision', 1)}",
            link.get("sha"),
        )
    from link import PROJECTS

    info = read(f / "fusion.json")
    ver = link.get("head") or link.get("source") or info.get("version")
    if ver and (not info.get("branch") or link.get("head") or link.get("source")):
        sources = []
        for marker in PROJECTS.glob("*/receipt.json"):
            entry = read(marker)
            if not entry.get("version") or family(entry["version"]) != family(ver):
                continue
            if not (marker.parent / "remote.json").is_file():
                continue
            remote = read(marker.parent / "remote.json")
            if (
                remote.get("verified")
                and remote.get("version") == entry["version"]
                and remote.get("revision") != link.get("revision")
            ):
                sources.append(
                    (
                        remote["revision"],
                        marker.parent / "embedded.sc",
                        entry["sourceSHA256"],
                    )
                )
        for rev, file, sha in sorted(sources, reverse=True):
            add(file, f"クラウド v{rev}  ·  照合済みの控え", sha)
    for s in sorted((f / "saved-sc").glob("*.sc"), reverse=True):
        add(s, dt(s.stat().st_mtime) + "   ローカル", s.stem.split("-")[-1])
    for s in sorted(
        f.glob("*/source.sc"), key=lambda p: p.stat().st_mtime, reverse=True
    )[:30]:
        if (s.parent / "verified.json").exists() and str(s) != link.get("snapshot"):
            add(s, dt(s.stat().st_mtime) + "   変換時")
    add(f / "model.sc", "最初の作業データ")
    return result


def check_entry(entry):
    _, path, sha = entry
    check(not sha or digest(path) == sha, "履歴の検証に失敗しました。")
    return path


def document(path):
    with zipfile.ZipFile(path) as z:
        return json.loads(z.read("document.json"))


def number(v):
    return f"{v:.6g}" if isinstance(v, float) else str(v)


def joints(model, labels=None):
    result = {}
    for j in model.get("assembly", {}).get("joints", []):
        title = (labels or {}).get(j["id"]) or j.get("name") or str(j["id"])
        for i, v in enumerate(j.get("values", [])):
            angle = (
                j["kind"] in ("revolute", "ball")
                or (j["kind"] == "cylindrical" and i == 0)
                or (j["kind"] == "pin_slot" and i == 1)
            )
            unit = "°" if angle else " mm"
            result[(j["id"], i)] = (
                title,
                number(math.degrees(v) if angle else v) + unit,
            )
        if "offset" in j:
            result[(j["id"], "offset")] = (
                title + " オフセット",
                number(j["offset"]) + " mm",
            )
        if "limits" in j:
            result[(j["id"], "limits")] = (title + " 可動範囲", str(j["limits"]))
    return result


def compare(old, now, *, labels=None, joint_names=None):
    lines = []

    def compare_keys(a, b):
        for key in dict.fromkeys([*a, *b]):
            if a.get(key) != b.get(key):
                name = (b.get(key) or a[key])[0]
                lines.append(
                    f"{name}　{a.get(key, ('', 'なし'))[1]} → {b.get(key, ('', '削除'))[1]}"
                )

    def params(d):
        return {
            p["name"]: ((labels or {}).get(p["name"], p["name"]), p["expr"])
            for p in d.get("params", [])
        }

    compare_keys(params(old), params(now))
    compare_keys(joints(old, joint_names), joints(now, joint_names))
    for group, caption in [
        ("features", "加工"),
        ("occurrences", "配置"),
        ("joints", "ジョイント"),
    ]:

        def by_id(d, group=group):
            rows = (d.get("assembly", {}) if group == "joints" else d).get(group, [])
            # SolidCraft 0.76 writes a face-picking hint when reopening old designs.
            # It is not a cut or dimension change. Retain it for the actual export checks.
            return {
                item.get("id", i): {
                    k: v for k, v in item.items() if k != "exact_box_pick"
                }
                for i, item in enumerate(rows)
            }

        a, b = by_id(old), by_id(now)
        delta = [k for k in a.keys() & b.keys() if a[k] != b[k]]
        if a != b:
            lines.append(
                f"{caption}　変更 {len(delta)}　追加 {len(b.keys() - a.keys())}　削除 {len(a.keys() - b.keys())}"
            )
        if group == "features":
            for k in sorted(delta, key=str):
                x, y = a[k], b[k]
                fields = []
                for prop in x.keys() & y.keys():
                    if (
                        x[prop] != y[prop]
                        and isinstance(x[prop], (float, int, str))
                        and len(str(x[prop])) < 40
                    ):
                        if prop == "suppressed":
                            fields.append("抑制" if y[prop] else "抑制を解除")
                        else:
                            fields.append(
                                f"{prop} {number(x[prop])} → {number(y[prop])}"
                            )
                lines.append(
                    (y.get("name") or str(k))
                    + "　"
                    + (", ".join(fields) or "形状・定義の変更")
                )
    return lines or ["比較対象の寸法・加工・配置・ジョイントに差分なし"]


def references(f):
    if not f:
        return []
    if (f / "ref.json").is_file():
        return read(f / "ref.json").get("children", [])
    for name in ("links.json", "references.json"):
        if (f / name).is_file():
            result = []
            for item in read(f / name):
                if isinstance(item, dict) and item.get("version") and item.get("name"):
                    version = item["version"]
                    number = re.search(r"[?&]version=(\d+)", version)
                    result.append(
                        (item["name"], int(number[1]) if number else "?", version)
                    )
            return result
    return []


def baseline(f, rec):
    if not f:
        return
    link = rec.get("cloud", {})
    if link.get("snapshot"):
        item = (
            f"照合済み  v{link.get('revision', 1)}",
            Path(link["snapshot"]),
            link.get("sha"),
        )
    else:
        item = ("取り込み時", f / "model.sc", None)
    if item[1].is_file() and item[1].resolve() == item[1]:
        return item


def assembly_joint_names(f):
    if not f or not all(
        (f / name).is_file() for name in ("mapping.json", "cloud-audit.json")
    ):
        return {}
    mapping = read(f / "mapping.json").get("mapping", {})
    original = read(f / "cloud-audit.json").get("joints", [])
    labels = {}
    for key, index in mapping.items():
        if (
            not str(key).isdigit()
            or not isinstance(index, int)
            or not 0 <= index < len(original)
        ):
            continue
        joint = original[index]
        # Repeated wheels can have identically named joints and leaf parts.
        left = (joint.get("a") or "").split("+")
        right = (joint.get("b") or "").split("+")
        shared = []
        for a, b in zip(left, right):
            if a != b:
                break
            shared.append(a)
        title = joint.get("name")
        group = " / ".join(shared) or right[-1] or left[-1]
        if group and title:
            labels[int(key)] = f"{group} / {title}"
    return labels


def dimension_labels(f):
    if not f or not (f / "live.json").is_file():
        return {}
    result = {}
    for key, item in read(f / "live.json").get("parameters", {}).items():
        role = {
            "Radius": "半径",
            "Diameter": "直径",
            "Distance": "距離",
            "Angle": "角度",
        }.get(item.get("role"))
        parts = [item.get("label"), item.get("feature"), role]
        title = " / ".join(str(x) for x in parts if x)
        if title:
            result[key] = f"{title}（{key}）"
    return result


def current_warnings(info, features):
    notes = list(map(str, info.get("warnings", [])[:5]))
    if not info.get("four"):
        return notes
    # Legacy projects stored suppression at import time. Read the current SC.
    notes = [
        line
        for line in notes
        if not line.startswith(
            ("テスト用のスイープと円形パターン", "床板にテスト用スイープと円形パターン")
        )
    ]
    names = {"SC_Sweep": "スイープ", "SC_Circular": "円形パターン"}
    states = []
    for x in features:
        if x.get("name") in names:
            state = "抑制中" if x.get("suppressed") else "有効"
            states.append(names[x["name"]] + " " + state)
    if states:
        notes.insert(0, "床板の追加加工（元設計にはありません）　" + "　".join(states))
    return notes


def assembly_counts(stats):
    joints = stats.get("joints", 0) + stats.get("asBuilt", 0)
    return f"F3D　履歴 {stats.get('timeline', '—')}　配置 {stats.get('occurrences', '—')}　ジョイント {joints}　外部参照 0"


def summary(path, f, rec, other=None):
    now = document(path)
    info = read(f / "fusion.json") if f else {}
    features = now.get("features", [])
    base = sum(r.get("type") in ("import", "mesh_import") for r in features)
    n = len(now.get("assembly", {}).get("joints", []))
    ref = references(f)
    count = len(ref) or info.get("linked") or 0
    if count is True:
        count = "あり"
    connection = f"ジョイント {n}"
    if f and info.get("inAssembly") and (f / "mapping.json").is_file():
        mapping = read(f / "mapping.json")
        ids = {str(j["id"]) for j in now.get("assembly", {}).get("joints", [])}
        mapped = set(mapping["mapping"])
        total = len(mapped) + len(mapping["missing"])
        connection = f"元のジョイント {len(mapped & ids)} / {total}　剛性グループ {mapping.get('groups', 0)}"
    lines = [
        f"SC 加工 {len(features) - base}　取込形状 {base}　{connection}　外部参照 {count}"
    ]
    timeline = info.get("timeline", {})
    if timeline.get("total"):
        source = "Fusion 履歴" if timeline["audited"] else "F3D 変換記録"
        status = "再計算済み" if timeline["replayed"] else "一部未検証"
        lines.append(
            f"受取時の{source}とSC加工の対応　{timeline['matched']} / {timeline['total']} 件　{status}"
        )
        if timeline.get("profiles"):
            lines.append(
                f"輪郭の対応は {timeline['profiles']} 件未確認です。編集後の形状を確認してください。"
            )
    if f and info.get("inAssembly"):
        coverage = info["inAssembly"]
        lines.append(
            f"加工・スケッチ・作業平面 {coverage['confirmed']} / {coverage['total']} 件に対応先があります。"
        )
        if coverage.get("childHistory"):
            lines.append(
                f"参照部品の履歴 {coverage['childHistory']} 件。加工等の対応 {coverage['childConfirmed']} / {coverage['childTotal']} 件を含みます。"
            )
        if coverage.get("relations"):
            lines.append(f"SolidCraft で再計算した幾何拘束 {coverage['relations']} 件")
    elif info.get("geometryMode") == "solid":
        stats = info.get("stats", {})
        lines.append(
            f"受取時に精密形状 {stats.get('bodies', 0)} ボディを照合。Fusion 履歴 {stats.get('timeline', 0)} 件は原本側に保持します。"
        )
    if any(feature.get("type") == "mesh_import" for feature in features):
        bodies = sum(
            len(item.get("meshes", []))
            for item in features
            if item.get("type") == "mesh_import"
        )
        lines.append(f"メッシュ {bodies} ボディ（軽量表示）")
    if count and (
        rec.get("cloud", {}).get("head")
        or (rec.get("label") == "独立版" and rec.get("detached"))
    ):
        lines[0] = lines[0].split("外部参照")[0] + "外部参照 0"
        lines.append(f"独立版の保存先です。元の参照 {count} 件は記録のみです。")
    elif info.get("linkedTimeline"):
        lines.append(
            "「Fusion で開く」で受取時の参照版を使います。単体 F3D に外部リンクは残りません。"
        )
    elif rec.get("detached") and count:
        lines.append("作業コピーです。別名保存で外部参照を独立化します。")
    elif (
        count
        and info.get("assembly")
        and not info.get("four")
        and not info.get("native")
    ):
        lines.append("参照情報は記録のみです。単独 F3D への書き戻しはできません。")
    elif count:
        lines.append("新版では参照を維持。参照先自体の変更は送信停止。別設計は独立化。")
    proof = {}
    if f and info.get("four") and (f / "whole-latest.json").is_file():
        candidate = read(f / "whole-latest.json")
        if (
            candidate.get("recheckedShapes")
            and candidate.get("references") == 0
            and candidate.get("stats")
            and candidate.get("sourceSHA256") == digest(path)
        ):
            proof = candidate
    if proof:
        lines[0] = (
            lines[0]
            .split("　外部参照")[0]
            .replace("ジョイント ", "ジョイント（固定含む） ")
            if rec.get("detached")
            else lines[0]
        )
        lines.append(assembly_counts(proof["stats"]))
    elif info.get("localBaseOnly"):
        lines.append("形状のみ。クラウド送信不可")
    elif info.get("linked") and not info.get("four"):
        lines.append("外部参照付きのため送信対象外")
    else:
        lines.append("履歴の変換可否は F3D 作成・再読込時に照合します。")
    if other is None and f:
        other = baseline(f, rec)
        if not other:
            lines.append("比較元の SC がありません。比較する版を選択してください。")
    if other:
        link = rec.get("cloud", {})
        current = "作業中の SC"
        if (
            proof
            and link.get("sha") == proof["sourceSHA256"]
            and link.get("revision")
            and other[2] != link["sha"]
        ):
            current = f"照合済み  v{link['revision']}（現在の SC）"
        lines += ["", other[0] + " → " + current]
        lines += compare(
            document(check_entry(other)),
            now,
            labels=dimension_labels(f),
            joint_names=assembly_joint_names(f) if info.get("four") else None,
        )
    notes = current_warnings(info, features)
    if notes:
        lines += ["", *notes]
    return lines


def restore(path, f, entry):
    # Restore to a new file only. The open document and every previous version survive.
    import auto_export

    check(path.parent.resolve() == path.parent, "保存場所が変わりました。")
    return auto_export.duplicate(
        path.with_name(safe(clean(path.stem)) + ".sc"),
        f,
        source=check_entry(entry),
        restored=True,
    )


def open_sc(path):
    import subprocess
    from live_sync import validated

    validated(path)
    check(path.suffix.lower() == ".sc", "SC ファイルを選択してください。")
    launcher = Path.home() / ".local/bin/solidcraft-launch.sh"
    program = [str(launcher)] if launcher.is_file() else ["xdg-open"]
    subprocess.Popen(
        ["systemd-run", "--user", "--collect", "--quiet", *program, str(path)],
        start_new_session=True,
    )


def geometry(previous, working):
    from part_edit import shape

    before = shape(check_entry(previous))
    after = shape(working)

    def describe(rows):
        extents = [
            max(b["bbox"]["max"][i] for b in rows)
            - min(b["bbox"]["min"][i] for b in rows)
            for i in range(3)
        ]
        return (
            f"{len(rows)} ボディ　{sum(b['volume'] for b in rows):,.3f} mm³\n"
            + " × ".join(f"{x:.3f}" for x in extents)
            + " mm"
        )

    return f"{previous[0]}\n{describe(before)}\n\n作業中の SC\n{describe(after)}\n\n体積と外形寸法の比較です。形状の完全一致を保証するものではありません。"
