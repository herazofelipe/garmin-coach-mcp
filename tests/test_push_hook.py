"""El hook de Claude Code reconoce un `git push` en cualquiera de sus formas comunes."""
import importlib.util
from pathlib import Path

import pytest

RUTA = Path(__file__).resolve().parents[1] / ".claude" / "hooks" / "verificar_push.py"


@pytest.fixture()
def h():
    spec = importlib.util.spec_from_file_location("verificar_push", RUTA)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("cmd", [
    "git push", "git push origin main", "cd {r} && git push", "cd {r}; git push -q origin main",
    "git -C {r} push origin main", "git status; git push", "git log -1\ngit push origin main",
    "git log -1 && git push origin main 2>&1 | tail -1", "(git push origin main)",
    "GIT_TRACE=1 git push", "bash -c 'cd {r} && git push'", "git push > /tmp/x.log 2>&1",
    "if true; then git push; fi",
])
def test_push_detected_in_the_right_repo(h, tmp_path, cmd):
    r = tmp_path.resolve()
    encontrados = h.pushes(cmd.format(r=r), r)
    assert len(encontrados) == 1
    assert encontrados[0][0][0] == "push" and encontrados[0][1] == r


def test_redirection_is_not_a_refspec(h, tmp_path):
    (resto, _), = h.pushes("git push -q origin 2>&1", tmp_path)
    assert resto == ["push", "-q", "origin"]


@pytest.mark.parametrize("cmd", [
    "ls", "echo git push", "git commit -m 'arregla git push'", "grep -rn 'git push' .",
    "git push --dry-run", "cat > a.md <<'EOF'\ngit push\nEOF\nls", "git stash push",
])
def test_not_a_push(h, tmp_path, cmd):
    assert h.pushes(cmd, tmp_path) == []


@pytest.mark.parametrize("cmd", [
    "for r in a b; do (cd $r && git push); done", "git add -A && git commit -qm x && git push",
])
def test_ambiguous_push_is_blocked(h, tmp_path, cmd):
    with pytest.raises(SystemExit) as e:
        h.pushes(cmd, tmp_path)
    assert e.value.code == 2


def test_merges_through_the_api_are_recognised(h):
    assert h.MERGE_API.search("gh pr merge 5 --squash")
    assert h.MERGE_API.search("gh api -X PUT repos/a/b/pulls/5/merge")
    assert not h.MERGE_API.search("gh api repos/a/b/pulls/5")
