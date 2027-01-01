"""Inventory the local Fusion timeline API and SC commands; never infer editability from a name."""

from collections import Counter, defaultdict
import json
import re
import subprocess

from link import BASE
from solid import cli

# Operations whose source name is different from the SolidCraft command.
ALIASES = {
    "ConstructionPlane": "construct.plane.offset",
    "CircularPatternFeature": "solid.pattern.circular",
    "RectangularPatternFeature": "solid.pattern.rectangular",
    "PathPatternFeature": "solid.pattern.path",
    "OffsetFacesFeature": "solid.offset_face",
    "Joint": "joint.create",
    "AsBuiltJoint": "joint.as_built",
    "JointOrigin": "joint.origin",
    "MotionLink": "joint.motion_link",
    "RigidGroup": "joint.rigid_group",
    "Occurrence": "component.create",
    "SketchLine": "sketch.line",
    "SketchArc": "sketch.arc.three_point",
    "SketchCircle": "sketch.circle.center",
    "SketchEllipse": "sketch.ellipse",
    "SketchPoint": "sketch.point",
    "SketchConicCurve": "sketch.conic",
    "Snapshot": "component.capture_position",
    "Sketch": "sketch.create",
}

DETAILS = {
    "SketchEntity",
    "SketchDimension",
    "GeometricConstraint",
    "JointMotion",
    "ExtentDefinition",
    "FilletEdgeSet",
    "MoveFeatureDefinition",
    "ChamferEdgeSet",
    "OffsetStartDefinition",
}


def api_types(text, roots=None):
    """Collect all Feature subclasses (including indirect ones), plus timeline owners."""
    classes = re.split(r"(?m)^class ", text)[1:]
    bases = {}
    owners = set()
    for block in classes:
        m = re.match(r"(\w+)\(([^)]+)\)", block)
        if m:
            bases[m[1]] = m[2]
            if re.search(r"(?m)^    def timelineObject\(", block):
                owners.add(m[1])
    features = set(roots or {"Feature"})
    while True:
        more = {key for key, base in bases.items() if base in features} - features
        if not more:
            break
        features.update(more)
    return features - set(roots) if roots else (features | owners) - {"Feature"}


def installed(details=False):
    path = BASE.parent / "Python/defs/adsk/fusion.py"
    text = path.read_text(encoding="utf8") if path.is_file() else ""
    kinds = api_types(text)
    if details:
        kinds.update(api_types(text, DETAILS))
    commands = json.loads(
        subprocess.run(
            [cli(), "commands"], check=True, capture_output=True, text=True, timeout=30
        ).stdout
    )
    return kinds, {v["id"] for v in commands}


def suggested(kind):
    if kind in ALIASES:
        return ALIASES[kind]
    if kind.endswith("Constraint"):
        name = kind.removesuffix("Constraint")
        return "sketch.constraint." + re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
    if kind.startswith("Sketch") and kind.endswith("Dimension"):
        return "sketch.dimension"
    return (
        "solid." + re.sub(r"(?<!^)(?=[A-Z])", "_", kind.removesuffix("Feature")).lower()
    )


def status(op):
    # A standalone parameter or imported body alone proves no operation replay.
    if op.get("suppressed"):
        return "抑制中"
    if op.get("inline"):
        return "組立内の加工"
    if op["features"]:
        return "SC 加工に対応"
    if any(x.get("paths") for x in op["dimensions"]):
        return "加工の式に接続"
    if op.get("imports"):
        return "メッシュ" if any(x["mesh"] for x in op["imports"]) else "取込形状"
    if op["links"]:
        return "構成・拘束に対応"
    if any(d.get("scParam") for d in op["dimensions"]):
        return "パラメータのみ"
    if op.get("frame"):
        return "操作時点のみ"
    return "未変換"


def audit(data, kinds, commands):
    grouped = defaultdict(Counter)
    for op in data["operations"]:
        grouped[op["type"]][status(op)] += 1
    return [
        dict(
            type=t,
            command=suggested(t) if suggested(t) in commands else None,
            count=sum(grouped[t].values()),
            states=dict(grouped[t]),
            api=t in kinds,
        )
        for t in sorted(kinds | grouped.keys())
    ]


if __name__ == "__main__":
    print(
        json.dumps(
            audit(dict(operations=[]), *installed(details=True)),
            ensure_ascii=False,
            indent=2,
        )
    )
