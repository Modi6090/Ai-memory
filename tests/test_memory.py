import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/memory.py"
SPEC = importlib.util.spec_from_file_location("memory_cli", SCRIPT)
CLI = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLI)


class MemoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.base = self.root / "memory"
        self.a = self.root / "first" / "shared-name"
        self.b = self.root / "second" / "shared-name"
        for project in (self.a, self.b):
            project.mkdir(parents=True)
        self.env = dict(os.environ, AI_MEMORY_HOME=str(self.base), HOME=str(self.root))

    def cli(self, project, *args, success=True):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=project, env=self.env, capture_output=True, text=True, check=False,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result.stdout if success else result.stderr

    def init(self, project, name):
        self.cli(project, "init", "--name", name)
        return (project / CLI.MARKER).read_text().strip()

    def folder(self, project_id):
        return self.base / "PROJECTS" / project_id

    def test_init_and_reopen_non_git_from_subdirectory(self):
        project_id = self.init(self.a, "Alpha")
        self.assertRegex(project_id, r"^[a-f0-9]{32}$")
        sub = self.a / "sub"
        sub.mkdir()
        self.assertEqual(self.init_from_subdir(sub), project_id)
        self.assertIn(f"Alpha ({project_id})", self.cli(sub, "status"))
        for file in ("PROJECT.md", "ARCHITECTURE.md", "DECISIONS.md",
                     "LESSONS.md", "TASKS/CURRENT_TASK.md"):
            self.assertTrue((self.folder(project_id) / file).is_file())
        for directory in ("CONVERSATIONS", "TASKS/HISTORY"):
            self.assertTrue((self.folder(project_id) / directory).is_dir())
        self.assertIn(project_id, (self.a / "AGENTS.md").read_text())

    def init_from_subdir(self, sub):
        self.cli(sub, "init", "--name", "Ignore on reopen")
        self.assertFalse((sub / CLI.MARKER).exists())
        return (sub.parent / CLI.MARKER).read_text().strip()

    @unittest.skipUnless(shutil.which("git"), "Git is unavailable")
    def test_git_root_from_subdirectory(self):
        subprocess.run(["git", "init", "-q", str(self.a)], check=True)
        deep = self.a / "src"
        deep.mkdir()
        project_id = self.init_from_subdir(deep)
        self.assertIn(project_id, self.cli(deep, "status"))

    def test_existing_agents_is_preserved(self):
        agents = self.a / "AGENTS.md"
        agents.write_text("# Existing\n")
        project_id = self.init(self.a, "Alpha")
        self.assertEqual(agents.read_text(), "# Existing\n")
        self.assertIn(project_id, (self.a / "AI-MEMORY.md").read_text())

    def test_two_project_isolation_and_explicit_global_search(self):
        alpha = self.init(self.a, "Alpha")
        beta = self.init(self.b, "Beta")
        self.assertNotEqual(alpha, beta)
        self.cli(self.a, "save", "--type", "decision", "--text", "Authentication problem alpha-only")
        self.cli(self.b, "save", "--type", "lesson", "--text", "Authentication problem beta-only")
        output = self.cli(self.a, "search", "authentication problem")
        self.assertIn("alpha-only", output)
        self.assertNotIn("beta-only", output)
        self.assertEqual(self.cli(self.a, "search", "beta"), "")
        self.assertNotIn("alpha-only", self.cli(self.b, "search", "authentication problem"))
        for command in ("context", "history"):
            self.assertNotIn("beta-only", self.cli(self.a, command))
            self.assertNotIn("alpha-only", self.cli(self.b, command))
        self.assertIn("Memories: 1", self.cli(self.a, "status"))
        output = self.cli(self.root, "search", "authentication problem", "--all-projects")
        self.assertIn("alpha-only", output)
        self.assertIn("beta-only", output)
        store = CLI.Store(self.base)
        self.addCleanup(store.db.close)
        store.fts = False
        self.assertEqual([row["project_id"] for row in store.search(alpha, "authentication problem", False)], [alpha])

    def test_checkpoint_history_and_resume(self):
        project_id = self.init(self.a, "Alpha")
        for next_step in ("First next action", "Second next action"):
            self.cli(self.a, "checkpoint", "--objective", "Build", "--completed", "One feature",
                     "--files", "none", "--issues", "none", "--tests", "verified",
                     "--next-step", next_step)
        folder = self.folder(project_id) / "TASKS"
        history = sorted((folder / "HISTORY").glob("*.md"))
        self.assertEqual(len(history), 2)
        self.assertIn("First next action", history[0].read_text())
        self.assertEqual((folder / "CURRENT_TASK.md").read_text(), history[1].read_text())
        results = self.cli(self.a, "history")
        self.assertLess(results.index("First next action"), results.index("Second next action"))
        self.assertIn("Second next action", self.cli(self.a, "context"))
        (folder / "CURRENT_TASK.md").unlink()
        self.init(self.a, "Alpha")
        self.assertEqual((folder / "CURRENT_TASK.md").read_text(), history[1].read_text())

    def test_import_requires_confirmation_and_preserves_all_formats(self):
        project_id = self.init(self.a, "Alpha")
        self.init(self.b, "Beta")
        content = {
            "markdown.md": b"# Discussion\r\nuniqueimport markdown",
            "text.txt": b"uniqueimport plain text",
            "conversation.json": json.dumps(
                {"messages": [{"content": "uniqueimport JSON chat"}]}
            ).encode(),
        }
        for filename, original in content.items():
            path = self.root / filename
            path.write_bytes(original)
            self.assertIn("Confirm", self.cli(self.a, "import", str(path), success=False))
            self.assertIn("Summary:", self.cli(self.a, "import", str(path), "--yes"))
            self.assertEqual(path.read_bytes(), original)
            saved, = (self.folder(project_id) / "CONVERSATIONS").glob("*-" + filename)
            self.assertEqual(saved.read_bytes(), original)
        self.assertIn("Conversations: 3", self.cli(self.a, "status"))
        self.assertIn("Conversations: 0", self.cli(self.b, "status"))
        self.assertEqual(self.cli(self.b, "search", "uniqueimport"), "")

    def test_database_persistence_after_restart(self):
        project_id = self.init(self.a, "Alpha")
        self.cli(self.a, "save", "--type", "general", "--text", "Persistent information")
        with sqlite3.connect(self.base / "DATABASE/memory.db") as database:
            record, = database.execute("SELECT project_id, text FROM memories").fetchall()
            self.assertEqual(record, (project_id, "Persistent information"))
        self.assertIn("Persistent information", self.cli(self.a, "search", "persistent"))

    def test_missing_invalid_and_copied_markers(self):
        self.assertIn("uninitialized", self.cli(self.a, "status", success=False))
        self.assertIn("home directory root", self.cli(self.root, "init", "--name", "Home", success=False))
        project_id = self.init(self.a, "Alpha")
        marker = self.a / CLI.MARKER
        marker.unlink()
        sub = self.a / "sub"
        sub.mkdir()
        self.assertIn("missing", self.cli(sub, "status", success=False))
        self.assertEqual(self.init(self.a, "Alpha"), project_id)
        marker.write_text("invalid")
        self.assertIn("Invalid", self.cli(self.a, "init", "--name", "Alpha", success=False))
        (self.b / CLI.MARKER).write_text(project_id)
        self.assertIn("does not match", self.cli(self.b, "init", "--name", "Beta", success=False))
        self.assertIn("does not match", self.cli(self.b, "status", success=False))
        (self.b / CLI.MARKER).unlink()
        self.assertNotEqual(self.init(self.b, "Beta"), project_id)


if __name__ == "__main__":
    unittest.main()
