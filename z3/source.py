"""The pinned source data: the complete Z1 input plus communication_records (assignment, section 2).

    python -m z3.source                # download what is missing, write source-manifest.json
    python -m z3.source --verify-only  # offline: check every file's size, SHA-256 and row count
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import duckdb

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_ROOT = PROJECT_ROOT / "data"  # shards are in data/data/<layer>/
MANIFEST_PATH = PROJECT_ROOT / "source-manifest.json"
REPO_ID = "kabasshouse/epstein-data"
REVISION = "133ef9f0a539fafc270cde8fa8638dc38d89968d"
DOCUMENTATION = ("README.md", "LICENSE", "PROVENANCE.md")

LAYERS = {  # layer: (shards, source rows), from the assignment
    "documents": (15, 1_424_673),
    "chunks": (11, 2_193_090),
    "entities": (18, 10_629_198),
    "persons": (1, 1_614),
    "kg_entities": (1, 467),
    "kg_relationships": (1, 2_198),
    "derived_events": (1, 3_038),
    "event_participants": (1, 5_751),
    "event_sources": (1, 21_910),
    "financial_transactions": (1, 49_770),
    "communication_records": (1, 128),
    "curated_docs": (1, 5_766),
    "provenance/runs": (1, 123),
    "provenance/files": (3, 1_387_775),
}


def expected_files() -> dict[str, str]:
    """Shard path -> layer, e.g. data/chunks/chunks-00003-of-00011.parquet -> chunks."""
    return {f"data/{layer}/{layer.split('/')[-1]}-{i:05d}-of-{count:05d}.parquet": layer
            for layer, (count, _) in LAYERS.items() for i in range(count)}


def sha256_of(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def row_count(con, path: Path) -> int:
    return con.execute("SELECT count(*) FROM read_parquet(?)", [str(path)]).fetchone()[0]


def load_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def layer_paths(manifest: dict, layer: str) -> list[str]:
    return [str(DATA_ROOT / f["path"]) for f in manifest["files"] if f["layer"] == layer]


def verify(manifest: dict) -> None:
    """Every prescribed file is present with the manifest's size, hash and row count."""
    if (manifest["repo_id"], manifest["revision"]) != (REPO_ID, REVISION):
        raise ValueError("The manifest is not for the prescribed repository and revision")
    if {f["path"] for f in manifest["files"]} != set(expected_files()):
        raise ValueError("The manifest does not list exactly the 57 prescribed shards")
    with duckdb.connect() as con:
        for entry in manifest["files"] + manifest["documentation"]:
            path = DATA_ROOT / entry["path"]
            if path.stat().st_size != entry["bytes"] or sha256_of(path) != entry["sha256"]:
                raise ValueError(f"File differs from the manifest: {entry['path']}")
            if "row_count" in entry and row_count(con, path) != entry["row_count"]:
                raise ValueError(f"Row count differs from the manifest: {entry['path']}")
    for layer, (_, rows) in LAYERS.items():
        if sum(f["row_count"] for f in manifest["files"] if f["layer"] == layer) != rows:
            raise ValueError(f"{layer} does not have the prescribed {rows} rows")


def download() -> dict:
    """Download missing or changed files of the pinned revision and write the manifest."""
    from huggingface_hub import HfApi, hf_hub_download

    remote = {entry.path: entry for entry in HfApi().list_repo_tree(
        REPO_ID, repo_type="dataset", revision=REVISION, recursive=True)}
    required = expected_files()
    files, documentation = [], []
    with duckdb.connect() as con:
        for relative in [*DOCUMENTATION, *sorted(required)]:
            upstream = remote[relative]
            upstream_hash = upstream.lfs.sha256 if upstream.lfs else None
            path = DATA_ROOT / relative
            present = (path.exists() and path.stat().st_size == upstream.size
                       and (upstream_hash is None or sha256_of(path) == upstream_hash))
            if not present:
                hf_hub_download(REPO_ID, relative, repo_type="dataset", revision=REVISION, local_dir=DATA_ROOT)
                print("downloaded", relative)
            entry = {"path": relative, "bytes": path.stat().st_size, "sha256": sha256_of(path)}
            if upstream_hash and entry["sha256"] != upstream_hash:
                raise RuntimeError(f"Downloaded file differs from the pinned revision: {relative}")
            if relative in required:
                files.append(entry | {"layer": required[relative], "row_count": row_count(con, path)})
            else:
                documentation.append(entry)
    manifest = {"repo_id": REPO_ID, "revision": REVISION, "files": files, "documentation": documentation}
    verify(manifest)
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--verify-only", action="store_true")
    if parser.parse_args().verify_only:
        verify(load_manifest())
        print("Source verified: 57 shards, sizes, hashes and row counts match the manifest")
    else:
        manifest = download()
        print(f"Source ready: {len(manifest['files'])} shards, "
              f"{sum(f['row_count'] for f in manifest['files']):,} rows")
