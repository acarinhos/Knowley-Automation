"""Environment loading and constants. Never prints secret values. Every env name here is AP_-prefixed (or the shared Firebase credential path)."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

FIRESTORE_COLLECTION = "ap_questions"  # the ONLY place the AP collection name lives
FORBIDDEN_COLLECTIONS = ("generated_sat_questions", "questions")  # SAT / app collections: never read or written by ap_engine
WRITES_ENV = "AP_GENERATION_WRITES_ENABLED"  # real Firestore writes need this AND --save (never shared with the SAT flag)
KEY_LEN_RATIO = 1.35  # verify gate: key rejected when it is the longest option and > this x the mean length of the other three
KEY_LEN_MIN_GAP = 5  # ...and longer than that mean by at least this many characters (short/numeric options are never flagged)
KEY_LEN_MIN_CHARS = 8  # options all shorter than this are skipped
KEY_LONGEST_WARN = 0.40  # session warning when the key is the longest option in more than this share of accepted questions
KEY_LONGEST_MIN_N = 10  # ...and at least this many accepted questions
OUTPUT_DIR = Path(__file__).resolve().parent / "output"


def find_env_file() -> Path | None:
    """AP_ENV_PATH override, else nearest .env walking up from this file."""
    override = os.environ.get("AP_ENV_PATH")
    if override:
        p = Path(override).expanduser()
        return p if p.is_file() else None
    for d in Path(__file__).resolve().parents:
        if (d / ".env").is_file():
            return d / ".env"
    return None


def load_env() -> Path | None:
    path = find_env_file()
    if path:
        load_dotenv(path, override=False)
    return path


ENV_PATH = load_env()
ENV_DIR = ENV_PATH.parent if ENV_PATH else Path.cwd()


def get_env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name) or default


def is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}
