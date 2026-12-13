#!/usr/bin/env python3
"""Gibt den Text eines GitHub-Release aus den Einträgen in frontend/changelog.json aus.

  python3 scripts/release-notes.py backend-v2.8.65 [--previous 2.8.64]

Mit --previous (letzte getaggte Version desselben Teils) kommen alle Einträge nach dieser
Version bis einschließlich der Tag-Version hinein, also auch Zwischenstände ohne eigenen Tag.
Ohne --previous nur die Einträge der Tag-Version.

Exit-Codes: 0 = Text ausgegeben, 1 = kein Changelog-Eintrag zum Tag, 2 = ungültiger Aufruf.
"""
import argparse
import json
import re
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parent.parent / "frontend" / "changelog.json"
TAG = re.compile(r"^(backend|frontend)-v(\d+\.\d+\.\d+)$")
IMAGES = {"backend": "depotradar-backend", "frontend": "depotradar-web"}


def key(version):
    return tuple(int(x) for x in version.split("."))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tag", help="z. B. backend-v2.8.65 oder frontend-v2.13.99")
    ap.add_argument("--previous", default="", help="vorherige getaggte Version desselben Teils")
    args = ap.parse_args()

    m = TAG.match(args.tag)
    if not m:
        ap.error(f"Kein Release-Tag: {args.tag}")
    part, version = m.groups()
    if args.previous and not re.match(r"^\d+\.\d+\.\d+$", args.previous):
        ap.error(f"Keine Version: {args.previous}")
    pattern = re.compile(part.capitalize() + r" v(\d+\.\d+\.\d+)")

    changes = []
    for entry in json.loads(CHANGELOG.read_text(encoding="utf-8"))["entries"]:
        found = pattern.search(str(entry.get("versions", "")))
        if not found:
            continue
        v = key(found.group(1))
        if args.previous:
            wanted = key(args.previous) < v <= key(version)
        else:
            wanted = v == key(version)
        if wanted:
            changes += entry.get("changes", [])

    if not changes:
        print(f"Fehler: kein Changelog-Eintrag zu {args.tag}", file=sys.stderr)
        sys.exit(1)

    print("## Änderungen\n")
    for change in changes:
        print(f"- {change}")
    print(f"\n## Image\n\n`ghcr.io/ckbaxter/{IMAGES[part]}:{version}`")


if __name__ == "__main__":
    main()
