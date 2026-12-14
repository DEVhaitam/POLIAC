# Usage

Everything you can invoke, what it takes as input, and how the pieces connect. For *why* the
tool is built this way, see [`ARCHITECTURE.md`](ARCHITECTURE.md) (the "what got built and why"
companion to the original [`SPEC.md`](SPEC.md)). This file is the reference for *how to
actually run it*.

---

## 1. The pipeline, end to end

```
results/<config>/<run_id>/           (raw Locust + system-sampler CSVs, one set per load step)
        │
        │  scripts/aggregate_run.py            <- one-time data prep, not part of poliac itself
        ▼
analysis.csv                         (aggregated production/runtime metrics)
        │
        ├──────────────┐
main.tf ┤              │
        │   contract.md┤
        ▼              ▼
   ┌─────────────────────────────────────────────────────────────────┐
   │  poliac analyse  /  poliac.analyse (LSP command)                │
   │                                                                  │
   │  parse .tf ──▶ load metrics ──▶ auto-detect provider vocab       │
   │       │                                                          │
   │       ▼                                                          │
   │  build_context() ──▶ LLM.complete() ──▶ validate() ──▶ (retry?)  │
   └─────────────────────────────────────────────────────────────────┘
        │
        ▼
  validated recommendations + overall_assessment
        │
        ├─ CLI:  JSON on stdout, rejections logged to .poliac/rejected.jsonl
        └─ LSP:  diagnostics / hover / codeAction / codeLens in the editor
```

The only step that costs money or takes real time is `LLM.complete()` (and its one possible
retry). Every other step is deterministic, free, and instant — which is why `poliac inspect`,
`--dry-run`, `didChange`, and `textDocument/didSave` (without `analyse_on_save`) never trigger it.

---

## 2. Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,gemini]"          # + ,anthropic / ,openai / ,deepseek for the other vendors
```

API keys are read from an environment variable named after the LLM vendor — never put them in
`.poliac.yaml`. Use a `.env` file (gitignored) loaded via `python-dotenv`, or export them in your
shell:

| `llm.provider` value | env var |
|---|---|
| `gemini` | `GEMINI_API_KEY` |
| `anthropic` / `claude` | `ANTHROPIC_API_KEY` |
| `openai` / `chatgpt` | `OPENAI_API_KEY` |
| `deepseek` | `DEEPSEEK_API_KEY` |

```bash
set -a; source /absolute/path/to/poliac/.env; set +a
```

See ARCHITECTURE.md §6 if `poliac` isn't found after an editable install — there's a documented `.pth`
quirk on this setup with a durable workaround already applied.

---

## 3. `poliac` — the CLI

Same binary either way: the installed console script `poliac`, or `python -m poliac` (which
just calls the identical `poliac.cli:main`).

### 3.1 `poliac --version`

```bash
poliac --version
```
No inputs. Prints the installed version and exits.

### 3.2 `poliac --stdio`

```bash
poliac --stdio
```
No inputs on the command line — starts the LSP server (`pygls`) listening on stdin/stdout.
Everything after this point arrives as LSP JSON-RPC messages; see §5.

### 3.3 `poliac inspect` — parse only, free, no LLM

```bash
poliac inspect main.tf [more.tf ...] [--metrics-csv analysis.csv] [--max-rows N] [--max-bytes N]
```

| Argument | Required | Default | Meaning |
|---|---|---|---|
| `files` (positional) | yes | — | one or more `.tf` files |
| `--metrics-csv` | no | — | if given, also loads and reports on this CSV |
| `--max-rows` | no | `300` | row guard, only applies if `--metrics-csv` is given |
| `--max-bytes` | no | `100000` | byte guard, only applies if `--metrics-csv` is given |

Does **not** read `.poliac.yaml`, does **not** call an LLM. Prints the parsed resource
inventory — address, provider, every attribute with its literal/non-literal flag and exact
source range — and, if `--metrics-csv` was given, the CSV's row/column counts.

```bash
poliac inspect examples/libvirt/2cpu-4gb/main.tf --metrics-csv examples/libvirt/2cpu-4gb/analysis.csv
```

### 3.4 `poliac analyse` — the real pipeline

```bash
poliac analyse main.tf [more.tf ...] \
  [--metrics-csv PATH] [--contract PATH] \
  [--llm-provider NAME] [--llm-model ID] [--temperature FLOAT] \
  [--dry-run]
