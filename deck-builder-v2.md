# Deck Builder v2 — Unified Deck Workshop & Curation Plan

> **Visual Walkthrough:** See [docs/videos/deck-hub-vision.mp4](docs/videos/deck-hub-vision.mp4) for the narrated 1080p UI mockup & architecture walkthrough covering all four use cases and the unified navigation model.

---

## 1. Problem Statement & Core Goal

Today, deck inspection, performance stats, building, and Limited deck recommendations are fragmented across **seven overlapping surfaces**:
- Desktop `Tools` menu mixes 15+ settings with 5 separate pages (`Draft deck recommendation…`, `Match History…`, `Decks…`, `Leaderboard & Community…`, `Open mtgacoach.com Profile ↗`).
- Win rates appear in four separate places (`Match History`, `Decks`, Web `Overview & Stats`, Web `My Decks`).
- Two separate deck editors (`DeckEditorDialog` modal vs. Web `Deck Builder`) and two separate deck finders (`DeckBuilderDialog` modal vs. Web `Discover Decks`) behave differently.
- Web-to-Arena deck sync is hidden inside `Leaderboard & Community`.
- Sealed & Draft deckbuilding is buried as a passive read-only preview (`Tools → Draft deck recommendation…`).

**Goal:** Unify all deck workflows into **one clear mental model** across both the Desktop app and `mtgacoach.com`, covering four core player use cases:
1. **Losing streak intervention** — Coach stops (both Auto-queue and manual play) and helps you switch to a better deck in the same format or modify your current deck.
2. **Deck Dashboard & "Show Modifications"** — One place to inspect every deck’s live legality/ban status, win rate, playbook readiness, and Oracle + meta + collection-grounded swaps applied **in place**.
3. **Build Around a Card, Commander, or Combo** — Start from a single newly opened card, any commander, or a 2-card combo and build a complete, format-legal deck directly from your owned collection.
4. **Sealed & Draft Event Builder** — Automatic pool detection with side-by-side color-pair builds powered by 17Lands win rates, Oracle set synergies, and mana-pip fixing math.

---

## 2. Target Information Architecture & Guardrails

### Navigation Model (4 Top-Level Destinations)
Collapse the current `Tools` sprawl into four obvious destinations:
1. **Coach** *(Live HUD)* — In-match advice, Autoplay/Auto-queue controls, losing-streak pause card, and automatic active Sealed/Draft pool prompt.
2. **Decks** *(The Deck Hub — identical structure on Desktop & `mtgacoach.com`)*:
   - **Tab 1: `My Decks`** — Unified dashboard (legality/ban badges, win rate & recent form, playbook status, planned web decks with `Send to Arena`) + unified deck detail view (`Overview & Modifications` | `Cards & Legality` | `How to Pilot`).
   - **Tab 2: `Build a Deck`** — Creation studio with 3 clear starting modes:
     1. **For My Collection & Meta** *(EDHREC collection-built Brawl + meta lists)*
     2. **Build Around a Card / Commander / Combo**
     3. **Sealed & Draft Event Pool**
3. **History** — Match replays, ladder rank progress, and Community Leaderboard.
4. **Settings** — Setup & Repair, bridge/device config, speech & voices, hotkeys, and loss-stop threshold.

### Non-Negotiable Engineering Guardrails
- **Modify in place by default:** Applying Coach modifications updates the existing Arena deck via `update_deck` (zero clone debris; `Duplicate…` remains a separate explicit action).
- **Never auto-spend wildcards:** Wildcard crafting always requires explicit user confirmation with exact rarity breakdown.
- **Deterministic legality & ownership truth:** Never trust LLM output for card legality, color identity, copy limits, or ownership. Validate every generated card against local `card_db` / `MTGADatabase` + `deck_legality.py` + `collection`.
- **Strategic thinking ON:** All deck tuning and deck-creation LLM calls run on `current-strategic` (`call_class="background.deck_study"`, `enable_thinking=True`, `thinking_token_budget=1536`, `max_tokens >= 3500`) per `AGENTS.md`.
- **Named Arena exports everywhere:** All clipboard exports and fallbacks include Arena’s `About\nName <Deck Name>` header.

