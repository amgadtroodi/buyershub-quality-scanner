import os
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

BASE_URL = "https://www.battlefinensemble.com/"
BUYERS_HUB_URL = "https://www.battlefinensemble.com/buyersHub"
AUTH_STATE = Path("auth_state.json")

def is_logged_in(page):
    return page.locator("text=For Data Buyers").count() > 0 or page.url.endswith("/feed")

def do_login(page, user, pwd):
    page.goto(BASE_URL + "index.html", wait_until="domcontentloaded")
    page.wait_for_selector('input[type="text"]', timeout=25000)
    page.fill('input[type="text"]', user)
    page.fill('input[type="password"]', pwd)
    page.get_by_role("button", name="Sign in").click()
    page.wait_for_timeout(4000)

def wait_buyershub_ready(page):
    page.goto(BUYERS_HUB_URL, wait_until="domcontentloaded")
    page.wait_for_selector("text=View More", timeout=45000)
    page.wait_for_timeout(1200)

def extract_first_profile_url_from_hub(page):
    btn = page.locator("text=View More").first
    container = btn.locator("xpath=ancestor::div[3]").first
    hrefs = container.evaluate("""
        (root) => Array.from(root.querySelectorAll('a'))
          .map(a => a.href)
          .filter(Boolean)
    """)
    for h in hrefs:
        if "company.html" in h and "buyerId=" in h:
            return h
    return None

def js_extract_company_and_sections(page):
    # Everything here runs inside the browser context
    return page.evaluate("""
    () => {
      const SECTION_LABELS = ["Overview", "Strategy", "Buyer Info", "Company Details"];

      function cleanText(t) {
        return (t || "")
          .replace(/\\s+/g, " ")
          .replace(/\\u00a0/g, " ")
          .trim();
      }

      function wordCount(t) {
        const s = cleanText(t);
        if (!s) return 0;
        return s.split(" ").filter(Boolean).length;
      }

      // --- 1) Find company name by scanning visible elements (NOT headings only)
      // Heuristic: pick the biggest-font, visible text in the main content area,
      // excluding known section labels and navbar words.
      const blacklist = new Set([
        "Events","For Data Buyers","For Data Providers","Company","Home",
        "Company Details","Products Details","My Profile","EnSights","Engage","Buyer Directory",
        "Details","Internal Comments","13F Metrics","13F Sector Allocation Over Time",
        "Top Holdings","Full Portfolio Positions","Leads","Meeting Request List","Meeting Schedule",
        ...SECTION_LABELS
      ]);

      function isVisible(el) {
        const r = el.getBoundingClientRect();
        if (r.width < 20 || r.height < 10) return false;
        const st = getComputedStyle(el);
        if (st.visibility === "hidden" || st.display === "none" || parseFloat(st.opacity || "1") === 0) return false;
        return true;
      }

      const candidates = [];
      const els = Array.from(document.querySelectorAll("div,span,p,a,strong,em,h1,h2,h3"));
      for (const el of els) {
        if (!isVisible(el)) continue;

        const text = cleanText(el.textContent);
        if (!text) continue;

        // avoid multi-item blocks (menus, whole page chunks)
        if (text.length > 80) continue;

        // ignore section/nav words
        if (blacklist.has(text)) continue;

        // ignore obvious menu concatenations
        if (text.includes("HomeCompany") || text.includes("DetailsProducts")) continue;

        const r = el.getBoundingClientRect();
        // focus on main content area (not very top, not far left nav)
        if (r.top < 120 || r.top > 520) continue;
        if (r.left < 180 || r.left > 900) continue;

        const fs = parseFloat(getComputedStyle(el).fontSize || "0");
        const fw = getComputedStyle(el).fontWeight || "";
        const boldish = (fw === "bold" || parseInt(fw || "0", 10) >= 600);

        candidates.push({ text, fs, boldish, top: r.top, left: r.left });
      }

      // pick best: highest font size, then bold, then closest to top
      candidates.sort((a,b) => {
        if (b.fs !== a.fs) return b.fs - a.fs;
        if (b.boldish !== a.boldish) return (b.boldish ? 1 : 0) - (a.boldish ? 1 : 0);
        return a.top - b.top;
      });

      const company = candidates.length ? candidates[0].text : "UNKNOWN";

      // --- 2) Extract section text by anchoring on H2 headings and taking text until next H2
      function extractSection(label) {
        const headings = Array.from(document.querySelectorAll("h2"))
          .filter(h => cleanText(h.textContent) === label);

        if (!headings.length) return "";

        const h = headings[0];

        // Take content from after heading until next h2
        let textParts = [];
        let node = h.nextElementSibling;

        while (node) {
          // stop at next section heading
          if (node.tagName && node.tagName.toLowerCase() === "h2") break;

          // ignore charts/scripts/empty
          const t = cleanText(node.innerText || node.textContent);
          if (t) textParts.push(t);

          node = node.nextElementSibling;
        }

        return cleanText(textParts.join("\\n"));
      }

      const sections = {};
      for (const label of SECTION_LABELS) {
        const txt = extractSection(label);
        sections[label] = {
          text: txt,
          words: wordCount(txt),
          lines: txt ? txt.split(/\\n+/).filter(Boolean).length : 0
        };
      }

      // --- 3) Leads extraction (best-effort)
      // Find the "Leads" block and parse cards.
      let leadsBlock = null;

      // Common: <h3>Leads</h3> then cards beneath
      const leadsH3 = Array.from(document.querySelectorAll("h3"))
        .find(h => cleanText(h.textContent) === "Leads");

      if (leadsH3) {
        // walk up a bit to a reasonable container
        let p = leadsH3.parentElement;
        for (let i=0; i<4 && p; i++) p = p.parentElement;
        leadsBlock = p || leadsH3.parentElement;
      }

      const leads = [];
      if (leadsBlock) {
        // Find cards: containers that have a name link and an image
        const cardCandidates = Array.from(leadsBlock.querySelectorAll("div"))
          .filter(d => d.querySelector("a") && d.querySelector("img"));

        for (const card of cardCandidates.slice(0, 50)) {
          const nameA = card.querySelector("a");
          const name = cleanText(nameA?.textContent || "");
          if (!name || name.length < 3) continue;

          const img = card.querySelector("img");
          const hasPhoto = !!(img && img.complete && img.naturalWidth > 0);

          // try to infer title: take the card's innerText lines and pick line after name
          const lines = (card.innerText || "")
            .split(/\\n+/)
            .map(x => cleanText(x))
            .filter(Boolean);

          let title = "";
          const nameIdx = lines.findIndex(x => x === name);
          if (nameIdx >= 0 && lines[nameIdx + 1]) title = lines[nameIdx + 1];

          leads.push({ name, title, hasPhoto });
        }
      }

      return {
        url: location.href,
        company,
        sections,
        leads: {
          count: leads.length,
          missingPhoto: leads.filter(x => !x.hasPhoto).length,
          missingTitle: leads.filter(x => !x.title).length,
          sample: leads.slice(0, 5)
        }
      };
    }
    """)

