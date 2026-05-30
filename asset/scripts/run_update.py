import sys
import logging
from pathlib import Path
from datetime import date

# Add project root
sys.path.append(str(Path(__file__).parent.parent.parent))
# Add asset module root
sys.path.append(str(Path(__file__).parent.parent))

from config import ONEDRIVE_DIR, REPORT_PATH
from storage.manager import StorageManager
from domain.analyzer import AssetAnalyzer
from providers.bootstrap import register_standard_providers

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

def main():
    logging.info("Starting background valuation update...")
    storage = StorageManager(ONEDRIVE_DIR)
    
    register_standard_providers(REPORT_PATH, ONEDRIVE_DIR / "cached_prices.csv")
    
    analyzer = AssetAnalyzer(storage)
    
    today = date.today()
    try:
        val_df = analyzer.update_valuation(today)
        logging.info(f"Valuation updated successfully. {len(val_df)} records written for {today}.")
    except Exception as e:
        logging.error(f"Failed to update valuation: {e}")

if __name__ == "__main__":
    main()
