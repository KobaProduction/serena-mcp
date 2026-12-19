"""Render and audit the tracked, private Serena image inputs."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = ROOT / "deploy" / "briareus"
PACKAGE = HERE / "package"
METADATA = ("pyproject.toml", "uv.lock", "README.md", "LICENSE")
SOURCE_ALLOW = (
    "**",
    "!Dockerfile.briareus",
    "!pyproject.toml",
    "!uv.lock",
    "!README.md",
    "!LICENSE",
    "!LICENSES/",
    "!LICENSES/**",
    "!src/",
    "!src/**",
    "!ops/",
    "!ops/serena/",
    "!ops/serena/**",
)
BUNDLE_ALLOW = (
    "!deploy/",
    "!deploy/briareus/",
    "!deploy/briareus/Dockerfile",
    "!deploy/briareus/package/",
    "!deploy/briareus/package/**",
)
PREVENT = ("**/.env", "**/.env.*", "**/*.pem", "**/*.key", "**/secrets/**", "**/__pycache__", "**/*.py[cod]")
WATCH_FOLDERS = ("deploy/briareus/**", "ops/serena/**", "src/**")


def regular(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file() or path.absolute() != path.resolve():
        raise ValueError(f"Expected checked-in regular file: {path.name}")
    return path.read_bytes()


def replace_once(source: str, original: str, replacement: str) -> str:
    if source.count(original) != 1:
        raise ValueError(f"Provider upstream template changed: {original.strip()}")
    return source.replace(original, replacement)


def source_ignore() -> bytes:
    path = ROOT / "Dockerfile.briareus.dockerignore"
    lines = regular(path).decode().splitlines()
    rules = tuple(line.strip() for line in lines if line.strip() and not line.startswith("#"))
    if rules != SOURCE_ALLOW:
        raise ValueError("The root Docker context allowlist changed; review its bundle equivalent")
    watched_inputs = ("!src/", "!src/**", "!ops/", "!ops/serena/", "!ops/serena/**")
    return ("\n".join(("**", *BUNDLE_ALLOW, *watched_inputs, *PREVENT)) + "\n").encode()


def package_inputs() -> dict[Path, bytes]:
    licenses = ROOT / "LICENSES"
    files = sorted(licenses.iterdir())
    if not files or any(path.suffix != ".txt" for path in files):
        raise ValueError("The package license inventory changed; inspect it before release")
    sources = [*(ROOT / name for name in METADATA), *files]
    return {PACKAGE / path.relative_to(ROOT): regular(path) for path in sources}


def bundle_dockerfile() -> bytes:
    original = regular(ROOT / "Dockerfile.briareus").decode()
    copies = (
        "COPY deploy/briareus/package/ /opt/serena/\n"
        "COPY src/ /opt/serena/src/\n"
        "COPY ops/serena/ /opt/serena/ops/serena/\n"
    )
    return replace_once(original, "COPY . /opt/serena/\n", copies).encode()


def bundle_compose() -> bytes:
    original = regular(ROOT / "docker-compose.coolify.yaml").decode()
    old = '      context: "."\n      dockerfile: Dockerfile.briareus\n'
    new = '      context: "../.."\n      dockerfile: deploy/briareus/Dockerfile\n'
    return replace_once(original, old, new).encode()


def build_outputs() -> dict[Path, bytes]:
    return {
        HERE / "Dockerfile": bundle_dockerfile(),
        HERE / "Dockerfile.dockerignore": source_ignore(),
        HERE / "docker-compose.coolify.yaml": bundle_compose(),
        **package_inputs(),
    }


def render_or_check(sync: bool) -> None:
    expected = build_outputs()
    unmanaged = {path for path in PACKAGE.rglob("*") if path.is_symlink() or path.is_file()} - expected.keys()
    if unmanaged:
        raise ValueError(f"Unmanaged package bundle files: {', '.join(path.name for path in unmanaged)}")
    for path, data in expected.items():
        if path.absolute() != path.resolve():
            raise ValueError(f"Unsafe bundle output path: {path.name}")
        if sync:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        elif not path.exists() or regular(path) != data:
            raise ValueError(f"Stale bundle: {path.relative_to(ROOT)}; run ops/provider-release/serena_bundle.py --sync")


def compare_compose(root_file: Path, bundle_file: Path) -> None:
    old, new = (json.loads(path.read_text()) for path in (root_file, bundle_file))
    old_recipe = old["services"]["serena-engine"]["build"].pop("dockerfile")
    new_recipe = new["services"]["serena-engine"]["build"].pop("dockerfile")
    if old_recipe != "Dockerfile.briareus" or new_recipe != "deploy/briareus/Dockerfile":
        raise ValueError("Resolved Compose used an unexpected engine recipe")
    if old != new:
        raise ValueError("Resolved Compose changed outside its Dockerfile path")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--sync", action="store_true", help="Regenerate only tracked bundle inputs")
    operation.add_argument("--compare-compose", nargs=2, type=Path, metavar=("ROOT_JSON", "BUNDLE_JSON"))
    args = parser.parse_args()
    render_or_check(args.sync)
    if args.compare_compose:
        compare_compose(*args.compare_compose)
    print("Provider release bundle verified; folder watches: " + ", ".join(WATCH_FOLDERS))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error)) from error
