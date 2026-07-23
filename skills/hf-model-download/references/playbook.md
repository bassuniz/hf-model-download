# Model Download Methods (V100 nodes) — Replication Guide

Resilient methods used to pull large model repos (10–100+ GB) from Hugging Face onto
the GPU nodes over slow/flaky links (~1–2 MB/s), plus durable node-to-node copies over LAN.

Developed on RHEL-family GPU nodes (Tesla V100-class, large `/home`, a 1 GbE
management subnet with faster NICs present but unconfigured), but nothing here is
site-specific. Substitute your own `user@host`, destination paths, and network
interface for the placeholders throughout.

---

## 1. Tools needed

| Tool | Purpose | Install |
|------|---------|---------|
| `aria2` (`aria2c`) ≥1.37 | The reliable downloader (segmented + control-file resume) | via micromamba env |
| `micromamba` | Isolated env holding `aria2`, `hf`, python | `~/.local/bin/micromamba`, `MAMBA_ROOT_PREFIX=$HOME/micromamba` |
| `hf` CLI (`huggingface_hub` ≥1.20) | Fallback for **Xet-backed** repos (`hf download`) | `pip install huggingface_hub` |
| `python3` + `curl` | Query the HF API for file list & exact sizes | system |
| `systemd --user` + `loginctl enable-linger` | Durable background service (survives logout/SSH drop) | system |
| `tmux` | Durable background session (alternative to systemd) | system |
| `rsync` ≥3.x + `ssh` | Node-to-node copy over LAN | system |
| `sshpass` | Non-interactive SSH from the orchestrating machine | local only |

Two env-vars that matter:
- `export HF_HUB_DISABLE_XET=1` — forces plain-HTTPS resolve URLs (the Xet client **hangs** on these links).
- `export XDG_RUNTIME_DIR=/run/user/$(id -u)` — required for `systemctl --user` over a non-login SSH session.

---

## 2. Decide the method per repo

```
Is the repo Xet-backed?  (download attempt 302-redirects to us.aws.cdn.hf.co/xet-bridge-us/…)
├── NO  → aria2 multi-connection works.
│         ├── many files → Method A (multi-file, -j3 -x4 -s4)
│         └── one big file → Method B (single-file, -x8)
└── YES → multi-connection aria2 FAILS (errorCode=22, per-range presigned URLs).
          hf_xet client hangs → avoid.  Use aria2 SINGLE connection (-x1 -s1):
          ├── one big file  → Method C
          └── many files    → Method D (multi-file input list + -j1 -x1 -s1)
```

⚠️ Check Xet on a **real weight shard**, not `config.json` — small files resolve via
`/api/resolve-cache/…` (plain HTTPS) even in Xet repos, so `config.json` looks non-Xet
while the `.safetensors` shards 302 to `us.aws.cdn.hf.co/xet-bridge-us/…`. Test the shard:
```bash
curl -sI ".../resolve/main/model-00001-of-00003.safetensors?download=true" | grep -i '^location'
```

Get the file list + exact byte sizes first (drives integrity checks later):

```bash
curl -s "https://huggingface.co/api/models/<ORG>/<REPO>?blobs=true" | python3 -c '
import sys,json
d=json.load(sys.stdin); tot=0
for s in d.get("siblings",[]):
    sz=s.get("size") or 0; tot+=sz
    print("%10.3f GB  %s" % (sz/1e9, s["rfilename"]))
print("TOTAL %.2f GB, %d files" % (tot/1e9, len(d.get("siblings",[]))))
'
```

---

## 3. Method A — multi-file repo (safetensors), durable via systemd

For repos with many shards (e.g. `Qwen/Qwen3.6-35B-A3B-FP8`, `…/DeepSeek-V4-Flash-180B`).
Generates an aria2 input file from the HF API (preserves sub-dirs), loops forever resuming.

