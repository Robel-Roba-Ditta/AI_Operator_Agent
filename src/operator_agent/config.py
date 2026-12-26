"""Runtime configuration loaded from environment variables (never logs secret values)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]


def _collect_gemini_keys() -> list[str]:
    keys: list[str] = []
    for name in ("GEMINI_API_KEY_1", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3", "GEMINI_API_KEY"):
        val = os.getenv(name, "").strip()
        if val and val not in keys:
            keys.append(val)
    return keys


@dataclass
class OperatorConfig:
    repo_root: Path = REPO_ROOT
    registries_dir: Path = REPO_ROOT / "registries"
    skills_dir: Path = REPO_ROOT / "skills"
    traces_dir: Path = REPO_ROOT / "traces"
    memory_dir: Path = REPO_ROOT / "memory"
    state_db_path: Path = REPO_ROOT / "state" / "operator.db"
    checkpoint_db_path: Path = REPO_ROOT / "state" / "checkpoints.db"
    week2_repo_path: Path = Path(os.getenv("WEEK2_REPO_PATH", str(REPO_ROOT.parent / "sim-hours-week2")))

    simhours_base_url: str = "https://simhours.10academy.org"
    simhours_relay_key: str = ""
    simhours_webhook_secret: str = ""
    simhours_transport: str = "relay"

    host: str = "127.0.0.1"
    port: int = 8090

    gemini_keys: list[str] = field(default_factory=list)
    openrouter_api_key: str = ""
    requesty_api_key: str = ""
    llm_mode: str = "live"  # "live" | "deterministic"
    daily_llm_budget_usd: float = 5.0
    session_llm_budget_usd: float = 15.0
    allow_local_http: bool = False

    def has_any_llm_key(self) -> bool:
        return bool(self.gemini_keys or self.openrouter_api_key or self.requesty_api_key)

    @classmethod
    def from_env(cls, env_file: Path | None = None, *, inherit_week2_keys: bool = False) -> "OperatorConfig":
        if env_file and env_file.is_file():
            load_dotenv(env_file, override=False)
        else:
            local_env = REPO_ROOT / ".env"
            if local_env.is_file():
                load_dotenv(local_env, override=False)

        if inherit_week2_keys:
            for candidate in (
                REPO_ROOT.parent / "sim-hours-week2" / ".env",
                REPO_ROOT.parent / "sim-hours-week1" / ".env",
            ):
                if candidate.is_file():
                    for raw in candidate.read_text(encoding="utf-8").splitlines():
                        line = raw.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k = k.strip()
                        if k in {
                            "GEMINI_API_KEY",
                            "GEMINI_API_KEY_1",
                            "GEMINI_API_KEY_2",
                            "GEMINI_API_KEY_3",
                            "OPENROUTER_API_KEY",
                            "REQUESTY_API_KEY",
                        } and not os.getenv(k):
                            os.environ[k] = v.strip().strip('"').strip("'")

        return cls(
            simhours_base_url=os.getenv("SIMHOURS_BASE_URL", "https://simhours.10academy.org").rstrip("/"),
            simhours_relay_key=os.getenv("SIMHOURS_RELAY_KEY", "").strip(),
            simhours_webhook_secret=os.getenv("SIMHOURS_WEBHOOK_SECRET", "").strip(),
            simhours_transport=os.getenv("SIMHOURS_TRANSPORT", "relay").strip().lower(),
            host=os.getenv("HOST", "127.0.0.1").strip(),
            port=int(os.getenv("PORT", "8090")),
            state_db_path=Path(os.getenv("STATE_DB_PATH", str(REPO_ROOT / "state" / "operator.db"))),
            checkpoint_db_path=Path(os.getenv("CHECKPOINT_DB_PATH", str(REPO_ROOT / "state" / "checkpoints.db"))),
            gemini_keys=_collect_gemini_keys(),
            openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
            requesty_api_key=os.getenv("REQUESTY_API_KEY", "").strip(),
            llm_mode=os.getenv("LLM_MODE", "live").strip().lower(),
            daily_llm_budget_usd=float(os.getenv("DAILY_LLM_BUDGET_USD", "5.0")),
            session_llm_budget_usd=float(os.getenv("SESSION_LLM_BUDGET_USD", "15.0")),
            allow_local_http=os.getenv("ALLOW_LOCAL_HTTP", "false").strip().lower() in {"1", "true", "yes"},
        )
