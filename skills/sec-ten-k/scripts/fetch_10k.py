"""Download a company's latest ten years of original SEC Form 10-K filings."""

import argparse
import csv
import hashlib
import os
from pathlib import Path, PurePosixPath
import sys
import tempfile

from filings import find_filings
from sec_http import SecClient, store_document


FIELDS = (
    "company", "cik", "form", "report_date", "filing_date", "accession",
    "primary_document", "url", "local_path", "bytes", "sha256",
)
DEFAULT_AGENT = "Filing Atlas/1.0 (https://github.com/fuzhekai37-lgtm/filing-atlas)"


def load_manifest(path):
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return {r["accession"]: r for r in csv.DictReader(stream)
                if r.get("accession")}


def verified_local(path, cached, url):
    if not cached or cached.get("url") != url or not path.is_file():
        return False
    if str(path.stat().st_size) != cached.get("bytes"):
        return False
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest() == cached.get("sha256")


def write_manifest(path, rows):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8-sig", newline="",
                                         dir=path.parent, delete=False) as stream:
            temp_path = Path(stream.name)
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def fetch_ten_k(company, output_dir="sec-10k", user_agent=None):
    """Return (manifest Path, chronological filing rows, coverage warnings).

    A successful manifest references only downloaded and verified primary files.
    A failed download raises an exception and preserves any earlier manifest.
    """
    agent = (user_agent or os.getenv("SEC_USER_AGENT")
             or os.getenv("EDGAR_IDENTITY") or DEFAULT_AGENT)
    client = SecClient(agent)
    identity, filings, warnings = find_filings(company, client.get_json, years=10)
    folder = Path(output_dir).expanduser().resolve() / f"CIK{int(identity['cik']):010d}"
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / "manifest.csv"
    prior = load_manifest(manifest)
    rows = []
    for filing in filings:
        accession = filing["accession"]
        filename = PurePosixPath(filing["primary_document"]).name
        relative = Path("filings", accession, filename)
        path = folder / relative
        cached = prior.get(accession)
        if verified_local(path, cached, filing["url"]):
            size, digest = path.stat().st_size, cached["sha256"]
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            size, digest = store_document(client, filing["url"], path)
        rows.append({
            **{key: filing[key] for key in ("report_date", "filing_date", "accession",
                                             "primary_document", "url")},
            "company": identity["name"], "cik": identity["cik"], "form": "10-K",
            "local_path": relative.as_posix(), "bytes": size, "sha256": digest,
        })
    write_manifest(manifest, rows)
    return manifest, rows, warnings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("company", help="Stock ticker, company name, or SEC CIK")
    parser.add_argument("--out", default="sec-10k", help="Parent output directory")
    parser.add_argument("--user-agent", help="SEC request identity (default: SEC_USER_AGENT or tool name)")
    args = parser.parse_args()
    try:
        path, rows, notices = fetch_ten_k(args.company, args.out, args.user_agent)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"SEC download failed: {error}\n")
    for note in notices:
        print(f"Note: {note}", file=sys.stderr)
    if rows:
        print(f"{rows[0]['company']}: {len(rows)} original 10-K filing(s), "
              f"periods ending {rows[0]['report_date']} through {rows[-1]['report_date']}.")
    else:
        print("No original 10-K filings found in the selected period.")
    print(f"Manifest: {path}")
    return 0


if __name__ == "__main__":
    if os.name == "nt":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