`~/dl_<name>.sh`:
```bash
#!/bin/bash
export PATH="$HOME/.local/bin:$PATH"; export MAMBA_ROOT_PREFIX="$HOME/micromamba"
export HF_HUB_DISABLE_XET=1
REPO="<ORG>/<REPO>"; DEST="$HOME/models/<REPO_BASENAME>"; mkdir -p "$DEST"
curl -s "https://huggingface.co/api/models/$REPO" | python3 -c "
import sys,json
d=json.load(sys.stdin); repo=\"$REPO\"; dest=\"$DEST\"
for s in d.get(\"siblings\",[]):
    f=s[\"rfilename\"]
    print(f\"https://huggingface.co/{repo}/resolve/main/{f}?download=true\")
    print(f\"  out={f}\"); print(f\"  dir={dest}\")
" > ~/<name>_input.txt
for a in $(seq 1 4000); do
  echo "=== aria2 pass $a @ $(date +%H:%M:%S) ==="
  micromamba run -n dl aria2c -i ~/<name>_input.txt -c \
    --file-allocation=none -j3 -x4 -s4 \
    --max-tries=5 --retry-wait=8 --timeout=30 --console-log-level=warn
  [ $? -eq 0 ] && { echo "=== DONE rc=0 ==="; exit 0; }
  echo "resuming in 6s..."; sleep 6
done
```

Launch as a **durable** user service (survives SSH disconnect, VPN drop, logout):
```bash
loginctl enable-linger $USER                  # once per machine
export XDG_RUNTIME_DIR=/run/user/$(id -u)
chmod +x ~/dl_<name>.sh
systemd-run --user --unit=<name>dl \
  bash -c "exec ~/dl_<name>.sh > ~/dl_<name>.log 2>&1"

systemctl --user is-active <name>dl.service    # status
systemctl --user restart <name>dl.service      # if it died with sidecars still present
```

Key aria2 flags:
- `-c` — continue/resume using the per-file `.aria2` control file (**the** reliable resume).
- `--file-allocation=none` — no pre-allocation (otherwise a sparse full-size file masks "is it done?").
- `-j3 -x4 -s4` — 3 files at once, 4 connections each (only safe for **non-Xet** repos).

---

## 4. Method B — single large file, non-Xet, via tmux

For one big file from a normal-LFS repo. `~/dl_<name>.sh`:
```bash
#!/bin/bash
export PATH="$HOME/.local/bin:$PATH"; export MAMBA_ROOT_PREFIX="$HOME/micromamba"
export HF_HUB_DISABLE_XET=1
REPO="<ORG>/<REPO>"; FILE="<file.gguf>"; DEST="$HOME/models"; mkdir -p "$DEST"
URL="https://huggingface.co/$REPO/resolve/main/$FILE?download=true"
for a in $(seq 1 2000); do
  echo "=== pass $a @ $(date +%H:%M:%S) ==="
  micromamba run -n dl aria2c -x8 -s8 -k1M -c --file-allocation=none \
    --max-tries=5 --retry-wait=8 --timeout=30 --console-log-level=warn \
    -d "$DEST" -o "$FILE" "$URL"
  [ $? -eq 0 ] && { echo "=== DONE rc=0 ==="; exit 0; }
  echo "resuming in 6s..."; sleep 6
done
```
```bash
tmux new-session -d -s dl-<name> "bash ~/dl_<name>.sh >> ~/dl_<name>.log 2>&1"
```
(tmux survives SSH/VPN drops but **not** a node reboot; systemd+linger survives both.)

---

## 5. Method C — single large file from a **Xet-backed** repo ⚠️

Xet repos (e.g. `unsloth/Qwen3.6-35B-A3B-MTP-GGUF`) break the usual approaches:

- `aria2 -x8` → **errorCode=22**. Multi-connection issues parallel byte-range requests,
  but HF's Xet bridge hands back a presigned URL locked to *one* range → other connections rejected.
- `hf download` with `hf_xet` installed → **hangs** (cache + output frozen at 0 B/s).
- `hf download` plain (Xet disabled) → works but **does not resume across process restarts**
  (it abandons the temp file and starts fresh — fragile on a blippy link).

**Working method: aria2 with a SINGLE connection** (`-x1 -s1`). One open-ended range request →
Xet presigns it correctly. Plus a proper `.aria2` control file for byte-accurate resume.

```bash
#!/bin/bash
export PATH="$HOME/.local/bin:$PATH"; export MAMBA_ROOT_PREFIX="$HOME/micromamba"
REPO="<ORG>/<REPO>"; FILE="<file.gguf>"; DEST="$HOME/models/<REPO_BASENAME>"; mkdir -p "$DEST"
URL="https://huggingface.co/$REPO/resolve/main/$FILE?download=true"
for a in $(seq 1 4000); do
  echo "=== aria2(x1) pass $a @ $(date +%H:%M:%S) ==="
  micromamba run -n dl aria2c -x1 -s1 -k1M -c --file-allocation=none \
    --max-tries=5 --retry-wait=8 --timeout=30 --lowest-speed-limit=100K \
    --console-log-level=warn -d "$DEST" -o "$FILE" "$URL"
  [ $? -eq 0 ] && { echo "=== DONE rc=0 ==="; exit 0; }
  echo "resuming in 6s..."; sleep 6
done
```
- `--lowest-speed-limit=100K` — aria2 self-aborts a stalled connection; the loop then resumes
  automatically (no manual intervention).
