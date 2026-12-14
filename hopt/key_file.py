"""Local file checks shared by the scan and watch launchers. Never echo the contents."""

from pathlib import Path


def read_key(path):
    path = Path(path)
    try:
        if not path.is_file():
            raise ValueError(f"expected an Anthropic key file at {path} (use --key-file)")
        if path.stat().st_mode & 0o077:
            raise ValueError(f"key file must be private (chmod 600 {path})")
        key = path.read_text().strip()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read key file at {path}") from exc
    if not key:
        raise ValueError(f"empty key file at {path}")
    return key
