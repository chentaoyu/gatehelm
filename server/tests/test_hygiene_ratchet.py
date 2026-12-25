"""Markdown 链接棘轮与行数棘轮回归：删除/改名目标、改名继承基线、链接语法边角、基线缺失。"""
import pytest
from conftest import git

from ap import hygiene


def _repo(tmp_path, files: dict[str, str]):
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    _write(repo, files)
    return repo, _commit(repo)


def _write(repo, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def _commit(repo) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "c", "--allow-empty")
    return git(repo, "rev-parse", "HEAD")


def _run(repo, base):
    return dict(hygiene.run_hygiene(repo, base=base))


def _long(n: int) -> str:
    return "".join(f"v{i} = {i}\n" for i in range(n))


@pytest.mark.parametrize("edit_doc", [True, False])
def test_deleting_link_target_is_reported_whether_or_not_doc_changed(tmp_path, edit_doc):
    repo, base = _repo(tmp_path, {"a.md": "[t](t.md)\n", "t.md": "# t\n"})
    (repo / "t.md").unlink()
    if edit_doc:
        _write(repo, {"a.md": "[t](t.md)\nmore\n"})
    _commit(repo)
    assert _run(repo, base)["hygiene.markdown_links"] == "a.md:1 断链 -> t.md"


def test_renaming_target_or_removing_directory_breaks_unchanged_docs(tmp_path):
    repo, base = _repo(tmp_path, {
        "docs/a.md": "[t](t.md)\n[d](sub/)\n[root](/docs/t.md)\n",
        "docs/t.md": "# t\n", "docs/sub/x.txt": "x\n",
    })
    (repo / "docs/t.md").rename(repo / "docs/u.md")
    (repo / "docs/sub/x.txt").unlink()
    (repo / "docs/sub").rmdir()
    _commit(repo)
    err = _run(repo, base)["hygiene.markdown_links"]
    assert err == "docs/a.md:1 断链 -> t.md；docs/a.md:2 断链 -> sub/；docs/a.md:3 断链 -> /docs/t.md"


def test_deleting_target_of_legacy_broken_free_repo_stays_quiet(tmp_path):
    """删掉没人引用的文件，不因存量断链误拦。"""
    repo, base = _repo(tmp_path, {"a.md": "[old](gone.md)\n", "unused.txt": "x\n"})
    (repo / "unused.txt").unlink()
    _commit(repo)
    assert _run(repo, base)["hygiene.markdown_links"] is None


def test_pure_rename_inherits_legacy_broken_links_and_line_count(tmp_path):
    repo, base = _repo(tmp_path, {"docs/旧.md": "# 说明\n\n[old](gone.md)\n", "big.py": _long(900), "big.tsx": _long(700)})
    (repo / "archive").mkdir()
    (repo / "docs/旧.md").rename(repo / "archive/新.md")
    (repo / "big.py").rename(repo / "moved.py")
    (repo / "big.tsx").rename(repo / "moved.tsx")
    _commit(repo)
    cases = _run(repo, base)
    assert cases["hygiene.markdown_links"] is None
    assert cases["hygiene.line_ratchet"] is None


def test_renamed_file_that_grows_or_newly_breaks_is_still_blocked(tmp_path):
    repo, base = _repo(tmp_path, {"docs/a.md": "# 说明\n\n[t](t.md)\n" + "正文\n" * 20, "docs/t.md": "# t\n", "big.py": _long(900)})
    (repo / "docs/a.md").rename(repo / "a.md")
    (repo / "big.py").unlink()
    _write(repo, {"moved.py": _long(910)})
    _commit(repo)
    cases = _run(repo, base)
    assert cases["hygiene.markdown_links"] == "a.md:3 断链 -> t.md"
    assert "moved.py: 910 行" in cases["hygiene.line_ratchet"] and "基线 900" in cases["hygiene.line_ratchet"]


def test_link_to_deleted_file_is_new_breakage_even_when_repeated(tmp_path):
    """基线判断只看基线提交树：当前工作树里目标已消失，不等于它本来就是断链。"""
    repo, base = _repo(tmp_path, {"a.md": "[t](t.md)\n", "t.md": "# t\n"})
    git(repo, "rm", "-q", "t.md")
    _write(repo, {"a.md": "[t](t.md)\n[again](t.md)\n"})
    git(repo, "add", "a.md")
    git(repo, "commit", "-qm", "rm")
    assert _run(repo, base)["hygiene.markdown_links"] == "a.md:1 断链 -> t.md；a.md:2 断链 -> t.md"


def test_link_syntax_edge_cases(tmp_path):
    repo, base = _repo(tmp_path, {"my file.md": "# f\n", "docs/b.md": "# b\n"})
    _write(repo, {"a.md": "\n".join([
        "[empty]( )", "[angle](<>)", "[enc](my%20file.md)", "[spaced](<my file.md> \"title\")",
        "[rooted](/docs/b.md)", "[route](/settings/profile)", "[anchor](#top)", "[proto](//cdn.example.com/x)",
        "[tel](tel:+100)", "[code](docs/b.md?plain=1#L1)",
    ]) + "\n"})
    _commit(repo)
    assert _run(repo, base)["hygiene.markdown_links"] is None
    _write(repo, {"a.md": "[bad](no%20such.md)\n"})
    _commit(repo)
    assert _run(repo, base)["hygiene.markdown_links"] == "a.md:1 断链 -> no%20such.md"


def test_missing_base_falls_back_without_fake_whitespace_error(tmp_path, capsys):
    repo, _ = _repo(tmp_path, {"a.md": "[t](t.md)\n", "t.md": "# t\n"})
    cases = _run(repo, "0" * 40)
    assert cases == {"hygiene.git_diff_check": None, "hygiene.line_ratchet": None, "hygiene.markdown_links": None}
    assert "基线" in capsys.readouterr().err