```

| Argument | Required | Default | Meaning |
|---|---|---|---|
| `files` (positional) | yes | — | one or more `.tf` files to analyse |
| `--metrics-csv` | if not set in config | `.poliac.yaml`'s `metrics.path` | the production/runtime metrics CSV |
| `--contract` | if not set in config | `.poliac.yaml`'s `contract.path` (no built-in default) | plain-text/Markdown statement of intent |
| `--llm-provider` | no | `.poliac.yaml`'s `llm.provider`, else `gemini` | LLM vendor: `gemini` \| `anthropic`/`claude` \| `openai`/`chatgpt` \| `deepseek` |
| `--llm-model` | no | `.poliac.yaml`'s `llm.model`, else `gemini-3.6-flash` | model id, e.g. `claude-opus-4-8`, `gpt-5`, `deepseek-chat` |
| `--temperature` | no | `.poliac.yaml`'s `llm.temperature`, else `0` | sampling temperature — `0` for the most deterministic output the API allows |
| `--dry-run` | no | off | print the assembled prompt and exit; **no API call, no cost** |

A flag always overrides the same-named `.poliac.yaml` value for that one invocation. If both are
absent, `--metrics-csv`/`--contract` fail loudly (no sensible default — "what you're trying to
achieve" is a decision only you can make); `--llm-provider`/`--llm-model` fall back to
`gemini`/`gemini-3.6-flash` since that pair has a working default for day-to-day use.

**What it does, in order** (`cli.py:_cmd_analyse`):
1. Load `.poliac.yaml` from the current directory (missing file → defaults, not an error;
   assumptions made are printed to stderr as `poliac: ...`).
2. Resolve metrics/contract paths and the LLM provider/model/temperature (flags > config >
   defaults, per the table above).
3. Parse the `.tf` file(s) → resource inventory.
4. Load the metrics CSV (enforcing the row/byte size guard — fails loudly rather than silently
   truncating).
5. Auto-detect which provider vocab packs apply, straight from the parsed resources (no config
   needed — see §4.4). Any resource type with no vocab file at all prints a stderr notice but
   does **not** stop the run.
6. Read the contract file verbatim.
7. Build the prompt (`build_context`): task instructions + terraform source + resource inventory
   (JSON) + metrics CSV (with a row index) + contract + provider vocab.
8. **`--dry-run`**: print the prompt, exit here — nothing below this line runs.
9. Call the LLM (`client.complete(...)`) — the one paid, slow step.
10. Validate every recommendation against the *actual* parsed Terraform / CSV / vocab (checks
    V1–V8 — see ARCHITECTURE.md §3.7). Anything that fails V1–V7 gets dropped; V8 (non-literal target,
    e.g. `var.vcpu`) is kept but marked `applicable: false`.
11. If anything failed V1–V7 and `llm.max_retries > 0` (default `1`): retry once, replaying the
    conversation with the specific validation errors appended, then re-validate.
12. Append every recommendation still rejected after the retry to `.poliac/rejected.jsonl`
    (created under the current directory if missing) — this file is the empirical record of how
    often and how the model hallucinates; it's never silently discarded.
13. Print the final JSON to stdout: `{"recommendations": [...], "overall_assessment": "..."}`,
    each recommendation carrying its `applicable` flag. If anything was rejected, a one-line
    summary + pointer to `rejected.jsonl` goes to stderr.

```bash
cd examples/libvirt/2cpu-4gb
poliac analyse main.tf --dry-run                                        # inspect the prompt, free
poliac analyse main.tf                                                  # real call, config's specification.md
poliac analyse main.tf --contract specification-cost-cutting.md         # the tension-testing contract
poliac analyse main.tf --llm-provider anthropic --llm-model claude-opus-4-8
poliac analyse main.tf --llm-provider openai    --llm-model gpt-5
poliac analyse main.tf --llm-provider deepseek  --llm-model deepseek-chat
```

The sibling `examples/libvirt/8cpu-4gb/` workspace runs the same two contracts against an
over-provisioned config of the same deployment (see ARCHITECTURE.md §4).

---

## 4. `.poliac.yaml` — workspace configuration

Optional. Read from the current working directory for the CLI, and from the LSP `initialize`
workspace root for the editor path. A missing file just means "use defaults."

```yaml
metrics:
  path: ./analysis.csv
  max_rows: 300
  max_bytes: 100000
