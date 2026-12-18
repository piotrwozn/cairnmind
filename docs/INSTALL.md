# Installing Cairnmind

Start in **15 seconds** with the zero-file sandbox, or in **60 seconds** with a persistent, fully deterministic **embedded SQLite** store (**Stable 1.0**, not a preview). The recommended Quickstart runs on Linux, macOS, and native Windows with **Python 3.12–3.15 and `uv` only**, with no Java, Docker, WSL2, `tmux`, or Ollama/GPU required. Pass `--backend sqlite` explicitly when calling `cairnmind init`: a bare `cairnmind init` on an empty data directory still defaults to ArcadeDB (`resolved_backend()`).

Need HNSW vector search on very large multi-repo graphs, a remote/Kubernetes database, or local LLM Q&A via Ollama? Skip to [Advanced / Full Stack (ArcadeDB 26.12.1, tmux & optional Ollama)](#advanced--full-stack-arcadedb-26121-tmux--optional-ollama). You can also start on SQLite today and migrate losslessly later.

## Quickstart (SQLite, recommended)

### 15-second zero-file sandbox

Try Cairnmind directly from PyPI over the bundled `examples/sample-project` (ephemeral in-memory SQLite, zero files written in your directory):

```bash
uvx cairnmind try
```

### Persistent local install (embedded SQLite, Stable 1.0)

Install `uv` once if you do not have it yet (`curl -LsSf https://astral.sh/uv/install.sh | sh` on Linux/macOS, or `winget install astral-sh.uv` on Windows), then run:

```bash
uv tool install cairnmind
cairnmind init --backend sqlite
cairnmind project add my-app .
cairnmind install my-app        # wires Claude Code / Codex CLI (or see MCP presets below)
```

For Cursor, Cline, Zed, VS Code, Windsurf, or any other stdio MCP client:

```bash
cairnmind mcp generate --client cursor --write
cairnmind mcp test-connection
```

Embedded SQLite (`WAL + FTS5`, `state.db` schema v6) is a **first-class, Stable 1.0 backend** locked by [STABLE_CONTRACT.md](STABLE_CONTRACT.md), not a preview. It supports plans, versioned tasks, SHA-256 fingerprint-bound test gates, the 12-language code graph, `pulse`, `brief`, `impact`, full-text passage search, portable snapshots, and optional local vector search (`cairnmind[vec]`). It never changes your Git history or downloads models unless you ask.

### Quickstart (SQLite) vs. Advanced / Full Stack (ArcadeDB)

| | Quickstart: Embedded SQLite *(recommended, Stable 1.0; `--backend sqlite`)* | Advanced / Full Stack: ArcadeDB 26.12.1 *(bare `cairnmind init` default)* |
| --- | --- | --- |
| **Setup time** | ~60 seconds | ~10–15 minutes (+ optional model download) |
| **Requirements** | Python 3.12–3.15 & `uv` only | Python 3.12–3.15, `uv`, and **Java 21 or Docker** (`tmux` optional on POSIX) |
| **Best for** | Day-to-day local repos on Linux, macOS, and native Windows | HNSW vector indexes, very large/multi-repo graphs, remote/K8s connect-only DB (also supported on native Windows) |
| **Migration** | Run `cairnmind engine install` (or `--docker`), then `cairnmind migrate --to server` | Lossless bidirectional `cairnmind migrate` |

To upgrade an existing SQLite installation later without losing records, check runs, or plans:

```bash
cairnmind engine install        # or: cairnmind engine start --docker
cairnmind migrate --to server
```

To add optional local cited Q&A models via Ollama at any time, jump to [5. Download the models (optional)](#5-download-the-models-optional).

---

## Advanced / Full Stack (ArcadeDB 26.12.1, tmux & optional Ollama)

Use this section **only** if you want the full ArcadeDB 26.12.1 engine (native Java 21, Docker, or remote server), the POSIX `tmux` multi-pane terminal workspace, or local Ollama models. It takes about 15 minutes plus any optional model download.

Cairnmind runs on Linux, native Windows 10/11, Windows WSL2 Ubuntu and macOS with Apple silicon (tested on an M3 Pro with macOS 27). Native Windows supports **both** embedded SQLite and the full ArcadeDB 26.12.1 engine (native Java 21 or Docker Desktop), plus the standalone Textual workspace without tmux. On native Windows, run the PowerShell steps below (`scripts/install-windows.ps1`); for WSL2 Ubuntu, follow the WSL2 steps (`scripts/install-wsl.sh`); on a Mac, follow the macOS parts of steps 2 and 4.

### What gets installed

| Component | Where it comes from | Size |
| --- | --- | --- |
| Cairnmind | PyPI or this repository, installed as an isolated `uv` tool | a few MB |
| ArcadeDB 26.12.1 *(Full Stack only)* | downloaded by the installer from the official release, verified with SHA-256 (not needed for SQLite) | about 86 MB |
| `hf.co/cairnmind/cairnmind-qwen35-4b-v3-gguf:Q4_K_M` knowledge model | Ollama (Hugging Face Hub), on request | about 2.7 GB (`:Q8_0` optional at 4.5 GB) |
| `qwen3-embedding:0.6b` embeddings | Ollama, on request | about 640 MB |

The installer never changes your Codex or Claude Code configuration, never downloads models unless you ask, and never downloads the GitHub Copilot runtime.

### Requirements (Advanced / Full Stack)

| Requirement | Version | Notes |
| --- | --- | --- |
| Linux, native Windows 10/11, or Windows WSL2 Ubuntu | Windows 10/11 & Ubuntu 24.04 tested | Native Windows uses PowerShell and stores data in `%LOCALAPPDATA%\cairnmind` |
| or macOS on Apple silicon | macOS 27 tested | The commands run in Terminal |
| Java | 21 or newer, or Docker | Only required for the ArcadeDB engine, not needed for embedded SQLite (`--backend sqlite`) or remote connect-only ArcadeDB |
| tmux | 3.4 or newer, optional (POSIX only) | Only for the POSIX terminal workspace (`cairnmind`); native Windows uses the standalone Textual workspace without tmux |
| uv | current | Installs Cairnmind on Python 3.12–3.15 (`.python-version` and `uv.lock` pin 3.12 for source installs) |
| Ollama | current, optional | Runs the knowledge agent's local models; without models Cairnmind works in deterministic-only mode |
| GPU | optional | Default 4B LoRA v3 (`Q4_K_M`) + `qwen3-embedding:0.6b` need roughly 3.3 GB on disk (~5.2 GB peak RAM on large repo Q&A; optional `qwen3.5:9b` needs ~7 GB); on CPU it works, but answers are slower; on an Apple M3 Pro, in one measured 9B run, an extraction call took up to 52 s ([measurement](evaluation/RESULTS.md#extraction-on-apple-silicon-266)) |
| Terminal | 80 × 24 or larger | The multi-pane Cockpit layout needs 140 × 42 |

### 1. Prepare Windows (WSL2 only — skip on native Windows, Linux and macOS)

*(This step is for WSL2 only. Native Windows supports both embedded SQLite and full ArcadeDB without WSL2; skip ahead to [Native Windows (PowerShell)](#native-windows-powershell).)*

In PowerShell, install WSL2 with Ubuntu and restart when asked:

```powershell
wsl --install -d Ubuntu
```

If you have an NVIDIA GPU, install the current Windows driver. Do not install an NVIDIA driver inside Ubuntu. Then open Ubuntu and check that the GPU is visible:

```bash
nvidia-smi
```

### 2. Install system tools

Inside Ubuntu:

```bash
sudo apt update
sudo apt install -y openjdk-21-jre-headless tmux git curl
curl -LsSf https://astral.sh/uv/install.sh | sh
curl -fsSL https://ollama.com/install.sh | sh  # optional
```

Open a new terminal so that `uv` is on your `PATH`, then check the versions:

```bash
java -version
tmux -V
uv --version
ollama --version
```

#### macOS

With [Homebrew](https://brew.sh) installed, in Terminal:

```bash
brew install openjdk@21 tmux uv ollama  # ollama is optional
brew services start ollama  # optional
```

Homebrew's programs (tmux, uv) are found only in a shell that has `/opt/homebrew/bin` on its PATH. If `tmux -V` says the command is not found, add Homebrew to your shell profile with the `brew shellenv` line its installer printed ("Next steps"), then open a new Terminal window. For the current window only:

```bash
eval "$(/opt/homebrew/bin/brew shellenv)"
```

macOS does not find Homebrew's Java on its own: `java` on a Mac without a JDK only says that no Java Runtime is found. Link it where macOS looks for Java, as Homebrew advises. Then `java` finds it in every program, also in one that a desktop app starts without reading your shell profile:

```bash
sudo ln -sfn "$(brew --prefix openjdk@21)/libexec/openjdk.jdk" /Library/Java/JavaVirtualMachines/openjdk-21.jdk
```

Check the versions:

```bash
/usr/libexec/java_home -v 21+
java -version
tmux -V
uv --version
ollama --version
```

A JDK installed from a package instead (Temurin, Zulu, Oracle) goes to `/Library/Java/JavaVirtualMachines` by itself and needs no link.

#### Native Windows (PowerShell)

On Windows 10/11 without WSL2, install Git, `uv` and Java 21 (or Docker Desktop) in PowerShell:

```powershell
winget install Git.Git astral-sh.uv EclipseAdoptium.Temurin.21.JDK
```

Open a new Windows Terminal or PowerShell window, clone or unpack Cairnmind, and run the native Windows installer:

```powershell
git clone https://github.com/piotrwozn/cairnmind.git
cd cairnmind
pwsh -File scripts/install-windows.ps1
# or with Windows PowerShell 5.1:
powershell -ExecutionPolicy Bypass -File scripts/install-windows.ps1
```

Pass `-PullModels` to also download the local Ollama models after installation, or `-Autostart` to register per-user logon autostart (with automatic restart on failure) in Windows Task Scheduler without requiring Administrator rights (you can also manage it later via `cairnmind service autostart install|status|remove`, and `cairnmind doctor --json` reports `service_autostart`). Data is stored in `%LOCALAPPDATA%\cairnmind` (override with `CAIRNMIND_HOME` or `--data-dir`), and `cairnmind` launches the standalone Textual workspace without needing tmux. When Java 21 is absent and Docker Desktop is running, `cairnmind engine start --docker` runs the pinned ArcadeDB container directly via `--mount type=bind` (verified on Windows 11 with Docker Desktop 4.100.0: 3.1 s start, `init` + `project add` + `index` + `backup`, 1.2 s stop).

### 3. Get Cairnmind

Choose one option.

**From PyPI (fastest).** Try Cairnmind in 15 seconds with zero files written, or install it directly as an isolated `uv` tool:

```bash
uvx cairnmind try
uv tool install cairnmind
```

**From a GitHub release archive.** Download the source archive of the [latest release](https://github.com/piotrwozn/cairnmind/releases/latest) and unpack it:

```bash
mkdir -p ~/src && cd ~/src
curl -LO https://github.com/piotrwozn/cairnmind/releases/download/v1.0.1/cairnmind-1.0.1.tar.gz
tar -xzf cairnmind-1.0.1.tar.gz
cd cairnmind-1.0.1
```

**From source.** Clone the repository to follow the latest `main`:

```bash
git clone https://github.com/piotrwozn/cairnmind.git ~/src/cairnmind
cd ~/src/cairnmind
```

#### Pre-releases (release candidates)

*(For normal use, install the latest stable `v1.0.1` release from PyPI above. `v1.0.0-rc1` below is only an example of pre-release tag and asset naming.)*

Release candidates (such as `v1.0.0-rc1`) are published as GitHub Pre-releases and do not move the `releases/latest` stable URL. Python package tools normalize `-rc1` to PEP 440 `rc1` in asset filenames, so the `v1.0.0-rc1` tag attaches `cairnmind-1.0.0rc1-py3-none-any.whl`, `cairnmind-1.0.0rc1.tar.gz`, and `SHA256SUMS`.

Download the checksum file and either the source archive or the pre-built wheel from the pre-release tag you are testing:

```bash
mkdir -p ~/src/cairnmind-rc && cd ~/src/cairnmind-rc
curl -LO https://github.com/piotrwozn/cairnmind/releases/download/v1.0.0-rc1/SHA256SUMS
curl -LO https://github.com/piotrwozn/cairnmind/releases/download/v1.0.0-rc1/cairnmind-1.0.0rc1.tar.gz
curl -LO https://github.com/piotrwozn/cairnmind/releases/download/v1.0.0-rc1/cairnmind-1.0.0rc1-py3-none-any.whl
sha256sum --ignore-missing -c SHA256SUMS
```

Choose one installation method:

- **With the platform installer (source archive):**

  ```bash
  tar -xzf cairnmind-1.0.0rc1.tar.gz
  cd cairnmind-1.0.0rc1
  bash scripts/install-wsl.sh                     # Linux, WSL2, or macOS
  # On native Windows (PowerShell):
  # pwsh -File scripts/install-windows.ps1
  ```

- **Directly from the wheel:** pre-release wheels are built with `CAIRNMIND_BUILD_UI=1`, so `cairnmind/ui_dist/` is bundled and Node.js is not required (Cairnmind supports Python 3.12–3.15; `--python 3.12` pins the runtime matched by `uv.lock`, and bare `cairnmind init` defaults to ArcadeDB — pass `--backend sqlite` for SQLite):

  ```bash
  uv tool install --python 3.12 --force ./cairnmind-1.0.0rc1-py3-none-any.whl
  cairnmind init
  cairnmind doctor
  ```

  To include optional extras (such as `vec` for SQLite vector search, `copilot`, or `nli` for `--verifier nli`), install from the unpacked source archive with `"./cairnmind-1.0.0rc1[all]"`.

To test a release candidate alongside an existing stable installation without touching your daily memory store, export an isolated `CAIRNMIND_HOME` (or pass `--data-dir PATH`) and set custom `CAIRNMIND_PORT` / `CAIRNMIND_COCKPIT_PORT` if running concurrently. To upgrade an existing installation's data directory to or between candidates, see [UPGRADING.md](UPGRADING.md#pre-releases-and-release-candidates).

### 4. Run the installer

**Upgrading from DevBrain.** The installer removes the earlier `devbrain` uv tool and keeps your memory in `~/.local/share/devbrain`. Projects set up by DevBrain still point their hooks and MCP entries at the removed Python, so the installer then lists one `cairnmind install <project>` command per registered project; run them before starting Codex or Claude Code in those projects. Since 0.13.0 the package installs only the `cairnmind` command; the `devbrain` alias is gone.

From the directory that contains `pyproject.toml`:

```bash
bash scripts/install-wsl.sh
```

The same script installs on Linux, WSL2 and macOS (with the bash that macOS ships). On native Windows, run `pwsh -File scripts/install-windows.ps1` (or `powershell -ExecutionPolicy Bypass -File scripts/install-windows.ps1`; see [Native Windows (PowerShell)](#native-windows-powershell)) instead.

The installer:

1. checks Java and tmux versions; without Java 21 it goes on when Docker answers, and without Java 21 and without Docker it stops, names both and says to run it again; without tmux 3.4+ it says the terminal workspace is unavailable and goes on (native Windows does not use tmux and runs the standalone Textual workspace instead);
2. installs Cairnmind as a `uv` tool, with dependency versions pinned by `uv.lock`;
3. downloads and verifies ArcadeDB, starts the engine and initialises your local memory in `~/.local/share/cairnmind` on Linux, macOS and WSL2 (or keeps using `~/.local/share/devbrain` if an earlier version created it), and in `%LOCALAPPDATA%\cairnmind` on native Windows; with Docker, the ArcadeDB archive is not downloaded; `cairnmind init` downloads Cairnmind's engine image instead;
4. runs `cairnmind doctor` and prints its summary: what is required and present, required and missing, optional and off, and the next step. The installer ends with doctor's exit code: 1 when something required is missing.

A run that replaces an installed version says when it stops the running service, and says that nothing is downloaded when the pinned engine is already unpacked.

If the installer prints `Add this directory to PATH`, add that directory to your shell profile and open a new terminal.

The Java it checks is the one the engine runs: on Linux `java` on `PATH`; on macOS an absolute `JAVA_HOME` when that has `bin/java`, otherwise the one that `/usr/libexec/java_home -v 21+` finds (checked by the installer), otherwise `java` on `PATH`; on native Windows an absolute `JAVA_HOME` when that has `bin\java.exe`, otherwise `java` on `PATH`. A `java_executable` set in `config.json` of the data directory comes before all of them.

#### Manual installation

The same steps can be run by hand from the directory that contains `pyproject.toml`, for example on a system where you do not want to run the script:

```bash
uv tool install --python 3.12 .
cairnmind engine install
cairnmind init
cairnmind engine status
```

This simpler form lets `uv` resolve dependency versions itself; the installer additionally pins them to `uv.lock`. Cairnmind supports Python 3.12–3.15 (`--python 3.12` pins the `.python-version` / `uv.lock` runtime for source installs). Bare `cairnmind init` initializes ArcadeDB because `resolved_backend()` defaults an empty data directory to `"arcade"`; to initialize SQLite manually instead, skip `cairnmind engine install` and run `cairnmind init --backend sqlite`.

#### Running the database in a container instead

**The engine in Docker, started by Cairnmind.** With Docker and without Java 21, the installer and `cairnmind init` choose Docker and say so: `cairnmind engine start` then runs Cairnmind's image (`ghcr.io/piotrwozn/cairnmind-arcadedb`, pinned by digest) on `127.0.0.1:2480`, with the data directory mounted and its files owned by you. Choose it yourself with `cairnmind engine start --docker` (or `--docker --build` to build the image on this machine), and go back with `cairnmind engine start --native`. The choice is saved as `engine_mode` in `config.json`; the two engines never run on one data directory at once. `cairnmind engine stop` stops and removes this installation's container (`docker ps -a` then shows none, and `cairnmind engine status` shows `container` as `absent` with the advice to start the engine); your memory stays in the data directory, and `cairnmind engine start` creates the container again on the same data. A data directory that already holds a native engine stays native until you choose Docker. Docker must run on this machine: a remote `DOCKER_HOST` or docker context, rootless Docker and Podman are not supported.

To run ArcadeDB yourself in a container, on a server or on a laptop for development, see [DEPLOYMENT.md](DEPLOYMENT.md). It also covers backups, restores and upgrading the database.

An installation that uses such a database is connect-only: it never installs, starts or stops an engine and needs no Java. Set `CAIRNMIND_ARCADE_CONNECT_URL` to the database address before you run the installer, and it skips the Java check and the ArcadeDB download; then follow [Connect-only installations](DEPLOYMENT.md#connect-only-installations) to create the database user and the store. The rest of this page (models, coding assistants, the first project) is the same.

### 5. Download the models (optional)

Ollama usually runs as a service after installation. If it does not, start it in a separate terminal with `ollama serve`. Then:

Optional: download local Ollama models:

```bash
cairnmind models pull  # optional
cairnmind doctor
```

Models are optional. When `cairnmind init` finds no model server, or not both models, it saves `knowledge_agent: disabled` in `config.json` and says so: plans, tasks, checks, `brief`, `impact`, memory and file indexing work as usual, extraction and embedding jobs wait, `cairnmind status` shows `models: not configured (deterministic-only mode)` and how many jobs wait (its `indexing` group counts the embedding jobs, which wait without models, while file indexing itself works), and `cairnmind ask` is a full-text search of the project's memory: it makes no answer (`unavailable`) and lists the passages that match words of the question. `cairnmind models pull` (or `cairnmind models set`) turns the knowledge agent on; restart the service afterwards and the waiting jobs run. To turn it off again, set `knowledge_agent` to `disabled` in `config.json` and restart the service. An installation from before 0.13.0 keeps its models.

`cairnmind doctor` checks Python, Java, tmux, the engine, Ollama and the coding clients, read-only (no logins, downloads or model sessions). It exits 1 when something required is missing (the engine, Java or Docker for it, a store whose writer role was lost or cannot be read, a shell whose commands are refused, an invalid `knowledge_agent`) and 0 otherwise. An installation that only reads a store another one writes is not missing anything: it exits 0, `store_writer.role` is `reader`, and the summary says so and names who writes (a moved or copied data directory of the writer itself is not that: it exits 1); models, tmux and the coding clients never change the exit code. In a terminal it prints a summary: required and present, required and missing, optional and not working (models or a client that are set up but fail), optional and off (on POSIX without tmux 3.4+ the terminal workspace — native Windows uses the standalone Textual workspace without tmux — and without models the local models), and the next step, which names `project add` until a project is registered. `cairnmind doctor --json` prints the full report, which is also what a pipe, a file or a script gets, with the same exit code; it has `projects`, the number of registered projects (`null` when the store cannot be read), and there, without tmux 3.4+ it has `cockpit: unavailable (tmux 3.4+ not found)`, and with no models `knowledge_agent: disabled (deterministic-only mode)`.

`cairnmind setup` shows, in three lines, where storage runs (and whether this installation writes it), where each memory model runs, where memory text goes, whether the models were evaluated, and what runs on this machine; `--json` prints the structured form. Without a profile it changes no setting of an initialized installation: it ends with the commands that do. Like every command, it first creates a missing `config.json` and saves a database address seen for the first time in `CAIRNMIND_ARCADE_CONNECT_URL`; an empty variable counts as unset. `cairnmind doctor` starts with the same lines as its `topology` key, and `cairnmind status` has it for the running service. A value that comes from a variable (`CAIRNMIND_ARCADE_CONNECT_URL`, `CAIRNMIND_OLLAMA_URL`, `CAIRNMIND_PORT`) names the variable; "config.json" in the report means "not from a variable".

`cairnmind setup PROFILE` moves them, one of three profiles. `local` is the engine Cairnmind manages on this machine, with the memory models on this computer. `remote-db` is a database this installation only connects to (`--url`, `--user`, `--database`, `--password-file`, and `--ca-file` for a private certificate authority), with the models on this computer. `remote` is the same database and both memory models on one server on another computer (`--models-url`, `--provider`, `--chat-model`, `--embedding-model`, `--credential-ref`, and `--allow-remote`, the consent to send memory text there). Each target is tested before anything is saved: the database (its version, the sign-in, the database itself), each model (the test call `models set` makes), and the private files. Without `--yes` the command only tests and prints what would change, what has to be rebuilt (the vectors, when the embedding model changes) and what is left as it is (the store on this machine, the remote store, a model server), and exits with status 1; with `--yes` it makes the change. No option takes a password or a key: you create the private file (mode 0600), `--password-file` names it, and only its path is saved; `--admin-password-file` names the server's root password for one step, creating the database and its user as `cairnmind db create-user` does, and is never saved. A store that another installation already writes makes this one a reader; `setup` never takes the writing over (`cairnmind store takeover --yes` is a separate decision). Going back to `local` from a store Cairnmind only connects to needs a choice: `--backup FILE` writes a checked backup of that store into the new file and restores it into the store on this machine under the same rule as `cairnmind restore` (the person's confirmations are kept only while the workspace is open and holds its key, otherwise each becomes the backup's claim and accepted transcript record kinds are withdrawn; the plan says which way it will go and the output, with `person_confirmations`, which way it went), `--empty` uses the store on this machine without that data; the remote store is only read, never changed or deleted. If a step fails, `config.json` is put back as it was and the backup file is named. `setup PROFILE` is refused while the knowledge service runs (`cairnmind stop` first; nothing restarts by itself), in a coding session, and while a variable such as `CAIRNMIND_ARCADE_USER` would replace a setting it saves. The workspace makes the same change from **More → Settings → Storage and models** (a button for each profile), which, after a consent dialog, stops the service, runs setup and starts it again ([Terminal](TERMINAL.md#changing-where-storage-and-models-run)). Moving out of a store on this machine does not copy its data: the plan names `cairnmind backup FILE` before and `cairnmind init` and `cairnmind restore FILE` after.

In the workspace, **More → Settings → Storage and models** shows the three lines of `cairnmind setup` as the running knowledge service loaded them (whether the models were evaluated is left to `cairnmind doctor`) and, for each profile, a button that carries the change out from the workspace (it tests the target, shows the plan and changes nothing until you agree) and the command to run after `cairnmind stop` as the other way (see [TERMINAL.md](TERMINAL.md)).

### 6. Connect your coding assistants

Install and sign in to the clients you want to use (inside the same Ubuntu distribution for WSL2 only, or directly on Linux, macOS or native Windows) with their own installers:

- [Codex CLI](https://developers.openai.com/codex/cli)
- [Claude Code](https://code.claude.com/docs/en/setup)

Then check that Cairnmind can drive them safely:

```bash
cairnmind doctor --contract
```

Each check shows the line of client output that proved it. A client that fails a check is not launched, because a verified resume cannot be guaranteed.

`cairnmind doctor --contract --format text` prints the client compatibility checks as one line per client and check, with the output line that confirmed each one or, for a failed check, what was needed and what was found. A check that needs no output shows its requirement in parentheses. Each installed client ends with a `verified_resume` line; the command exits with 1 only when that line is `failed`. A client that is not installed gets a single `installed  missing` line and does not change the exit code. JSON stays the default.

API agents (OpenAI, Anthropic, OpenAI-compatible endpoints, Ollama) and GitHub Copilot are configured later in the workspace under **Connections**; see [API.md](API.md). GitHub Copilot needs its SDK, which is an optional extra of the package: `uv tool install --python 3.12 --reinstall "cairnmind[copilot]"` (or `".[copilot]"` from an unpacked release or source checkout; Cairnmind supports Python 3.12–3.15, and `--python 3.12` matches the lockfile pin — replace or omit it if installing on 3.13–3.15 with compatible wheels). The other optional extras are `"cairnmind[vec]"` (vectors for the SQLite store), `"cairnmind[nli]"` (`onnxruntime` and `tokenizers` for the opt-in refuse-only local CPU NLI verifier `cairnmind ask --verifier nli`, reading offline local ONNX files from `CAIRNMIND_MODEL_DIR` or `<data_dir>/models/nli/`, fine-tuned export `cairnmind/cairnmind-nli-deberta-v3-base-v3` [704 MB FP32 ONNX]; see `RECOMMENDED_NLI_MODEL` in `src/cairnmind/agents/nli_verifier.py`), or `"cairnmind[all]"` to install all three (`copilot`, `vec`, and `nli`). `cairnmind doctor` names the command when a Copilot connection exists and the SDK is missing.

### 7. Open your first project

```bash
cairnmind project add my-app ~/src/my-app
cairnmind remember my-app "Accounts lock after five failed logins."
cairnmind brief my-app
cairnmind install my-app
cairnmind
```

`cairnmind remember` stores a first finding as proposed, and `cairnmind brief` shows it waiting for review: neither needs models, tmux or a coding assistant.

`cairnmind install` adds the project's MCP server entry, session hooks and agent instructions for the installed clients, keeping your existing configuration. It writes for the installed clients only: a client that is not installed gets nothing, not even its instruction block. In the project it creates or updates `.mcp.json`, `AGENTS.md`, `CLAUDE.md`, `.claude/` and `.codex/`; for Claude Code 2.1.238 or newer it also writes the `cairnmind-recorder` subagent, `.claude/agents/cairnmind-recorder.md` ([EXTERNAL_CLIENTS.md](EXTERNAL_CLIENTS.md#recording-without-spending-the-conversations-context); `cairnmind install --no-recorder` removes it and keeps it off for the project, `--recorder` turns it on again); review them before committing. Cairnmind's own block in `AGENTS.md` and `CLAUDE.md` is left out of the project's index, so it does not come back in `ask`; a block indexed by an earlier version leaves the index the next time the project is indexed (`cairnmind index my-app`, or by itself when the service indexes the project after it starts). `cairnmind` opens the workspace. Choose the project, check the assistant, then select **Start work**. See [TERMINAL.md](TERMINAL.md) for navigation.

A project registered by mistake: `cairnmind project remove my-app` says what would stop, what stays and where, and changes nothing; `--yes` removes it from the registry and keeps its memory. `cairnmind project add` with the same name and folder brings it back with its memory (not for a folder inside the data directory, which `project add` refuses: its memory stays until it is deleted in the workspace (More, then Delete project memory), after a backup); any other name or folder is a new project, and the workspace's Add folder says which happened. `--root FOLDER` removes one extra folder instead. `cairnmind project list --removed` lists removed projects. It is refused while the project has a session in the workspace or a job in work. Nothing in the project's folder is changed, so the files `cairnmind install` wrote stay there, and the hooks among them keep recording events that wait until the project is back.

## Verify the installation (optional)

These evaluations use your local models in isolated databases and never touch your projects:

```bash
cairnmind eval run       # 20 recall questions with the local knowledge agent
cairnmind eval memory    # extraction, portable transfer and cited recall
```

See [EVALUATION.md](EVALUATION.md) for what they measure.

## Upgrading

- From DevBrain 0.8.0, or from 0.7.2 with existing data: follow [UPGRADING.md](UPGRADING.md).
- For later releases, read the release notes first, then run the installer from the new source directory. If an editor has `cairnmind mcp --client external` open, the installer names that process and stops: close the server in the editor, or end the process, run the installer again, and start the server again afterwards. When the installed version's configuration has a Copilot profile, the installer adds the Copilot extra and says so in one line; a fresh install, or an upgrade without such a profile, installs no extra (and when the configuration cannot be read, the installer says so and names the command that adds the extra).

## Uninstalling

```bash
cairnmind workspace stop
cairnmind stop
cairnmind engine stop
uv tool uninstall cairnmind
```

Close editors that use `cairnmind mcp --client external` before this: their next tool call starts the service again.

With the engine in Docker, its image (about 640 MB, pinned by digest) stays in Docker's storage: `cairnmind engine status` names it (`image`); remove it with `docker image rm` and that reference.

This keeps your memory in the data directory that `cairnmind doctor` names ("Memory is kept in ...": `~/.local/share/cairnmind` on Linux, macOS and WSL2, or `%LOCALAPPDATA%\cairnmind` on native Windows). To remove it too, first make a backup with `cairnmind backup ~/cairnmind-backup.cairnmind.json.gz` (on native Windows PowerShell: `cairnmind backup $env:USERPROFILE\cairnmind-backup.cairnmind.json.gz`), then delete the directory. Deleting it cannot be undone.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `cairnmind: command not found` | Add the directory printed by the installer to `PATH`, or run `uv tool update-shell` and open a new terminal. |
| `Java 21+ is required` | `sudo apt install openjdk-21-jre-headless`, and check that `java -version` reports 21 or newer. On macOS: `brew install openjdk@21` and the `sudo ln -sfn` line of step 2; when the message names `JAVA_HOME`, that Java is too old: point `JAVA_HOME` at Java 21 or unset it. |
| `ArcadeDB HTTP 401 ... does not accept the sign-in of ...` | Another data directory's engine runs on the same port. Set `arcade_url` in this data directory's `config.json` to a free port (for example `http://127.0.0.1:2490`), or stop that engine with `cairnmind stop` and `cairnmind engine stop`, run with the `--data-dir` that started it. |
| `Or install Docker and start it; the engine then runs in a container` after `Java not found` | Neither Java 21 nor Docker was found. Install one of them (Docker must be running), then run the installer again. |
| `Docker is on the path but did not answer` | No Java 21, and `docker` is installed but its daemon does not answer (Docker Desktop stopped, or its WSL integration off). Start Docker and run the installer again, or install Java 21 as above. |
| `Java not found` or `macOS answers so when no JDK is installed` on macOS | No Java 21 is found. If Homebrew's `openjdk@21` is installed, the installer prints the `sudo ln -sfn ...` line that links it where macOS finds it. |
| `Version 3.4+ is required` for tmux, or `The terminal workspace needs tmux 3.4 or newer` | Only the POSIX terminal workspace (Linux, WSL2 and macOS) needs tmux 3.4+; on native Windows `cairnmind` opens the standalone Textual workspace without tmux, and `cairnmind serve`, `run`, `mcp` and `brief` work without it everywhere. Ubuntu 24.04 ships tmux 3.4. On older releases, upgrade Ubuntu or build tmux 3.4. On macOS: `brew upgrade tmux`. |
| `Cannot reach Ollama` | Start `ollama serve`, then run `cairnmind models pull` again. |
| `Local ArcadeDB is unavailable (ReadTimeout)` after about 30 seconds, while `cairnmind engine status` says the engine runs | Very rarely the engine does not read one request. Nothing is half-written: run the command again. See [STORAGE_AND_MAINTENANCE.md](STORAGE_AND_MAINTENANCE.md#when-the-engine-does-not-read-a-request-558) for backups, restores and indexing. |
| `cairnmind` exits with code 2 | It needs an interactive terminal. Run it directly in Windows Terminal or another terminal, not through a pipe. |
| A client is not launched | Run `cairnmind doctor --contract`; the failing check names the missing capability. |
| The layout looks cramped | Enlarge the terminal, or stay in the default Focus view, which works at 80 × 24. |
