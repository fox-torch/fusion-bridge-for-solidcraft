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
        "movebody": "move",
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
    # Some archives group emitted records by component; ordinals refer to
    # the unfiltered Fusion timeline, not to their order in the report.
    ordinals = Counter(x.get("ordinal") for x in records)
    relative = len(records) == len(positions) and [
        x.get("ordinal") for x in records
    ] == list(range(len(positions)))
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
        index = i
        if actual is not None:
            index = positions[i] if relative else r.get("ordinal")
            valid = (
                type(index) is int
                and 0 <= index < len(audit["history"])
                and ordinals[r.get("ordinal")] == 1
            )
            entry = audit["history"][index] if valid else None
            ok = bool(
                ok
                and entry
                and kind(entry[1]) == t
                and entry[2] is False
                and entry[3] == 0
            )
            if not valid:
                index = -1
        nodes.append(
            dict(
                index=index,
                source=r.get("source_id"),
                kind=r["kind"],
                ids=ids,
                matched=ok,
                profileUnchecked=bool(r.get("profile_unverified")),
            )
        )
    matched = sum(x["matched"] for x in nodes)
    exact_order = [j for n in nodes for j in n["ids"]] == retained and (
        audit is None or [n["index"] for n in nodes] == positions
    )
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
    """Rebind unique literal dimensions even inside a structured SC feature field."""
    from copy import deepcopy
    from collections import defaultdict

    params = {p["name"]: p for p in model.get("params", [])}
    by_id = {x["id"]: x for x in model["features"]}
    owners = defaultdict(list)
    for d in dimensions:
        owners[d.get("index"), kind(d["type"])].append(d)

    def literals(value, path):
        if isinstance(value, dict):
            for key, v in value.items():
                if key not in (
                    "name",
                    "id",
                    "component",
                    "body",
                    "bodies",
                    "body_names",
                    "type",
                    "file",
                    "sketch",
                    "profiles",
                    "param",
                ):
                    yield from literals(v, path + [key])
        elif isinstance(value, list):
            for i, v in enumerate(value):
                yield from literals(v, path + [i])
        elif isinstance(value, str) and (m := LITERAL.fullmatch(value)):
            yield path, m

    commands = []
    for node in graph["nodes"]:
        if not node["matched"]:
            continue
        owner = owners[node["index"], kind(node["kind"])]
        if not owner:
            continue
        proposals = []
        for feature in node["ids"]:
            x = by_id[feature]
            for path, m in literals(x, []):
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
                    proposals.append((name, feature, path))
        # A source parameter and two identical literals are ambiguous in either direction.
        counts = Counter(name for name, _, _ in proposals)
        patches = defaultdict(dict)
        for name, feature, path in proposals:
            if counts[name] != 1:
                continue
            fields = patches[feature]
            fields.setdefault(path[0], deepcopy(by_id[feature][path[0]]))
            container = fields
            for index in path[:-1]:
                container = container[index]
            container[path[-1]] = name
        for feature, fields in patches.items():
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
    if audit:
        from operation_links import operation_map, optional

        links = operation_map(
            audit,
            optional(folder, "dimensions", []),
            optional(folder, "targets", {}),
            document(model),
            graph,
            optional(folder, "mapping", {}),
        )
        graph.update(links)
    write(folder / "history.json", graph)
    return summary
