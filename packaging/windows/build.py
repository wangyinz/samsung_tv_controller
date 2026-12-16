"""Build the clean Windows installer payload from Python 3.12 and its app wheels."""
import argparse
import os
import shutil
import subprocess
import tempfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIRS = frozenset(
    "certifi charset_normalizer idna multidict propcache requests samsungtvws urllib3 websocket yarl".split()
)
DISTRIBUTIONS = (PACKAGE_DIRS - {"websocket"}) | {"websocket_client"}
RUNTIME_FILES = (
    "python.exe", "pythonw.exe", "python3.dll", "python312.dll",
    "vcruntime140.dll", "vcruntime140_1.dll", "LICENSE.txt",
)
LOCAL_FILES = frozenset({
    "__pycache__", "direct_url.json", "pyvenv.cfg", "credentials.json",
    "config.json", "ip-remote.json", "token.json", "placements.json",
})


def add_tree(archive, source, destination, excluded=frozenset()):
    if not source.is_dir():
        raise ValueError(f"Missing source directory: {source}")
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if any(part in excluded or part in LOCAL_FILES for part in relative.parts):
            continue
        if path.is_file() and not path.is_symlink() and path.suffix != ".pyc":
            archive.write(path, (destination / relative).as_posix())


def make_payload(output, python_root, dependencies):
    with zipfile.ZipFile(output, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        required = {"Install-QN990FController.ps1", "QN990FController.py", "StatusTray.ps1"}
        windows_files = sorted(path for path in (ROOT / "QN990F_Windows_Controller").iterdir()
                               if path.is_file() and path.suffix in {".cmd", ".ps1", ".py", ".txt", ".xaml"})
        if not required.issubset(path.name for path in windows_files):
            raise ValueError("Windows controller application files are missing.")
        for path in windows_files:
            archive.write(path, path.name)
        archive.write(ROOT / "LICENSE", "LICENSE")
        add_tree(archive, ROOT / "controller", Path("controller"), {"tests", "IP-Remote.command"})
        add_tree(archive, ROOT / "HubDeck", Path("HubDeck"),
                 {"Configure-macOS.command", "Install-TV-Plugin.command", "test_reverse_horizontal_scroll.py"})

        runtime = Path("runtime", "Scripts")
        for name in RUNTIME_FILES:
            archive.write(python_root / name, (runtime / name).as_posix())
        add_tree(archive, python_root / "DLLs", runtime / "DLLs")
        add_tree(archive, python_root / "Lib", runtime / "Lib", {"site-packages", "test", "tests"})
        add_tree(archive, python_root / "tcl", runtime / "tcl")

        site = runtime / "Lib" / "site-packages"
        seen = {}
        for path in sorted(dependencies.glob("*.dist-info")):
            name, _, version = path.name.removesuffix(".dist-info").rpartition("-")
            if name not in DISTRIBUTIONS:
                continue
            if name in seen:
                raise ValueError(f"Multiple installed versions of {name}")
            metadata = BytesParser().parsebytes((path / "METADATA").read_bytes())
            if metadata["Version"] != version:
                raise ValueError(f"Unexpected version metadata in {path}")
            seen[name] = version
            add_tree(archive, path, site / path.name)
        if set(seen) != DISTRIBUTIONS or seen.get("samsungtvws") != "3.0.5":
            raise ValueError(f"Missing or unexpected application dependencies: {seen}")
        for name in sorted(PACKAGE_DIRS):
            add_tree(archive, dependencies / name, site / name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python-root", type=Path, required=True)
    parser.add_argument("--dependencies", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--payload-only", action="store_true")
    parser.add_argument("--iscc", type=Path, help="Path to the Inno Setup 6 compiler.")
    parser.add_argument("--version", default="3.3.0", help="Version shown by Windows Settings.")
    args = parser.parse_args()
    if args.payload_only:
        make_payload(args.output, args.python_root, args.dependencies)
    else:
        compiler = args.iscc or Path(shutil.which("ISCC.exe") or (
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) /
            "Inno Setup 6" / "ISCC.exe"
        ))
        if not compiler.is_file():
            parser.error("Install Inno Setup 6 or pass --iscc.")
        parts = args.version.split(".")
        if not 2 <= len(parts) <= 4 or any(
            not part.isascii() or not part.isdecimal() or int(part) > 65535 for part in parts
        ):
            parser.error("--version must have two to four numeric components in the range 0–65535.")
        output = args.output.resolve()
        if output.suffix.lower() != ".exe":
            parser.error("--output must be an .exe path.")
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="qn990f-build-") as temporary:
            archive = Path(temporary) / "Package.zip"
            make_payload(archive, args.python_root, args.dependencies)
            payload = Path(temporary) / "payload"
            with zipfile.ZipFile(archive) as package:
                package.extractall(payload)
            subprocess.run(
                [str(compiler.resolve()), "/Qp", f"/DPayload={payload}", f"/DVersion={args.version}",
                 f"/O{output.parent}", f"/F{output.stem}", "Setup.iss"],
                cwd=Path(__file__).resolve().parent,
                check=True, timeout=240,
            )


if __name__ == "__main__":
    main()