---

## 3. Phase 0 — Core Engine Foundation *(Completed Locally)*

The core backend, legality engine, losing-streak intervention, EDHREC collection Brawl builder, and in-place Commander editing are already implemented and tested locally:

- **Losing-streak stop & offer (Auto-queue + Manual play):**
  - [src/arenamcp/between_match_coach.py](src/arenamcp/between_match_coach.py) — Format-scoped alternative deck comparison (`format_bucket_for_event`), `trailing_session_losses`, and `build_deck_intervention_payload`.
  - [src/arenamcp/standalone_auto_queue.py](src/arenamcp/standalone_auto_queue.py) & [src/arenamcp/standalone_postmatch.py](src/arenamcp/standalone_postmatch.py) — Emits structured `deck_intervention` for both Auto-queue pauses and manual 3-loss streaks (suppressed in Limited/Draft, Bo3-deduped).
  - [src/arenamcp/desktop/compact_coach.py](src/arenamcp/desktop/compact_coach.py) & [src/arenamcp/desktop/main_window.py](src/arenamcp/desktop/main_window.py) — Inline `FlowLayout` sidebar pause card + non-modal intervention dialog offering **Modify this deck** and **Choose a better deck** (pre-filtered to active format).
- **Deterministic format legality & Competitive Brawl banned-as-commander:**
  - [src/arenamcp/deck_legality.py](src/arenamcp/deck_legality.py), [src/arenamcp/scryfall.py](src/arenamcp/scryfall.py), [src/arenamcp/card_db.py](src/arenamcp/card_db.py) — Enforces Competitive Brawl banned-as-commander (including `Minsc & Boo, Timeless Heroes`), deck size, copy limits, Scryfall legalities, and automatic legal RG/matching commander swaps from the 99.
- **In-place Commander editing & Coach Tune backend:**
  - [src/arenamcp/deck_tuner.py](src/arenamcp/deck_tuner.py), [src/arenamcp/deck_library.py](src/arenamcp/deck_library.py), [src/arenamcp/standalone_decks.py](src/arenamcp/standalone_decks.py), [src/arenamcp/pipe_adapter.py](src/arenamcp/pipe_adapter.py), [src/arenamcp/desktop/coach_session.py](src/arenamcp/desktop/coach_session.py), [src/arenamcp/desktop/deck_editor.py](src/arenamcp/desktop/deck_editor.py), [src/arenamcp/backends/proxy.py](src/arenamcp/backends/proxy.py).
- **EDHREC collection-tailored Brawl builder, named Arena exports, and 4× unlimited-copy pricing:**
  - [src/arenamcp/edhrec.py](src/arenamcp/edhrec.py), [src/arenamcp/deck_candidates.py](src/arenamcp/deck_candidates.py), [src/arenamcp/mtgadb.py](src/arenamcp/mtgadb.py), [src/arenamcp/cloud_sync.py](src/arenamcp/cloud_sync.py), [src/arenamcp/desktop/deck_builder.py](src/arenamcp/desktop/deck_builder.py), [website/profiles.py](website/profiles.py).
- **Regression suites:** `tests/test_deck_curation_and_intervention.py`, `tests/test_edhrec_brawl_builder.py`, `tests/test_deck_builder.py`, `tests/test_between_match_coach.py`.

---

## 4. Phase 1 — Unified Navigation & "My Decks" Dashboard (Desktop + Web)

**Objective:** Eliminate the 7-screen maze and deliver **Use Case 2** ("inspect all my decks in one dashboard + click Show Modifications") with consistent UX on both Desktop and `mtgacoach.com`.

### Deliverables

