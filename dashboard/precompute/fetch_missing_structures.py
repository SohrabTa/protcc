#!/usr/bin/env python
"""Stage 6b. The AlphaFold DB models that stage 6 could not find, straight from EBI.

Stage 6 extracts backbones from a Foldcomp database. That database is a snapshot: every key in
`afdb_swissprot.lookup` ends in `model_v3`, so it lacks each protein that has no v3 model.

This stage asks the AlphaFold DB API for each protein without a model, picks one entry, and
writes the same backbone mmCIF that stage 6 writes, with the same function, so the two sets of
files cannot drift apart.

The API, not a file name built from the accession, decides what exists. Until 2026-12-09 this
stage asked only for `AF-<acc>-F1-model_v<n>.pdb`. Those are the models of provider GDM. Other
providers deposit models under ids such as `AF-0000000365761195`, and the API listed such
entries for 5 of 20 accessions that got 404 at every F1 version.

Which entry
-----------
An entry counts only if it is not a complex, it covers residue 1 to the last residue, and its
sequence equals the Swiss-Prot sequence of the protein in this tree. Of those, the first in
this order wins: provider GDM, then a tool whose name starts with "AlphaFold", then the higher
mean pLDDT (`globalMetricValue`), then the smaller entry id. The order keeps the tree as close
as it can to the GDM models that stage 6 holds.

A model of another provider carries (provider, tool, entry id) in its file, and the structure
panel names them.

Reads
-----
<web>/protein_lookup.json          every protein the dashboard holds
<web>/proteins/shard_<n>.json      the Swiss-Prot sequence of each protein
<web>/structures/<XX>/<acc>.cif.gz what is already there
https://alphafold.ebi.ac.uk/api/prediction/<acc>, then the pdbUrl of the chosen entry

Writes
------
<web>/structures/<XX>/<acc>.cif.gz  the same format as stage 6
<web>/structures_backfill.json      what this run did
<web>/structures_fetch_errors.tsv   every accession whose request failed, with its last error
<web>/structures_from_ebi.txt       every accession downloaded here, so a re-run cannot double it
<web>/structures_ebi_entries.tsv    the chosen entry of each accession that this API path wrote.
                                    The accessions in structures_from_ebi.txt without a row came
                                    from the F1 files of the runs before 2026-12-09 (provider GDM)
<web>/manifest.json                 counts.structures and counts.no_structure, in place

Repro
-----
uv run python fetch_missing_structures.py --web ../data/web
Deterministic, no randomness, no seed. It is safe to run again: it downloads only what is
absent, so an interrupted run continues where it stopped. The answer of the API can change
between runs.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from build_structures import pdb_to_backbone_cif

API = "https://alphafold.ebi.ac.uk/api/prediction"
GDM = "GDM"
# EBI answers 403 to the default User-Agent of curl, and 200 to this one.
HEADERS = {"User-Agent": "protcc-dashboard"}
TRIES = 5
# EBI answers 429 when a client asks too fast. The 2026-12-06 run used 8 workers, and on
# 2026-12-07 the same rate got 429 for every request. A 429 is not a try: the worker waits and
# asks again, up to this many times for one URL.
RATE_LIMIT_WAITS = 60
RATE_LIMIT_SECONDS = 30
ENTRY_COLUMNS = ("accession", "entry", "provider", "tool", "version", "created", "mean_plddt")


class Outcome(str, Enum):
    MODEL = "model"
    NO_ENTRY = "no_entry"  # the API answered 404 or an empty list
    NO_MATCH = "no_match"  # entries exist, but none is the full Swiss-Prot sequence
    ERROR = "error"  # a request never answered, so it is not known if a model exists


@dataclass(frozen=True)
class Entry:
    entry: str
    provider: str
    tool: str
    version: int
    created: str
    mean_plddt: float
    pdb_url: str

    def row(self, acc: str) -> str:
        return "\t".join(map(str, (acc, self.entry, self.provider, self.tool, self.version,
                                   self.created, self.mean_plddt))) + "\n"


@dataclass(frozen=True)
class Result:
    acc: str
    outcome: Outcome
    entry: Entry | None = None
    pdb: str | None = None
    error: str = ""


class Missing(Exception):
    """The server answered 404."""


def get(url: str) -> bytes:
    """The unpacked body at `url`. Raises Missing on 404, and the last error after TRIES failures."""
    attempt = waits = 0
    while True:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS),
                                        timeout=60) as r:
                body = r.read()
            # EBI sends some files with Content-Encoding gzip, and urllib does not unpack them.
            return gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise Missing(url) from e
            if e.code == 429 and waits < RATE_LIMIT_WAITS:
                waits += 1
                after = e.headers.get("Retry-After", "")
                time.sleep(int(after) if after.isdigit() else RATE_LIMIT_SECONDS)
                continue
            last: Exception = e
        except Exception as e:  # a timeout or a reset
            last = e
        attempt += 1
        if attempt >= TRIES:
            raise last
        time.sleep(2 * attempt)


def choose(entries: list[dict], sequence: str) -> Entry | None:
    """The entry to use for a protein with this sequence, by the rule in the module docstring."""
    usable = [
        e for e in entries
        if not e.get("isComplex")
        and e.get("sequence") == sequence
        and e.get("uniprotStart") == 1
        and e.get("uniprotEnd") == len(sequence)
        and e.get("pdbUrl")
    ]
    if not usable:
        return None
    best = min(usable, key=lambda e: (
        e.get("providerId") != GDM,
        not str(e.get("toolUsed", "")).startswith("AlphaFold"),
        -float(e.get("globalMetricValue") or 0),
        e["entryId"],
    ))
    return Entry(
        entry=best["entryId"],
        provider=str(best.get("providerId", "")),
        tool=str(best.get("toolUsed", "")),
        version=int(best.get("latestVersion") or 0),
        created=str(best.get("modelCreatedDate", ""))[:10],
        mean_plddt=float(best.get("globalMetricValue") or 0),
        pdb_url=best["pdbUrl"],
    )


def fetch(acc: str, sequence: str) -> Result:
    """Ask the API for `acc`, choose an entry, and download its PDB text."""
    try:
        entries = json.loads(get(f"{API}/{acc}"))
    except Missing:
        return Result(acc, Outcome.NO_ENTRY)
    except Exception as e:
        return Result(acc, Outcome.ERROR, error=f"api: {type(e).__name__}")
    if not entries:
        return Result(acc, Outcome.NO_ENTRY)
    entry = choose(entries, sequence)
    if entry is None:
        return Result(acc, Outcome.NO_MATCH)
    try:
        return Result(acc, Outcome.MODEL, entry, get(entry.pdb_url).decode())
    except Exception as e:  # a Missing here is a broken link in the API answer
        return Result(acc, Outcome.ERROR, entry, error=f"pdb: {type(e).__name__}")


def sequences(web: Path, lookup: dict, accessions: list[str]) -> dict[str, str]:
    """The Swiss-Prot sequence of each accession, read shard by shard."""
    by_shard: dict[int, list[str]] = {}
    for acc in accessions:
        by_shard.setdefault(lookup[acc][1], []).append(acc)
    out = {}
    for shard, accs in by_shard.items():
        proteins = json.loads((web / "proteins" / f"shard_{shard}.json").read_text())["proteins"]
        out.update({acc: proteins[acc]["s"] for acc in accs})
    return out


def structure_path(web: Path, acc: str) -> Path:
    return web / "structures" / acc[:2].upper() / f"{acc}.cif.gz"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--web", type=Path, required=True)
    ap.add_argument("--stage6", type=Path, default=None,
                    help="stage 6's output directory, to rewrite its missing.txt")
    ap.add_argument("--workers", type=int, default=2, help="more than 2 got 429 from EBI")
    ap.add_argument("--limit", type=int, default=0, help="stop after this many, to test")
    a = ap.parse_args()
    web: Path = a.web

    lookup = json.loads((web / "protein_lookup.json").read_text())
    todo = [acc for acc in sorted(lookup) if not structure_path(web, acc).exists()]
    if a.limit:
        todo = todo[: a.limit]
    print(f"{len(lookup):,} proteins, {len(todo):,} without a model", flush=True)
    if not todo:
        return
    seqs = sequences(web, lookup, todo)

    started = time.time()
    counts = {o: 0 for o in Outcome}
    errors: dict[str, str] = {}
    unparsed: list[str] = []
    sources: dict[str, int] = {}
    total_bytes = 0
    # Each written accession goes into the two records at once, so a run that stops early
    # still records where its files came from.
    from_ebi_path = web / "structures_from_ebi.txt"
    entries_path = web / "structures_ebi_entries.tsv"
    if not entries_path.exists():
        entries_path.write_text("\t".join(ENTRY_COLUMNS) + "\n")
    with from_ebi_path.open("a") as record, entries_path.open("a") as entry_record, \
            ThreadPoolExecutor(max_workers=a.workers) as pool:
        results = pool.map(lambda acc: fetch(acc, seqs[acc]), todo)
        for n, res in enumerate(results, 1):
            counts[res.outcome] += 1
            if res.outcome is Outcome.ERROR:
                errors[res.acc] = res.error
            elif res.outcome is Outcome.MODEL:
                e = res.entry
                source = None if e.provider == GDM else (e.provider, e.tool, e.entry)
                body, _ = pdb_to_backbone_cif(res.acc, res.pdb, source)
                if body is None:
                    unparsed.append(res.acc)
                else:
                    blob = gzip.compress(body.encode(), 9)
                    p = structure_path(web, res.acc)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(blob)
                    record.write(f"{res.acc}\n")
                    record.flush()
                    entry_record.write(e.row(res.acc))
                    entry_record.flush()
                    total_bytes += len(blob)
                    key = f"{e.provider}: {e.tool}"
                    sources[key] = sources.get(key, 0) + 1
            if n % 200 == 0:
                rate = n / (time.time() - started)
                left = (len(todo) - n) / max(rate, 1e-6)
                print(f"  {n:,} of {len(todo):,}, {rate:.2f}/s, {left/60:.1f} min left",
                      flush=True)
    written = sum(sources.values())

    # The dashboard reads these counts out of the manifest, so they move with the files.
    mf_path = web / "manifest.json"
    mf = json.loads(mf_path.read_text())
    have = sum(1 for acc in lookup if structure_path(web, acc).exists())
    mf["counts"]["structures"] = have
    mf["counts"]["no_structure"] = len(lookup) - have
    # The list is the record, not a running count, so a second run cannot double it.
    from_ebi = set(from_ebi_path.read_text().split())
    from_ebi_path.write_text("".join(f"{x}\n" for x in sorted(from_ebi)))
    mf["counts"]["structures_from_ebi"] = len(from_ebi)
    rows = [line.split("\t") for line in entries_path.read_text().splitlines()[1:]]
    mf["counts"]["structures_other_providers"] = sum(1 for r in rows if r[2] != GDM)
    # The site prints this note as the reason for the proteins without a model, so it may claim
    # only what this run measured.
    day = time.strftime("%Y-%m-%d")
    reasons = []
    if counts[Outcome.NO_ENTRY]:
        reasons.append(f"For {counts[Outcome.NO_ENTRY]:,}, the AlphaFold DB API had no entry "
                       f"on {day}.")
    if counts[Outcome.NO_MATCH]:
        reasons.append(f"For {counts[Outcome.NO_MATCH]:,}, AlphaFold DB has entries, but none "
                       f"covers the whole Swiss-Prot sequence ({day}).")
    if errors:
        reasons.append(f"For {len(errors):,}, the request to EBI failed after {TRIES} tries, "
                       "so it is not known if a model exists.")
    if unparsed:
        reasons.append(f"For {len(unparsed):,}, the model had no backbone atoms to extract.")
    mf["counts"]["no_structure_note"] = " ".join(reasons)
    mf_path.write_text(json.dumps(mf, indent=2) + "\n")

    # Stage 4 reads missing.txt for the same two counts, so it has to agree with the files.
    still = [acc for acc in sorted(lookup) if not structure_path(web, acc).exists()]
    if a.stage6:
        (a.stage6 / "missing.txt").write_text("".join(f"{x}\n" for x in still))

    out = {
        "stage": "6b-structure-backfill",
        "built": day,
        "source": API,
        "requested": len(todo),
        "written": written,
        "no_entry": counts[Outcome.NO_ENTRY],
        "no_match": counts[Outcome.NO_MATCH],
        "errors": len(errors),
        "unparsed": len(unparsed),
        "error_kinds": {k: sum(1 for e in errors.values() if e == k)
                        for k in sorted(set(errors.values()))},
        "errors_file": "structures_fetch_errors.tsv" if errors else None,
        "sources": dict(sorted(sources.items())),
        "bytes": total_bytes,
        "seconds": round(time.time() - started, 1),
        # Relative, because this file goes into the public release (see build_indexes.py).
        "missing_txt_rewritten": os.path.relpath(a.stage6 / "missing.txt") if a.stage6 else None,
        "structures_now": have,
        "no_structure_now": len(lookup) - have,
        "script": "dashboard/precompute/fetch_missing_structures.py",
    }
    # Every failed accession with its last error, so the next run or a reader can check them.
    (web / "structures_fetch_errors.tsv").write_text(
        "".join(f"{acc}\t{err}\n" for acc, err in sorted(errors.items())))
    (web / "structures_backfill.json").write_text(json.dumps(out, indent=2) + "\n")
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
