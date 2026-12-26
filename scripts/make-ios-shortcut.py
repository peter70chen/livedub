#!/usr/bin/env python3
"""Writes the iOS Share Sheet shortcut that opens a video in LiveDub Theater. The result is unsigned; iOS only takes it
after `shortcuts sign --mode anyone -i <this> -o <signed>` on a Mac. The name of the signed file becomes its name.

    make-ios-shortcut.py -o out.shortcut --url https://example.ts.net:10000/theater
    make-ios-shortcut.py -o out.shortcut                 # the address in ../run/service.json
"""
import argparse
import json
import plistlib
import uuid
from pathlib import Path
from urllib.parse import urlsplit

HOLE = "\ufffc"                     # where a variable goes into a text


def output(of: str, name: str) -> dict:
    return {"Type": "ActionOutput", "OutputUUID": of, "OutputName": name}


def variable(value: dict) -> dict:
    return {"Value": value, "WFSerializationType": "WFTextTokenAttachment"}


def text(before: str, value: dict) -> dict:
    return {"Value": {"string": before + HOLE, "attachmentsByRange": {f"{{{len(before)}, 1}}": value}},
            "WFSerializationType": "WFTextTokenString"}


def action(kind: str, **parameters) -> dict:
    return {"WFWorkflowActionIdentifier": "is.workflow.actions." + kind, "WFWorkflowActionParameters": parameters}


def shortcut(base: str) -> dict:
    found, encoded, address = (str(uuid.uuid4()).upper() for _ in range(3))
    return {
        "WFWorkflowClientVersion": "2302.0.4",
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowIcon": {"WFWorkflowIconStartColor": 4282601983, "WFWorkflowIconGlyphNumber": 59511},      # red
        "WFWorkflowTypes": ["ActionExtension", "NCWidget"],
        "WFWorkflowInputContentItemClasses": ["WFURLContentItem", "WFStringContentItem"],
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowImportQuestions": [],
        "WFWorkflowHasShortcutInputVariables": True,
        "WFWorkflowActions": [
            # YouTube may share a title with the address: take the address out of whatever arrives
            action("detect.link", UUID=found, WFInput=variable({"Type": "ExtensionInput"})),
            action("urlencode", UUID=encoded, WFEncodeMode="Encode", WFInput=text("", output(found, "URLs"))),
            action("url", UUID=address, WFURLActionURL=text(base + "?url=", output(encoded, "URL Encoded Text"))),
            action("openurl", WFInput=variable(output(address, "URL"))),
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", help="the theater, e.g. https://<your-host>/theater")
    ap.add_argument("-o", "--out", type=Path, required=True)
    a = ap.parse_args()
    url = a.url
    if not url:
        conf = Path(__file__).resolve().parents[2] / "run/service.json"
        public = json.loads(conf.read_text()).get("public_url") if conf.exists() else ""
        url = public.rstrip("/") + "/theater" if public else ""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc or parts.query or parts.fragment:
        ap.error("--url must be an https address without ? or #")
    a.out.write_bytes(plistlib.dumps(shortcut(url), fmt=plistlib.FMT_BINARY))


if __name__ == "__main__":
    main()