1. **Server-Synced Format Banlist Feed (Zero-Release B&R Updates)**
   - Serve canonical Arena banlists (including Competitive Brawl `banned_as_commander` and `banned`, plus casual Brawl/Standard/Historic/Alchemy/Pioneer/Timeless deltas) from `mtgacoach.com` (`/v1/meta/banlists`), cached locally by `deck_legality.py` with the built-in snapshot as offline fallback.
   - Surface a one-line **Banlist Alert banner** at the top of `My Decks` whenever any owned deck is affected by a ban or rotation.

2. **Desktop Navigation Cleanup (`main_window.py`, `compact_coach.py`)**
   - Add a clean 4-destination switcher (`Coach` · `Decks` · `History` · `Settings`) and trim redundant page entries from the `Tools` dropdown (keeping `Tools` strictly for utilities/actions/diagnostics).
   - Move pending web-deck sync (`Send to Arena`) out of `LeaderboardTab` into `DecksTab` (`My Decks`) so planned web decks and Arena decks live in one unified list.

3. **Unified Desktop `Decks` Workspace (`decks_tab.py`, `deck_editor.py`, `deck_card_study.py`)**
   - Upgrade `DecksTab` to a two-tab container (`My Decks` | `Build a Deck`) instead of popping disconnected modal windows:
     - **`My Decks` table columns:** `Deck` · `Format` · `Legality & Health` (live pill: `Legal`, `Banned Commander`, `Illegal (N)`, `Missing N`) · `Win Rate & Form` (`W-L` + last-5 dots) · `Playbook` · primary `Show Modifications` action.
     - **Embedded Deck Detail Workspace** (replaces juggling `DeckEditorDialog`, `DeckCardStudyDialog`, and raw prose label):
       - **Overview & Modifications:** Win rate, matchup splits, legality issues, conversational goal box, Oracle + meta + loss-history diagnosis, checkable modification cards (`Required`, `Owned · 0 WC`, `Optional WC`), and **Apply Changes to Arena (In Place)**.
       - **Cards & Legality:** Grouped card list (Commander, Companion, Main, Sideboard) with live legality & owned counts and manual +/- edits.
       - **How to Pilot:** Unifies existing `Deck Strategy` playbook and `Card Study` under one clear piloting label.

4. **`mtgacoach.com` Deck Dashboard & "Show Modifications" API (`website/profiles.py`, `website/templates/profile.html`, `website/templates/deck_detail.html`)**
   - Add live legality badges (`check_deck_legality`) and banlist alert banner to `#decks` (`My Decks`).
   - Add `POST /v1/decks/{deck_id}/modifications` (authenticated, rate-limited, backed by `deck_tuner.tune_deck()` + synced collection/wildcards + player match history + `current-strategic` LLM).
   - Render the exact same checkable modification cards on `mtgacoach.com`, with **Save & Queue for Arena** syncing the modified deck cleanly back to the desktop bridge **in place** (updating the existing `arena_deck_id` instead of creating a duplicate clone).
   - Collapse `mtgacoach.com/profile` tabs from 5 overlapping views to match the unified model (`My Decks`, `Build a Deck`, `History & Stats`, `Leaderboard`).

### Acceptance Criteria & Tests
- Opening `Decks` on Desktop or `mtgacoach.com` immediately highlights `Minsc & Boo, Timeless Heroes` as `Banned Commander` in Competitive Brawl without opening Arena.
- Clicking **Show Modifications** on either Desktop or Web returns verified swaps grounded in Oracle text, meta, and recent losses, and applying updates the existing Arena deck in place.
- Pending web decks appear directly in `My Decks` (not only inside `Leaderboard`).
- Focused tests: `tests/test_decks_tab.py`, `tests/test_desktop_deck_editor.py`, `tests/test_main_window.py`, plus new web API tests for `/v1/meta/banlists` and `/v1/decks/{deck_id}/modifications`.

---

## 5. Phase 2 — "Build Around a Card, Commander, or Combo" (Use Case 3)

