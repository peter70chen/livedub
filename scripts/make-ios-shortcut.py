#!/usr/bin/env python3
"""Writes the iOS Share Sheet shortcut that sends a video to LiveDub without opening anything; the theater then sends a
notification. iOS asks for the device's shortcut key once, when the shortcut is added. The result is unsigned; iOS only
takes it after `shortcuts sign --mode anyone -i <this> -o <signed>` on a Mac. The signed file's name becomes its name.

    make-ios-shortcut.py -o out.shortcut --url https://example.ts.net:10000/theater
    make-ios-shortcut.py -o out.shortcut                 # the address in ../run/service.json
"""
from __future__ import annotations

import argparse
import json
import plistlib
import uuid
from pathlib import Path
from urllib.parse import urlsplit

HOLE = "\ufffc"                     # where a variable goes into a text


def output(of: str, name: str) -> dict:
    return {"Type": "ActionOutput", "OutputUUID": of, "OutputName": name}


def text(before: str, value: dict | None = None) -> dict:
    """A text, with a variable after it if one is given."""
    if value is None:
        return {"Value": {"string": before}, "WFSerializationType": "WFTextTokenString"}
    return {"Value": {"string": before + HOLE, "attachmentsByRange": {f"{{{len(before)}, 1}}": value}},
            "WFSerializationType": "WFTextTokenString"}


def fields(**items: dict) -> dict:
    return {"Value": {"WFDictionaryFieldValueItems": [{"WFItemType": 0, "WFKey": text(k), "WFValue": v} for k, v in items.items()]},
            "WFSerializationType": "WFDictionaryFieldValue"}


def action(kind: str, **parameters) -> dict:
    return {"WFWorkflowActionIdentifier": "is.workflow.actions." + kind, "WFWorkflowActionParameters": parameters}


def shortcut(base: str) -> dict:
    key = str(uuid.uuid4()).upper()
    site = urlsplit(base)
    return {
        "WFWorkflowClientVersion": "2302.0.4",
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowIcon": {"WFWorkflowIconStartColor": 4282601983, "WFWorkflowIconGlyphNumber": 59511},      # red
        "WFWorkflowTypes": ["ActionExtension", "NCWidget"],
        "WFWorkflowInputContentItemClasses": ["WFURLContentItem", "WFStringContentItem"],
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowHasShortcutInputVariables": True,
        # asked when the shortcut is added, and put into the first action
        "WFWorkflowImportQuestions": [{"ActionIndex": 0, "Category": "Parameter", "ParameterKey": "WFTextActionText",
                                       "DefaultValue": "", "Text": "LiveDub 捷徑金鑰"}],
        "WFWorkflowActions": [
            action("gettext", UUID=key, WFTextActionText=""),
            # The server takes the address out of whatever YouTube shares.
            action("downloadurl", WFURL=f"{site.scheme}://{site.netloc}/api/v1/cast", WFHTTPMethod="POST", ShowHeaders=True,
                   WFHTTPHeaders=fields(Authorization=text("Bearer ", output(key, "Text"))),
                   WFHTTPBodyType="JSON", WFJSONValues=fields(url=text("", {"Type": "ExtensionInput"}))),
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
