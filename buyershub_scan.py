"""
buyershub_scan.py

BattleFin Ensemble BuyersHub quality scanner + (optional) OpenAI AI review.

✅ What this script does
1) Uses Playwright with saved session (auth_state.json).
2) If auth_state.json is missing or expired, it can auto-login (email/password from .env or CLI).
3) Opens BuyersHub, scrolls, collects "company.html?buyerId=..." links, scans first N companies.
4) Extracts:
   - Overview / Strategy text
   - Buyer Info table
   - Company Details table
   - Leads (name/title/photo)
5) Runs deterministic quality checks (word thresholds + placeholder heuristics).
6) Optional AI step (OpenAI API) to:
   - Detect “placeholder / generic / weak” text more intelligently
   - Suggest improved Overview/Strategy drafts
   - Summarize key missing fields

📦 Install
pip install playwright python-dotenv requests
playwright install

🔐 Create .env next to this file
BUYERSHUB_EMAIL=you@email.com
BUYERSHUB_PASSWORD=yourPassword
OPENAI_API_KEY=sk-xxxxx
MAX_PROFILES=10
HEADLESS=false
SLOWMO=0

▶ Run
python buyershub_scan.py

▶ Run with AI
python buyershub_scan.py --ai

▶ Override max
python buyershub_scan.py --max 10 --ai

Notes
- Never hardcode passwords/API keys in the .py file.
- Add .env to .gitignore.
"""

import os
import csv
import json
import re
import argparse
from pathlib import Path
from datetime import datetime
from collections import Counter

import requests
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeoutError

# ---------------------------
# Config
# ---------------------------

BUYERS_HUB_URL = "https://www.battlefinensemble.com/buyersHub"
AUTH_STATE = Path("auth_state.json")
REPORTS_DIR = Path("reports")
REPORTS_DIR.mkdir(exist_ok=True)

# Default thresholds
MIN_OVERVIEW = 50
MIN_STRATEGY = 50
MIN_BUYERINFO = 20
MIN_DETAILS = 20

# Required facts (treat missing as FAIL)
REQUIRE_AUM = True
REQUIRE_HQ = True
REQUIRE_LINKEDIN_COMPANY = True

PLACEHOLDER_PHOTO_HINTS = [
    "default", "placeholder", "silhouette", "anonymous", "blank", "avatar", "noimage",
    "profile_image.png",
]

STATUS_NOTE_HINTS = [
    "attending next event",
    "coming to next event",
    "will be attending next event",
    "registered for next event",
    "attending the next event",
    "next event",
]

GENERIC_TITLES = {
    "c-suite", "c suite", "executive", "principal", "partner", "founder",
    "vp", "svp", "evp", "director", "managing director",
    "head", "analyst", "associate", "portfolio manager",
}

GENERIC_LEVELS = {"c-suite", "c suite", "executive", "principal", "partner"}

NAME_RE = re.compile(r"^[A-Z][A-Za-z\.\-']+(?:\s+[A-Z][A-Za-z\.\-']+)+$")

PLACEHOLDER_TEXT_HINTS = [
    "lorem", "tbd", "to be determined", "coming soon", "n/a", "na", "not available",
    "unknown", "none", "null",
]

# ---------------------------
# Env helpers
# ---------------------------

load_dotenv()


def env_bool(name: str, default: bool = False) -> bool:
    v = (os.getenv(name) or "").strip().lower()
    if v in {"1", "true", "yes", "y", "on"}:
        return True
    if v in {"0", "false", "no", "n", "off"}:
        return False
    return default


def env_int(name: str, default: int) -> int:
    try:
        return int((os.getenv(name) or "").strip())
    except Exception:
        return default


# ---------------------------
# Text utils
# ---------------------------

def clean_text(s: str) -> str:
    return " ".join((s or "").replace("\u00a0", " ").split()).strip()


def normalize(s: str) -> str:
    return clean_text(s).lower()


def word_count(s: str) -> int:
    s = clean_text(s)
    if not s:
        return 0
    return len([w for w in s.split(" ") if w])


def line_count(s: str) -> int:
    if not s:
        return 0
    lines = [clean_text(x) for x in (s or "").splitlines()]
    lines = [x for x in lines if x]
    return len(lines)


