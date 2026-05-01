#!/usr/bin/env python3
"""
redis_enterprise_replicate.py
=============================

Build a Redis Enterprise Service Broker tile clone (e.g. "perflab") from an
upstream .pivotal, performing the following:

  * Suffix the product name in metadata.yml
  * Suffix the release name in metadata.yml (top-level + provides + job templates)
  * Rename the release tarball file
  * Repack the release tarball with a modified release.MF (name field)
  * Suffix the CF broker registration name and service_name in the embedded
    broker_registrar manifest
  * Recompute sha1/sha256 of the repacked release tarball and update metadata
  * Re-zip into a new .pivotal

Mutations are applied as targeted text replacements (not full YAML round-trip)
to avoid reformatting metadata.yml in ways that could surprise OpsMan or
make diffs unreviewable. Each replacement asserts an exact match count, so if
the upstream metadata changes shape unexpectedly, the script fails loudly
rather than silently producing a broken tile.

Tested target: redislabs-service-broker upstream tile, metadata_version 1.8,
product_version 7.8.4950000002.

Usage:
  # Always start with a dry run
  python3 redis_enterprise_replicate.py \\
      --src redis-enterprise-7.8.495.pivotal \\
      --suffix perflab --dry-run

  # Then write the output
  python3 redis_enterprise_replicate.py \\
      --src redis-enterprise-7.8.495.pivotal \\
      --suffix perflab \\
      --out redis-enterprise-perflab-7.8.495.pivotal

Prerequisites:
  pip install pyyaml
"""

import argparse
import hashlib
import io
import re
import shutil
import sys
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("PyYAML required: pip install pyyaml")


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Suffix validation: must be safe for use in BOSH release names, CF broker
# names, and OpsMan product slugs. Conservative pattern.
SUFFIX_PATTERN = re.compile(r"^[a-z][a-z0-9]{0,9}$")

# The upstream tile's identifiers we expect to find. If the upstream tile
# changes these, the script will fail an assertion and we know we need to
# update the rename map rather than silently producing a broken tile.
EXPECTED = {
    "product_name": "redislabs-service-broker",
    "release_name": "redislabs-service-broker",
    "broker_name": "redislabs-broker",
    "service_name": "redislabs",
}


# ---------------------------------------------------------------------------
# Mutation plan
# ---------------------------------------------------------------------------

@dataclass
class TextMutation:
    """A text replacement on metadata.yml with an asserted match count."""
    description: str
    pattern: str        # raw regex string (compiled with re.MULTILINE)
    replacement: str    # may contain {suffix}; .format(suffix=...) applied later
    expected_count: int


def build_mutations(suffix: str) -> list[TextMutation]:
    """Build the list of text mutations to apply to metadata.yml."""
    s = suffix
    return [
        TextMutation(
            "top-level product name",
            r"^name: redislabs-service-broker$",
            f"name: redislabs-service-broker-{s}",
            expected_count=1,
        ),
        TextMutation(
            "top-level product label",
            r"^label: Redis Enterprise Service Broker$",
            f"label: Redis Enterprise Service Broker ({s})",
            expected_count=1,
        ),
        TextMutation(
            "releases[] entry name",
            r"^  name: redislabs-service-broker$",
            f"  name: redislabs-service-broker-{s}",
            expected_count=1,
        ),
        TextMutation(
            "provides_product_versions[] entry name",
            r"^- name: redislabs-service-broker$",
            f"- name: redislabs-service-broker-{s}",
            expected_count=1,
        ),
        TextMutation(
            "release file reference",
            r"^- file: redislabs-service-broker-(\d[\d.]*)\.tgz$",
            f"- file: redislabs-service-broker-{s}-" + r"\1.tgz",
            expected_count=1,
        ),
        TextMutation(
            "job template release reference",
            r"^    release: redislabs-service-broker$",
            f"    release: redislabs-service-broker-{s}",
            expected_count=4,  # broker, registrar, deregistrar, smoke-test
        ),
        TextMutation(
            "broker registration name",
            r"^      name: redislabs-broker$",
            f"      name: redislabs-{s}-broker",
            expected_count=2,  # appears in broker job manifest + registrar errand manifest
        ),
        TextMutation(
            "service marketplace name",
            r"^      service_name: redislabs$",
            f"      service_name: redislabs-{s}",
            expected_count=2,
        ),
    ]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def sha_bytes(data: bytes, algo: str) -> str:
    h = hashlib.new(algo)
    h.update(data)
    return h.hexdigest()