**Objective:** Let a player type any card they just opened, any commander, or a 2-card combo—without external netdecks—and generate a complete, format-legal deck tailored to their owned cards and wildcard budget.

### Deliverables

1. **Unified `Build a Deck` Studio (Desktop & `mtgacoach.com`)**
   - Replace the separate `DeckBuilderDialog` modal and Web `Discover Decks` / `Deck Builder` tabs with one `Build a Deck` tab containing three mode pills:
     - **For My Collection & Meta** *(existing EDHREC Brawl + sourced meta decks)*
     - **Build Around a Card / Combo** *(new)*
     - **Sealed & Draft Event Pool** *(Phase 3)*

2. **Collection-First Synergy Builder Engine (`src/arenamcp/deck_brewery.py`)**
   - **Input:** `seed_cards: list[str]` (1–3 cards: commander, build-around mythic, or 2-card combo), `format_name`, `wildcard_budget` (`owned_only` | `within_balance` | `unlimited`), optional `archetype_hint`, `collection`, `wildcards`.
   - **Commander Path (Brawl / Competitive Brawl / Standard Brawl):**
     - Queries `EDHRECClient.get_commander_page(commander_slug(seed))` for *any* searched commander (not restricted to top 100).
     - Enforces Competitive Brawl banned-as-commander and color identity rules; filters strictly to collectible Arena cards.
     - Assembles owned cards first via `assemble_brawl_deck_from_edhrec`, then optionally runs a `current-strategic` refinement pass to fill gaps from the player’s owned collection when EDHREC data is sparse (e.g., brand-new Arena sets or Alchemy commanders).
   - **Non-Commander / 60-Card / 2-Card Combo Path:**
     - **Mechanical Tag & Synergy Retrieval:** Extracts mechanics/themes from the seed cards’ Oracle text and `card_facts` (e.g., *landfall*, *+1/+1 counters*, *sacrifice*, *lifegain*, *artifacts*, *enchantments*, *graveyard*, *spellslinger*, *tribal subtypes*), then scores and retrieves the top ~150 format-legal **owned** cards (synergy enablers, payoffs, ramp, removal, dual lands).
     - **Meta Shell Prior:** Checks synced meta archetypes playing the seed card(s) to seed curve & land-count targets.
     - **Strategic Assembly + Deterministic Verification:** Calls `current-strategic` (`background.deck_study`, thinking ON) to select the exact 60-card (or 100-card) list and write a concise "How It Wins" summary, then runs deterministic repair/verification (exact deck size, copy limits, format legality, color identity, ownership/wildcard cap).

3. **Netdeck "Adapt to My Collection (0 WC)" Action**
   - On any meta list in **For My Collection & Meta** that exceeds the player’s wildcard balance, add an **Adapt to My Collection** button that invokes `deck_tuner` to replace unowned slots with owned same-role cards in the same colors/format.

4. **Shared Finish Bar**
   - Shows generated deck name, mana curve chart, role breakdown (Ramp / Threats / Interaction / Lands), live legality pill, exact wildcard delta, and 1-click **Create Deck in Arena** or **Copy Named Import (`About / Name`)**.

### Acceptance Criteria & Tests
- Seeding `Bristly Bill, Spine Sower` (or any owned non-banned Arena commander) produces a 100% legal 100-card Competitive Brawl deck using owned cards first with `0` unverified/hallucinated cards.
- Seeding a banned commander in Competitive Brawl immediately warns and offers casual Brawl or legal commander alternatives.
- Seeding a 2-card Standard combo builds a legal 60-card deck respecting 4-of limits and owned card counts.
- Focused tests: `tests/test_deck_brewery.py` (offline mocked EDHREC + mocked `current-strategic` + negative legality/ownership/hallucination tests).

---

## 6. Phase 3 — Interactive Sealed & Draft Event Deck Builder (Use Case 4)

