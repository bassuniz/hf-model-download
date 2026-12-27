---
name: hf-model-download
description: >
  Download Hugging Face model repos (10–100+ GB) resiliently onto a local or remote
  machine over slow/flaky links, with automatic Xet-backend detection, the correct
  aria2 method, durable background execution (systemd --user or tmux), correct
  progress monitoring, and byte-exact integrity verification. Use this skill whenever
  the user asks to download, pull, fetch, or mirror a model, GGUF, safetensors repo,
  or checkpoint from Hugging Face — especially onto a GPU node — even if they just say
  "get model X onto the remote node". Do NOT hand-roll curl/wget/hf-cli downloads for large
  models; naive methods silently fail on these links.
license: MIT
compatibility: "Claude Code, Codex, Cursor, and other Agent Skills-spec agents"
metadata:
  version: 1.0.0
---

# HF Model Download (resilient, local or remote)

Downloads large HF repos over links that drop, stall, and throttle (~1–2 MB/s).
The core ideas: aria2 `.aria2` control files are the only reliable resume mechanism;
Xet-backed repos reject multi-connection downloads; the download must run in a
durable unit that survives SSH/VPN drops; and `du` lies about progress.

Full background, rationale, and node-to-node copy instructions: `references/playbook.md`.

## Step 1 — Collect inputs

