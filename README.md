# vector-bench

Automated, reproducible performance benchmark suite comparing **Vector**, **`agent-browser`**, and **`@playwright/mcp`**.

Designed to run locally or on a **Jenkins Azure VM** with full artifact archiving and JUnit XML reporting.

## Methodology (Why These Numbers Are Trustworthy)

- **Deterministic local fixtures (`fixtures/`):** 4 embedded HTML torture-test pages served from `127.0.0.1:0` (zero internet jitter), plus optional `--live-urls` for real sites like `https://pop-in.dev/`.
- **Statistical rigor:** Configurable `--iterations N` (default `20`) reporting **`p50` (median), `p95`, `min`, and `max`**.
- **Full process-tree RSS:** Sums controller + **all Chromium child processes** (`ps -axo pid=,ppid=,rss=`).
- **Explicit transport labels:** Separates `cli` (subprocess per call) from `mcp-stdio` (persistent pipe).
- **Snapshot completeness assertions:** Verifies expected interactive labels appear in each snapshot so smaller-by-dropping-content is flagged as a failure in JUnit XML.
- **Token counting:** Uses `tiktoken` (`cl100k_base`) when installed, otherwise explicitly labels `est:chars/4`.

## Local Usage

```bash
export PATH="$HOME/.cargo/bin:$HOME/.local/node/bin:$PATH"
export VECTOR_BIN=/path/to/vector/target/release/vector

python3 bench/runner.py \
  --iterations 20 \
  --tools vector,agent-browser,playwright-mcp \
  --live-urls https://pop-in.dev/,https://pop-in.dev/signup?accountType=ATTENDEE \
  --out-dir results
```

Outputs:
- `results/latest.json` — structured metrics
- `results/latest.md` — human-readable Markdown tables
- `results/junit.xml` — Jenkins JUnit trend/completeness report

## Deploying on Your Azure VM (Jenkins)

1. SSH into your Azure VM and run the one-shot setup script:
   ```bash
   git clone https://github.com/rufatazizzade/vector-bench.git
   chmod +x vector-bench/scripts/setup-azure-vm.sh
   ./vector-bench/scripts/setup-azure-vm.sh
   ```
2. In Jenkins:
   - Create a new **Pipeline** job (`vector-bench`).
   - Select **Pipeline script from SCM** → Git → `https://github.com/rufatazizzade/vector-bench.git` (branch `main`, script path `Jenkinsfile`).
   - Optionally add a **Build periodically** trigger (e.g. `H 3 * * *` for nightly benchmarks).
3. Click **Build with Parameters** — Jenkins will clone & build Vector in release mode, run the suite, archive `results/*`, and publish `results/junit.xml`.