def looks_like_status_note(line: str) -> bool:
    low = normalize(line)
    if not low:
        return False
    return any(h in low for h in STATUS_NOTE_HINTS)


def looks_like_placeholder_photo(src: str) -> bool:
    if not src:
        return True
    s = src.strip().lower()
    if any(h in s for h in PLACEHOLDER_PHOTO_HINTS):
        return True
    if s.startswith("data:image/svg"):
        return True
    if s.endswith(".svg") or ".svg?" in s:
        return True
    return False


def is_probably_name(t: str) -> bool:
    t = clean_text(t)
    if not t or len(t) < 5:
        return False
    low = t.lower()
    if low in {"view more", "post", "overview", "strategy", "buyer info", "company details"}:
        return False
    return bool(NAME_RE.match(t))


def canon_key(k: str) -> str:
    k = normalize(k)
    k = k.replace("&", "and")
    k = re.sub(r"[^a-z0-9]+", " ", k)
    k = re.sub(r"\s+", " ", k).strip()
    return k


# ---------------------------
# Table extraction + fact normalization
# ---------------------------

def extract_kv_table(page, table_selector: str) -> dict:
    loc = page.locator(table_selector)
    if loc.count() == 0:
        return {}

    try:
        rows = loc.locator("xpath=.//tr")
        out = {}
        for i in range(rows.count()):
            r = rows.nth(i)
            cells = r.locator("xpath=.//th|.//td")
            if cells.count() < 2:
                continue
            k = clean_text(cells.nth(0).inner_text())
            v = clean_text(cells.nth(1).inner_text())
            if k:
                out[k] = v
        return out
    except Exception:
        return {}


def normalize_facts(buyer_info_raw: dict, company_details_raw: dict) -> dict:
    norm = {}
    bi = {canon_key(k): (k, v) for k, v in buyer_info_raw.items()}

    def bi_get(*keys):
        for kk in keys:
            if kk in bi:
                return bi[kk][1]
        return ""

    norm["aum"] = bi_get("current aum in millions", "current aum in $ millions", "current aum", "aum")
    norm["date_launched"] = bi_get("date launched", "launch date", "inception")
    norm["investment_process"] = bi_get("investment process", "process", "strategy")
    norm["has_data_team"] = bi_get("has data team", "data team")
    norm["securities_trading"] = bi_get("securities trading", "securities")
    norm["sectors_trading"] = bi_get("sectors trading", "sectors")
    norm["datasets_purchased"] = bi_get("number of datasets purchased", "datasets purchased", "number of datasets")

    cd = {canon_key(k): (k, v) for k, v in company_details_raw.items()}

    def cd_get(*keys):
        for kk in keys:
            if kk in cd:
                return cd[kk][1]
        return ""

    norm["employees"] = cd_get("number of employees", "employees")
    norm["hq"] = cd_get("company headquarters", "headquarters", "hq")
    norm["linkedin_company_url"] = cd_get("linkedin company url", "linkedin url", "linkedin")
    norm["phone"] = cd_get("phone", "telephone")
    norm["sec_number"] = cd_get("securities and exchange commission", "sec", "sec number", "sec id")

    return norm


# ---------------------------
# Deterministic section quality rules
# ---------------------------

def text_quality_rules(text: str) -> dict:
    """
    Deterministic quality checks.
    Returns:
      { quality: "ok"|"weak"|"bad", reasons: [..], stats: {...} }
    """
    t = clean_text(text)
    low = normalize(t)

    stats = {
        "words": word_count(t),
        "lines": line_count(text),
        "chars": len(t),
    }

    if not t:
        return {"quality": "bad", "reasons": ["empty"], "stats": stats}

    reasons = []

    if any(h in low for h in PLACEHOLDER_TEXT_HINTS):
        reasons.append("placeholder_text")

    comma_ratio = (t.count(",") / max(1, len(t)))
    if comma_ratio > 0.03 and stats["words"] < 120:
        reasons.append("looks_like_keywords_list")

    sent_marks = t.count(".") + t.count("!") + t.count("?")
    if sent_marks == 0 and stats["words"] >= 25:
        reasons.append("no_sentences")

    tokens = [w.lower() for w in re.findall(r"[A-Za-z']+", t)]
    if tokens:
        c = Counter(tokens)
        top_word, top_count = c.most_common(1)[0]
        if top_count >= 6 and top_count / max(1, len(tokens)) > 0.18:
            reasons.append(f"repetitive_word:{top_word}")

    raw_lines = [clean_text(x) for x in (text or "").splitlines()]
    raw_lines = [x for x in raw_lines if x]
    short_lines = sum(1 for x in raw_lines if len(x.split()) <= 2)
    if len(raw_lines) >= 6 and short_lines / max(1, len(raw_lines)) > 0.6:
        reasons.append("many_short_lines")

    if any(r in reasons for r in ["placeholder_text"]) and stats["words"] < 80:
        q = "bad"
    elif len(reasons) >= 2:
        q = "weak"
    else:
        q = "ok"

    return {"quality": q, "reasons": reasons, "stats": stats}