- Single-stream ≈ link speed anyway (the link, not connection count, is the bottleneck here).

---

## 5b. Method D — multi-file **Xet-backed** repo (safetensors), durable via systemd ⚠️

For a repo that is **both** multi-shard **and** Xet-backed (e.g. `nvidia/Qwen3.6-27B-NVFP4`,
3 shards + configs, ~22 GB). Method A's structure (input list, durable loop) but with
Method C's Xet-safe single-connection flags. In testing, `nvidia/Qwen3.6-27B-NVFP4`
pulled cleanly this way (~4.5 h @ ~1.3 MB/s, zero `errorCode=22`).

`~/dl_<name>.sh`:
```bash
#!/bin/bash
export PATH="$HOME/.local/bin:$PATH"; export MAMBA_ROOT_PREFIX="$HOME/micromamba"
REPO="<ORG>/<REPO>"; DEST="$HOME/models/<REPO_BASENAME>"; mkdir -p "$DEST"
curl -s "https://huggingface.co/api/models/$REPO" | python3 -c "
import sys,json
d=json.load(sys.stdin); repo=\"$REPO\"; dest=\"$DEST\"
for s in d.get(\"siblings\",[]):
    f=s[\"rfilename\"]
    print(f\"https://huggingface.co/{repo}/resolve/main/{f}?download=true\")
    print(f\"  out={f}\"); print(f\"  dir={dest}\")
" > ~/<name>_input.txt
for a in $(seq 1 4000); do
  echo "=== aria2(x1) pass $a @ $(date +%H:%M:%S) ==="
  micromamba run -n dl aria2c -i ~/<name>_input.txt -c \
    --file-allocation=none -j1 -x1 -s1 -k1M \
    --max-tries=5 --retry-wait=8 --timeout=30 --lowest-speed-limit=100K \
    --console-log-level=warn
  [ $? -eq 0 ] && { echo "=== DONE rc=0 @ $(date +%H:%M:%S) ==="; exit 0; }
  echo "resuming in 6s..."; sleep 6
done
```
Launch as the durable user service exactly as in Method A (`systemd-run --user --unit=…`).

Why these flags (differ from Method A):
- `-j1 -x1 -s1` — the Xet bridge presigns **one range per file**, so any multi-connection
  (`-x>1`) → `errorCode=22`. Single connection per file is mandatory. (`-j>1` *could* work
  since each file gets its own presigned URL, but the link is the bottleneck anyway and `-j1`
  keeps it simple/robust.)
- `--lowest-speed-limit=100K` — aria2 self-aborts a stalled socket; the loop resumes from the
  `.aria2` control file. Do **not** set `HF_HUB_DISABLE_XET=1` — it's a client-lib flag with
  no effect on aria2 (the resolve URL 302s to Xet regardless).
- Observed behaviour: with `-j1`, aria2 downloads shards roughly in order but will drop a slow
  shard mid-flight and move to the next, returning later — every shard keeps its own `.aria2`
  control file, so nothing is lost. Shards finish out of order; that's normal.

Verify as a multi-file repo (Section 7), plus check the safetensors header on each shard:
```bash
# 8-byte little-endian header length, then the JSON must start with '{'
python3 -c "import struct,sys;print(struct.unpack('<Q',open(sys.argv[1],'rb').read(8))[0])" \
  "$DEST/model-00001-of-00003.safetensors"
# and confirm the index references only shards that exist:
python3 -c "import json,os;d='$DEST';m=json.load(open(d+'/model.safetensors.index.json'));\
print(all(os.path.exists(d+'/'+s) for s in set(m['weight_map'].values())))"
```

---

## 6. Monitoring (do NOT trust `du` for resumed single-file aria2)

- **Multi-file (Method A):** `du` is fine. Track `du -sB1 $DEST` vs total, count
  `find $DEST -name '*.safetensors' | wc -l`, and `.aria2` sidecars (`find $DEST -name '*.aria2'`).
- **Multi-file single-conn (Method D):** `du` **overcounts** mid-download — the in-flight shard
  is sparsely allocated near its final size, so `du` can read ~21 GB while real bytes are ~17 GB.
  Trust per-shard `stat -c%s` and the `[OK]` (no `.aria2` sidecar) transition per shard instead;
  a shard is done when its size == the exact HF API size and its `.aria2` file is gone.