def main():
    user = os.environ.get("ENSEMBLE_USER")
    pwd = os.environ.get("ENSEMBLE_PASS")
    if not user or not pwd:
        raise SystemExit("Missing ENSEMBLE_USER or ENSEMBLE_PASS env vars.")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(storage_state=str(AUTH_STATE)) if AUTH_STATE.exists() else browser.new_context()
        page = context.new_page()

        page.goto(BASE_URL, wait_until="domcontentloaded")
        if not is_logged_in(page):
            do_login(page, user, pwd)
            context.storage_state(path=str(AUTH_STATE))
            print("Saved auth_state.json")

        wait_buyershub_ready(page)
        profile_url = extract_first_profile_url_from_hub(page)
        if not profile_url:
            raise SystemExit("Could not find a profile URL from BuyersHub.")

        print("Testing profile:", profile_url)
        page.goto(profile_url, wait_until="domcontentloaded")
        page.wait_for_timeout(2500)

        data = js_extract_company_and_sections(page)

        # Save debug screenshot once
        page.screenshot(path="profile_debug.png", full_page=True)
        print("Saved profile_debug.png\n")

        print("RESULT:")
        print("Company:", data["company"])
        print("URL:", data["url"])
        print("Overview words:", data["sections"]["Overview"]["words"])
        print("Strategy words:", data["sections"]["Strategy"]["words"])
        print("Buyer Info words:", data["sections"]["Buyer Info"]["words"])
        print("Company Details words:", data["sections"]["Company Details"]["words"])
        print("Leads:", data["leads"]["count"], "| missingPhoto:", data["leads"]["missingPhoto"], "| missingTitle:", data["leads"]["missingTitle"])
        print("Leads sample:", data["leads"]["sample"])

        browser.close()

if __name__ == "__main__":
    main()