Required from the user (ask only for what's missing; infer the rest from context):

1. **Target machine**: `local` or `remote`.
   - If **remote**: IP address, SSH password, and username (e.g.
     `user@<NODE_IP>`; if the user gives only IP+password, ask for the username
     unless context makes it obvious).
2. **Repo** (`ORG/REPO`) and optionally a **single file** within it (e.g. one GGUF quant).
3. **Destination dir** — default `$HOME/models/<repo-basename>` on the target machine.

Pick a short **slug** `<name>` for the job (e.g. `qwen35fp8`) — it names the script,
log, input list, and systemd unit / tmux session.

## Step 2 — Execution contract (local vs remote)

All commands below run **on the target machine**.

- **Local**: run directly with Bash.
- **Remote**: run each command via a *single, short* SSH call:
  ```bash
  sshpass -p '<PASS>' ssh -o StrictHostKeyChecking=no <user>@<ip> '<command>'
  ```
  Copy files with `sshpass -p '<PASS>' scp -o StrictHostKeyChecking=no <local> <user>@<ip>:<remote>`.

  ⚠️ Remote discipline (learned the hard way):
  - **Never open parallel/stacked SSH sessions** — some nodes' sshd locks out on
    concurrent sessions. Serial, short calls only; long work lives in the durable unit.
  - **Never overwrite a script that is currently running** (bash reads scripts
    incrementally — overwriting corrupts the running process). Deploy fixes under a
    new filename and restart the unit pointing at it.

## Step 3 — Preflight on the target

Check in ONE combined call: `aria2c` availability (bare, or via
`micromamba run -n <env> aria2c`, e.g. an env named `dl` with
`MAMBA_ROOT_PREFIX=$HOME/micromamba`), free disk vs repo size (`df -h ~`), and
whether `systemd --user` works (`loginctl enable-linger $USER` once, then
`export XDG_RUNTIME_DIR=/run/user/$(id -u)`). If systemd --user is unusable, fall
back to tmux (survives disconnects but not reboot).

## Step 4 — Analyze the repo & pick the method

Run **from the orchestrating machine** (needs HTTPS to huggingface.co):

```bash
python3 scripts/hf_repo_info.py ORG/REPO [--file FILE.gguf] --json
```

This prints file list + exact byte sizes (save the total — verification needs it),
probes the **largest weight shard** for Xet redirection (never trust `config.json` —
small files resolve via plain HTTPS even in Xet repos), and recommends a method:

| | non-Xet | Xet-backed (`…xet-bridge…` redirect) |
|---|---|---|
| **many files** | **A**: `-j3 -x4 -s4` | **D**: `-j1 -x1 -s1` |
| **one big file** | **B**: `-x8 -s8` | **C**: `-x1 -s1` |

Why Xet forces single-connection: the Xet bridge presigns **one byte-range per URL**,
so any `-x>1` fails with `errorCode=22`; the `hf_xet` client hangs outright. Single
open-ended range works and the link (not connection count) is the bottleneck anyway.
`--lowest-speed-limit=100K` (methods C/D) makes aria2 self-abort a stalled socket so
the retry loop resumes it — no manual babysitting.

## Step 5 — Generate, deploy, launch

Generate the download script (writes a forever-resuming loop; exits 0 only on success):

```bash
python3 scripts/make_dl_script.py --repo ORG/REPO --method <A|B|C|D> --name <name> \
  [--file FILE] [--dest '$HOME/models/…'] [--micromamba-env dl] --out dl_<name>.sh
```

Deploy to the target's `~` (scp if remote), then launch **durably**:

**Preferred — systemd user unit** (survives SSH/VPN drop and logout. It does not survive a
reboot, because a `systemd-run` unit is transient: relaunch it and aria2 resumes from `.aria2`):
```bash
loginctl enable-linger $USER   # once per machine
export XDG_RUNTIME_DIR=/run/user/$(id -u)
chmod +x ~/dl_<name>.sh
systemd-run --user --unit=<name>dl bash -c "exec ~/dl_<name>.sh > ~/dl_<name>.log 2>&1"
```
Note: transient units **cannot** be restarted with `systemctl start` after they exit —
relaunch with `systemd-run` again (new unit name if the old one is still loaded, or
`systemctl --user reset-failed` first). Diagnose the network before restarting.

**Fallback — tmux** (survives disconnects, not reboot):
```bash
chmod +x ~/dl_<name>.sh
tmux new-session -d -s dl-<name> "bash ~/dl_<name>.sh >> ~/dl_<name>.log 2>&1"
```

Tell the user the download is running, its ETA at observed link speed, and that it
survives disconnects. Do NOT sit polling in a loop unless asked to babysit.

## Step 6 — Monitoring (don't trust `du`)

- Unit alive: `systemctl --user is-active <name>dl.service` (remember
  `XDG_RUNTIME_DIR`) or `tmux has-session -t dl-<name>`.
- **Method A** (multi-file, multi-conn): `du -sB1 $DEST` vs API total is fine; also
  count finished shards and remaining `.aria2` sidecars.
- **Methods B/C/D**: `du` counts sparse-allocated blocks and reads flat or *above*
  real progress — a false stall. Trust the aria2 log line instead:
  ```bash
  tail -40 ~/dl_<name>.log | grep -oE '[0-9.]+([KMG]i)?B/[0-9.]+([KMG]i)?B\([0-9]+%\) CN:[0-9]+ DL:[0-9.]+([KMG]i)?B' | tail -1
  ```
  For per-file truth: `stat -c%s <file>` == exact API size AND its `.aria2` sidecar
  is gone. Only kill a hung socket (`pkill -f 'aria2c.*<FILE>'` for B/C,
  `pkill -f 'aria2c.*<name>_input.txt'` for D, whose command line names only the input list;
  the loop resumes) if the log line is unchanged **and** `DL:0` on two consecutive checks.

## Step 7 — Integrity verification (before declaring done)

All of these must hold — sizes and preallocation can otherwise lie:

```bash
grep -c "DONE rc=0" ~/dl_<name>.log        # >=1
find $DEST -name '*.aria2' | wc -l          # ==0
find $DEST -type f -printf '%s\n' | awk '{s+=$1} END {print s}'   # == API total (multi-file)
```
Single GGUF extra checks: `stat -c%s` == exact API size, `head -c4` == `GGUF`,
`tail -c 1048576 <f> | tr -d '\0' | wc -c` > 0 (tail isn't zero-fill).
Safetensors extra checks: 8-byte LE header length parses and index's `weight_map`
references only shards that exist (snippets in `references/playbook.md` §5b/§7).
Missing dotfiles (`.gitattributes` etc.) are normal — not an incomplete model.

Report to the user: method used, where the model landed, total bytes verified
against the API, and how to re-check the unit later.

## Gotchas quick-list

- `curl -C -` resume is unreliable; only aria2 `.aria2` control files are dependable.
- `--file-allocation=none` always — preallocation masks completion and confuses `du`.
- `HF_HUB_DISABLE_XET=1` affects HF client libs only, not aria2.
- Shards finishing out of order under `-j1` is normal (aria2 parks slow shards).
- For copying a model between machines on the same LAN, don't re-download — use the
  rsync-over-ssh recipe in `references/playbook.md` §8 (near line rate on the local link).
- FP8/AWQ/NVFP4 quants won't *run* on older GPUs (e.g. sm_70) — mention it if the user
  plans to serve on such hardware, but download anyway if asked.