def evaluate_quality(row: dict) -> dict:
    issues = []

    if row["overview_words"] < MIN_OVERVIEW:
        issues.append(f"Overview too short (<{MIN_OVERVIEW})")
    if row["strategy_words"] < MIN_STRATEGY:
        issues.append(f"Strategy too short (<{MIN_STRATEGY})")
    if row["buyerinfo_words"] < MIN_BUYERINFO:
        issues.append(f"Buyer Info too short (<{MIN_BUYERINFO})")
    if row["details_words"] < MIN_DETAILS:
        issues.append(f"Company Details too short (<{MIN_DETAILS})")

    if row["leads_count"] < 1:
        issues.append("No leads")
    if row["leads_missing_photo"] > 0:
        issues.append(f"Leads missing photo ({row['leads_missing_photo']})")
    if row["leads_missing_title"] > 0:
        issues.append(f"Leads missing title ({row['leads_missing_title']})")

    facts = row.get("facts", {}) or {}
    if REQUIRE_AUM and not clean_text(facts.get("aum", "")):
        issues.append("Missing required fact: AUM")
    if REQUIRE_HQ and not clean_text(facts.get("hq", "")):
        issues.append("Missing required fact: Company Headquarters")
    if REQUIRE_LINKEDIN_COMPANY and not clean_text(facts.get("linkedin_company_url", "")):
        issues.append("Missing required fact: LinkedIn Company URL")

    row["status"] = "PASS" if not issues else "FAIL"
    row["issues"] = "; ".join(issues)
    return row


# ---------------------------
# BuyersHub navigation
# ---------------------------

def wait_buyershub_ready(page):
    page.goto(BUYERS_HUB_URL, wait_until="domcontentloaded")
    page.wait_for_timeout(1200)


def scroll_to_load_all(page, max_scrolls=120):
    prev_h = 0
    stable = 0
    for _ in range(max_scrolls):
        page.mouse.wheel(0, 12000)
        page.wait_for_timeout(900)
        h = page.evaluate("document.body.scrollHeight")
        if h == prev_h:
            stable += 1
        else:
            stable = 0
            prev_h = h
        if stable >= 4:
            break


def collect_profile_links(page, limit: int):
    scroll_to_load_all(page)
    buttons = page.locator("text=View More")
    total = buttons.count()
    take = min(total, limit)

    links = []
    seen = set()

    for i in range(take):
        btn = buttons.nth(i)
        container = btn.locator("xpath=ancestor::div[3]").first
        hrefs = container.evaluate("""
            (root) => Array.from(root.querySelectorAll('a'))
              .map(a => a.href)
              .filter(Boolean)
        """)

        for h in hrefs:
            if "company.html" in h and "buyerId=" in h:
                if h not in seen:
                    seen.add(h)
                    links.append(h)
                break

    return links


# ---------------------------
# Leads parsing
# ---------------------------

def validate_title_note(company: str, title: str, note: str):
    c = normalize(company)
    t = clean_text(title)
    n = clean_text(note)

    if not t and n:
        return "", n, "note_only"

    if t and normalize(t) == c:
        return "", n, "company_name"

    if t and looks_like_status_note(t):
        if not n:
            n = t
        return "", n, "note_only"

    if t:
        return t, n, "ok"

    return "", n, "missing"


