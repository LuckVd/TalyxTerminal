"""Generate the deep-learning locks: the research lock plus one torch build.

Run from the repository root:
  python modules/quant/runtime/build_deep_locks.py [--platform windows|linux] [cpu cuda]

The platform installs with `uv --no-config pip sync --require-hashes`, which only knows PyPI, so the
locks carry no index lines; packages PyPI lacks are written as one direct wheel URL with one hash.

A lock is resolved for one platform: torch and the Python wheels a deep environment pulls differ per
OS, and pip sync installs whatever the lock names. Windows keeps `deep-<name>.lock`; Linux writes
`deep-<name>-linux-x86_64.lock`, and the backend picks the one that matches the machine.
"""
import argparse
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
# The published locks name these files directly; this host serves the same index and the same wheels.
VARIANTS = {
    "cpu": "https://download-r2.pytorch.org/whl/cpu",
    "cuda": "https://download-r2.pytorch.org/whl/cu132",
}
PLATFORMS = {
    # The platform uv resolves for, the interpreter location inside the scratch venv, and the wheel
    # tags of the interpreter's packages on that platform.
    "windows": {"uv": "windows", "python": ("Scripts", "python.exe"), "tags": ("cp312-cp312-win_amd64", "none-win_amd64", "none-any"), "suffix": ""},
    "linux": {"uv": "linux", "python": ("bin", "python"), "tags": ("cp312-cp312-manylinux", "cp312-cp312-linux_x86_64", "cp312-cp312-musllinux", "none-manylinux", "none-linux_x86_64", "none-any"), "suffix": "-linux-x86_64"},
}
# A Linux compile records every architecture the index offers; a direct URL must name this machine's.
OTHER_ARCHES = ("aarch64", "armv7", "i686", "ppc64", "s390x", "riscv64", "win32", "win_arm64", "macosx", "win_amd64")


def uv():
    """uv from PATH, or from the user-local install many Linux hosts have but their shells do not set."""
    found = shutil.which("uv")
    if found is None:
        candidate = Path.home() / ".local" / "bin" / "uv"
        if candidate.is_file():
            return str(candidate)
        raise SystemExit("uv is required to generate the deep-learning locks")
    return found


def run(command, **kw):
    executable = uv() if command[0] == "uv" else command[0]
    return subprocess.run([executable, *command[1:]], capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=ROOT, **kw)


def strip_indexes(text):
    return "".join(line for line in text.splitlines(True) if not line.startswith(("--index-url", "--extra-index-url", "--find-links")))


def direct(lock, index, python, tags, platform):
    """Rewrite packages PyPI lacks as direct wheel URLs until a dry-run sync resolves."""
    for _ in range(40):
        out = run(["uv", "--no-config", "pip", "sync", "--dry-run", "--python", python, "--require-hashes", str(lock)])
        text = out.stdout + out.stderr
        found = re.search(r"there is no version of ([A-Za-z0-9_.\-]+)==(\S+?)(?: and|,)", text)
        if not found:
            if out.returncode:
                raise SystemExit(f"{lock.name}: dry-run still fails\n{text[-1500:]}")
            return
        name, version = found.group(1), found.group(2)
        page = urllib.request.urlopen(f"{index}/{name.lower().replace('_', '-')}/", timeout=60).read().decode()
        stem = re.sub(r"[-.]", "_", name)
        files = re.findall(r'href="([^"#]*?/(' + re.escape(stem) + "-" + re.escape(version.replace("+", "%2B")) + r'-[^"#]*?\.whl))#sha256=([0-9a-f]+)', page, re.I)
        picks = [f for f in files if any(tag in f[1] for tag in tags)
                 and not (platform == "linux" and any(other in f[1] for other in OTHER_ARCHES))]
        if not picks:
            raise SystemExit(f"no {lock.name} wheel for {name} {version} at {index}")
        href, _, digest = picks[0]
        url = href if href.startswith("http") else index.rstrip("/") + "/" + href.lstrip("/")
        body = open(lock, encoding="utf-8").read()
        block = re.search(r"(?ms)^" + re.escape(name) + "==" + re.escape(version) + r" \\\n((?:    --hash=\S+(?: \\)?\n)+)", body)
        if not block:
            raise SystemExit(f"{name}=={version} not found in {lock.name}")
        body = body.replace(block.group(0), f"{name} @ {url} \\\n    --hash=sha256:{digest}\n")
        open(lock, "w", encoding="utf-8", newline="\n").write(body)
        print("direct:", name, version)


def main(names, platform):
    specification = PLATFORMS[platform]
    with tempfile.TemporaryDirectory() as scratch:
        venv = Path(scratch) / "venv"
        made = run(["uv", "venv", "--python", "3.12", str(venv)])
        if made.returncode:
            raise SystemExit(made.stderr)
        python = str(venv.joinpath(*specification["python"]))
        for name in names:
            source = HERE / f"deep-{name}.in"
            lock = HERE / f"deep-{name}{specification['suffix']}.lock"
            command = ["uv", "pip", "compile", str(source.relative_to(ROOT)).replace("\\", "/"), "--python-version", "3.12",
                       "--python-platform", specification["uv"], "--generate-hashes", "--index", VARIANTS[name],
                       "--index-strategy", "unsafe-best-match", "-o", str(lock.relative_to(ROOT)).replace("\\", "/")]
            done = run(command)
            if done.returncode:
                raise SystemExit(done.stderr[-2000:])
            body = strip_indexes(open(lock, encoding="utf-8").read())
            open(lock, "w", encoding="utf-8", newline="\n").write(body)
            direct(lock, VARIANTS[name], python, specification["tags"], platform)
            print(name, platform, lock.name, lock.stat().st_size, "bytes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("variants", nargs="*", choices=sorted(VARIANTS), default=[])
    parser.add_argument("--platform", choices=sorted(PLATFORMS), default="windows" if sys.platform == "win32" else "linux")
    args = parser.parse_args()
    main(args.variants or list(VARIANTS), args.platform)
