#!/usr/bin/env python3
"""Bereitet ein Release vor, wenn sich seit dem letzten Tag nur Abhängigkeiten geändert haben.

  python3 scripts/dependency-release.py [--dry-run]

Geprüft wird je Teil (Backend, Web-Image) seit dem Tag der aktuellen Version:
  backend/requirements.txt, backend/Dockerfile (FROM)  → neues Backend-Release
  nginx/Dockerfile (FROM)                              → neues Web-Release

Passt etwas davon, werden in frontend/changelog.json die Patch-Version erhöht und ein Eintrag
ergänzt. Committen, taggen und bauen übernimmt der Workflow „Abhängigkeits-Release“.

Ein Teil wird übersprungen (mit Warnung), wenn seine aktuelle Version noch keinen Tag hat oder
sich seit dem Tag auch etwas anderes als Abhängigkeitsversionen geändert hat: Das muss erst auf
dem Server getestet und von Hand veröffentlicht werden.

Braucht die Git-Historie samt Tags (actions/checkout mit fetch-depth: 0).
In GitHub Actions landen die neuen Versionen in $GITHUB_OUTPUT (backend=…, frontend=…).
"""
import argparse
import json
import os
import re
import subprocess
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHANGELOG = ROOT / "frontend" / "changelog.json"
MONTHS = ("Januar", "Februar", "März", "April", "Mai", "Juni",
          "Juli", "August", "September", "Oktober", "November", "Dezember")

# paths: was in dieses Image wandert. changelog.json ist ausgenommen, weil jedes Release sie ändert.
PARTS = {
    "backend": {
        "name": "Backend",
        "paths": ["backend"],
        "requirements": "backend/requirements.txt",
        "dockerfile": "backend/Dockerfile",
    },
    "frontend": {
        "name": "Frontend",
        "paths": ["frontend", "nginx", ":(exclude)frontend/changelog.json"],
        "requirements": None,
        "dockerfile": "nginx/Dockerfile",
    },
}


class Skip(Exception):
    pass


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


def old_and_new(tag, path):
    return git("show", f"{tag}:{path}"), (ROOT / path).read_text(encoding="utf-8")


def requirement_changes(old, new):
    def parse(text):
        pins = {}
        for line in text.splitlines():
            line = line.split("#")[0].strip()
            if not line:
                continue
            m = re.fullmatch(r"([A-Za-z0-9._\[\]-]+)==(\S+)", line)
            if not m:
                raise Skip(f"Zeile in requirements.txt ist keine feste Version: {line}")
            pins[m.group(1)] = m.group(2)
        return pins

    a, b = parse(old), parse(new)
    if a.keys() != b.keys():
        raise Skip("in requirements.txt wurden Pakete ergänzt oder entfernt")
    return [f"{p} {a[p]} → {b[p]}" for p in b if a[p] != b[p]]


def dockerfile_changes(old, new):
    def split(text):
        lines = text.splitlines()
        images = [ln.split()[1] for ln in lines if ln.startswith("FROM ")]
        return images, [ln for ln in lines if not ln.startswith("FROM ")]

    (old_images, old_rest), (new_images, new_rest) = split(old), split(new)
    if old_rest != new_rest or len(old_images) != len(new_images):
        raise Skip("im Dockerfile wurde mehr als das Base Image geändert")
    return [f"Basis-Image {a} → {b}" for a, b in zip(old_images, new_images) if a != b]


def dependency_changes(part, version):
    cfg = PARTS[part]
    tag = f"{part}-v{version}"
    if not git("tag", "--list", tag).strip():
        raise Skip(f"Tag {tag} fehlt – diese Version ist noch nicht veröffentlicht")

    changed = set(git("diff", "--name-only", tag, "HEAD", "--", *cfg["paths"]).split())
    other = changed - {cfg["requirements"], cfg["dockerfile"]}
    if other:
        raise Skip(f"seit {tag} wurde auch geändert: {', '.join(sorted(other))}")

    changes = []
    if cfg["requirements"] in changed:
        changes += requirement_changes(*old_and_new(tag, cfg["requirements"]))
    if cfg["dockerfile"] in changed:
        changes += dockerfile_changes(*old_and_new(tag, cfg["dockerfile"]))
    return changes


def bump(version):
    major, minor, patch = version.split(".")
    return f"{major}.{minor}.{int(patch) + 1}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="nur anzeigen, nichts schreiben")
    args = ap.parse_args()

    data = json.loads(CHANGELOG.read_text(encoding="utf-8"))
    today = date.today()
    released, new_entries = {}, []

    for part, cfg in PARTS.items():
        key = f"{part}_version"
        try:
            changes = dependency_changes(part, data[key])
        except Skip as e:
            print(f"::warning::{cfg['name']} übersprungen: {e}")
            continue
        if not changes:
            print(f"{cfg['name']}: keine neuen Abhängigkeiten seit v{data[key]}")
            continue
        data[key] = released[part] = bump(data[key])
        text = f"Technische Komponenten im Hintergrund wurden aktualisiert ({', '.join(changes)})."
        new_entries.append({
            "label": f"{MONTHS[today.month - 1]} {today.year}",
            "versions": f"{cfg['name']} v{data[key]}",
            "changes": [text],
        })
        print(f"{cfg['name']} v{data[key]}: {text}")

    if args.dry_run or not released:
        return

    data["entries"] = new_entries + data["entries"]
    CHANGELOG.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as f:
            for part, version in released.items():
                f.write(f"{part}={version}\n")


if __name__ == "__main__":
    main()
