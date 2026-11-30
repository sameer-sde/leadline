#!/usr/bin/env python3
"""Download OrderWindow's public source documents into data/docs/.

Every document is public (city council packets, published specs,
manufacturer terms and manuals). We don't commit third-party files to the
repo; this script fetches them so anyone can reproduce the test set.

Usage:
    python scripts/fetch_docs.py              # download everything missing
    python scripts/fetch_docs.py --force      # re-download everything
    python scripts/fetch_docs.py --only quote # one category

Writes data/docs/manifest.json with the SHA-256, size and fetch time of each
file, so test results can name the exact document version they used.
Uses only the Python standard library.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "data" / "docs"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 OrderWindow-fetch/1.0"
)
TIMEOUT_S = 60
RETRIES = 3

# Magic bytes each binary kind must start with (HTML is checked separately).
MAGIC = {
    "pdf": b"%PDF",
    "docx": b"PK\x03\x04",  # docx is a zip archive
}


@dataclass(frozen=True)
class Doc:
    id: str
    category: str  # quote | spec | warranty | battery | switchgear
    kind: str      # pdf | docx | html
    title: str
    url: str

    @property
    def filename(self) -> str:
        return f"{self.category}/{self.id}.{self.kind}"


DOCS: list[Doc] = [
    # --- Vendor quotes: Quote Clock test data -------------------------------
    Doc("vero-beach-abb-switchgear", "quote", "pdf",
        "City of Vero Beach council item: ABB switchgear quote (lead time after drawing approval)",
        "https://www.covb.org/DocumentCenter/View/1662/3-C"),
    Doc("jea-powell-4kv-switchgear", "quote", "pdf",
        "JEA: Powell St John's 4 kV switchgear schedule (approval, RTM, shipment stages)",
        "https://www.wip.jea.com/Pdf/Download/12884938007"),
    Doc("palo-alto-iem-switchboard", "quote", "pdf",
        "Palo Alto USD: IEM switchboard quote (lead time table, cancellation schedule)",
        "https://go.boarddocs.com/ca/pausd/Board.nsf/files/D8TTRZ78B2CD/$file/20240910HVACSwitchgearQuoteswithIEM.pdf"),
    Doc("ventura-rockwell-switchboard", "quote", "pdf",
        "City of Ventura agenda item: Rockwell switchboard (lead time after approved drawings)",
        "https://www.cityofventura.ca.gov/DocumentCenter/View/36655/17"),
    Doc("blaine-eaton-vfi-switch", "quote", "pdf",
        "City of Blaine: Eaton VFI switch quote (59 weeks, subject to factory loading)",
        "https://www.ci.blaine.wa.us/DocumentCenter/View/23078/CA---Purchasing-of-VFI-switch-for-electrical-department"),

    # --- Division 01 submittal review periods: Quote Clock input ------------
    Doc("portland-powerpay-013300", "spec", "pdf",
        "Portland ME, PowerPay offices: Section 01 33 00 (14-day review)",
        "https://parcelsfolder.portlandmaine.gov/Files/027/027%20%20A001/PDF%20090381/POWERPAY%20FINAL%20SPECS%20PDFs/11.%20013300%20Submittal%20Proc.pdf"),
    Doc("cps-013300", "spec", "pdf",
        "Chicago Public Schools: Section 01 33 00 (10 working days, excl. holidays)",
        "https://sis-production.cps.edu/globalassets/cps-pages/services-and-supports/school-facilities/facilities-standards/cps-infrastructure-handbook/general/gen013300_submittalprocedures.pdf"),
    Doc("portland-ccsb-013300", "spec", "pdf",
        "Portland ME, CCSB renovations: Section 01 33 00 (21-day sequential review)",
        "https://parcelsfolder.portlandmaine.gov/Files/041/041%20%20A017/PDF%20101205/FULL%20Permit%20%20Documents/CCS%20FINAL%20PERMIT%20SPECS%209.24.10/01%2033%2000%20Submittal%20Procedures.pdf"),
    Doc("durham-013300", "spec", "docx",
        "Region of Durham: Section 01 33 00 (working-day review periods)",
        "https://durham.ca/en/resources/Facilities-DCAM/Section-01-33-00---Submittal-Procedures.docx"),

    # --- Warranty terms: Holdover --------------------------------------------
    Doc("schneider-us-terms-of-sale", "warranty", "pdf",
        "Schneider Electric US standard terms and conditions of sale (commissioning vs 18 months from shipment)",
        "https://query.prod.cms.rt.microsoft.com/cms/api/am/binary/RW1oEPw"),
    Doc("abb-us-terms", "warranty", "html",
        "ABB Electrification US terms (12 months after installation or 18 months after shipment)",
        "https://electrification.us.abb.com/terms"),

    # --- Battery storage manuals: Holdover -----------------------------------
    Doc("enersys-opzv-iom-amer", "battery", "pdf",
        "EnerSys PowerSafe OPzV IOM (refresh charge 12/6/3 months at 20/30/40 C)",
        "https://www.enersys.com/49c761/globalassets/documents/product-documentation/powersafe/opzv/amer/amer-en-iom-ps-opzv.pdf"),
    Doc("enersys-sbs-eon-guide", "battery", "pdf",
        "EnerSys SuperSafe SBS EON operating guide (storage time vs temperature table)",
        "https://integration.enersys.com/493bb4/globalassets/documents/product-documentation/supersafe/sbs-eon/apac-en-ogh-ss-sbs-eon-1118.pdf"),
    Doc("enersys-opzv-hybrid-guide", "battery", "pdf",
        "EnerSys PowerSafe OPzV hybrid operating guide (storage time and OCV audit intervals)",
        "https://www.enersys.com/48d6a8/globalassets/documents/product-documentation/powersafe/opzv/apac/07---en-opzv-ogh-004---sep-16---op-guide-hybrid.pdf"),

    # --- Switchgear storage manuals: Holdover --------------------------------
    Doc("abb-safegear-iomm", "switchgear", "pdf",
        "ABB SafeGear 5/15 kV arc-resistant switchgear IOM manual",
        "https://library.e.abb.com/public/867948817e3e4b0fa69bdbf09ae1a564/1VAL108002-MB_RevC_SafeGearIOMM.pdf"),
    Doc("schneider-sureset-storage", "switchgear", "html",
        "Schneider SureSeT MV switchgear: receiving, handling and storage",
        "https://www.productinfo.schneider-electric.com/sureset_tech_lit/nnz9886800-sureset-mv-indoor-switchgear-user-guide/English/NNZ9886800%20(bookmap).xml/$/ReceivingHandlingAndStorage-8A84E80B"),
]


def looks_like(kind: str, head: bytes) -> bool:
    if kind == "html":
        return head.lstrip()[:1] == b"<" or head.startswith(b"\xef\xbb\xbf<")
    return head.startswith(MAGIC[kind])


def download(url: str) -> bytes:
    last_err: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
            last_err = err
            if isinstance(err, urllib.error.HTTPError) and 400 <= err.code < 500 and err.code != 429:
                break  # client errors won't fix themselves
            time.sleep(2 ** attempt)
    raise RuntimeError(f"download failed: {last_err}")


def fetch(doc: Doc, force: bool) -> dict:
    path = OUT_DIR / doc.filename
    entry = {"id": doc.id, "category": doc.category, "kind": doc.kind,
             "title": doc.title, "url": doc.url, "path": str(path.relative_to(ROOT))}

    if path.exists() and not force:
        data = path.read_bytes()
        entry.update(status="cached")
    else:
        try:
            data = download(doc.url)
        except RuntimeError as err:
            return entry | {"status": "failed", "error": str(err)}
        if not looks_like(doc.kind, data[:16]):
            return entry | {"status": "failed",
                            "error": f"response is not a {doc.kind} file "
                                     f"(starts with {data[:16]!r}); site may block scripts, download by hand"}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        entry.update(status="downloaded",
                     fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))

    return entry | {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--force", action="store_true", help="re-download files that already exist")
    parser.add_argument("--only", choices=sorted({d.category for d in DOCS}),
                        help="fetch one category only")
    args = parser.parse_args()

    docs = [d for d in DOCS if args.only in (None, d.category)]
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    manifest_path = OUT_DIR / "manifest.json"
    manifest = {}
    if manifest_path.exists():
        manifest = {e["id"]: e for e in json.loads(manifest_path.read_text())["documents"]}

    failed = 0
    for doc in docs:
        entry = fetch(doc, args.force)
        if entry["status"] == "cached" and doc.id in manifest:
            entry["fetched_at"] = manifest[doc.id].get("fetched_at")
        manifest[doc.id] = entry
        mark = {"downloaded": "OK  ", "cached": "HAVE", "failed": "FAIL"}[entry["status"]]
        size = f"{entry['bytes'] / 1024:8.0f} KB" if "bytes" in entry else " " * 11
        print(f"[{mark}] {size}  {doc.filename}")
        if entry["status"] == "failed":
            failed += 1
            print(f"         {entry['error']}\n         from: {doc.url}\n         save as: {entry['path']}")

    ordered = [manifest[d.id] for d in DOCS if d.id in manifest]
    manifest_path.write_text(json.dumps({"documents": ordered}, indent=2) + "\n")

    print(f"\n{len(docs) - failed}/{len(docs)} documents ready in {OUT_DIR.relative_to(ROOT)}/")
    if failed:
        print("For any FAIL: open the URL in a browser, save the file to the path shown, and re-run.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