- **Single-file resumed aria2 (Methods B/C):** `du -B1` counts **sparse-allocated blocks** and can
  sit flat (or *above* real progress) while aria2 fills earlier gaps → reads as a false stall.
  Read aria2's own log line instead:
  ```bash
  tail -40 ~/dl_<name>.log | grep -oE '[0-9.]+GiB/[0-9]+GiB\([0-9]+%\) CN:[0-9]+ DL:[0-9.]+[KM]iB' | tail -1
  ```
  Only kick a hung socket (`pkill -f "aria2c.*<FILE>"`; loop resumes from `.aria2`) if that log
  line is unchanged **and** `DL:0` for two consecutive checks.

---

## 7. Integrity verification (before declaring "done")

A download is only complete when **all** of these hold — sizes/preallocation can otherwise lie:

```bash
# Multi-file:
grep -c "DONE rc=0" ~/dl_<name>.log          # ==1
find $DEST -name '*.aria2' | wc -l            # ==0  (no control files left)
find $DEST -name '*.safetensors' | wc -l      # == expected shard count
du -sB1 $DEST                                  # == TOTAL bytes from the HF API

# Single GGUF file:
[ ! -f "$F.aria2" ] && grep -q "DONE rc=0" log # no sidecar + done
stat -c%s "$F"                                  # == exact size from HF API
head -c4 "$F"                                   # == "GGUF" (magic)
tail -c 1048576 "$F" | tr -d '\0' | wc -c       # >0  (last 1 MB is real data, not zero-fill)
```
Dotfiles (`.gitattributes`, `.msc`, etc.) are often absent from the API list — a missing
*non-model* file does not mean the model is incomplete.

---

## 8. Node-to-node copy (LAN, ~110 MB/s on 1 GbE)

Direct node→node beats re-downloading. One-time key setup, then `rsync` over SSH in tmux.

```bash
# 1. one-time: key from SOURCE node so it can SSH to DEST node passwordless
#    (run ssh-keygen on source, append source's id_ed25519.pub to dest ~/.ssh/authorized_keys)

# 2. transfer script on the SOURCE node (resumable, preserves dir structure):
DST="<user>@<DEST_IP>:~/models/"
SSHOPT="-o StrictHostKeyChecking=no -o BatchMode=yes -c aes128-gcm@openssh.com"
for it in "$HOME/models/<itemA>" "$HOME/models/<itemB.gguf>"; do
  echo "=== $(date +%H:%M:%S) rsync: $(basename "$it") ==="
  rsync -aP --partial --inplace --exclude='.cache' --exclude='*.aria2' \
    -e "ssh $SSHOPT" "$it" "$DST"
done
echo "=== ALL XFER DONE rc=0 ==="
```
```bash
tmux new-session -d -s xfer "bash ~/xfer.sh >> ~/xfer.log 2>&1"
```
- `--partial --inplace` → resume; `--exclude='.cache' '*.aria2'` → skip HF/aria2 junk.
- `-c aes128-gcm@openssh.com` → fast cipher; on 1 GbE the link is the limit (~110 MB/s) anyway.
- Measure throughput first: `dd if=/dev/zero bs=1M count=3000 | ssh <dest> 'cat >/dev/null'` (timed).
- Check the real path's link speed: `cat /sys/class/net/<iface>/speed`; confirm route with
  `ip route get <dest_ip>` (confirm the route rides the fast link, not an unconfigured NIC).

---

## 9. Lessons / gotchas

- **`curl -C -` is unreliable** for resume (restarts on non-206 responses). Use aria2's `.aria2`
  control file — it is the dependable resume mechanism.
- **`--file-allocation=none`** is important: pre-allocation creates a full-size sparse file that
  masks completion and confuses `du`-based monitoring.
- **Xet repos**: multi-conn aria2 fails, `hf_xet` hangs → single-conn aria2 is the answer.
- **`du` ≠ progress** on resumed single-file aria2 (sparse blocks). Trust the aria2 log line.
- **Durability**: `systemd --user` + `loginctl enable-linger` survives logout/VPN/SSH drop **and**
  reboot. tmux survives drops but not reboot. Neither depends on your laptop staying connected.
- **FP8 / AWQ / NVFP4** quant formats need sm_75+/sm_89+ and **won't run on V100 (sm_70)** — these
  are download-only on these nodes.
