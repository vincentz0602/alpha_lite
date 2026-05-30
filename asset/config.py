import os
from pathlib import Path
from dotenv import load_dotenv

env_path = Path(__file__).parent.parent / ".env"
load_dotenv(dotenv_path=env_path)

ONEDRIVE_DIR = Path(os.getenv("ONEDRIVE_DIR", str(Path.home() / "OneDrive" / "AssetManager")))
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
