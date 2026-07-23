#!/usr/bin/env python3
"""Analyze a Hugging Face repo: file list + sizes, Xet-backed detection, method recommendation.

Usage:
    python3 hf_repo_info.py ORG/REPO [--file FILENAME] [--json]

Outputs a human-readable report by default, or JSON with --json.
The Xet probe follows the redirect of the LARGEST weight file (never config.json —
small files resolve via plain HTTPS even in Xet repos and give a false negative).

Runs on the orchestrating machine (needs outbound HTTPS to huggingface.co).
Xet-backedness is a property of the repo, so probing locally is valid even when
the download will run on a remote node.
"""
import argparse
import json
import sys
import urllib.request
import urllib.error

WEIGHT_EXTS = (".safetensors", ".gguf", ".bin", ".pt", ".onnx")


def api_files(repo: str):
    url = f"https://huggingface.co/api/models/{repo}?blobs=true"
    with urllib.request.urlopen(url, timeout=30) as r:
        d = json.load(r)
    files = [
        {"name": s["rfilename"], "size": s.get("size") or 0}
        for s in d.get("siblings", [])
    ]
    return files


def probe_xet(repo: str, filename: str) -> dict:
    """HEAD the resolve URL without following redirects; inspect Location."""
    url = f"https://huggingface.co/{repo}/resolve/main/{filename}?download=true"

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(url, method="HEAD")
    location = ""
    try:
        opener.open(req, timeout=30)
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location", "") or ""
    is_xet = "xet-bridge" in location or "cdn.hf.co/xet" in location
    return {"probe_file": filename, "location": location, "xet": is_xet}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("repo", help="ORG/REPO")
    ap.add_argument("--file", help="only this file will be downloaded (single-file mode)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    files = api_files(args.repo)
    if not files:
        print(f"ERROR: no files returned for {args.repo} (gated/private repo or typo?)", file=sys.stderr)
        sys.exit(1)

    total = sum(f["size"] for f in files)
    weights = [f for f in files if f["name"].endswith(WEIGHT_EXTS)]

    if args.file:
        target = next((f for f in files if f["name"] == args.file), None)
        if target is None:
            print(f"ERROR: {args.file} not found in {args.repo}", file=sys.stderr)
            sys.exit(1)
        probe_target = args.file
        multi_file = False
    else:
        # probe the largest weight file; fall back to largest file overall
        pool = weights or files
        probe_target = max(pool, key=lambda f: f["size"])["name"]
        multi_file = len(weights) > 1 or (len(weights) <= 1 and len(files) > 3)

    probe = probe_xet(args.repo, probe_target)

    if probe["xet"]:
        method = "D" if multi_file else "C"
    else:
        method = "A" if multi_file else "B"

    result = {
        "repo": args.repo,
        "total_bytes": total,
        "total_gb": round(total / 1e9, 2),
        "file_count": len(files),
        "weight_file_count": len(weights),
        "xet": probe["xet"],
        "probe": probe,
        "multi_file": multi_file,
        "recommended_method": method,
        "files": files,
    }

    if args.json:
        json.dump(result, sys.stdout, indent=2)
        print()
    else:
        for f in files:
            print(f"{f['size']/1e9:10.3f} GB  {f['name']}")
        print(f"TOTAL {total/1e9:.2f} GB, {len(files)} files")
        print(f"Xet-backed: {probe['xet']}  (probed {probe_target})")
        print(f"Recommended method: {method}")


if __name__ == "__main__":
    main()