def compute_photo_placeholder_and_reason(ld: dict, ref_counts: dict):
    ref = ld.get("photo_ref", "") or ""

    obvious = looks_like_placeholder_photo(ref)
    if obvious:
        return True, "default_image"

    svg_placeholder = (not ref) and bool(ld.get("has_svg"))
    if svg_placeholder:
        return True, "svg"

    naturalW = int(ld.get("naturalW") or 0)
    naturalH = int(ld.get("naturalH") or 0)
    has_svg = bool(ld.get("has_svg"))

    broken = (ref and naturalW == 0 and naturalH == 0) or ((not ref) and naturalW == 0 and naturalH == 0 and (not has_svg))
    if broken:
        return True, "broken"

    alt = (ld.get("alt") or "").lower()
    cls = (ld.get("cls") or "").lower()
    meta_hint = any(x in (alt + " " + cls) for x in PLACEHOLDER_PHOTO_HINTS)
    if meta_hint:
        return True, "meta_hint"

    repeated = bool(ref) and ref_counts.get(ref, 0) >= 2
    if repeated:
        return True, "repeated"

    return False, "ok"


def extract_leads_strict(page, company_name: str):
    leads_h = page.locator("xpath=//h3[contains(normalize-space(.),'Leads')]")
    if leads_h.count() == 0:
        return 0, 0, 0, []

    panel = leads_h.first.locator(
        "xpath=ancestor::div[contains(@class,'panel') or contains(@class,'card') or contains(@class,'box') or contains(@class,'widget')][1]"
    )
    if panel.count() == 0:
        panel = leads_h.first.locator("xpath=ancestor::div[1]")
    panel = panel.first

    link_locs = panel.locator("xpath=.//a[normalize-space(.)!='']")
    candidates = []
    for i in range(link_locs.count()):
        t = clean_text(link_locs.nth(i).inner_text())
        if is_probably_name(t):
            candidates.append((t, link_locs.nth(i)))

    leads_raw = []
    seen_names = set()

    for name, link in candidates:
        if name in seen_names:
            continue

        try:
            href_abs = clean_text(link.evaluate("(a) => a.href || ''"))
        except Exception:
            href_abs = ""
        linkedin_url = href_abs if "linkedin.com" in (href_abs or "").lower() else ""
        lead_key = (linkedin_url or name).strip()

        root = link.evaluate_handle("""
            (a) => {
              function hasAvatar(node){
                if (!node) return false;
                if (node.querySelector("img")) return true;
                if (node.querySelector("svg")) return true;
                const nodes = [node, ...Array.from(node.querySelectorAll("*"))];
                for (const el of nodes) {
                  const bg = window.getComputedStyle(el).backgroundImage || "";
                  if (bg.includes("url(")) return true;
                }
                return false;
              }

              function linkCount(node){
                return (node.querySelectorAll ? node.querySelectorAll("a").length : 0);
              }

              let node = a;
              for (let up = 0; up < 10 && node; up++) {
                node = node.parentElement;
                if (!node) break;
                if (!hasAvatar(node)) continue;
                if (linkCount(node) > 10) continue;
                return node;
              }
              return a.parentElement || a;
            }
        """)

        try:
            root_text = root.evaluate("(n) => n.innerText || ''") or ""
            lines = [clean_text(x) for x in root_text.splitlines() if clean_text(x)]
        except Exception:
            lines = []

        if not lines:
            continue

        seen_names.add(name)

        avatar = root.evaluate("""
            (n) => {
              const out = {
                imgSrc: "",
                imgCurrentSrc: "",
                imgAlt: "",
                imgClass: "",
                naturalW: 0,
                naturalH: 0,
                bgUrl: "",
                hasSvg: false
              };

              const img = n.querySelector("img");
              if (img) {
                out.imgSrc = img.getAttribute("src") || "";
                out.imgCurrentSrc = img.currentSrc || "";
                out.imgAlt = img.getAttribute("alt") || "";
                out.imgClass = img.getAttribute("class") || "";
                out.naturalW = img.naturalWidth || 0;
                out.naturalH = img.naturalHeight || 0;
              }

              out.hasSvg = !!n.querySelector("svg");

              const nodes = [n, ...Array.from(n.querySelectorAll("*"))];
              for (const el of nodes) {
                const bg = window.getComputedStyle(el).backgroundImage || "";
                const m = bg.match(/url\\(["']?(.*?)["']?\\)/i);
                if (m && m[1]) { out.bgUrl = m[1]; break; }
              }

              return out;
            }
        """)

        photo_ref = (
            clean_text(avatar.get("imgCurrentSrc") or "") or
            clean_text(avatar.get("imgSrc") or "") or
            clean_text(avatar.get("bgUrl") or "")
        )

        title_found = ""
        note_found = ""

        filtered = [ln for ln in lines if ln.lower() != name.lower()]

        for ln in filtered:
            low = ln.lower()

            if looks_like_status_note(ln):
                if not note_found:
                    note_found = ln
                continue

            if low in GENERIC_LEVELS:
                continue

            nln = normalize(ln)
            if nln in GENERIC_TITLES:
                continue

            if ("," in ln or len(ln.split()) >= 2) and not title_found:
                title_found = ln
                continue

        title_found, note_found, title_reason = validate_title_note(company_name, title_found, note_found)

        leads_raw.append({
            "name": name,
            "title": title_found,
            "note": note_found,
            "title_reason": title_reason,
            "linkedin_url": linkedin_url,
            "lead_key": lead_key,
            "photo_ref": photo_ref,
            "has_svg": bool(avatar.get("hasSvg")),
            "naturalW": int(avatar.get("naturalW") or 0),
            "naturalH": int(avatar.get("naturalH") or 0),
            "alt": clean_text(avatar.get("imgAlt") or "").lower(),
            "cls": clean_text(avatar.get("imgClass") or "").lower(),
        })

    ref_counts = {}
    for ld in leads_raw:
        ref = ld.get("photo_ref", "")
        if ref:
            ref_counts[ref] = ref_counts.get(ref, 0) + 1

    leads_details = []
    missing_photo = 0
    missing_title = 0

    for ld in leads_raw:
        is_placeholder, photo_reason = compute_photo_placeholder_and_reason(ld, ref_counts)
        title_is_missing = not clean_text(ld.get("title", ""))

        if is_placeholder:
            missing_photo += 1
        if title_is_missing:
            missing_title += 1

        leads_details.append({
            "name": ld["name"],
            "title": ld["title"],
            "note": ld["note"],
            "title_reason": ld["title_reason"],
            "linkedin_url": ld["linkedin_url"],
            "lead_key": ld["lead_key"],
            "photo_placeholder": is_placeholder,
            "photo_reason": photo_reason,
            "photo_ref": ld.get("photo_ref", ""),
        })

    return len(leads_details), missing_photo, missing_title, leads_details