def sha_file(path: Path, algo: str) -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def apply_mutations(text: str, mutations: list[TextMutation]) -> tuple[str, list[str]]:
    """Apply each mutation; verify expected match count; return new text + log."""
    log = []
    for m in mutations:
        pattern = re.compile(m.pattern, re.MULTILINE)
        matches = pattern.findall(text)
        if len(matches) != m.expected_count:
            raise RuntimeError(
                f"mutation '{m.description}': expected {m.expected_count} match(es) "
                f"but found {len(matches)}. Pattern: {m.pattern!r}. "
                f"This usually means the upstream tile structure changed; the "
                f"rename map needs updating."
            )
        text = pattern.sub(m.replacement, text)
        log.append(f"  ✓ {m.description}: {m.expected_count} replacement(s)")
    return text, log


def repack_release_tarball(src_tgz: Path, dst_tgz: Path, suffix: str) -> dict:
    """Open src .tgz, modify release.MF (name field), write to dst .tgz.

    Preserves all other contents, member order, mtime, mode. Returns dict
    with old/new release identity and digests.
    """
    info = {}
    with tarfile.open(src_tgz, mode="r:gz") as src:
        members = src.getmembers()
        # Find release.MF
        mf_member = next((m for m in members if m.name in ("release.MF", "./release.MF")), None)
        if mf_member is None:
            raise RuntimeError(f"release.MF not found in {src_tgz}")
        mf_bytes = src.extractfile(mf_member).read()
        mf_data = yaml.safe_load(mf_bytes)
        info["old_release_name"] = mf_data.get("name")
        info["release_version"] = mf_data.get("version")

        if mf_data.get("name") != EXPECTED["release_name"]:
            raise RuntimeError(
                f"release.MF inside {src_tgz.name} has name={mf_data.get('name')!r}, "
                f"expected {EXPECTED['release_name']!r}"
            )

        new_name = f"{EXPECTED['release_name']}-{suffix}"
        mf_data["name"] = new_name
        info["new_release_name"] = new_name

        # Re-serialize release.MF preserving common BOSH conventions
        new_mf_bytes = yaml.safe_dump(mf_data, default_flow_style=False, sort_keys=False).encode()

        # Write the new tarball, replacing release.MF, preserving everything else
        dst_tgz.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(dst_tgz, mode="w:gz") as dst:
            for m in members:
                if m.name in ("release.MF", "./release.MF"):
                    new_member = tarfile.TarInfo(name=m.name)
                    new_member.size = len(new_mf_bytes)
                    new_member.mtime = m.mtime
                    new_member.mode = m.mode
                    new_member.type = m.type
                    new_member.uid = m.uid
                    new_member.gid = m.gid
                    new_member.uname = m.uname
                    new_member.gname = m.gname
                    dst.addfile(new_member, io.BytesIO(new_mf_bytes))
                else:
                    extracted = src.extractfile(m) if m.isfile() else None
                    dst.addfile(m, extracted)

    info["src_size"] = src_tgz.stat().st_size
    info["dst_size"] = dst_tgz.stat().st_size
    info["src_sha1"] = sha_file(src_tgz, "sha1")
    info["dst_sha1"] = sha_file(dst_tgz, "sha1")
    info["src_sha256"] = sha_file(src_tgz, "sha256")
    info["dst_sha256"] = sha_file(dst_tgz, "sha256")
    return info


