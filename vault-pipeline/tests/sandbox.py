"""Shared test scaffolding: every test runs the real scripts against a made-up
vault in a temporary folder, with an empty environment, no keys and no network
(a dead proxy, and stubs where a script would call out)."""
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
AGENTS = SCRIPTS.parent.parent / "claude-code-agents"
FAKE_PAPERQA = Path(__file__).resolve().parent / "fake_paperqa"
DEAD_PROXY = "http://127.0.0.1:9"


class SandboxCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vault-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.vault, self.nav, self.logs = (self.root / n for n in ("vault", "nav", "logs"))
        self.bin = self.root / "bin"
        for d in (self.vault, self.nav, self.logs, self.bin, self.root / "sources", self.root / "home"):
            d.mkdir()
        self.env = {
            "HOME": str(self.root / "home"),
            "PATH": f"{self.bin}{os.pathsep}{Path(sys.executable).parent}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "VENV_PYTHON": sys.executable,
            "VAULT_DIR": str(self.vault),
            "NAV_DIR": str(self.nav),
            "SOURCE_DIR": str(self.root / "sources"),
            "LOG_DIR": str(self.logs),
            "QMD_INDEX": str(self.root / "qmd.sqlite"),
            "OPENROUTER_API_KEY": "not-a-key",
            "http_proxy": DEAD_PROXY, "https_proxy": DEAD_PROXY, "all_proxy": DEAD_PROXY,
        }

    def run_script(self, script, *args, **env):
        cmd = [str(script), *args]
        if str(script).endswith(".py"):
            cmd.insert(0, sys.executable)
        return subprocess.run(cmd, env={**self.env, **env}, cwd=self.root, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60)

    def run_inside(self, script, *args, **replace):
        """Run a script's main() in this process with some of its functions
        replaced, so that network answers can be scripted. Returns its output
        and exit code."""
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(sys, "path", [str(SCRIPTS), *sys.path]), \
                mock.patch.object(sys, "argv", [script, *map(str, args)]):
            spec = importlib.util.spec_from_file_location(script.split(".")[0].replace("-", "_"), SCRIPTS / script)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            out, code = io.StringIO(), 0
            with (mock.patch.multiple(mod, **replace) if replace else nullcontext()), redirect_stdout(out), redirect_stderr(out):
                try:
                    code = mod.main()
                except SystemExit as e:
                    code = e.code
        return out.getvalue(), code or 0

    def note(self, name, body="Some body text.", **fields):
        lines = [f"{k}: {v}" for k, v in fields.items()]
        path = self.vault / name
        path.write_text("---\n" + "\n".join(lines) + "\n---\n" + body + "\n", encoding="utf-8")
        return path

    def unedited(self, path):
        """List a note as written by the pipeline, with nothing of the user's in it."""
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
            import safe_write
            if hasattr(safe_write, "remember"):   # not in older scripts
                safe_write.remember(path.read_text(encoding="utf-8"), path.name)
        return path

    def executable(self, path, text):
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
        return path

    def snapshot(self, folder=None):
        folder = folder or self.vault
        return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
