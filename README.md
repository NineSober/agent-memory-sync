# agent-memory-sync

Screened, searchable shared memory for multiple AI coding agents.

When several AI coding agents (on different machines, in different tools) work on
the same projects, each of them only sees its own sessions. This tool collects
their conversation transcripts, screens every turn against a versioned rule set,
stores what passes in PostgreSQL, and lets the other agents search the shared
memory through AgentsView's read-only MCP interface. Anything the rules reject
never leaves the machine it was written on.

## What it does

- Collects completed Codex session transcripts (JSONL rollouts, plus the local
  session index databases when present) for a configured set of projects.
- Screens every turn with a rule engine before anything is staged:
  credentials and assignments of secret values, contact details, infrastructure
  identifiers, opaque tokens, explicit opt-outs ("do not share this"), and
  cross-project content are held back.
- Stages the surviving dialogue — user and assistant messages only, no tool
  calls, no reasoning traces — as clean JSONL projections.
- Pushes the staged projections to a PostgreSQL database via AgentsView, then
  reads the remote state back and compares it message-by-message (hashes,
  order, timestamps) before marking anything as verified.
- Keeps the screening rules themselves in the database as an append-only,
  versioned chain, so every machine screens with the same published revision.

## How it works

```
Codex JSONL sessions
        │
        ▼
cloud_collect.py   parse + cross-check dual sources (JSONL vs local index DB)
        │          project mapping, native-session checks, per-turn screening
        ▼
memory_policy.py   rule engine: versioned JSON rules, canonical digest,
        │          whole-turn isolation, blocked-value replay tracking
        ▼
staged projections (filtered home) ──► AgentsView source sync
        │
        ▼
cloud_sync.py      fetch published rules from PostgreSQL → collect →
        │          push → full read-back verification → checkpoint
        ▼
PostgreSQL (agent_memory) ──► AgentsView MCP (read-only) for other agents
```

One sync cycle is a single locked run (`cloud_sync.py config.json sync`), meant
to be driven by the included systemd timer every 15 minutes. `preview` and
`prepare` modes run the same pipeline without pushing.

## Files

| File | Purpose |
| --- | --- |
| `cloud_collect.py` | Local collector: parses session rollouts, cross-checks sources, applies policy, writes staged projections and the manifest. Local I/O only. |
| `cloud_sync.py` | One locked sync cycle: rule fetch, collection, AgentsView push, remote read-back verification, checkpointing. |
| `memory_policy.py` | The shared rule engine: rule loading/validation, screening reasons, turn policy, versioned rule cache updates. |
| `install.sql` | One-time database setup: append-only policy-version schema, least-privilege grants, and the seed rules (version 1, base64-encoded canonical JSON). |
| `rules-v1.json`, `rules-v2.json` | Example screening rules with generic sample projects (`project-a` … `shared-tooling`). Replace the project groups and terms with your own. |
| `config.example.json` | Example configuration. Copy to `config.json` and set real paths locally; never commit it. |
| `projects.example.json` | Example project map: absolute project roots → project names used by the rules. |
| `agent-memory-sync.service.example`, `agent-memory-sync.timer.example` | systemd unit and timer examples. |
| `test_cloud.py` | Collector and sync test suite (synthetic inputs only, mocked subprocesses). |
| `test_recovery.py` | Crash/recovery behaviour: missing, shortened, rewritten and unreadable sources are frozen per-session instead of aborting the batch. |
| `test_handoff.py` | Policy spot-checks against a rules file. Three "good text" cases document a known over-matching gap in the shipped v2 OPTOUT pattern (fixed in a later, unpublished revision). |

## Setup (outline)

1. Install PostgreSQL and AgentsView (the sync checks for AgentsView v0.53.0),
   and create a database named `agent_memory` with separate
   roles: an owner, a writer (publisher), a policy publisher, and read-only
   readers. Passwords are supplied through your local credential loader
   (`PGPASSWORD` / `PGPASSFILE` / `AGENT_MEMORY_WRITER_PW`); nothing secret is
   stored in this repository.
2. Run `install.sql` once as the database owner. It creates the `am_policy`
   schema, refuses to adopt an existing schema, and seeds rule version 1.
3. Write your screening rules (start from `rules-v2.json`), publish them with
   `memory_policy.py`, and create your project map from `projects.example.json`.
4. Copy `config.example.json` to `config.json`, point it at your filtered home,
   source session directory, state directory and AgentsView binary. The config
   also carries a *legacy baseline*: one pre-existing session that was staged
   before this pipeline existed, pinned by file path and SHA-256 so it can be
   re-verified — never silently replaced — on every cycle.
5. Run `cloud_sync.py config.json preview`, then `prepare`, then `sync`.
   Install the systemd examples if you want the 15-minute cadence.

## Design principles

- **Whole-turn isolation.** Screening is per turn, and a held turn is dropped
  as a unit — including its reply. Blocked values from a held turn are
  remembered for the rest of the thread, so a secret cannot re-enter through a
  later, innocent-looking turn (replay tracking).
- **Push and read-back ranges are identical.** What is staged locally, what
  AgentsView indexes, and what is verified in PostgreSQL are compared as one
  and the same transcript — hashes, ordinals, roles and timestamps. A mismatch
  holds the cycle instead of publishing a partial truth.
- **One bad session never blocks the batch.** A source that disappears,
  shrinks, is rewritten, or becomes unreadable is frozen at its last verified
  state and reported, while clean sessions keep syncing. Frozen sessions only
  re-enter after a full re-screen under the current rules.
- **Rules are data, versioned and append-only.** Rule documents are canonical
  JSON with a SHA-256 digest; the database stores them as a gapless,
  trigger-protected version chain. Changing the rules re-screens everything.
- **Fail closed.** Unexpected files, changed projections, version changes
  mid-cycle, or a missing credential all stop the cycle with a held status —
  nothing is pushed on a guess.

## 中文简介

多 AI 编程助手协作时的共享记忆同步工具：从各机器收集 Codex 会话记录，先按
版本化的规则逐轮筛查（凭据、联系方式、基础设施信息、明确要求不共享的内容、
跨项目内容一律拦下），通过的对话才整理成干净的投影文件，经 AgentsView 推入
PostgreSQL，并逐条回读校验后才标记为已验证；其他助手通过只读 MCP 检索这份
共享记忆。单个会话损坏、缩短或消失只会冻结它自己，不阻塞整批同步。

## License

MIT — see [LICENSE](LICENSE).
