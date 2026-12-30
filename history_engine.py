"""Bind F3D operations and their dimensions to a recomputable SolidCraft timeline."""

from collections import Counter
import hashlib
import zipfile
import math
import re
import subprocess
from tempfile import TemporaryDirectory
from pathlib import Path

from assembly import document
from link import read, write
from solid import INSPECT, check, run, same_solids, measures


def digest(path):
    with zipfile.ZipFile(path) as z:
        return hashlib.sha256(z.read("document.json")).hexdigest()


def kind(value):
    value = value.split("::")[-1].removesuffix("Feature").replace("_", "").lower()
    return {
        "spatialsketch": "sketch",
        "circularpattern": "pattern",
        "rectangularpattern": "pattern",
    }.get(value, value)


def trace(report, model, audit=None):
    """Count source operations, not SC features. A split operation counts once."""
    history = report.get("history") or {}
    records = history.get("features") or []
    actual = audit["history"] if audit is not None else None
    positions = list(range(len(actual or [])))
    structural = 0
    if actual is not None and audit.get("occ"):
        # Assembly placements and constraints are independently validated by repair().
        positions = [
            i
            for i, row in enumerate(actual)
            if kind(row[1])
            not in ("occurrence", "joint", "asbuiltjoint", "rigidgroup", "snapshot")
        ]
        actual = [actual[i] for i in positions]
        structural = sum(
            x["kind"] == "assembly_joint" and not x["output_ids"] for x in records
        )
        records = [
            x for x in records if x["kind"] != "assembly_joint" or x["output_ids"]
        ]
    features = model.get("features", [])
    by_id = {x["id"]: x for x in features}
    claims = Counter(i for r in records for i in r.get("output_ids", []))
    sources = Counter(r.get("source_id") for r in records)
    imports = {
        x["id"]
        for x in features
        if x["type"] in ("import", "mesh_import", "base_feature")
    }
    retained = [x["id"] for x in features if x["id"] not in imports]
    total = max(len(records), history.get("total", 0) - structural, len(actual or []))
    nodes = []
    for i, r in enumerate(records):
        ids = r.get("output_ids", [])
        t = kind(r["kind"])
        ok = bool(
            ids
            and r["status"] == "mapped"
            and r.get("source_id")
            and sources[r["source_id"]] == 1
            and not r.get("body_unchecked")
            and all(
                j in by_id
                and j not in imports
                and claims[j] == 1
                and not by_id[j].get("suppressed")
                for j in ids
            )
            and kind(by_id[ids[-1]]["type"]) == t
            and all(kind(by_id[j]["type"]) in (t, "sketch") for j in ids)
        )
        if actual is not None:
            ok = (
                ok
                and i < len(actual)
                and kind(actual[i][1]) == t
                and actual[i][2] is False
                and actual[i][3] == 0
            )
        nodes.append(
            dict(
                index=positions[i] if i < len(positions) else i,
                source=r.get("source_id"),
                kind=r["kind"],
                ids=ids,
                matched=ok,
                profileUnchecked=bool(r.get("profile_unverified")),
            )
        )
    matched = sum(x["matched"] for x in nodes)
    exact_order = [j for n in nodes for j in n["ids"]] == retained
    complete = bool(
        total
        and matched == total
        and exact_order
        and len(by_id) == len(features)
        and all(by_id[i].get("suppressed") for i in imports)
        and report.get("ok")
        and (report.get("verification") or {}).get("status") == "verified"
        and not report.get("missing_linked_components")
        and not history.get("unchecked")
        and not any(
            (report.get("completeness") or {}).get(k)
            for k in ("left_out", "unplaced", "placed_empty")
        )
        and (
            audit is None
            or audit.get("stats", {}).get("timeline", len(audit["history"]))
            == len(audit["history"])
        )
        and (
            not model.get("occurrences")
            or (audit is not None and bool(audit.get("occ")))
        )
    )
    return dict(
        nodes=nodes,
        summary=dict(
            total=total,
            matched=matched,
            audited=actual is not None,
            profiles=sum(n["profileUnchecked"] for n in nodes),
            replayed=False,
        ),
        eligible=complete,
    )