def update_metadata_release_digest(text: str, new_filename: str, new_sha1: str) -> str:
    """Patch the release entry's sha1 to match the repacked tarball."""
    # Match the sha1 that immediately follows our (now renamed) file: line in releases
    pattern = re.compile(
        rf"^(- file: {re.escape(new_filename)}\n  name: [^\n]+\n  sha1: )[a-f0-9]+",
        re.MULTILINE,
    )
    new_text, n = pattern.subn(rf"\g<1>{new_sha1}", text)
    if n != 1:
        raise RuntimeError(f"could not patch sha1 for {new_filename}; pattern matched {n} time(s)")
    return new_text


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--src", required=True, type=Path, help="source upstream .pivotal")
    ap.add_argument("--suffix", required=True, help="suffix to append (e.g. 'perflab')")
    ap.add_argument("--out", type=Path, help="output .pivotal (required unless --dry-run)")
    ap.add_argument("--dry-run", action="store_true",
                    help="show planned mutations without producing output")
    args = ap.parse_args()

    if not SUFFIX_PATTERN.match(args.suffix):
        sys.exit("--suffix must be 1-10 chars, lowercase alphanumeric, starting with a letter")
    if not args.dry_run and not args.out:
        sys.exit("--out is required unless --dry-run is set")
    if args.out and args.out.exists():
        sys.exit(f"refusing to overwrite existing file: {args.out}")
    if not args.src.exists():
        sys.exit(f"source not found: {args.src}")

    suffix = args.suffix
    print(f"=== Redis Enterprise tile replicator ===")
    print(f"source:  {args.src}")
    print(f"suffix:  {suffix}")
    print(f"output:  {args.out if args.out else '(dry-run)'}")
    print()

    with tempfile.TemporaryDirectory(prefix="redis-replicate-") as tmp:
        work = Path(tmp) / "tile"
        work.mkdir()

        # 1. Unpack
        print("[1] Unpacking source .pivotal")
        with zipfile.ZipFile(args.src) as zf:
            zf.extractall(work)

        # 2. Locate metadata
        md_files = list((work / "metadata").glob("*.yml"))
        if len(md_files) != 1:
            sys.exit(f"expected one file in metadata/, found {len(md_files)}")
        md_path = md_files[0]
        md_text = md_path.read_text()
        print(f"    metadata: metadata/{md_path.name} ({len(md_text):,} bytes)")

        # 3. Validate upstream identity
        if f"name: {EXPECTED['product_name']}\n" not in md_text:
            sys.exit(f"upstream metadata does not contain expected product name "
                     f"{EXPECTED['product_name']!r}; this script targets that tile.")

        # 4. Identify the release tarball
        releases_dir = work / "releases"
        tgz_files = list(releases_dir.glob("*.tgz"))
        if len(tgz_files) != 1:
            sys.exit(f"expected exactly one release tarball, found {len(tgz_files)}: {tgz_files}")
        src_tgz = tgz_files[0]
        version_match = re.match(rf"^{EXPECTED['release_name']}-(.+)\.tgz$", src_tgz.name)
        if not version_match:
            sys.exit(f"release tarball name {src_tgz.name!r} does not match expected pattern")
        version = version_match.group(1)
        new_tgz_name = f"{EXPECTED['release_name']}-{suffix}-{version}.tgz"
        print(f"    release:  {src_tgz.name} → {new_tgz_name}")
        print()

        # 5. Repack release tarball with renamed release.MF
        print("[2] Repacking release tarball with renamed release.MF")
        if args.dry_run:
            # In dry-run, repack to a temp file just to compute new digest, then discard
            temp_dst = Path(tmp) / "preview" / new_tgz_name
            info = repack_release_tarball(src_tgz, temp_dst, suffix)
        else:
            new_tgz_path = releases_dir / new_tgz_name
            info = repack_release_tarball(src_tgz, new_tgz_path, suffix)
            src_tgz.unlink()  # remove the original-named tarball from the unpacked tree
        print(f"    release.MF name: {info['old_release_name']} → {info['new_release_name']}")
        print(f"    version:         {info['release_version']}")
        print(f"    src sha1:  {info['src_sha1']}")
        print(f"    new sha1:  {info['dst_sha1']}")
        print(f"    src size:  {info['src_size']:,} bytes")
        print(f"    new size:  {info['dst_size']:,} bytes")
        print()

        # 6. Apply text mutations to metadata
        print("[3] Applying metadata mutations")
        mutations = build_mutations(suffix)
        new_md_text, mutation_log = apply_mutations(md_text, mutations)
        for line in mutation_log:
            print(line)

        # Patch the sha1 in the release entry to match the repacked tarball
        new_md_text = update_metadata_release_digest(
            new_md_text, new_tgz_name, info["dst_sha1"]
        )
        print(f"  ✓ release sha1 updated to match repacked tarball")
        print()

        if args.dry_run:
            print("[dry-run] No output written. Re-run without --dry-run to produce a tile.")
            return

        # 7. Write modified metadata
        md_path.write_text(new_md_text)

        # 8. Re-zip into output .pivotal
        print(f"[4] Building output .pivotal")
        with zipfile.ZipFile(args.out, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(work.rglob("*")):
                if path.is_file():
                    zf.write(path, arcname=path.relative_to(work))
        out_size = args.out.stat().st_size
        out_sha = sha_file(args.out, "sha256")
        print(f"    wrote:  {args.out}")
        print(f"    size:   {out_size:,} bytes")
        print(f"    sha256: {out_sha}")
        print()
        print("Done.")


if __name__ == "__main__":
    main()
