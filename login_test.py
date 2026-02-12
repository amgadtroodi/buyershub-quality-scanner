from pathlib import Path
from playwright.sync_api import sync_playwright

AUTH_STATE = Path("auth_state.json")
BUYERS_HUB_URL = "https://www.battlefinensemble.com/buyersHub"

def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()

        page = context.new_page()
        page.goto(BUYERS_HUB_URL, wait_until="domcontentloaded")

        print("\n=====================================================")
        print("1) Login manually in the opened browser window")
        print("2) When you FINISH and you can see BuyersHub page,")
        print("   come back here and press ENTER")
        print("=====================================================\n")

        input("Press ENTER after you are logged in and BuyersHub is visible...")

        # Verify we're on a logged-in state (best effort)
        page.wait_for_timeout(500)
        context.storage_state(path=str(AUTH_STATE))

        print(f"\nSaved: {AUTH_STATE.resolve()}")
        print("Now run: python buyershub_scan.py --max 10 --ai\n")

        context.close()
        browser.close()

if __name__ == "__main__":
    main()
