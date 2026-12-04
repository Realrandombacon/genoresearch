"""
Tests for tools/file_tools.py — the agent must not read secrets or escape the project.
"""

import os

import tools.file_tools as ft


def _setup(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    (root / "findings").mkdir(parents=True)
    monkeypatch.setattr(ft, "ALLOWED_ROOTS", [str(root)])
    monkeypatch.setattr(ft, "BASE_DIR", str(root))
    monkeypatch.setattr(ft, "FINDINGS_DIR", str(root / "findings"))
    monkeypatch.setattr(ft, "SEQUENCES_DIR", str(root / "sequences"))
    monkeypatch.setattr(ft, "DATA_DIR", str(root / "data"))
    return root


def test_reads_a_normal_project_file(tmp_path, monkeypatch):
    root = _setup(tmp_path, monkeypatch)
    (root / "findings" / "GENE1.md").write_text("hello finding", encoding="utf-8")
    out = ft.read_file("GENE1.md")
    assert "hello finding" in out


def test_blocks_dotenv_secrets(tmp_path, monkeypatch):
    root = _setup(tmp_path, monkeypatch)
    (root / ".env").write_text("GROQ_API_KEY=gsk_secret", encoding="utf-8")
    out = ft.read_file(".env")
    assert out.startswith("[ERROR]")
    assert "gsk_secret" not in out


def test_blocks_git_internals(tmp_path, monkeypatch):
    root = _setup(tmp_path, monkeypatch)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[remote]", encoding="utf-8")
    assert ft.read_file(".git/config").startswith("[ERROR]")


def test_blocks_parent_traversal(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")
    assert ft.read_file("../outside.txt").startswith("[ERROR]")


def test_blocks_sibling_dir_with_same_prefix(tmp_path, monkeypatch):
    """'proj-evil' starts with 'proj' — a naive startswith() check let this through."""
    _setup(tmp_path, monkeypatch)
    evil = tmp_path / "proj-evil"
    evil.mkdir()
    (evil / "loot.txt").write_text("secret", encoding="utf-8")
    assert ft.read_file(str(evil / "loot.txt")).startswith("[ERROR]")


def test_blocks_absolute_path_outside(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    target = tmp_path / "abs.txt"
    target.write_text("secret", encoding="utf-8")
    assert ft.read_file(os.path.abspath(target)).startswith("[ERROR]")
