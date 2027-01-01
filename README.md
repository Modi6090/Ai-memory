# AI Memory

A local command-line tool for picking up where you left off in a coding project.
Save decisions, import conversations, and record the next task. When you return,
run `context` to see the project's notes and latest checkpoint.

AI Memory works with Codex CLI or directly from a terminal. It uses Python's
standard library and SQLite. No server, API key, or package installation is
required.

## Quick start

You need Python 3.8+ with SQLite support and Git to clone the repository.
The examples use Bash on Linux. Run these commands in the same terminal.

**1. Download the tool.**

```bash
git clone https://github.com/Modi6090/Ai-memory.git "$HOME/AI-Memory"
MEMORY="$HOME/AI-Memory/scripts/memory.py"
```

**2. Initialize the project you want to remember.** This example creates a
demo directory. To use an existing project, change into its directory instead.

```bash
mkdir -p "$HOME/projects/notes-demo"
cd "$HOME/projects/notes-demo"
python3 "$MEMORY" init --name "Notes demo"
```

Inside a Git repository, the CLI uses the repository root even when you run it
from a subdirectory. For a new project without Git, run `init` at its top level.
The CLI creates a local project marker and writes instructions for Codex.

**3. Save and retrieve a decision.**

```bash
python3 "$MEMORY" save --type decision --text "Use SQLite for offline notes."
python3 "$MEMORY" search "offline notes"
```

The search returns the decision with its type.

```text
[decision] Use SQLite for offline notes.
```

## Resume work across sessions

At the end of a session, run `python3 "$MEMORY" checkpoint` for interactive
prompts, or supply the fields directly.

```bash
python3 "$MEMORY" checkpoint \
  --objective "Add offline notes" \
  --completed "Chose SQLite for storage" \
  --files "No source files changed" \
  --commands "Saved and searched the storage decision" \
  --issues "None" \
  --tests "Confirmed the decision appeared in search" \
  --pending "Implement and test the notes table" \
  --next-step "Create the notes table with id, title and body columns"
```

In a new terminal, return to the same project and load its context.

```bash
MEMORY="$HOME/AI-Memory/scripts/memory.py"
cd "$HOME/projects/notes-demo"
python3 "$MEMORY" context
```

`context` prints optional global preferences, project Markdown notes, the five
most recent entries **per type** for decisions, lessons, and architecture, and
the latest checkpoint. Use `search` for older entries and imported conversations.

## Command reference

Run `python3 "$MEMORY" <command> --help` for the options of any command.

| Command | What it does |
| --- | --- |
| `init --name "Project name"` | Register the project or reopen its existing memory. |
| `status` | Show the project ID, root directory, record counts, and latest checkpoint. |
| `context` | Load the notes and checkpoint for the current project. |
| `save --type TYPE --text "Note"` | Add a searchable entry to SQLite. |
| `search "words"` | Find entries matching all search terms in this project, newest first. |
| `search "words" --all-projects` | Search every project in the same database, including from outside a project. |
| `checkpoint` | Record progress and write current and historical Markdown copies. |
| `history` | List this project's saved entries in chronological order. |
| `import transcript.json` | Confirm the destination, store the original file, and index its text. |

Valid `save` types are `decision`, `lesson`, `architecture`, `task`,
`conversation`, and `general`. Use `checkpoint` to update the task shown by
`context`. A `save --type task` entry only appears in search and history.

### Import a conversation

```bash
python3 "$MEMORY" import ./transcript.md
```

The importer accepts UTF-8 Markdown (`.md`, `.markdown`), text (`.txt`), and
JSON (`.json`). It prints a short preview and keeps the **full original file**
in SQLite and on disk. Remove secrets before importing. Use `--yes` to skip the
confirmation when you have already checked the destination with `status`.

## Where the files live

**In your working project**, `init` creates `.ai-memory-project` with a unique ID
and an `AGENTS.md` file with Codex instructions. It preserves existing
instructions. If they differ or an `AGENTS.override.md` file exists, check
`AI-MEMORY.md` for the memory instructions.

Keep the marker local. It is tied to the registered project path. Generated
instructions include absolute paths, so review them before sharing. In a Git
project, you can add the marker and any local-only instruction files to
`.git/info/exclude` without changing the team's ignore rules.

**In the AI Memory installation**, a single SQLite database stores records
by project ID. Two projects can share a name and still have separate histories.

```text
AI-Memory/
├── scripts/memory.py
├── tests/test_memory.py
├── DATABASE/memory.db
├── GLOBAL/                    # Optional shared context
│   ├── PROFILE.md
│   ├── PREFERENCES.md
│   └── CODING_RULES.md
└── PROJECTS/<project-id>/
    ├── PROJECT.md
    ├── ARCHITECTURE.md
    ├── DECISIONS.md
    ├── LESSONS.md
    ├── CONVERSATIONS/         # Copies of imported files
    └── TASKS/
        ├── CURRENT_TASK.md
        └── HISTORY/           # Numbered checkpoints
```

Edit the four project Markdown notes directly for long-lived context. The
`save` command writes to SQLite and leaves those notes unchanged. Use
`checkpoint` to update `CURRENT_TASK.md`, which the CLI regenerates from SQLite.

By default the storage directory is the parent of `scripts/`. To change it,
set `AI_MEMORY_HOME` to an absolute path and use it consistently. Generated
Codex instructions expect `scripts/memory.py` under that directory.

## Troubleshooting

- **Project is uninitialized** — Check the working directory and
  `AI_MEMORY_HOME`, then run `init` in the intended project.
- **Project marker is missing** — Run `init` again at the registered path with
  the same database to restore the original ID.
- **Project marker does not match** — Check whether you copied a project or
  changed storage directories. For a new independent copy, move the copied
  marker aside before running `init`. To resume the original history, use the
  original registered path and database.

## Run the tests

From the AI Memory repository root, run the standard library test suite.

```bash
cd "$HOME/AI-Memory"
python3 -m unittest discover -s tests -v
```

The tests use temporary projects and databases. They cover project isolation,
Git root detection, search, checkpoint recovery, imports, and persistence.