LITERAL = re.compile(r"\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)\s*(mm|deg)\s*")


def binding_commands(model, graph, dimensions):
    """Recover lost parameter links by owner, unit and value, never by translated names."""
    params = {p["name"]: p for p in model.get("params", [])}
    by_id = {x["id"]: x for x in model["features"]}
    commands = []
    for node in graph["nodes"]:
        if not node["matched"]:
            continue
        owner = [
            d
            for d in dimensions
            if d.get("index") == node["index"] and kind(d["type"]) == kind(node["kind"])
        ]
        for feature in node["ids"]:
            x = by_id[feature]
            fields = {}
            for key, value in x.items():
                if key in ("name", "body", "component", "type"):
                    continue
                m = LITERAL.fullmatch(value) if isinstance(value, str) else None
                if not m:
                    continue
                scale = 10 if m[2] == "mm" else 180 / math.pi
                candidates = [
                    d
                    for d in owner
                    if d.get("unit") == m[2]
                    and d.get("value") is not None
                    and math.isclose(d["value"] * scale, float(m[1]), abs_tol=1e-8)
                ]
                if len(candidates) != 1:
                    continue
                name = candidates[0]["name"]
                if params.get(name, {}).get("unit") == m[2]:
                    fields[key] = name
            if fields:
                commands.append(("timeline.edit", dict(feature=feature, set=fields)))
    return commands


def compile_history(folder, model, report, *, reference=None):
    """Stage and replay without the translator's backup solids. Publish only on success."""
    audit = (
        read(folder / "original.json") if (folder / "original.json").is_file() else None
    )
    doc = document(model)
    graph = trace(report, doc, audit)
    summary = graph["summary"]
    if graph["eligible"]:
        dims = (
            read(folder / "dimensions.json")
            if audit and (folder / "dimensions.json").is_file()
            else []
        )
        edits = binding_commands(doc, graph, dims)
        names = {x["id"]: x.get("name") for x in doc["features"]}
        rename = []
        if audit:
            for node in graph["nodes"]:
                if len(node["ids"]) == 1:
                    fid = node["ids"][0]
                    name = audit["history"][node["index"]][0]
                    if name and names[fid] != name:
                        rename.append(("timeline.rename", dict(feature=fid, name=name)))
        remove = [
            ("timeline.delete", dict(feature=x["id"]))
            for x in reversed(doc["features"])
            if x["type"] in ("import", "mesh_import", "base_feature")
        ]
        expected = [j for n in graph["nodes"] for j in n["ids"]]
        with TemporaryDirectory(dir=folder) as temp:
            out = Path(temp) / "native.sc"
            for attempt in [edits, []] if edits else [[]]:
                try:
                    run(
                        rename
                        + attempt
                        + remove
                        + [("timeline.compute_all", {})]
                        + INSPECT,
                        model,
                        out,
                    )
                    result = document(out)
                    check(
                        [x["id"] for x in result["features"]] == expected,
                        "履歴順が変わりました。",
                    )
                    check(
                        same_solids(model, out)
                        and (reference is None or same_solids(reference, out)),
                        "再計算後の形状が一致しません。",
                    )
                    solids = measures(out)
                    check(
                        solids
                        and all(
                            b["closed"] and b.get("volume_mm3", 0) > 0 for b in solids
                        ),
                        "有効なソリッドがありません。",
                    )
                    check(
                        audit is None
                        or audit.get("stats", {}).get("bodies", len(solids))
                        == len(solids),
                        "元設計とボディ数が異なります。",
                    )
                    graph["bindings"] = [args for _, args in attempt]
                    graph["baseline"] = digest(out)
                    out.replace(model)
                    summary.update(
                        replayed=True,
                        rebound=sum(len(args["set"]) for _, args in attempt),
                    )
                    break
                except (RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    graph["error"] = str(exc)[:350]
                    out.unlink(missing_ok=True)
    write(folder / "history.json", graph)
    return summary
