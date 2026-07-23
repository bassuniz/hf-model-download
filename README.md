# hf-model-download

An **Agent Skill** that downloads large Hugging Face model repos (10–100+ GB)
resiliently onto a **local or remote** machine over slow, flaky links — the kind of
download that quietly fails with `curl`/`wget`/`hf download`.

It encodes a battle-tested method: segmented `aria2` with `.aria2` control-file
resume, automatic **Xet-backend detection**, durable background execution that
survives SSH/VPN drops (and reboots), correct progress monitoring, and byte-exact
integrity verification. Works with **Claude Code, Codex, Cursor, Gemini CLI, Copilot**
and other agents that support the [Agent Skills spec](https://agentskills.io).

## Why it exists

Pulling 10–100 GB repos over a ~1–2 MB/s link is a minefield:

- `curl`/`wget` don't resume reliably — a blip restarts from zero.
- `hf download` **hangs** on Xet-backed repos (most of Hugging Face now).
- Multi-connection downloaders get **rejected** (`errorCode=22`) by HF's Xet bridge.
- A download that dies when your VPN drops has to start over.

This skill picks the right strategy automatically and runs it durably so it just
finishes.

## What it does

Ask your agent, in plain language, to grab a model. It will:

1. Ask whether the target is **local or remote** (IP + user + password for remote,
   driven over `sshpass`).
2. Analyze the repo against the HF API — file list, exact sizes, and probe the
   **largest weight shard** for Xet backing (small files give false negatives).
3. Pick the correct `aria2` strategy from the Xet × file-count matrix (see below).
4. Launch it **durably** — `systemd --user` + linger, or `tmux` — so it keeps running
   after you disconnect.
5. Monitor it correctly (`du` lies on resumed single-file downloads) and **verify
   integrity** before declaring done.

### Method matrix

| | non-Xet | Xet-backed |
|---|---|---|
| **many files** | A — `-j3 -x4 -s4` | D — `-j1 -x1 -s1` |
| **one big file** | B — `-x8 -s8` | C — `-x1 -s1` |

Xet-backed repos presign **one byte-range per URL**, so any multi-connection download
fails; single-connection is mandatory (the link, not connection count, is the
bottleneck anyway).

## Install

### Option 1 — `npx skills` (the "npm for skills", cross-agent)
```bash
npx skills add bassuniz/hf-model-download        # into ~/.claude/skills or project
npx skills add bassuniz/hf-model-download -g -y   # global, skip prompts
```

### Option 2 — Claude Code plugin marketplace
```
/plugin marketplace add bassuniz/hf-model-download
/plugin install hf-model-download@hf-model-download
```

### Option 3 — Manual (git clone)
```bash
git clone https://github.com/bassuniz/hf-model-download
cp -r hf-model-download/skills/hf-model-download ~/.claude/skills/   # personal scope
# or into <your-repo>/.claude/skills/ for project scope (shared via git)
```

## Requirements

- **On the machine driving the download** (where the agent runs): `python3`, `curl`,
  and — for remote targets — `sshpass`.
- **On the target machine**: `aria2c` (≥1.37, standalone or via a micromamba env),
  plus `systemd --user` or `tmux` for durability.

## Usage

> Download `Qwen/Qwen2.5-72B-Instruct` onto the remote node `user@<ip>`, password `…`.

> Pull the Q4_K_M GGUF from `bartowski/Meta-Llama-3.1-8B-Instruct-GGUF` to my local `~/models`.

> Mirror `mistralai/Mixtral-8x7B-Instruct-v0.1` onto the GPU box and verify it when done.

The skill triggers automatically on download/pull/fetch/mirror requests for HF models.

## Repo layout

```
hf-model-download/
├── .claude-plugin/
│   ├── marketplace.json          # makes this repo a Claude Code plugin marketplace
│   └── plugin.json               # plugin metadata (this repo = one plugin)
└── skills/
    └── hf-model-download/        # THE SKILL
        ├── SKILL.md              # workflow the agent follows
        ├── scripts/
        │   ├── hf_repo_info.py   # query HF API, probe Xet, recommend method
        │   └── make_dl_script.py # generate the resilient aria2 loop script (A–D)
        └── references/
            └── playbook.md       # full background, node-to-node copy, verification
```

## License

[MIT](LICENSE)
