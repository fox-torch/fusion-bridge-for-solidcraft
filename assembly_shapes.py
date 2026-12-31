"""Replace only individually identified mesh imports whose shape survives a full solve."""

import hashlib
import math
from collections import defaultdict

from assembly import audit_at, document, match
from link import read
from operation_frames import asset
from solid import check, measures
from assembly_timeline import pack, near


def definitions(f, model_path, model):
    """Use a hash-checked, revision-specific assembly cache when a definition has no frame."""
    if not (f / "local-cache.json").is_file():
        return {}
    from link import PROJECTS
    from auto_export import digest
    import re

    rev = read(f / "fusion.json").get("version")
    for item in read(f / "local-cache.json"):
        if not rev or item.get("version") != rev or item.get("dimensions"):
            continue
        keys = [item["project"], item["build"]]
        if not all(re.fullmatch("[a-f0-9]{32}", k) for k in keys):
            continue
        base = PROJECTS.joinpath(*keys)
        filename = base / "wheel.json"
        if (
            not filename.is_file()
            or digest(filename) != item["files"].get("wheel.json")
            or read(base.parent / "ref.json") != read(f / "ref.json")
        ):
            continue
        cache = read(filename)
        ids = match(
            model_path, audit_at(f), read(f / "mapping.json").get("wrapper", False)
        )[0]
        if cache["tree"].keys() != ids.keys():
            continue
        occ = {x["id"]: x["component"] for x in model["occurrences"]}
        owners = defaultdict(set)
        for path, oid in ids.items():
            owners[occ[oid]].add(cache["tree"][path])
        parts = {
            key: (base / "parts" / f"{i:04d}.step", row["bodies"])
            for i, (key, row) in enumerate(cache["parts"].items())
        }
        return {
            cid: parts[next(iter(keys))]
            for cid, keys in owners.items()
            if len(keys) == 1
        }
    return {}


def convert(f, data, src, work, baseline, progress, observe):
    frames = read(asset(data, "frames.json"))
    model = document(src)
    sources = definitions(f, src, model)
    by_id = {}
    for op in data["operations"]:
        frame = frames.get(str(op["index"]), {})
        if op["type"] != "BaseFeature" or op.get("suppressed") or frame.get("error"):
            continue
        steps = [r for r in frame.get("steps", []) if r["slot"] == 0]
        if len(steps) == 1:
            for ref in op.get("imports", []):
                if ref["mesh"]:
                    by_id[ref["feature"]] = steps[0]
    proposed = {}
    names = {}
    for ft in model["features"]:
        if ft["type"] != "mesh_import" or ft.get("suppressed"):
            continue
        observe()
        cid = ft.get("component", 0)
        step = by_id.get(ft["id"])
        path, rows = sources.get(cid, (None, []))
        if step:
            path = asset(data, step["file"])
            bodies = step["bodies"]
            volumes = step.get("volumes")
        elif rows and path.is_file() and not path.is_symlink():
            bodies = [r[0] for r in rows]
            volumes = None
        else:
            continue
        if rows and bodies == [r[0] for r in rows]:
            volumes = [r[1] for r in rows]
        if (
            not volumes
            or len(volumes) != len(bodies)
            or ft["body_names"] != [f"{v} [{cid}.{i}]" for i, v in enumerate(bodies)]
        ):
            continue
        proposed[ft["id"]] = path
        for name, vol in zip(ft["body_names"], volumes, strict=True):
            check(name not in names, "重複する取込形状があります。")
            names[name] = (ft["id"], vol)
    if not proposed:
        return src, []

    def build(accepted, dest):
        doc = document(src)
        blobs = {}
        for ft in doc["features"]:
            if ft["id"] in accepted:
                file = proposed[ft["id"]]
                raw = file.read_bytes()
                blob = "blobs/" + hashlib.sha256(raw).hexdigest() + ".step"
                blobs[blob] = raw
                ft.update(type="import", step="", step_blob=blob, file=file.name)
                for field in ("made_component", "meshes"):
                    ft.pop(field, None)
        pack(src, dest, doc, blobs)

    accepted = set(proposed)
    for attempt in range(2):
        observe()
        progress(
            f"組立内の取込形状 {len(accepted)} 件を照合中（数分かかる場合があります）"
        )
        dest = work / f"shapes-{attempt}.sc"
        build(accepted, dest)
        result = measures(dest, on_wait=observe)
        check(len(result) == len(baseline), "取込形状のボディ数が変わりました。")
        seen = set()
        rejected = set()
        for x, y in zip(baseline, result, strict=True):
            check(x["name"] == y["name"], "取込形状の順序が異なります。")
            name = x["name"].split(" (", 1)[0] if x["name"] not in names else x["name"]
            fid, vol = names.get(name, (None, None))
            if fid not in accepted:
                check(
                    all(near(x["bbox"][k], y["bbox"][k], 0.001) for k in ("min", "max"))
                    and x["closed"] == y["closed"],
                    "対象外の形状が変化しました。",
                )
                continue
            seen.add(name)
            if (
                y["measured_by"] == "mesh"
                or not all(
                    near(x["bbox"][k], y["bbox"][k], 0.02) for k in ("min", "max")
                )
                or vol is not None
                and (
                    not y["closed"]
                    or y["volume_mm3"] is None
                    or not math.isclose(
                        vol, y["volume_mm3"], rel_tol=0.002, abs_tol=0.01
                    )
                )
            ):
                rejected.add(fid)
        rejected.update(
            fid
            for name, (fid, _) in names.items()
            if fid in accepted and name not in seen
        )
        if not rejected:
            return dest, sorted(accepted)
        accepted -= rejected
        if not accepted:
            break
    return src, []
