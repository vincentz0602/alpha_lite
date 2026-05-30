import sys
from pathlib import Path
import argparse
import os

# Add project root to sys.path to resolve 'providers'
sys.path.append(str(Path(__file__).parent.parent))
# Add asset directory to sys.path
sys.path.append(str(Path(__file__).parent))

from config import ONEDRIVE_DIR, REPORT_PATH

import uvicorn
from app.api import app as fastapi_app, asset_analyzer, storage_mgr
import app.api as api_module

def setup(clear_cache=False):
    # 0. Clear cache if requested
    cache_path = ONEDRIVE_DIR / "cached_prices.csv"
    if clear_cache and cache_path.exists():
        print(f"Clearing cache at {cache_path}...")
        os.remove(cache_path)

    api_module.configure_runtime_storage(ONEDRIVE_DIR)
    analyzer = api_module.asset_analyzer
    storage = api_module.storage_mgr
    
    return analyzer, storage

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Start Asset Analyzer")
    parser.add_argument("--clear-cache", action="store_true", help="Clear the price cache before starting")
    args = parser.parse_args()

    analyzer, storage = setup(clear_cache=args.clear_cache)
    
    print("Starting FastAPI Backend at http://127.0.0.1:8000")
    uvicorn.run(fastapi_app, host="127.0.0.1", port=8000)