# ---------------------------
# Profile extraction
# ---------------------------

def extract_profile(page) -> dict:
    page.wait_for_timeout(800)

    page.wait_for_selector("#dtProductName", timeout=60000)
    company = clean_text(page.locator("#dtProductName").inner_text())

    overview_text = page.locator("#dtProductOverView").inner_text() if page.locator("#dtProductOverView").count() else ""
    strategy_text = page.locator("#dtProductSummary").inner_text() if page.locator("#dtProductSummary").count() else ""
    buyerinfo_text = page.locator("#buyerInfoTable").inner_text() if page.locator("#buyerInfoTable").count() else ""
    details_text = page.locator("#companyDetailsContainer").inner_text() if page.locator("#companyDetailsContainer").count() else ""

    buyer_info_raw = extract_kv_table(page, "#buyerInfoTable")
    company_details_raw = extract_kv_table(page, "#companyDetailsContainer")
    facts = normalize_facts(buyer_info_raw, company_details_raw)

    overview_q = text_quality_rules(overview_text)
    strategy_q = text_quality_rules(strategy_text)
    buyerinfo_q = text_quality_rules(buyerinfo_text)
    details_q = text_quality_rules(details_text)

    leads_count, missing_photo, missing_title, leads_details = extract_leads_strict(page, company)

    return {
        "url": page.url,
        "company": company,

        "overview": clean_text(overview_text),
        "strategy": clean_text(strategy_text),
        "buyer_info_text": clean_text(buyerinfo_text),
        "company_details_text": clean_text(details_text),

        "overview_words": word_count(overview_text),
        "strategy_words": word_count(strategy_text),
        "buyerinfo_words": word_count(buyerinfo_text),
        "details_words": word_count(details_text),

        "sections": {
            "overview": overview_q,
            "strategy": strategy_q,
            "buyer_info": buyerinfo_q,
            "company_details": details_q,
        },

        "facts": facts,
        "facts_raw": {
            "buyer_info": buyer_info_raw,
            "company_details": company_details_raw,
        },

        "leads_count": leads_count,
        "leads_missing_photo": missing_photo,
        "leads_missing_title": missing_title,
        "leads": leads_details,
    }