contract:
  path: ./contract.md          # no built-in default -- required, one way or another
llm:
  provider: gemini              # defaults to gemini
  model: gemini-3.6-flash       # defaults to gemini-3.6-flash
  temperature: 0
  max_retries: 1
  timeout_s: 60
analyse_on_save: false
```

### 4.1 `metrics.path` / `metrics.max_rows` / `metrics.max_bytes`

Path to the metrics CSV, and the size guard on it. Exceeding either limit fails loudly rather
than silently truncating the evidence the model sees.

### 4.2 `contract.path`

Path to the plain-text/Markdown statement of intent. **No built-in default** — without a stated
goal, "here's a change the metrics could support" and "here's the change you actually asked for"
are different questions.

### 4.3 `llm.provider` / `llm.model` / `llm.temperature` / `llm.max_retries` / `llm.timeout_s`

Which LLM to call and how. `provider`/`model` default to `gemini`/`gemini-3.6-flash`; every
other field has its own default shown above. `temperature: 0` asks the API for its most
deterministic output mode (note: observed in practice to not be perfectly reproducible with
Gemini — see ARCHITECTURE.md §10). `max_retries` controls the one-correction-attempt retry policy (§3.4
step 11); set to `0` to disable retries entirely.

### 4.4 Why there's no `providers:` / `iac_providers:` key

An earlier version of this file had one, and it read confusingly next to `llm.provider` (a
completely different concept — the LLM vendor vs. which infrastructure vocab packs to load).
It's also unnecessary: the parser already derives each resource's provider from its type prefix
(`aws_instance` → `aws`, `libvirt_domain` → `libvirt`), so `load_providers_for_resources` just
loads whichever `providers/<name>.yaml` matches what's actually in your `.tf` file(s). Nothing
to declare.

### 4.5 `analyse_on_save`

Whether saving a `.tf` file in the editor automatically re-runs analysis. Defaults to `false`
because every run is a real, paid API call — automatic-on-keystroke or automatic-on-save-by-
default would silently spend money on every edit. Flip to `true` if you want linter-like
behavior anyway.

---

## 5. The LSP server (`poliac --stdio`)

Point any LSP-capable client at `poliac --stdio` for `*.tf` files. Namespaced `poliac.*` /
source `"poliac"` so it runs alongside `terraform-ls` without conflict. Any client that can
launch the command and call `workspace/executeCommand` works — §5.3 covers the packaged VS Code
extension, §5.4 a minimal Neovim attach that doesn't depend on it.

### 5.1 What triggers analysis

| Trigger | Behaviour |
|---|---|
| `initialize` | loads `.poliac.yaml` for the workspace root; any assumptions made are sent as an info `showMessage` |
| `workspace/executeCommand` → `poliac.analyse` | **the primary path.** One positional argument: the target document's URI. Runs the full pipeline (§3.4 steps 3–13) against the *in-memory* buffer content and whatever `.poliac.yaml` (+ session overrides, §5.2) currently resolve to — there's no per-call flag override here, unlike the CLI |
| `workspace/executeCommand` → `poliac.setMetricsFile` | one positional argument: a path. Overrides the session's metrics path without editing `.poliac.yaml` or restarting |
| `workspace/executeCommand` → `poliac.setContractFile` | same, for the contract path |
| `textDocument/didSave` | re-runs analysis **only if** `analyse_on_save: true` |
| `textDocument/didChange` | drops only the recommendations whose value you edited (e.g. the one whose quick fix you applied) and keeps the rest, shifted to their new positions; does **not** re-run |

Command arguments are unpacked **positionally into named parameters** by pygls (e.g.
`cmd_analyse(ls, uri)`), not passed as a list to index into — worth knowing if you're writing a
client.

### 5.2 What you see once analysis completes

| Feature | Behaviour |
|---|---|
| `publishDiagnostics` | one `Information`-severity diagnostic per valid recommendation, at the attribute's real source range |
| `hover` | over a recommended attribute: full rationale, a table of citations (row/column/value), confidence, model name |
| `codeAction` | `Apply: vcpu = 4` quickfix — **only** when `applicable: true` (i.e. V8 passed: the target is a literal, not `var.x`) |
| `codeLens` | recommendation count above each resource block |
| `window/workDoneProgress` | progress notification while the API call is in flight |
| `window/showMessage` | `overall_assessment`, always — including when there are zero recommendations, which is a valid, expected result |

Scope note: one document per command invocation, not the whole workspace — extending to
multi-file is mechanical but not done yet.

### 5.3 VS Code extension (`client-vscode/`)

A minimal client — see `client-vscode/README.md` for install/dev instructions (`npm install &&
npm run compile`, then F5 for an Extension Development Host preloaded with
`examples/libvirt/2cpu-4gb`). It contributes the three commands from §5.1 to the Command Palette
(`poliac: Analyse Current File`, `poliac: Set Metrics CSV File`, `poliac: Set Contract File`)
and one setting, `poliac.serverCommand` (default `"poliac"`, override if it's not on `PATH`).
No logic of its own — it only starts `poliac --stdio` and forwards commands; every diagnostic,
hover, quick-fix, and code lens still comes from the server.

### 5.4 Attaching from Neovim (no extension needed)

Confirms the server works with any LSP client, not just the packaged one. With
[`nvim-lspconfig`](https://github.com/neovim/nvim-lspconfig):

```lua
local lspconfig = require("lspconfig")
local configs = require("lspconfig.configs")

