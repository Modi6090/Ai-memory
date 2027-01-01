#!/usr/bin/env python3
"""Local, project-scoped memory for Codex CLI."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import NamedTemporaryFile
from uuid import uuid4

MARKER = ".ai-memory-project"
KINDS = ("conversation", "decision", "lesson", "architecture", "task", "general")

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, root TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS projects_created ON projects(created_at);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
    type TEXT NOT NULL CHECK(type IN
        ('conversation','decision','lesson','architecture','task','general')),
    text TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memories_project_time ON memories(project_id, created_at);
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
    filename TEXT NOT NULL, summary TEXT NOT NULL, original BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS conversations_project_time ON conversations(project_id, created_at);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
    content TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_project_time ON tasks(project_id, created_at);
"""

FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(text, content='memories', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS memories_fts_insert AFTER INSERT ON memories BEGIN
    INSERT INTO memory_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS memories_fts_delete AFTER DELETE ON memories BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS memories_fts_update AFTER UPDATE ON memories BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO memory_fts(rowid, text) VALUES (new.id, new.text);
END;
"""


class MemoryError(Exception):
    pass


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def create_once(path, content):
    """Publish a complete file atomically, preserving an existing destination."""
    publish(path, content, replace=False)


def publish(path, content, *, replace):
    data = content.encode("utf-8") if isinstance(content, str) else content
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            if replace:
                temporary.replace(path)
            else:
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    pass
        finally:
            temporary.unlink(missing_ok=True)


def read_marker(root):
    marker = root / MARKER
    if not marker.exists() and not marker.is_symlink():
        return None
    if marker.is_symlink() or not marker.is_file():
        raise MemoryError(f"Invalid project marker at {marker}.")
    value = marker.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", value):
        raise MemoryError(f"Invalid project marker at {marker}.")
    return value


def detect_root(cwd, registered_roots):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    git_paths = (directory / ".git" for directory in (cwd, *cwd.parents))
    if any(path.is_file() or path.is_symlink() or (path / "HEAD").exists()
           for path in git_paths):
        git = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, env=env, check=False,
        )
        if git.returncode:
            raise MemoryError("Git could not resolve the repository root. Check Git and repository access.")
        return Path(git.stdout.rstrip("\n")).resolve()
    for directory in (cwd, *cwd.parents):
        marker = directory / MARKER
        if marker.exists() or marker.is_symlink() or str(directory) in registered_roots:
            return directory
    return cwd


class Store:
    def __init__(self, base):
        self.base = base.resolve()
        database = self.base / "DATABASE"
        database.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(database / "memory.db", timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
        try:
            self.db.execute("CREATE VIRTUAL TABLE temp.fts_probe USING fts5(text)")
        except sqlite3.OperationalError as exc:
            if "no such module: fts5" not in str(exc):
                raise
            self.fts = False
            # A database may have been opened on a build with FTS5 previously.
            # Remove these write hooks until the index can be rebuilt.
            with self.write():
                for trigger in ("insert", "delete", "update"):
                    self.db.execute(f"DROP TRIGGER IF EXISTS memories_fts_{trigger}")
        else:
            self.fts = True
            self.db.execute("DROP TABLE temp.fts_probe")
            # Only build the index once. The triggers maintain it thereafter.
            with self.write():
                existing = self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='memories_fts_insert'"
                ).fetchone()
                if not existing:
                    self.install_fts()

    def install_fts(self):
        statement = ""
        for line in FTS.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                self.db.execute(statement)
                statement = ""
        self.db.execute("INSERT INTO memory_fts(memory_fts) VALUES ('rebuild')")

    @contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            yield

    def root(self):
        roots = {row["root"] for row in self.db.execute("SELECT root FROM projects")}
        root = detect_root(Path.cwd().resolve(), roots)
        if root in (Path.home().resolve(), Path(root.anchor)):
            raise MemoryError("Choose a project directory outside the home directory root.")
        return root

    def registered(self, root):
        return self.db.execute("SELECT * FROM projects WHERE root=?", (str(root),)).fetchone()

    def active(self, root):
        marker = read_marker(root)
        row = self.registered(root)
        if marker is None and row is None:
            raise MemoryError(f"Project is uninitialized at {root}. Run memory.py init --name 'Project Name'.")
        if marker is None:
            raise MemoryError(f"Project marker is missing at {root}. Restore the registered ID {row['id']}.")
        if row is None or row["id"] != marker:
            raise MemoryError(f"Project marker at {root} does not match its registered path and ID.")
        return row

    def initialize(self, name):
        with self.write():
            root = self.root()
            marker = read_marker(root)
            row = self.registered(root)
            if marker is not None:
                row = self.active(root)
            elif row is None:
                project_id = uuid4().hex
                self.db.execute(
                    "INSERT INTO projects VALUES (?, ?, ?, ?)",
                    (project_id, name, str(root), timestamp()),
                )
                row = self.registered(root)
            # An explicit init can repair a missing marker using the same registered ID.
        with self.write():
            marker = read_marker(root)
            if marker is not None:
                self.active(root)
            else:
                create_once(root / MARKER, row["id"] + "\n")
                self.active(root)
            self.prepare_files(row)
        self.sync_checkpoint(row)
        for conversation in self.db.execute(
            "SELECT id FROM conversations WHERE project_id=?", (row["id"],)
        ).fetchall():
            self.sync_conversation(row, conversation["id"])
        return row

    def project_directory(self, project):
        folder = self.base / "PROJECTS" / project["id"]
        if folder.resolve() != folder:
            raise MemoryError(f"Project memory directory uses a symlink at {folder}.")
        return folder

    def prepare_files(self, project):
        directory = self.project_directory(project)
        for folder in ("CONVERSATIONS", "TASKS/HISTORY"):
            self.path(project, folder).mkdir(parents=True, exist_ok=True)
        templates = {
            "PROJECT.md": f"# {project['name']}\n\nProject ID `{project['id']}`\n\n## Purpose\n",
            "ARCHITECTURE.md": "# Architecture\n\n## Components\n\n## Data flow\n",
            "DECISIONS.md": "# Decisions\n\n## Notes\n",
            "LESSONS.md": "# Lessons\n\n## Verified fixes\n",
            "TASKS/CURRENT_TASK.md": "# Current Task\n\nNo checkpoint recorded.\n",
        }
        for filename, content in templates.items():
            create_once(self.path(project, filename), content)
        root = Path(project["root"])
        agents = root / "AGENTS.md"
        instructions = self.instructions(directory)
        create_once(agents, instructions)
        override = root / "AGENTS.override.md"
        if (agents.is_symlink() or agents.read_text(encoding="utf-8") != instructions
                or override.exists() or override.is_symlink()):
            create_once(root / "AI-MEMORY.md", instructions)

    def path(self, project, filename):
        path = self.project_directory(project) / filename
        if path.resolve() != path:
            raise MemoryError(f"Project memory path uses a symlink at {path}.")
        return path

    def instructions(self, directory):
        return f"""# Project Memory

Run `python3 "{self.base / 'scripts/memory.py'}" context` before substantial work.
Use only the project memory under `{directory}`. Read `PROJECT.md`,
`ARCHITECTURE.md`, `DECISIONS.md`, `LESSONS.md`, and `TASKS/CURRENT_TASK.md`
as relevant. Search project conversations with the memory CLI. Save verified
decisions and lessons and write checkpoints at milestones and before ending.
"""

    def add_memory(self, project_id, kind, text, created):
        self.db.execute(
            "INSERT INTO memories(project_id, type, text, created_at) VALUES (?, ?, ?, ?)",
            (project_id, kind, text, created),
        )

    def search(self, project_id, query, all_projects):
        scope = "" if all_projects else " AND m.project_id = ?"
        tokens = re.findall(r"[^\W_]+", query)
        if self.fts and tokens:
            condition = "m.id IN (SELECT rowid FROM memory_fts WHERE memory_fts MATCH ?)"
            parameters = [' AND '.join(f'"{token}"' for token in tokens)]
        else:
            words = tokens or [query]
            condition = " AND ".join("instr(lower(m.text), lower(?)) > 0" for _ in words)
            parameters = words
        if not all_projects:
            parameters.append(project_id)
        return self.db.execute(
            f"SELECT m.*, p.name FROM memories m JOIN projects p ON p.id=m.project_id "
            f"WHERE {condition}{scope} ORDER BY m.id DESC", parameters,
        )

    def latest(self, project_id):
        return self.db.execute(
            "SELECT * FROM tasks WHERE project_id=? ORDER BY id DESC LIMIT 1", (project_id,)
        ).fetchone()

    def sync_checkpoint(self, project):
        with self.write():
            self.path(project, "TASKS/HISTORY").mkdir(parents=True, exist_ok=True)
            rows = self.db.execute("SELECT * FROM tasks WHERE project_id=? ORDER BY id", (project["id"],))
            latest = None
            for row in rows:
                create_once(self.path(project, f"TASKS/HISTORY/{row['id']:08}.md"), row["content"])
                latest = row
            if latest:
                current = self.path(project, "TASKS/CURRENT_TASK.md")
                if not current.exists() or current.read_text(encoding="utf-8") != latest["content"]:
                    publish(current, latest["content"], replace=True)

    def sync_conversation(self, project, conversation_id):
        folder = self.path(project, "CONVERSATIONS")
        folder.mkdir(parents=True, exist_ok=True)
        row = self.db.execute(
            "SELECT * FROM conversations WHERE id=? AND project_id=?", (conversation_id, project["id"])
        ).fetchone()
        filename = f"{row['id']:08}-{row['filename']}"
        create_once(self.path(project, f"CONVERSATIONS/{filename}"), row["original"])


def prompt(label):
    if not sys.stdin.isatty():
        raise MemoryError(f"Interactive input is unavailable for {label}. Supply the corresponding option.")
    return input(f"{label}> ").strip()


def required(value, label):
    value = value.strip()
    if not value:
        raise MemoryError(f"{label} cannot be empty.")
    return value


def checkpoint(store, project, args):
    fields = (
        ("Objective", args.objective), ("Completed work", args.completed),
        ("Changed files", args.files), ("Commands executed", args.commands),
        ("Unresolved issues", args.issues), ("Tests and verification", args.tests),
        ("Pending work", args.pending), ("Next step", args.next_step),
    )
    created = timestamp()
    content = f"# Task Checkpoint\n\nRecorded {created}\n"
    for title, value in fields:
        if value is None and not sys.stdin.isatty() and title in ("Commands executed", "Pending work"):
            value = "Unrecorded"
        value = required(value if value is not None else prompt(title), title)
        content += f"\n## {title}\n\n{value}\n"
    with store.write():
        store.db.execute(
            "INSERT INTO tasks(project_id, content, created_at) VALUES (?, ?, ?)",
            (project["id"], content, created),
        )
        store.add_memory(project["id"], "task", content, created)
    store.sync_checkpoint(project)
    print("Checkpoint saved.")


def summarize(content, suffix):
    if suffix == ".json":
        payload = json.loads(content)
        fragments = []

        def collect(node):
            if isinstance(node, str):
                fragments.append(node)
            elif isinstance(node, list):
                for child in node:
                    collect(child)
            elif isinstance(node, dict):
                for key, child in node.items():
                    if key in {"title", "summary", "messages", "conversation", "mapping",
                               "message", "content", "text", "parts", "value"}:
                        collect(child)
                    elif isinstance(child, dict) and "message" in child:
                        collect(child)

        collect(payload)
        content = " ".join(fragments) or json.dumps(payload, ensure_ascii=False)
    text = " ".join(content.split())
    return (text[:297] + "…") if len(text) > 300 else (text or "Empty transcript")


def import_transcript(store, project, args):
    path = args.transcript
    suffix = path.suffix.lower()
    if suffix not in (".md", ".markdown", ".txt", ".json"):
        raise MemoryError("Supported transcript formats are Markdown, TXT, and JSON.")
    if not args.yes:
        answer = prompt(f"Confirm {path.name} belongs to {project['name']} ({project['id']}) [y/N]")
        if answer.lower() not in ("y", "yes"):
            raise MemoryError("Import cancelled.")
    original = path.read_bytes()
    content = original.decode("utf-8-sig")
    summary = summarize(content, suffix)
    created = timestamp()
    with store.write():
        cursor = store.db.execute(
            "INSERT INTO conversations(project_id, filename, summary, original, created_at) VALUES (?, ?, ?, ?, ?)",
            (project["id"], path.name, summary, original, created),
        )
        store.add_memory(project["id"], "conversation", content, created)
    store.sync_conversation(project, cursor.lastrowid)
    print(f"Conversation imported into {project['name']} ({project['id']}).\nSummary: {summary}")


def print_context(store, project):
    for filename in ("PROFILE.md", "PREFERENCES.md", "CODING_RULES.md"):
        path = store.base / "GLOBAL" / filename
        if path.is_file():
            print(path.read_text(encoding="utf-8"))
    for filename in ("PROJECT.md", "ARCHITECTURE.md", "DECISIONS.md", "LESSONS.md"):
        path = store.path(project, filename)
        if path.is_file():
            print(path.read_text(encoding="utf-8"))
    for kind in ("decision", "lesson", "architecture"):
        rows = store.db.execute(
            "SELECT * FROM memories WHERE project_id=? AND type=? ORDER BY id DESC LIMIT 5",
            (project["id"], kind),
        )
        for row in rows:
            print(f"[{kind}] {row['text']}")
    latest = store.latest(project["id"])
    print(latest["content"] if latest else "No checkpoint recorded.")


def print_status(store, project):
    project_id = project["id"]
    print(f"{project['name']} ({project_id})\nRoot: {project['root']}")
    for label, table in (("Memories", "memories"), ("Conversations", "conversations")):
        count = store.db.execute(
            f"SELECT count(*) FROM {table} WHERE project_id=?", (project_id,)
        ).fetchone()[0]
        print(f"{label}: {count}")
    latest = store.latest(project_id)
    print(latest["content"] if latest else "No checkpoint recorded.")


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("init").add_argument("--name", required=True)
    commands.add_parser("status")
    commands.add_parser("context")
    save = commands.add_parser("save")
    save.add_argument("--type", choices=KINDS, required=True)
    save.add_argument("--text", required=True)
    search = commands.add_parser("search")
    search.add_argument("query")
    search.add_argument("--all-projects", action="store_true")
    task = commands.add_parser("checkpoint")
    for field in ("objective", "completed", "files", "commands", "issues", "tests", "pending", "next-step"):
        task.add_argument(f"--{field}")
    commands.add_parser("history")
    transcript = commands.add_parser("import")
    transcript.add_argument("transcript", type=Path)
    transcript.add_argument("--yes", action="store_true", help="Confirm the transcript belongs to the active project.")
    return cli


def run(store, args):
    command = args.command
    if command == "init":
        project = store.initialize(required(args.name, "Project name"))
        print(f"Ready: {project['name']} ({project['id']})")
        return
    if command == "search" and args.all_projects:
        project_id = None
    else:
        project = store.active(store.root())
        project_id = project["id"]
    if command == "status":
        print_status(store, project)
    elif command == "context":
        print_context(store, project)
    elif command == "save":
        with store.write():
            store.add_memory(project_id, args.type, required(args.text, "Memory text"), timestamp())
        print("Memory saved.")
    elif command == "search":
        rows = store.search(project_id, required(args.query, "Query"), args.all_projects)
        for row in rows:
            prefix = f"{row['name']} ({row['project_id']}) " if args.all_projects else ""
            print(f"{prefix}[{row['type']}] {row['text']}")
    elif command == "checkpoint":
        checkpoint(store, project, args)
    elif command == "history":
        rows = store.db.execute(
            "SELECT * FROM memories WHERE project_id=? ORDER BY created_at, id", (project_id,)
        )
        for row in rows:
            print(f"{row['created_at']} [{row['type']}] {row['text']}")
    elif command == "import":
        import_transcript(store, project, args)


def main():
    args = parser().parse_args()
    base = Path(os.environ.get("AI_MEMORY_HOME", Path(__file__).resolve().parents[1]))
    try:
        store = Store(base)
        try:
            run(store, args)
        finally:
            store.db.close()
    except (MemoryError, OSError, sqlite3.Error, ValueError, EOFError, RecursionError) as exc:
        print(f"Memory error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