# ---------------------------
# Login (auto) to create auth_state.json
# ---------------------------

def is_logged_in(page) -> bool:
    try:
        page.goto(BUYERS_HUB_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(1200)
        if page.locator("text=View More").count() > 0:
            return True
    except Exception:
        pass
    return False


def do_login_and_save_state(context, email: str, password: str) -> None:
    if not email or not password:
        raise SystemExit("Missing email/password. Put them in .env (BUYERSHUB_EMAIL/BUYERSHUB_PASSWORD) or pass --email/--password")

    page = context.new_page()
    page.goto(BUYERS_HUB_URL, wait_until="domcontentloaded")
    page.wait_for_timeout(1500)

    email_locators = [
        "input[type='email']",
        "input[name='email']",
        "input[id*='email' i]",
        "input[placeholder*='email' i]",
    ]
    pass_locators = [
        "input[type='password']",
        "input[name='password']",
        "input[id*='password' i]",
        "input[placeholder*='password' i]",
    ]

    email_filled = False
    for sel in email_locators:
        if page.locator(sel).count() > 0:
            page.locator(sel).first.fill(email)
            email_filled = True
            break

    pass_filled = False
    for sel in pass_locators:
        if page.locator(sel).count() > 0:
            page.locator(sel).first.fill(password)
            pass_filled = True
            break

    if not (email_filled and pass_filled):
        raise SystemExit("Login page selectors not found. Open BuyersHub in browser, inspect the login fields, then we can update selectors.")

    btn_candidates = [
        "button:has-text('Sign in')",
        "button:has-text('Sign In')",
        "button:has-text('Login')",
        "button:has-text('Log in')",
        "input[type='submit']",
    ]
    clicked = False
    for b in btn_candidates:
        if page.locator(b).count() > 0:
            page.locator(b).first.click()
            clicked = True
            break

    if not clicked:
        page.keyboard.press("Enter")

    try:
        page.wait_for_timeout(2000)
        page.goto(BUYERS_HUB_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        page.wait_for_selector("text=View More", timeout=60000)
    except Exception:
        raise SystemExit("Login did not reach BuyersHub successfully (View More not found). Check credentials or add correct login selectors.")

    context.storage_state(path=str(AUTH_STATE))
    page.close()


# ---------------------------
# OpenAI AI review (optional)
# ---------------------------

def openai_review(openai_key: str, company: str, overview: str, strategy: str, facts: dict, leads: list) -> dict:
    """
    Calls OpenAI Responses API and returns structured JSON.

    NOTE: Responses API uses `text.format` for JSON mode (json_object).
    """
    if not openai_key:
        return {"enabled": False, "error": "OPENAI_API_KEY missing"}

    def clip(s: str, n: int) -> str:
        s = s or ""
        return s if len(s) <= n else s[:n] + "…"

    payload = {
        "model": "gpt-4.1-mini",
        "input": [
            {
                "role": "system",
                "content": (
                    "You are a strict data-quality reviewer for investment firm profiles. "
                    "Return ONLY valid JSON with keys: "
                    "overview_quality, strategy_quality (ok/weak/bad), "
                    "overview_issues[], strategy_issues[], "
                    "rewrite_overview, rewrite_strategy, "
                    "missing_fields[] and lead_fixes[]. "
                    "Keep rewrites factual: do NOT invent AUM, HQ, dates, employees, etc."
                )
            },
            {
                "role": "user",
                "content": json.dumps({
                    "company": company,
                    "overview": clip(overview, 1600),
                    "strategy": clip(strategy, 2200),
                    "facts": facts,
                    "leads": leads[:10],
                }, ensure_ascii=False)
            }
        ],
        # ✅ FIX: Responses API JSON mode lives under text.format (NOT response_format)
        "text": {"format": {"type": "json_object"}},
    }

    headers = {
        "Authorization": f"Bearer {openai_key}",
        "Content-Type": "application/json",
    }

    r = requests.post("https://api.openai.com/v1/responses", headers=headers, json=payload, timeout=60)
    if r.status_code >= 300:
        return {"enabled": True, "error": f"OpenAI error {r.status_code}: {r.text[:800]}"}

    data = r.json()

    # Responses API output can be nested; collect output_text/text chunks
    text = ""
    try:
        for item in data.get("output", []):
            for c in item.get("content", []):
                if c.get("type") in ("output_text", "text"):
                    text += c.get("text", "")
    except Exception:
        pass

    text = (text or "").strip()
    if not text:
        return {"enabled": True, "error": "OpenAI returned empty output"}

    try:
        return {"enabled": True, "result": json.loads(text)}
    except Exception:
        # In JSON mode, this should be rare, but keep a safe fallback
        return {"enabled": True, "error": "Failed to parse JSON", "raw": text[:2000]}


# ---------------------------
# Main
# ---------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", default=os.getenv("BUYERSHUB_EMAIL", ""))
    parser.add_argument("--password", default=os.getenv("BUYERSHUB_PASSWORD", ""))
    parser.add_argument("--openai_key", default=os.getenv("OPENAI_API_KEY", ""))

    parser.add_argument("--max", type=int, default=env_int("MAX_PROFILES", 10))
    parser.add_argument("--headless", action="store_true", default=env_bool("HEADLESS", False))
    parser.add_argument("--slowmo", type=int, default=env_int("SLOWMO", 0))

    parser.add_argument("--ai", action="store_true", help="Enable OpenAI AI review step")
    args = parser.parse_args()

    results = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=args.headless, slow_mo=args.slowmo)
        context = browser.new_context()

        # If we already have auth_state.json, load it; otherwise try login
        if AUTH_STATE.exists():
            try:
                context = browser.new_context(storage_state=str(AUTH_STATE))
            except Exception:
                context = browser.new_context()

        # Check login; if not logged in, attempt auto login
        page = context.new_page()
        if not is_logged_in(page):
            print("Not logged in (or auth_state expired). Attempting login...")
            page.close()
            context.close()
            context = browser.new_context()
            do_login_and_save_state(context, args.email, args.password)
            context.close()
            context = browser.new_context(storage_state=str(AUTH_STATE))
            page = context.new_page()

        print("Mode: CRAWL BUYERSHUB")
        wait_buyershub_ready(page)
        try:
            page.wait_for_selector("text=View More", timeout=60000)
        except Exception:
            raise SystemExit("BuyersHub did not load 'View More'. Login may have failed or page layout changed.")

        links = collect_profile_links(page, args.max)

        print(f"Profiles found: {len(links)}")
        if not links:
            raise SystemExit("No profile links found. BuyersHub layout/selector might have changed.")

        for i, url in enumerate(links, start=1):
            print(f"[{i}/{len(links)}] {url}")
            try:
                page.goto(url, wait_until="domcontentloaded")
                page.wait_for_timeout(1200)

                row = extract_profile(page)
                row = evaluate_quality(row)

                # Optional AI review
                if args.ai:
                    ai = openai_review(
                        openai_key=args.openai_key,
                        company=row.get("company", ""),
                        overview=row.get("overview", ""),
                        strategy=row.get("strategy", ""),
                        facts=row.get("facts", {}) or {},
                        leads=row.get("leads", []) or [],
                    )
                    row["ai_review"] = ai

                results.append(row)

                sec = row.get("sections", {})
                print(
                    "  ->", row["company"], row["status"],
                    f"leads={row['leads_count']}",
                    f"missing_photo={row['leads_missing_photo']}",
                    f"missing_title={row['leads_missing_title']}",
                    f"ov_q={sec.get('overview', {}).get('quality', '')}",
                    f"st_q={sec.get('strategy', {}).get('quality', '')}",
                    f"bi_q={sec.get('buyer_info', {}).get('quality', '')}",
                    f"cd_q={sec.get('company_details', {}).get('quality', '')}",
                )

            except PWTimeoutError as e:
                print("  TIMEOUT:", e)
                row = {
                    "url": url,
                    "company": "ERROR_TIMEOUT",
                    "overview": "",
                    "strategy": "",
                    "buyer_info_text": "",
                    "company_details_text": "",
                    "overview_words": 0,
                    "strategy_words": 0,
                    "buyerinfo_words": 0,
                    "details_words": 0,
                    "sections": {},
                    "facts": {},
                    "facts_raw": {"buyer_info": {}, "company_details": {}},
                    "leads_count": 0,
                    "leads_missing_photo": 0,
                    "leads_missing_title": 0,
                    "leads": [],
                }
                row = evaluate_quality(row)
                row["issues"] = "Timeout loading/extracting page"
                row["status"] = "FAIL"
                results.append(row)

            except Exception as e:
                print("  ERROR:", repr(e))
                row = {
                    "url": url,
                    "company": "ERROR",
                    "overview": "",
                    "strategy": "",
                    "buyer_info_text": "",
                    "company_details_text": "",
                    "overview_words": 0,
                    "strategy_words": 0,
                    "buyerinfo_words": 0,
                    "details_words": 0,
                    "sections": {},
                    "facts": {},
                    "facts_raw": {"buyer_info": {}, "company_details": {}},
                    "leads_count": 0,
                    "leads_missing_photo": 0,
                    "leads_missing_title": 0,
                    "leads": [],
                }
                row = evaluate_quality(row)
                row["issues"] = f"Exception: {type(e).__name__}"
                row["status"] = "FAIL"
                results.append(row)

        context.close()
        browser.close()

    if not results:
        raise SystemExit("No results produced.")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_name = REPORTS_DIR / f"buyershub_report_{ts}.csv"
    json_name = REPORTS_DIR / f"buyershub_report_{ts}.json"

    # CSV summary + AI qualities
    fieldnames = [
        "url", "company",
        "overview_words", "strategy_words", "buyerinfo_words", "details_words",
        "aum", "hq", "linkedin_company_url",
        "leads_count", "leads_missing_photo", "leads_missing_title",
        "overview_quality", "strategy_quality", "buyerinfo_quality", "details_quality",
        "status", "issues",
        "ai_overview_quality", "ai_strategy_quality", "ai_error",
    ]

    with open(csv_name, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in results:
            facts = r.get("facts", {}) or {}
            sec = r.get("sections", {}) or {}

            ai_ov = ""
            ai_st = ""
            ai_err = ""

            ai_review = r.get("ai_review") or {}
            if isinstance(ai_review, dict) and ai_review.get("enabled"):
                if "result" in ai_review and isinstance(ai_review["result"], dict):
                    ai_ov = ai_review["result"].get("overview_quality", "") or ""
                    ai_st = ai_review["result"].get("strategy_quality", "") or ""
                else:
                    ai_err = ai_review.get("error", "") or ""

            row_out = {
                "url": r.get("url", ""),
                "company": r.get("company", ""),
                "overview_words": r.get("overview_words", 0),
                "strategy_words": r.get("strategy_words", 0),
                "buyerinfo_words": r.get("buyerinfo_words", 0),
                "details_words": r.get("details_words", 0),
                "aum": facts.get("aum", ""),
                "hq": facts.get("hq", ""),
                "linkedin_company_url": facts.get("linkedin_company_url", ""),
                "leads_count": r.get("leads_count", 0),
                "leads_missing_photo": r.get("leads_missing_photo", 0),
                "leads_missing_title": r.get("leads_missing_title", 0),
                "overview_quality": (sec.get("overview", {}) or {}).get("quality", ""),
                "strategy_quality": (sec.get("strategy", {}) or {}).get("quality", ""),
                "buyerinfo_quality": (sec.get("buyer_info", {}) or {}).get("quality", ""),
                "details_quality": (sec.get("company_details", {}) or {}).get("quality", ""),
                "status": r.get("status", ""),
                "issues": r.get("issues", ""),
                "ai_overview_quality": ai_ov,
                "ai_strategy_quality": ai_st,
                "ai_error": ai_err,
            }
            writer.writerow(row_out)

    with open(json_name, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)

    print("Saved:", str(csv_name))
    print("Saved:", str(json_name))
    if any(r.get("ai_review") for r in results):
        print("AI review included in JSON under key: ai_review")


if __name__ == "__main__":
    main()
