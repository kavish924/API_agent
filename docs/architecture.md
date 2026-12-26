# API Change Guardian — Architecture

> Matches PRD v3 and the specs in [`../specs/`](../specs/README.md).
> Diagrams are [Mermaid](https://mermaid.js.org/), rendered natively on GitHub.

---

## 1. System overview

The trigger is the provider: a new SDK release or a changed deprecation page. A daily
poll finds it, and one run starts per installed repository.

```text
Daily poll -> watcher -> change records -> release gate -> fan-out (one run per repo):
  scan -> fix (bump · codemods · agent · AST guard) -> sandbox -> draft upgrade PR / issue / nothing
```

```mermaid
flowchart LR
    subgraph GitHub
        EV["App events<br/>install, uninstall"]
        REPO["Repository<br/>default branch head"]
        REL["SDK releases<br/>(openai, stripe)"]
        OUT["Draft upgrade PR<br/>or issue"]
    end

    subgraph CF["API Change Guardian on Cloudflare"]
        APP["Webhook Worker<br/>signature check"]
        SCH["Cron Trigger<br/>daily poll"]
        Q["Workflow<br/>one instance per job"]
        subgraph RUN["Runner container"]
            W1["1 Watcher<br/>releases, API pages"] --> W2["2 Change records<br/>extract + API diff"] --> W3["3 Scanner<br/>libcst call sites"]
            W3 --> W4["4 Fixer<br/>codemods · agent · AST guard"] --> W5["5 Verifier<br/>L1 to L3"] --> W6["6 PR writer"]
        end
        SBX["Sandbox containers<br/>no secrets, PyPI only"]
        R2[("R2 blobs")]
    end

    NEON[("Neon Postgres")]
    GEM["Gemini API"]

    PYPI["PyPI"]
    DOCS["Provider docs<br/>deprecation pages"]

    EV -->|webhook| APP --> Q
    SCH --> Q
    Q --> W1
    REL -->|release notes| W1
    DOCS --> W1
    REPO -->|clone| W3
    W6 -->|open PR| OUT
    W5 --> SBX --> PYPI
    RUN --> R2
    RUN --> NEON
    RUN --> GEM
    RUN --> PYPI
```

**Components:** a schedule (Cron Trigger), a webhook Worker, jobs (one Workflow instance
each), one runner container that runs the watcher, change-record builder, scanner, fixer,
verifier and PR writer, and sandbox containers that run repo code.

The webhook only checks the signature and starts a job. The runner is the only part that
reaches the database, storage, the LLM, GitHub and provider pages. Repo code runs only in
the sandbox containers, which hold no secrets.

---

## 2. Layered view

```mermaid
flowchart TB
    subgraph Edge["Edge"]
        SCHED["Scheduled poll"]
        WEBHOOK["Installation webhooks"]
        GHAPI["GitHub REST API"]
        CLI["guardian CLI"]
    end
    subgraph App["Application"]
        SVC["App service<br/>(FastAPI)"]
        POLL["pipeline.poll<br/>watch · gate · fan-out"]
        RUN["pipeline.run<br/>scan · fix · verify · deliver"]
    end
    subgraph Tools["Analysis tools"]
        LLM["LLM client<br/>structured output · tool use"]
        GRIFFE["griffe API differ"]
        LIBCST["libcst<br/>scanner + codemods"]
        AGENT["Agent fixer<br/>bounded tools"]
        GUARD["AST guard"]
        SBX["Sandbox<br/>local Docker / Cloudflare containers"]
    end
    subgraph Interfaces["Swappable interfaces"]
        DB[("Database<br/>SQLite / Neon Postgres")]
        QUEUE["Job queue<br/>in-process / Workflows"]
        BLOB[("Blob store<br/>local dir / R2")]
    end

    SCHED --> QUEUE
    WEBHOOK --> SVC --> QUEUE
    QUEUE --> POLL --> QUEUE
    QUEUE --> RUN
    CLI --> POLL
    CLI --> RUN
    POLL --> LLM
    POLL --> GRIFFE
    RUN --> LIBCST
    RUN --> AGENT --> GUARD
    AGENT --> LLM
    AGENT --> SBX
    RUN --> SBX
    RUN --> GHAPI
    POLL --> DB
    RUN --> DB
    POLL --> BLOB
```

The three interfaces at the bottom are why the same code runs on a laptop and on Cloudflare.

---

## 3. End-to-end sequence

```mermaid
sequenceDiagram
    autonumber
    participant SCH as Cron Trigger
    participant Q as Jobs Workflow
    participant WK as Runner
    participant SRC as Provider sources
    participant LLM as Gemini
    participant GH as GitHub
    participant SB as Sandbox

    SCH->>Q: poll job (daily)
    Q->>WK: Deliver poll
    WK->>SRC: Conditional fetch (ETag)
    SRC-->>WK: New release note / changed page
    WK->>LLM: Extract change records (no tools, schema only)
    WK->>WK: Evidence check · API diff vs previous release
    alt No breaking or deprecating change
        WK->>Q: Done (release gate: no runs)
    else Passes the gate
        WK->>Q: One run job per installed repo
    end

    Q->>WK: Deliver run (one repo)
    WK->>GH: Read dependency files on the default branch
    alt Package not used, not pinned, or up to date
        WK->>Q: Done (run ends silently)
    else Pinned version is behind
        WK->>WK: Notes for (pinned, latest] · API diff · confidence
        WK->>GH: Clone default branch head
        WK->>WK: libcst scan for call sites
        alt No findings
            WK->>Q: Ack (no output)
        else Findings
            WK->>WK: Bump editor + codemods
            WK->>LLM: Agent session per remaining finding
            WK->>WK: AST guard on every proposed patch
            WK->>SB: Install (PyPI only), then run offline
            SB-->>WK: Level reached (L1 / L2 / L3) or failure
            alt L1 or higher (within 2 retries)
                WK->>GH: Branch guardian/upgrade-… + draft PR (bump + fix)
            else Not verified, or report-only changes
                WK->>GH: One issue listing the call sites
            end
            WK->>Q: Ack
        end
    end
```

---

## 4. The agent fixer loop

The fixer is the one place where a model chooses the next action. It can read, check
and propose. It cannot run commands, reach the network, or write to the repo.

```mermaid
flowchart TB
    START["Finding + change record<br/>+ enclosing function"] --> THINK{"Model picks<br/>a tool"}
    THINK -->|read_file / search_repo| REPOT["Scanned checkout<br/>(confined, secrets denied)"]
    THINK -->|lookup_api| SURF["New SDK surface<br/>(griffe)"]
    THINK -->|get_change| REC["Change record<br/>+ migration hint"]
    THINK -->|run_typecheck| SBX["Offline sandbox<br/>new errors only"]
    REPOT --> THINK
    SURF --> THINK
    REC --> THINK
    SBX --> THINK
    THINK -->|propose_patch| GUARD{"AST guard<br/>+ size cap"}
    GUARD -->|rejected: reason returned| THINK
    GUARD -->|accepted| DONE["Patch joins the run<br/>→ full verification"]
    THINK -->|cannot_fix| REPORT["Finding becomes<br/>report-only"]
    BUDGET["Budget: steps · proposals<br/>tokens · wall clock"] -.->|exceeded| REPORT
```

Every step is written to `agent_steps`, so a session can be replayed. A single-shot
mode (one LLM call, no tools) runs on the same findings for comparison in the evals.

---

## 5. Data model

```mermaid
erDiagram
    SOURCES ||--o{ SOURCE_DOCUMENTS : "publishes"
    SOURCE_DOCUMENTS ||--o{ CHANGE_RECORDS : "yields"
    REPOS ||--o{ RUNS : "has"
    RUNS ||--o{ FINDINGS : "produces"
    CHANGE_RECORDS ||--o{ FINDINGS : "matched by"
    REPOS ||--o{ PULL_REQUESTS : "receives"
    RUNS ||--o{ LLM_CALLS : "costs"
    FINDINGS ||--o{ AGENT_STEPS : "fixed through"

    REPOS {
        int installation_id
        string full_name
        bool active
        string default_branch
    }
    SOURCES {
        string kind
        string provider
        string package
        string etag
        string last_seen
    }
    SOURCE_DOCUMENTS {
        string version_or_snapshot
        int revision
        string content_hash
        string raw_text_ref
    }
    CHANGE_RECORDS {
        string layer
        string change_type
        string qualified_symbol
        string identifier
        string replacement
        bool fixable
        date shutdown_date
        string evidence_quote
        string origin
    }
    RUNS {
        string target
        string head_sha
        string from_version
        string to_version
        string outcome
        string verification_level
    }
    FINDINGS {
        string file
        int line
        string matched_symbol
        string match_tier
        string confidence
        string fix_tier
        string fix_status
    }
    PULL_REQUESTS {
        string package_or_source
        int number
        string branch
        string state
        json covered_change_ids
        json declined_change_ids
    }
    LLM_CALLS {
        string purpose
        string model
        json input
        json output
        int tokens
        float latency_ms
        float cost
    }
    AGENT_STEPS {
        int step_number
        string tool
        json arguments
        string result_summary
        int tokens
        float latency_ms
    }
```

- `source_documents` is keyed on (source, version or snapshot, revision). An edited
  note becomes a new revision, never a second record.
- `runs` is keyed on (repo, target, head SHA), which makes queue redelivery safe. A
  target looks like `openai@1.45.0` or `openai-deprecations@rev7`.
- `pull_requests` remembers the change IDs a closed PR covered, so the same changes
  are never proposed twice.

---

## 6. Trust boundaries and safety design

```mermaid
flowchart LR
    subgraph Untrusted["Untrusted input"]
        NOTE["Release notes"]
        PAGE["Provider pages"]
        CODE["Repo code and comments"]
        TOUT["Tool and test output"]
        HOOK["Webhook payloads"]
    end
    subgraph Controls["Controls"]
        SIG["Signature check"]
        SCHEMA["Extraction:<br/>no tools · schema only"]
        EVID["Evidence-quote check<br/>symbol-exists check"]
        TOOLS["Agent: fixed tools<br/>budgets · path confinement"]
        GUARD["AST guard on<br/>model-written diffs"]
    end
    subgraph Sandbox["Docker sandbox"]
        INSTALL["Install: PyPI only, no secrets"]
        RUN["Run: no network, no secrets"]
    end
    subgraph Human["Human in the loop"]
        DRAFT["Draft PR on its own branch"]
        MERGE["Human merges"]
    end

    HOOK --> SIG
    NOTE --> SCHEMA
    PAGE --> SCHEMA
    SCHEMA --> EVID
    CODE --> TOOLS
    TOUT --> TOOLS
    TOOLS --> GUARD
    CODE --> INSTALL --> RUN
    GUARD --> RUN
    RUN --> DRAFT --> MERGE
```

| Threat | Control |
|---|---|
| Injected text steers extraction | No tools; schema-only output; evidence-quote and symbol-exists checks |
| One poisoned release note reaches every installed repo through fan-out | Same checks; drafts only; the pause switch; fixes still pass the guard per repo |
| Injected text in a repo file steers the agent into writing harmful code | AST guard on every proposed patch: edits confined to matched statements and SDK imports; no new non-SDK imports; `.py` files with findings only |
| Agent reads secrets committed in the repo and sends them to the model | Read tools confined to the checkout; secret-looking files denied; output size caps |
| Agent runs away in a loop or runs up cost | Step, proposal, token and time budget per finding; per-run cost cap |
| Agent reaches outside the repo | No shell, network, GitHub or write tools; path checks reject escapes and symlinks |
| PR branch runs in the repo's own CI, which may hold secrets | Same AST guard; no Workflows permission; issue-only mode pushes nothing |
| Repo code attacks the host during install or tests | A separate container per environment: no secrets, PyPI-only network for install, no network for run, CPU, memory and time limits. The local Docker sandbox also drops root and every capability |
| Sandbox reaches a metadata server or the service's own gateways | It has no Internet access, and only the PyPI hostnames resolve; checked by canaries in both phases |
| Leaked or over-broad cloud credentials | Two Workers split by privilege: the webhook holds only its own secret; the runner holds no Cloudflare credentials; secrets only in Worker secrets |
| Forged or flooding webhooks | Signature check on every request; the webhook can only start installation-event jobs; Workers spending limit |

The structural defence is what a model's output is allowed to do, not what the prompt
asks of it. Residual risk: the AST guard narrows what a model-written diff can do but
does not prove it harmless. Repos with sensitive CI secrets should use issue-only mode.

---

## 7. Deployment view

### On Cloudflare

```text
   Cron Trigger ── daily poll ──┐                 GitHub
                                │      webhook (signed) │      ▲ REST API (installation token)
                                │                       ▼      │
                                │   ┌───────────────────────┐  │
                                │   │ guardian-webhook      │  │
                                │   │ public Worker         │  │
                                │   └──────────┬────────────┘  │
   ┌────────────────────────────┼──────────────┼─ guardian-worker (no public address) ─────┐
   │                            ▼              ▼               │                           │
   │            jobs Workflow: poll · run · event, 3 attempts  │                           │
   │                     │ submit, then poll     ▲ fan-out     │                           │
   │                     ▼                       │             │                           │
   │            runner container ── pipeline.poll / pipeline.run ── KV: pause switch       │
   │                     │                       │                                         │
   │                     │ private gateway       └── R2: blobs                             │
   │                     ▼                                                                 │
   │            sandbox containers:  install (PyPI only)  │  checks (no network)           │
   └───────────────────────────────────────────────────────────────────────────────────────┘
        runner also reaches: Neon Postgres · Gemini · PyPI · provider pages
```

- Jobs are Workflow instances because a verification can outlast a 15-minute queue
  consumer. The Workflow submits a job and polls it in short steps.
- One job at a time in one runner, which stops when idle.
- A pause switch stops every write to GitHub without a deploy.

### Local

```text
guardian CLI ──► pipeline.poll / pipeline.run ──► SQLite · local blob directory · local Docker sandbox
```

No GitHub App and no cloud account are needed for local runs. Details →
[`../specs/09-cloudflare-deployment.md`](../specs/09-cloudflare-deployment.md)
