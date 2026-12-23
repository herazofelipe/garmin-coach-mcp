#!/usr/bin/env python3
"""Hook PreToolUse de Claude Code: frena un push o una subida a Agensi sin verificación.

Claude Code le pasa por stdin la llamada que Claude está por hacer. Si no es un
`git push`, un merge por la API de GitHub ni una subida a Agensi, sale con 0 y no
hace nada. Si lo es, revisa y sale con 2 (bloquea) cuando algo falla; lo que imprime
en stderr le llega a Claude como el motivo.

En cualquier push (cualquier rama, porque en el repo público toda rama es pública):
  1. Secretos en los commits que salen: gitleaks si está instalado; si no, las reglas
     propias de .gitleaks.toml más unas genéricas.
  2. Solo en el repo público: correo noreply en autor y committer de esos commits.
En un push o merge a main (main despliega en Render):
  3. Sin force push y sin cambios a medio guardar (se prueba lo mismo que se sube).
  4. La suite de pruebas pasa.
  5. Solo en el repo privado: existe el reporte de la skill
     verificacion-coach-predespliegue para el commit que se sube, en
     .git/verificacion/<sha>.md, con sus secciones de antes de desplegar (la prueba
     en vivo se hace después del despliegue y no se puede exigir aquí).
Antes de una subida a Agensi: el paso 5 para el HEAD del repo privado.

El hook no juzga la calidad de la coherencia: obliga a que la verificación se haga y
quede escrita para ese commit exacto. El CI (pruebas + secretos) sigue siendo la
barrera que Render espera antes de desplegar.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    tomllib = None

ROOT = Path(__file__).resolve().parents[2]
SECCIONES = ("Coherencia", "Seguridad", "Pruebas", "Agensi")  # la prueba en vivo va después del despliegue
CORREOS_OK = re.compile(r"(@users\.noreply\.github\.com|^noreply@github\.com|^noreply@anthropic\.com)$")
GENERICAS = [
    ("llave-privada", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("token-github", r"\b(ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{40,}"),
    ("clave-anthropic", r"\bsk-ant-[A-Za-z0-9_\-]{20,}"),
    ("clave-aws", r"\bAKIA[0-9A-Z]{16}\b"),
]


def bloquear(motivo: str) -> None:
    print(f"Verificación antes de subir: {motivo}", file=sys.stderr)
    sys.exit(2)


def git(repo: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        bloquear(f"falló `git {' '.join(args)}`: {r.stderr.strip()[:300]}")
    return r.stdout


def es_publico(repo: Path) -> bool:
    return (repo / "build_exercise_catalog.py").exists()


def ruta_reporte(repo: Path, sha: str) -> Path:
    return Path(git(repo, "rev-parse", "--absolute-git-dir").strip()) / "verificacion" / f"{sha}.md"


def exigir_reporte(repo: Path, sha: str) -> None:
    if es_publico(repo):
        return
    reporte = ruta_reporte(repo, sha)
    if not reporte.exists():
        bloquear(
            f"falta el reporte de la verificación para el commit {sha[:10]}. Carga la skill "
            "verificacion-coach-predespliegue, cúmplela completa y guarda su reporte en "
            f"{reporte} (secciones: {', '.join(SECCIONES)}). Si cambias el commit, el "
            "reporte se hace de nuevo.")
    texto = reporte.read_text(encoding="utf-8", errors="replace").lower()
    faltan = [s for s in SECCIONES if s.lower() not in texto]
    if faltan:
        bloquear(f"al reporte {reporte.name} le faltan las secciones: {', '.join(faltan)}.")


# --------------------------------------------------------------------------- #
# Qué se está subiendo
# --------------------------------------------------------------------------- #
SEPARADORES = {"&&", "||", ";", "|", "&", "(", ")", "|&", ";;"}
PREFIJOS = {"sudo", "env", "time", "exec", "command", "nohup", "then", "do", "else", "!", "{"}
CAMBIAN_HEAD = {"commit", "merge", "rebase", "cherry-pick", "revert", "am", "reset", "pull",
                "checkout", "switch"}
MERGE_API = re.compile(r"\bpulls/[^/\s]+/(merge|ccr/auto_merge)\b|\bgh\s+pr\s+merge\b")


def comandos(cmd: str) -> list[list[str]]:
    """El texto de Bash partido en comandos simples, sin redirecciones ni heredocs."""
    cmd = re.sub(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?^\s*\2\s*$", r"\3", cmd, flags=re.S | re.M)
    cmd = cmd.replace("\\\n", " ")
    cmd = re.sub(r"\d*>>?\s*&\s*[\d-]+|&>>?\s*[^\s;&|()]+|\d*>>?\s*[^\s;&|()]+", " ", cmd)
    lex = shlex.shlex(cmd, posix=True, punctuation_chars="();|&\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        palabras = list(lex)
    except ValueError:
        palabras = re.sub(r"([;&|()\n]+)", r" \1 ", cmd).split(" ")
    salida, actual = [], []
    for w in palabras:
        if w in SEPARADORES or (w and set(w) <= set("();|&\n")):
            salida.append(actual)
            actual = []
        elif w:
            actual.append(w)
    salida.append(actual)
    limpios = []
    for c in salida:
        while c and (c[0] in PREFIJOS or re.match(r"^[A-Za-z_]\w*=", c[0])):
            c = c[1:]
        if c:
            limpios.append(c)
    return limpios


def subcomando(c: list[str]) -> tuple[str, list[str], list[str]] | None:
    """(subcomando de git, rutas de -C, palabras desde el subcomando); None si no es git."""
    if Path(c[0]).name != "git":
        return None
    i, rutas = 1, []
    while i < len(c) and c[i].startswith("-"):
        if c[i] in ("-C", "-c", "--git-dir", "--work-tree"):
            if c[i] == "-C" and i + 1 < len(c):
                rutas.append(c[i + 1])
            i += 1
        i += 1
    return (c[i], rutas, c[i:]) if i < len(c) else None


def pushes(cmd: str, cwd: Path) -> list[tuple[list[str], Path]]:
    """Cada `git push` del comando con el repo desde el que corre, siguiendo los `cd`."""
    encontrados, aqui, cambia = [], cwd, None
    for c in comandos(cmd):
        if c[0] in ("bash", "sh", "zsh", "eval"):
            for texto in c[1:]:
                if " " in texto:
                    encontrados += pushes(texto, aqui or cwd)
            continue
        if c[0] in ("cd", "pushd"):
            aqui = mover(aqui, next((x for x in c[1:] if not x.startswith("-")), "~"))
            continue
        g = subcomando(c)
        if not g:
            continue
        sub, rutas, resto = g
        if sub in CAMBIAN_HEAD:
            cambia = sub
        if sub != "push" or "--dry-run" in resto or "-n" in resto:
            continue
        repo = aqui
        for r in rutas:
            repo = mover(repo, r)
        if repo is None:
            bloquear("no se puede saber desde qué repo sale el push (la ruta usa variables). "
                     "Hazlo con la ruta escrita: git -C /ruta/al/repo push ...")
        if cambia:
            bloquear(f"el push va en el mismo comando que `git {cambia}`, así que lo que se "
                     "revisa no es lo que se sube. Haz el push en un comando aparte.")
        encontrados.append((resto, repo))
    return encontrados


def mover(desde: Path | None, ruta: str) -> Path | None:
    if "$" in ruta or "`" in ruta or ruta == "-":
        return None
    destino_ = Path(os.path.expanduser(ruta))
    if destino_.is_absolute():
        return destino_.resolve()
    return None if desde is None else (desde / destino_).resolve()


def destino(pz: list[str], repo: Path) -> tuple[str, list[str], bool]:
    """(ref local que se sube, ramas destino, si es forzado)."""
    resto = pz[pz.index("push") + 1:]
    forzado = any(a in ("-f", "--force", "--force-with-lease", "--mirror")
                  or a.startswith(("--force-with-lease=", "+")) for a in resto)
    args = [a for a in resto if not a.startswith("-")]
    rama = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if "--all" in resto or "--mirror" in resto:
        return "HEAD", ["main"], forzado
    refspecs = args[1:]  # el primero es el remoto
    if not refspecs:
        return "HEAD", [rama], forzado
    origen, ramas = "HEAD", []
    for rs in refspecs:
        rs = rs.lstrip("+")
        src, _, dst = rs.partition(":")
        dst = dst or src
        origen = src or "HEAD"
        ramas.append(dst.removeprefix("refs/heads/").replace("HEAD", rama))
    return origen, ramas, forzado


def commits_nuevos(repo: Path, ref: str) -> list[str] | None:
    """None si la ref no existe: git push fallará solo, no hay nada que revisar."""
    if not git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False).strip():
        return None
    return git(repo, "rev-list", ref, "--not", "--remotes").split()


# --------------------------------------------------------------------------- #
# Revisiones
# --------------------------------------------------------------------------- #
def revisar_secretos(repo: Path, ref: str, commits: list[str]) -> None:
    if not commits:
        return
    gl = shutil.which("gitleaks")
    cfg = repo / ".gitleaks.toml"
    if gl and cfg.exists():
        r = subprocess.run([gl, "git", str(repo), "--config", str(cfg), "--redact",
                            "--no-banner", "-v", "--log-opts", f"{ref} --not --remotes"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            bloquear("gitleaks encontró posibles secretos en lo que vas a subir:\n"
                     + (r.stdout + r.stderr)[-1500:])
        return
    reglas = list(GENERICAS)
    if cfg.exists() and tomllib:
        for regla in tomllib.loads(cfg.read_text()).get("rules", []):
            if regla.get("regex"):
                permitidas = [a for al in regla.get("allowlists", []) for a in al.get("regexes", [])]
                reglas.append((regla.get("id", "regla"), regla["regex"], permitidas))
    diff = git(repo, "log", "-p", "--format=commit %H", ref, "--not", "--remotes")
    hallazgos, commit = [], "?"
    for linea in diff.splitlines():
        if linea.startswith("commit "):
            commit = linea.split()[1][:10]
            continue
        if not linea.startswith("+") or linea.startswith("+++") or "gitleaks:allow" in linea:
            continue
        for regla in reglas:
            rid, rx, *perm = regla
            for m in re.finditer(rx, linea[1:]):
                if not any(re.search(p, m.group(0)) for p in (perm[0] if perm else [])):
                    hallazgos.append(f"{commit} regla {rid}")
    if hallazgos:
        bloquear("posibles secretos en lo que vas a subir (sin gitleaks, revisión por "
                 "reglas): " + "; ".join(sorted(set(hallazgos))[:10]))


def revisar_correos(repo: Path, commits: list[str]) -> None:
    if not es_publico(repo) or not commits:
        return
    malos = set()
    for c in commits:
        for correo in git(repo, "show", "-s", "--format=%ae%n%ce", c).split():
            if not CORREOS_OK.search(correo):
                malos.add(c[:10])
    if malos:
        bloquear("en el repo público, autor y committer deben usar un correo noreply. "
                 f"Commits con otro correo: {', '.join(sorted(malos))}.")


def python_con_dependencias(repo: Path) -> str:
    candidatos = [os.environ.get("VERIFICAR_PYTHON"), sys.executable,
                  str(repo / ".venv/bin/python"), str(repo / "venv/bin/python")]
    for py in filter(None, candidatos):
        if Path(py).exists() and subprocess.run(
                [py, "-c", "import fastmcp, pytest"], capture_output=True).returncode == 0:
            return py
    bloquear("no hay un Python con las dependencias para correr las pruebas. Instálalas con "
             "`python -m pip install --require-hashes -r requirements.txt -r "
             "requirements-dev.txt` (o indica el intérprete en VERIFICAR_PYTHON).")


def revisar_pruebas(repo: Path) -> None:
    py = python_con_dependencias(repo)
    r = subprocess.run([py, "-m", "pytest", "-q", "-x", "tests"], cwd=repo,
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        bloquear("las pruebas no pasan:\n" + (r.stdout + r.stderr)[-2000:])


def revisar_push(pz: list[str], repo: Path) -> None:
    if git(repo, "rev-parse", "--is-inside-work-tree", check=False).strip() != "true":
        return
    ref, ramas, forzado = destino(pz, repo)
    commits = commits_nuevos(repo, ref)
    if commits is None:
        return
    revisar_secretos(repo, ref, commits)
    revisar_correos(repo, commits)
    if "main" not in ramas:
        return
    if forzado:
        bloquear("no se hace force push a main.")
    if git(repo, "status", "--porcelain", "--untracked-files=no").strip():
        bloquear("hay cambios sin commit: guárdalos o descártalos para que lo probado sea "
                 "lo mismo que se sube.")
    revisar_pruebas(repo)
    exigir_reporte(repo, git(repo, "rev-parse", ref).strip())


def main() -> None:
    try:
        evento = json.load(sys.stdin)
    except json.JSONDecodeError:
        bloquear("el hook no pudo leer la llamada.")
    herramienta = evento.get("tool_name", "")
    entrada = evento.get("tool_input") or {}
    cwd = Path(evento.get("cwd") or os.getcwd())

    if herramienta.startswith("mcp__Agensi__"):
        exigir_reporte(ROOT, git(ROOT, "rev-parse", "HEAD").strip())
        return
    if herramienta != "Bash":
        return
    cmd = entrada.get("command", "")
    if MERGE_API.search(cmd):
        bloquear("los merges a main se hacen con git push desde una copia local, para que "
                 "este hook pueda revisar las pruebas y el reporte.")
    for pz, repo in pushes(cmd, cwd):
        revisar_push(pz, repo)


if __name__ == "__main__":
    main()