if not configs.poliac then
  configs.poliac = {
    default_config = {
      cmd = { "poliac", "--stdio" },        -- absolute path if not on PATH
      filetypes = { "terraform" },
      root_dir = lspconfig.util.root_pattern(".poliac.yaml", ".git"),
    },
  }
end

lspconfig.poliac.setup({})
```

Trigger `poliac.analyse` the same way any other `workspace/executeCommand` is invoked in your
setup, e.g.:

```lua
vim.lsp.buf_request(0, "workspace/executeCommand", {
  command = "poliac.analyse",
  arguments = { vim.uri_from_bufnr(0) },
})
```

Diagnostics, hover (`K`), and code actions (`vim.lsp.buf.code_action()`) work exactly as in
§5.2 — they're server features, not client-specific.

---

## 6. Supporting scripts (`scripts/`)

These are not part of poliac's runtime pipeline — they're tooling around it.

### 6.1 `scripts/aggregate_run.py` — build a metrics CSV from raw load-test output

```bash
python3 scripts/aggregate_run.py "ops data/<config>/<run_id>" --out examples/libvirt/<config>/analysis.csv
```

| Argument | Required | Meaning |
|---|---|---|
| `run_dir` (positional) | yes | a `results/<config>/<run_id>/` directory |
| `--out` | yes | output CSV path |

Input directory must contain `u<N>_system.csv` (host CPU/RAM/disk/network, MySQL, JVM heap
samples) and `u<N>_stats.csv` (Locust per-endpoint stats) per concurrency step `N` — steps are
auto-discovered by globbing `u*_system.csv`, no need to list them. Output is one row per step,
columns grouped `compute_*` / `network_*` / `storage_*` / `database_*` / `functions_*`, plain
mean/max/p95 over what was actually observed. Columns never collected for a given run are
dropped entirely, never zero-filled — a recommendation based on a hidden gap in the evidence
would be worse than no recommendation.

### 6.2 `scripts/lsp_smoke_test.py` — manual LSP handshake check

```bash
PYTHONPATH=src python3 scripts/lsp_smoke_test.py [workspace_root]
```

| Argument | Required | Default | Meaning |
|---|---|---|---|
| `workspace_root` (positional) | no | `.` | root path sent in the `initialize` request |

Spawns `python -m poliac --stdio`, hand-frames a single `initialize` request over stdin
(`Content-Length` header + JSON body), prints whatever comes back (the response, plus a
`showMessage` if `.poliac.yaml` loading had assumptions to report), then kills the subprocess.
**Only exercises the handshake** — no document is opened, no `poliac.analyse` is sent. Useful
for confirming the server starts and responds without needing a real editor.

---

## 7. Testing

```bash
pytest tests/ -v
```

No API key needed for anything — every LLM-touching test uses a stubbed/mocked client. See
ARCHITECTURE.md §8/§9 for what's covered per module.
