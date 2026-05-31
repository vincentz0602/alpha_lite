import os
from pathlib import Path
import json
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).parent.parent
RUNTIME_SETTINGS_PATH = PROJECT_ROOT / "runtime_settings.json"

env_path = PROJECT_ROOT / ".env"
load_dotenv(dotenv_path=env_path)

def load_runtime_settings() -> dict:
    if not RUNTIME_SETTINGS_PATH.exists():
        return {}
    try:
        data = json.loads(RUNTIME_SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}

def save_runtime_settings(settings: dict) -> None:
    RUNTIME_SETTINGS_PATH.write_text(
        json.dumps(settings, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

_runtime_settings = load_runtime_settings()

ONEDRIVE_DIR = Path(os.getenv("ONEDRIVE_DIR") or _runtime_settings.get("data_dir") or str(Path.home() / "OneDrive" / "AssetManager"))
REPORT_PATH = Path(os.getenv("REPORT_PATH", str(Path(__file__).parent / "report" / "Asset_Allocation_Report-v1.md")))
DEFAULT_CURRENCY = os.getenv("DEFAULT_CURRENCY", "CNY")
TIMEZONE = os.getenv("TIMEZONE", "Asia/Shanghai")

def check_health():
    if not ONEDRIVE_DIR.exists():
        ONEDRIVE_DIR.mkdir(parents=True, exist_ok=True)
    
    if not REPORT_PATH.exists():
        print(f"Warning: Report file not found at {REPORT_PATH}")

if __name__ == "__main__":
    check_health()
    print("Health check pass. OneDrive paths configured.")