**Objective:** Bring our existing Limited engine (`sealed_eval.py`, `limited_deck.py`, `draft_deck_plan.py`, `limited_preview.py`) out of the hidden `Tools` menu into a first-class, interactive 40-card event builder.

### Deliverables

1. **Automatic Pool Detection & Sidebar Prompt**
   - When Arena enters a Sealed deckbuilding screen or completes a Draft (detected via `Player.log` / bridge), Compact Coach displays a non-intrusive card: **"Limited pool detected (N cards) — Open 40-Card Builder"**.
   - Clicking opens **Decks → Build a Deck → Sealed & Draft Event Pool** pre-loaded with the active pool.

2. **Side-by-Side Color Pair & Splash Comparison (`src/arenamcp/limited_builder_view.py`)**
   - Surfaces the top 2–3 builds from `sealed_eval.py` / `limited_deck.py` side by side:
     - **Recommended 2-color build** (e.g., `GB Midrange`) vs. **Runner-Up color pair** vs. **Splash option** (e.g., `GB + r`).
     - Displays **17Lands GIH Win Rate** average (when available for the set), creature/removal counts, **Oracle set-synergy pairs**, and **mana-pip fixing math** (`9 Forest / 8 Swamp` vs. why a double-pip splash was cut).

3. **Interactive Swaps & Direct Arena Apply**
   - Clicking any card moves it between the 23 playables and sideboard pool, updating the live mana curve, average MV, color pip ratios, and recommended basic land split immediately.
   - Provides **Apply 40-Card Build in Arena** (via bridge where supported) and a crisp **Cut / Add Checklist** fallback for manual clicks in Arena’s event deckbuilder.

### Acceptance Criteria & Tests
- Entering a Sealed pool or finishing a Draft triggers the Compact Coach prompt and populates the builder automatically without manual export.
- Swapping cards interactively recalculates land counts and mana-pip targets cleanly without dropping below 40 cards.
- Focused tests: `tests/test_limited_builder_ui.py` alongside existing `tests/test_sealed_deck.py`, `tests/test_limited_deck.py`, and `tests/test_event_deck_builder.py`.

---

## 7. Phase 4 — Closed-Loop Curation & Version Tracking

**Objective:** Make deck curation compound win rate over time.

### Deliverables
1. **Per-Revision Win Rate Tracking (`deck_identity` lineage):** Link pre-edit and post-edit `deck_identity` hashes when applying Coach modifications in place so `My Decks` shows version progression (e.g., `Before tuning: 38% (5W-8L) → After tuning: 58% (11W-8L)`).
2. **Automatic Playbook Refresh on Edit:** Saving an in-place deck modification immediately invalidates the old playbook cache and queues a background `Deck Strategy` rebuild so the in-game coach knows your new commander and cards before the next match.
3. **Arena Deck-Screen Context Companion:** When Arena is open to a specific deck in its Deck Editor, surface a subtle Compact Coach chip (`Viewing Minsc & Boo · Illegal in Competitive Brawl — [Show Modifications]`).

---

## 8. Execution Summary

| Phase | Core Use Case | Primary Surfaces | Status |
|---|---|---|---|
| **Phase 0** | Use Case 1 (Losing streak stop, Comp Brawl legality, in-place tune, EDHREC Brawl, named imports) | Desktop + Backend | **Complete locally** |
| **Phase 1** | Use Case 2 (Unified 4-destination nav, `My Decks` dashboard, `Show Modifications`, server banlists, web sync consolidation) | Desktop + `mtgacoach.com` | Next |
| **Phase 2** | Use Case 3 (`Build Around a Card / Commander / Combo`, netdeck collection adaptation) | Desktop + `mtgacoach.com` | Planned |
| **Phase 3** | Use Case 4 (Automatic Sealed & Draft 40-card builder with top color-pair comparison) | Desktop HUD + `Decks` | Planned |
| **Phase 4** | Closed-loop revision win-rate tracking & auto-playbook refresh | Desktop + `mtgacoach.com` | Planned |
