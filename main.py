import argparse
import importlib
import shutil
import sys
from pathlib import Path


def init_local_configs(root_dir: Path | None = None, *, force: bool = False) -> tuple[list[Path], list[Path]]:
    """Copy .env.example and config/*.example.json to local targets without overwriting unless force=True."""
    root = Path(root_dir) if root_dir is not None else Path(__file__).resolve().parent
    created: list[Path] = []
    skipped: list[Path] = []

    pairs: list[tuple[Path, Path]] = []
    env_example = root / ".env.example"
    if env_example.is_file():
        pairs.append((env_example, root / ".env"))

    config_dir = root / "config"
    if config_dir.is_dir():
        for src in sorted(config_dir.glob("*.example.json")):
            target_name = src.name.removesuffix(".example.json") + ".json"
            pairs.append((src, config_dir / target_name))

    for src, dst in pairs:
        if dst.exists() and not force:
            skipped.append(dst)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        created.append(dst)

    return created, skipped


def cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Iris Discord Bot")
    parser.add_argument(
        "--init",
        action="store_true",
        help="Copy .env.example and config/*.example.json to local config files without overwriting existing ones.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="With --init, overwrite existing local config files.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate configuration, locales, and emojis without connecting to Discord.",
    )
    args = parser.parse_args(argv)

    if args.init:
        root = Path(__file__).resolve().parent
        created, skipped = init_local_configs(root, force=args.force)
        for path in created:
            print(f"[created] {path.relative_to(root)}")
        for path in skipped:
            print(f"[exists ] {path.relative_to(root)}")
        if not args.check:
            return

    # Defer importing iris.bot (which initializes Config) so --init works on fresh clones.
    importlib.import_module("iris.bot").main(check_only=args.check)


if __name__ == "__main__":
    cli(sys.argv[1:])
