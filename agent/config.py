from __future__ import annotations

from .local_paths import state_home

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]


def _path(value: str | None, default: Path) -> Path:
    if not value:
        return default
    return Path(value).expanduser()


@dataclass(frozen=True)
class Settings:
    credentials_path: Path
    participants_path: Path
    db_path: Path
    sop_path: Path
    media_dir: Path
    reports_dir: Path
    sdk_deps_dir: Path

    @property
    def data_home(self) -> Path:
        """Root of the project data tree (``<home>/config`` -> ``<home>``)."""
        return self.credentials_path.parent.parent

    @property
    def credentials(self) -> dict[str, Any]:
        with self.credentials_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        # Internal metadata is used only to resolve relative key paths and is
        # never written back into the credentials file.
        data["_credentials_path"] = str(self.credentials_path)
        return data

    @classmethod
    def from_env(cls) -> "Settings":
        agent_home = state_home()
        return cls(
            credentials_path=_path(
                os.getenv("WEWORK_CREDENTIALS"),
                agent_home / "config" / "credentials.local.json",
            ),
            participants_path=_path(
                os.getenv("WEWORK_PARTICIPANTS"),
                agent_home / "config" / "participants.json",
            ),
            db_path=_path(os.getenv("ARCHIVE_DB_PATH"), agent_home / "data" / "archive.db"),
            sop_path=_path(os.getenv("SOP_PATH"), ROOT / "sop" / "sop_steps.yaml"),
            media_dir=_path(os.getenv("AGENT_MEDIA_DIR"), agent_home / "data" / "media"),
            reports_dir=_path(os.getenv("AGENT_REPORTS_DIR"), agent_home / "reports"),
            sdk_deps_dir=_path(os.getenv("AGENT_SDK_DEPS"), ROOT / "work" / "deps3"),
        )

    def validate(self) -> None:
        if not self.credentials_path.exists():
            raise FileNotFoundError(f"credentials file not found: {self.credentials_path}")
        if not self.participants_path.exists():
            raise FileNotFoundError(f"participants file not found: {self.participants_path}")
        if not self.db_path.exists():
            raise FileNotFoundError(f"archive database not found: {self.db_path}")
        if not self.sop_path.exists():
            raise FileNotFoundError(f"SOP file not found: {self.sop_path}")

    def validate_for_review(self) -> None:
        """Relaxed validation for offline review (workbench / report reading).

        The review workbench only needs the SOP definition and the reports
        directory.  It must start on a package that ships reports but no
        WeCom credentials or archive database.
        """
        if not self.sop_path.exists():
            raise FileNotFoundError(f"SOP file not found: {self.sop_path}")
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)


def load_settings(review_only: bool = False) -> Settings:
    settings = Settings.from_env()
    if review_only:
        settings.validate_for_review()
    else:
        settings.validate()
    return settings

