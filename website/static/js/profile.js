/* mtgacoach.com profile, deck builder, discover, and leaderboard client */
(function () {
    "use strict";

    var root = document.getElementById("profile-app");
    if (!root) return;

    var PAGE = root.dataset.page || "profile";
    var CSRF = root.dataset.csrf || "";
    var toastEl = document.getElementById("toast-region");

    function showToast(msg, isError) {
        if (!toastEl) return;
        toastEl.textContent = msg || "";
        toastEl.classList.toggle("is-error", Boolean(isError));
    }

    function api(url, opts) {
        var options = opts || {};
        var headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
        if (CSRF && options.method && options.method !== "GET") {
            headers["X-CSRF-Token"] = CSRF;
        }
        return fetch(url, Object.assign({ credentials: "same-origin" }, options, { headers: headers })).then(function (r) {
            return r.json().catch(function () { return {}; }).then(function (data) {
                if (!r.ok) {
                    throw new Error(data.detail || data.message || ("Request failed (" + r.status + ")"));
                }
                return data;
            });
        });
    }

    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function clear(node) {
        while (node && node.firstChild) node.removeChild(node.firstChild);
    }

    function fmtPct(val) {
        if (val === null || val === undefined) return "—";
        return Math.round(Number(val) * 1000) / 10 + "%";
    }

    function fmtCraftBadge(cinfo) {
        if (!cinfo || !cinfo.has_collection) return "Sync collection for cost";
        if (cinfo.owned) return "Owned (0 WCs)";
        var s = cinfo.spend || {};
        var costText = [
            s.mythic ? s.mythic + "M" : "",
            s.rare ? s.rare + "R" : "",
            s.uncommon ? s.uncommon + "U" : "",
            s.common ? s.common + "C" : "",
        ].filter(Boolean).join(" ");
        if (cinfo.affordable) return "Buildable (" + (costText || "0 WCs") + ")";
        if (cinfo.unknown && cinfo.unknown.length) return "Unknown rarity (" + cinfo.unknown.length + ")";
        return "Need " + cinfo.extra_wildcards_needed + " more WC (" + costText + ")";
    }

    function legalityToneClass(legality) {
        if (!legality) return "warn";
        if (legality.tone === "good") return "good";
        if (legality.tone === "bad") return "bad";
        return "warn";
    }

    function fmtWildcardDelta(delta) {
        if (!delta || !delta.total) return "0 wildcards needed";
        var parts = [];
        if (delta.mythic) parts.push(delta.mythic + "M");
        if (delta.rare) parts.push(delta.rare + "R");
        if (delta.uncommon) parts.push(delta.uncommon + "U");
        if (delta.common) parts.push(delta.common + "C");
        return parts.join(" · ") || (delta.total + " WC");
    }

    function buildNamedExportText(deckName, piles) {
        var cleanName = " ".concat(deckName || "Deck").trim().replace(/\s+/g, " ").slice(0, 80) || "Deck";
        var blocks = ["About\nName " + cleanName];
        [["Commander", "commander"], ["Companion", "companion"], ["Deck", "main"], ["Sideboard", "sideboard"]].forEach(function (pair) {
            var arr = (piles && piles[pair[1]]) || [];
            var lines = arr
                .filter(function (c) { return c && Number(c.count) > 0 && c.name; })
                .map(function (c) { return Number(c.count) + " " + c.name; });
            if (lines.length) blocks.push(pair[0] + "\n" + lines.join("\n"));
        });
        return blocks.join("\n\n");
    }

    function copyTextToClipboard(text, okMessage) {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            return navigator.clipboard.writeText(text).then(function () {
                showToast(okMessage);
            }).catch(function () {
                openExportDialog("Deck", text);
            });
        }
        openExportDialog("Deck", text);
        return Promise.resolve();
    }

    // ---- Accessible Tabs & Builder Modes ---------------------------------
    var tabs = Array.prototype.slice.call(root.querySelectorAll('[role="tab"]'));
    var panels = Array.prototype.slice.call(root.querySelectorAll('[role="tabpanel"]'));
    var builderModeBtns = Array.prototype.slice.call(root.querySelectorAll("[data-builder-mode]"));
    var currentBuilderMode = "meta";

    function activateBuilderMode(modeName) {
        if (!builderModeBtns.length) return;
        var chosenMode = ["meta", "brew", "manual"].indexOf(modeName) >= 0 ? modeName : "meta";
        currentBuilderMode = chosenMode;
        builderModeBtns.forEach(function (btn) {
            btn.setAttribute("aria-pressed", btn.dataset.builderMode === chosenMode ? "true" : "false");
        });
        ["meta", "brew", "manual"].forEach(function (m) {
            var pane = document.getElementById("builder-mode-" + m);
            if (pane) pane.hidden = m !== chosenMode;
        });
        if (chosenMode === "meta") loadDiscover();
    }

    builderModeBtns.forEach(function (btn) {
        btn.addEventListener("click", function () {
            activateBuilderMode(btn.dataset.builderMode);
        });
    });

    function activateTab(tabName) {
        if (!tabs.length) return;
        var requested = tabName;
        var resolved = requested === "discover" ? "builder" : requested;
        var chosen = tabs.find(function (t) { return t.dataset.tab === resolved; }) || tabs[0];
        tabs.forEach(function (tab) {
            var active = tab === chosen;
            tab.setAttribute("aria-selected", active ? "true" : "false");
            if (active) tab.setAttribute("focusgroupstart", "");
            else tab.removeAttribute("focusgroupstart");
        });
        panels.forEach(function (panel) {
            var isTarget = panel.id === "panel-" + chosen.dataset.tab;
            if (isTarget) {
                panel.removeAttribute("hidden");
                panel.setAttribute("tabindex", "0");
            } else {
                panel.setAttribute("hidden", "until-found");
                panel.removeAttribute("tabindex");
            }
        });
        if (requested === "discover") {
            activateBuilderMode("meta");
        } else if (chosen.dataset.tab === "builder" && currentBuilderMode === "meta") {
            loadDiscover();
        }
        if (chosen.dataset.tab === "leaderboard") loadLeaderboard();
        if (chosen.dataset.tab === "decks") loadProfile();
    }

    tabs.forEach(function (tab, idx) {
        tab.addEventListener("click", function () {
            activateTab(tab.dataset.tab);
            tab.scrollIntoView({ block: "nearest", inline: "nearest" });
        });
        tab.addEventListener("keydown", function (e) {
            if (e.key === "ArrowRight") {
                e.preventDefault();
                var next = tabs[(idx + 1) % tabs.length];
                next.focus();
                activateTab(next.dataset.tab);
            } else if (e.key === "ArrowLeft") {
                e.preventDefault();
                var prev = tabs[(idx - 1 + tabs.length) % tabs.length];
                prev.focus();
                activateTab(prev.dataset.tab);
            }
        });
    });

    panels.forEach(function (panel) {
        panel.addEventListener("beforematch", function () {
            activateTab(panel.id.replace(/^panel-/, ""));
        });
    });

    // ---- Export & Delete Dialogs -----------------------------------------
    var exportDialog = document.getElementById("export-dialog");
    var exportText = document.getElementById("export-dialog-text");
    var exportCopyBtn = document.getElementById("export-copy-btn");
    if (exportCopyBtn && exportText) {
        exportCopyBtn.addEventListener("click", function () {
            navigator.clipboard.writeText(exportText.value).then(function () {
                showToast("Copied Arena deck export to clipboard.");
            });
        });
    }
    function openExportDialog(name, text) {
        if (!exportDialog || !exportText) return;
        document.getElementById("export-dialog-title").textContent = "Arena Export — " + name;
        exportText.value = text || "";
        exportDialog.showModal();
    }

    var deleteDialog = document.getElementById("confirm-delete-dialog");
    var pendingDeleteId = null;
    if (deleteDialog) {
        deleteDialog.addEventListener("close", function () {
            var val = deleteDialog.returnValue;
            deleteDialog.returnValue = "";
            if (val === "delete" && pendingDeleteId) {
                var targetId = pendingDeleteId;
                pendingDeleteId = null;
                api("/v1/decks/" + encodeURIComponent(targetId), { method: "DELETE" })
                    .then(function () {
                        showToast("Deck deleted.");
                        loadProfile();
                    })
                    .catch(function (err) { showToast(err.message, true); });
            } else {
                pendingDeleteId = null;
            }
        });
    }

    // ---- Profile State & Overview ----------------------------------------
    var profileState = { profile: null, decks: [], deck_counts: null, banlist_alerts: [] };
    var profileModsCtrl = null;
    var activeDeckFilter = "active";
    var deckSearchQuery = "";

    function renderBanlistBanner(alerts) {
        var banner = document.getElementById("banlist-alert-banner");
        var textEl = document.getElementById("banlist-alert-text");
        var jumpBtn = document.getElementById("banlist-jump-btn");
        if (!banner || !textEl || !jumpBtn) return;
        if (!alerts || !alerts.length) {
            banner.hidden = true;
            textEl.textContent = "";
            jumpBtn.dataset.deckId = "";
            return;
        }
        var first = alerts[0];
        var extra = alerts.length > 1 ? " (+" + (alerts.length - 1) + " more)" : "";
        textEl.textContent = "Banlist Alert (" + alerts.length + "): " + (first.message || first.deck_name || "Illegal deck") + extra;
        jumpBtn.dataset.deckId = first.deck_id || "";
        banner.hidden = false;
    }

    var banlistJumpBtn = document.getElementById("banlist-jump-btn");
    if (banlistJumpBtn) {
        banlistJumpBtn.addEventListener("click", function () {
            var targetId = banlistJumpBtn.dataset.deckId;
            var deckObj = (profileState.decks || []).find(function (d) { return d.id === targetId; }) || (profileState.decks || [])[0];
            if (deckObj && profileModsCtrl) {
                profileModsCtrl.openForDeck(deckObj, true);
            }
        });
    }

    function setupModificationsController(cfg) {
        var panel = document.getElementById(cfg.panelId);
        if (!panel) return null;
        var deckNameEl = document.getElementById(cfg.deckNameId);
        var legalityPillEl = document.getElementById(cfg.legalityPillId);
        var progressionEl = cfg.progressionId ? document.getElementById(cfg.progressionId) : null;
        var goalInput = document.getElementById(cfg.goalId);
        var ownedOnlyCheck = document.getElementById(cfg.ownedOnlyId);
        var runBtn = document.getElementById(cfg.runBtnId);
        var editManualBtn = cfg.editManualBtnId ? document.getElementById(cfg.editManualBtnId) : null;
        var closeBtn = cfg.closeBtnId ? document.getElementById(cfg.closeBtnId) : null;
        var warningEl = document.getElementById(cfg.warningId);
        var diagnosisEl = document.getElementById(cfg.diagnosisId);
        var listEl = document.getElementById(cfg.listId);
        var wcSummaryEl = document.getElementById(cfg.wcSummaryId);
        var wcConfirmRow = document.getElementById(cfg.wcConfirmRowId);
        var wcConfirmCheck = document.getElementById(cfg.wcConfirmId);
        var wcConfirmLabel = document.getElementById(cfg.wcConfirmLabelId);
        var applyBtn = document.getElementById(cfg.applyBtnId);

        var state = {
            deckId: cfg.initialDeckId || "",
            deckFormat: cfg.initialFormat || "",
            deckObj: null,
            changes: [],
            rowCheckboxes: [],
        };

        function updateLegalityPill(legality) {
            if (!legalityPillEl) return;
            var leg = legality || { pill_label: "Legal", tone: "good" };
            legalityPillEl.className = "legality-pill " + legalityToneClass(leg);
            legalityPillEl.textContent = leg.pill_label || "Legal";
        }

        function computeCheckedWc() {
            var counts = { common: 0, uncommon: 0, rare: 0, mythic: 0, total: 0 };
            state.changes.forEach(function (ch, idx) {
                var cb = state.rowCheckboxes[idx];
                if (!cb || !cb.checked) return;
                var cost = Number(ch.wildcard_cost || 0);
                if (cost > 0) {
                    var rar = String(ch.rarity || "common").toLowerCase();
                    if (counts[rar] === undefined) rar = "common";
                    counts[rar] += cost;
                    counts.total += cost;
                }
            });
            return counts;
        }

        function refreshWcSummary() {
            var counts = computeCheckedWc();
            if (wcSummaryEl) {
                wcSummaryEl.textContent = fmtWildcardDelta(counts);
            }
            if (wcConfirmRow && wcConfirmCheck) {
                if (counts.total > 0) {
                    wcConfirmRow.hidden = false;
                    if (wcConfirmLabel) {
                        wcConfirmLabel.textContent = "Confirm spending " + fmtWildcardDelta(counts) + " (explicit confirmation required)";
                    }
                } else {
                    wcConfirmRow.hidden = true;
                    wcConfirmCheck.checked = false;
                }
            }
        }

        function renderChanges(changes) {
            state.changes = changes || [];
            state.rowCheckboxes = [];
            if (!listEl) return;
            clear(listEl);
            if (!state.changes.length) {
                var emptyLi = el("li", "muted small", "No modifications suggested right now.");
                listEl.appendChild(emptyLi);
                refreshWcSummary();
                return;
            }
            state.changes.forEach(function (ch, idx) {
                var li = el("li", "mod-card");
                var cb = document.createElement("input");
                cb.type = "checkbox";
                cb.id = cfg.listId + "-item-" + idx;
                cb.checked = Boolean(ch.default_checked);
                cb.addEventListener("change", function () {
                    if (cb.checked && ch.kind === "swap_commander") {
                        state.changes.forEach(function (otherCh, otherIdx) {
                            if (otherIdx !== idx && otherCh.kind === "swap_commander" && state.rowCheckboxes[otherIdx]) {
                                state.rowCheckboxes[otherIdx].checked = false;
                            }
                        });
                    }
                    refreshWcSummary();
                });
                state.rowCheckboxes.push(cb);

                var body = el("div", "mod-card-body");
                var head = el("div", "mod-card-head");
                var titleText = "";
                if (ch.kind === "swap_commander") {
                    titleText = "Swap Commander: " + (ch.cut_card || "") + " → " + (ch.add_card || "");
                } else if (ch.kind === "swap") {
                    titleText = "Swap (" + (ch.count || 1) + "x): -" + (ch.cut_card || "") + " / +" + (ch.add_card || "");
                } else if (ch.kind === "cut") {
                    titleText = "Cut " + (ch.count || 1) + "x " + (ch.cut_card || "") + (ch.pile && ch.pile !== "main" ? " [" + ch.pile + "]" : "");
                } else {
                    titleText = "Add " + (ch.count || 1) + "x " + (ch.add_card || "") + (ch.pile && ch.pile !== "main" ? " [" + ch.pile + "]" : "");
                }
                var labelEl = el("label", "", titleText);
                labelEl.setAttribute("for", cb.id);
                head.appendChild(labelEl);

                if (ch.category === "required") {
                    head.appendChild(el("span", "mod-badge required", "Required"));
                } else if (!ch.wildcard_cost) {
                    head.appendChild(el("span", "mod-badge owned", "Owned · 0 WC"));
                } else {
                    head.appendChild(
                        el("span", "mod-badge wc", "Optional WC · " + ch.wildcard_cost + (ch.rarity ? " " + ch.rarity : ""))
                    );
                }

                body.appendChild(head);
                if (ch.reason) {
                    body.appendChild(el("p", "muted small", ch.reason));
                }
                li.append(cb, body);
                listEl.appendChild(li);
            });
            refreshWcSummary();
        }

        function runReview() {
            if (!state.deckId) return;
            if (runBtn) {
                runBtn.disabled = true;
                runBtn.textContent = "Reviewing…";
            }
            if (warningEl) warningEl.hidden = true;
            if (diagnosisEl) diagnosisEl.hidden = true;

            api("/v1/decks/" + encodeURIComponent(state.deckId) + "/modifications", {
                method: "POST",
                body: JSON.stringify({
                    goal: goalInput ? goalInput.value.trim() : "",
                    owned_only: ownedOnlyCheck ? Boolean(ownedOnlyCheck.checked) : true,
                    format: state.deckFormat || "",
                }),
            })
                .then(function (res) {
                    updateLegalityPill(res.legality);
                    if (warningEl) {
                        if (res.warning) {
                            warningEl.textContent = res.warning;
                            warningEl.hidden = false;
                        } else {
                            warningEl.hidden = true;
                        }
                    }
                    if (diagnosisEl) {
                        if (res.diagnosis) {
                            diagnosisEl.textContent = res.diagnosis;
                            diagnosisEl.hidden = false;
                        } else {
                            diagnosisEl.hidden = true;
                        }
                    }
                    renderChanges(res.changes || []);
                })
                .catch(function (err) {
                    showToast(err.message, true);
                })
                .finally(function () {
                    if (runBtn) {
                        runBtn.disabled = false;
                        runBtn.textContent = "Run Coach Review";
                    }
                });
        }

        if (runBtn) runBtn.addEventListener("click", runReview);
        if (editManualBtn) {
            editManualBtn.addEventListener("click", function () {
                if (typeof cfg.onEditManual === "function" && state.deckObj) {
                    panel.hidden = true;
                    cfg.onEditManual(state.deckObj);
                }
            });
        }
        if (closeBtn) {
            closeBtn.addEventListener("click", function () {
                panel.hidden = true;
            });
        }
        if (applyBtn) {
            applyBtn.addEventListener("click", function () {
                if (!state.deckId) return;
                var selected = [];
                state.changes.forEach(function (ch, idx) {
                    var cb = state.rowCheckboxes[idx];
                    if (cb && cb.checked) {
                        selected.push({
                            kind: ch.kind,
                            pile: ch.pile,
                            cut_card: ch.cut_card || "",
                            add_card: ch.add_card || "",
                            count: Number(ch.count || 1),
                            checked: true,
                        });
                    }
                });
                if (!selected.length) {
                    showToast("Select at least one modification to apply.", true);
                    return;
                }
                var wcCounts = computeCheckedWc();
                if (wcCounts.total > 0 && wcConfirmCheck && !wcConfirmCheck.checked) {
                    showToast("Check the wildcard confirmation box before applying optional wildcard changes.", true);
                    wcConfirmCheck.focus();
                    return;
                }
                applyBtn.disabled = true;
                api("/v1/decks/" + encodeURIComponent(state.deckId) + "/modifications/apply", {
                    method: "POST",
                    body: JSON.stringify({
                        changes: selected,
                        queue_for_arena: true,
                        confirm_wildcards: Boolean(wcConfirmCheck && wcConfirmCheck.checked),
                    }),
                })
                    .then(function (res) {
                        showToast("Saved changes in place & queued '" + ((res.deck && res.deck.name) || "deck") + "' for Arena!");
                        if (res.deck) {
                            state.deckObj = res.deck;
                            updateLegalityPill(res.deck.legality);
                            if (progressionEl && res.deck.revision_progression && res.deck.revision_progression.has_progression) {
                                progressionEl.textContent = "Revision Progression: " + res.deck.revision_progression.summary_text;
                                progressionEl.hidden = false;
                            }
                        }
                        if (cfg.onApplied) cfg.onApplied(res);
                    })
                    .catch(function (err) {
                        showToast(err.message, true);
                    })
                    .finally(function () {
                        applyBtn.disabled = false;
                    });
            });
        }

        return {
            openForDeck: function (deckObj, autoRun) {
                state.deckId = deckObj.id;
                state.deckFormat = deckObj.format || "";
                state.deckObj = deckObj;
                if (editManualBtn) editManualBtn.hidden = false;
                if (deckNameEl) deckNameEl.textContent = "Modify — " + (deckObj.name || "Deck");
                updateLegalityPill(deckObj.legality);
                if (progressionEl) {
                    if (deckObj.revision_progression && deckObj.revision_progression.has_progression) {
                        progressionEl.textContent = "Revision Progression: " + deckObj.revision_progression.summary_text;
                        progressionEl.hidden = false;
                    } else {
                        progressionEl.hidden = true;
                    }
                }
                if (warningEl) warningEl.hidden = true;
                if (diagnosisEl) diagnosisEl.hidden = true;
                if (listEl) clear(listEl);
                if (wcConfirmCheck) wcConfirmCheck.checked = false;
                if (wcConfirmRow) wcConfirmRow.hidden = true;
                if (wcSummaryEl) wcSummaryEl.textContent = "0 wildcards needed";
                panel.hidden = false;
                panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
                if (autoRun) runReview();
            },
            runReview: runReview,
        };
    }

    profileModsCtrl = setupModificationsController({
        panelId: "modifications-panel",
        deckNameId: "mod-deck-name",
        legalityPillId: "mod-legality-pill",
        progressionId: "mod-progression",
        goalId: "mod-goal",
        ownedOnlyId: "mod-owned-only",
        runBtnId: "mod-run-btn",
        editManualBtnId: "mod-edit-manual-btn",
        closeBtnId: "mod-close-btn",
        warningId: "mod-warning",
        diagnosisId: "mod-diagnosis",
        listId: "mod-list",
        wcSummaryId: "mod-wc-summary",
        wcConfirmRowId: "mod-wc-confirm-row",
        wcConfirmId: "mod-wc-confirm",
        wcConfirmLabelId: "mod-wc-confirm-label",
        applyBtnId: "mod-apply-btn",
        onEditManual: function (deckObj) {
            loadDeckIntoBuilder(deckObj);
            activateTab("builder");
            activateBuilderMode("manual");
        },
        onApplied: function () {
            loadProfile();
        },
    });

    function refreshProfileHero(data) {
        if (!data) return;
        var prof = data.profile || null;
        var sub = document.getElementById("profile-subtitle");
        if (sub && prof) {
            clear(sub);
            sub.appendChild(document.createTextNode("Constructed: "));
            sub.appendChild(el("strong", "", prof.constructed_rank || "Unranked"));
            sub.appendChild(document.createTextNode(" · Limited: "));
            sub.appendChild(el("strong", "", prof.limited_rank || "Unranked"));
            sub.appendChild(document.createTextNode(" · Synced cards: "));
            sub.appendChild(el("strong", "", String(prof.collection_card_count || 0)));
        }
        var wc = prof && prof.wildcards;
        if (wc) {
            ["common", "uncommon", "rare", "mythic"].forEach(function (rar) {
                var strong = root.querySelector(".wc-pill." + rar + " strong");
                if (strong) strong.textContent = String(wc[rar] || 0);
            });
        }
        var accts = data.linked_accounts;
        var acctBar = document.getElementById("acct-switcher-bar");
        if (acctBar && Array.isArray(accts)) {
            var byOwner = {};
            accts.forEach(function (a) { if (a && a.owner) byOwner[a.owner] = a; });
            acctBar.querySelectorAll(".js-switch-account").forEach(function (btn) {
                var a = byOwner[btn.dataset.owner || ""];
                if (!a) return;
                btn.classList.toggle("is-active", Boolean(a.is_active));
                btn.setAttribute("aria-pressed", a.is_active ? "true" : "false");
                var rankSpan = btn.querySelector(".acct-rank");
                if (a.constructed_rank && a.constructed_rank !== "Unranked") {
                    if (!rankSpan) {
                        rankSpan = el("span", "acct-rank", a.constructed_rank);
                        btn.appendChild(rankSpan);
                    } else {
                        rankSpan.textContent = a.constructed_rank;
                    }
                } else if (rankSpan) {
                    rankSpan.remove();
                }
            });
        }
    }

    var deckFilterBtns = Array.prototype.slice.call(root.querySelectorAll("[data-deck-filter]"));
    var myDecksSearchInput = document.getElementById("my-decks-search");

    function closeAllRowMenus(exceptMenu) {
        root.querySelectorAll("details.row-menu[open]").forEach(function (menu) {
            if (!exceptMenu || menu !== exceptMenu) menu.open = false;
        });
    }

    document.addEventListener("click", function (e) {
        if (!e.target || !e.target.closest || !e.target.closest("details.row-menu")) {
            closeAllRowMenus(null);
        }
    });

    document.addEventListener("keydown", function (e) {
        if (e.key !== "Escape") return;
        var openMenu = root.querySelector("details.row-menu[open]");
        if (!openMenu) return;
        openMenu.open = false;
        var summaryEl = openMenu.querySelector("summary");
        if (summaryEl) summaryEl.focus();
    });

    function computeDeckBucketCounts(decks) {
        var c = { active: 0, unplayed_arena: 0, archived: 0, all: decks.length };
        decks.forEach(function (d) {
            var b = d.deck_bucket || "active";
            if (b === "active") c.active += 1;
            else if (b === "unplayed_arena") c.unplayed_arena += 1;
            else c.archived += 1;
        });
        return c;
    }

    function renderMyDecksTable() {
        var decksBody = document.getElementById("my-decks-body");
        if (!decksBody) return;
        clear(decksBody);
        var allDecks = profileState.decks || [];
        var counts = computeDeckBucketCounts(allDecks);

        if (activeDeckFilter === "unplayed_arena" && counts.unplayed_arena === 0) {
            activeDeckFilter = counts.active > 0 ? "active" : "all";
        } else if (activeDeckFilter === "archived" && counts.archived === 0) {
            activeDeckFilter = counts.active > 0 ? "active" : "all";
        }

        var effectiveFilter = activeDeckFilter;
        if (effectiveFilter === "active" && counts.active === 0) {
            if (counts.unplayed_arena > 0) effectiveFilter = "unplayed_arena";
            else if (counts.archived > 0) effectiveFilter = "archived";
        }

        var setBadge = function (id, val) {
            var node = document.getElementById(id);
            if (node) node.textContent = String(val);
        };
        setBadge("deck-count-active", counts.active);
        setBadge("deck-count-unplayed", counts.unplayed_arena);
        setBadge("deck-count-archived", counts.archived);
        setBadge("deck-count-all", counts.all);

        deckFilterBtns.forEach(function (btn) {
            var key = btn.dataset.deckFilter;
            if (key === "unplayed_arena") btn.hidden = counts.unplayed_arena === 0;
            if (key === "archived") btn.hidden = counts.archived === 0;
            btn.setAttribute("aria-pressed", key === effectiveFilter ? "true" : "false");
        });

        var q = (deckSearchQuery || "").trim().toLowerCase();
        var visibleDecks = allDecks.filter(function (d) {
            var b = d.deck_bucket || "active";
            if (effectiveFilter === "active" && b !== "active") return false;
            if (effectiveFilter === "unplayed_arena" && b !== "unplayed_arena") return false;
            if (effectiveFilter === "archived" && b !== "limited" && b !== "archived") return false;
            if (q) {
                var hay = ((d.name || "") + " " + (d.canonical_name || "") + " " + (d.format || "") + " " + (d.archetype || "")).toLowerCase();
                if (hay.indexOf(q) < 0) return false;
            }
            return true;
        });

        if (!allDecks.length) {
            var emptyTr = el("tr");
            var emptyTd = el("td", "muted", "No decks synced yet. Open Coach with Arena or build a deck in Build a Deck.");
            emptyTd.colSpan = 5;
            emptyTr.appendChild(emptyTd);
            decksBody.appendChild(emptyTr);
            return;
        }
        if (!visibleDecks.length) {
            var filtTr = el("tr");
            var filtTd = el("td", "muted", "No decks match this filter.");
            filtTd.colSpan = 5;
            filtTr.appendChild(filtTd);
            decksBody.appendChild(filtTr);
            return;
        }

        visibleDecks.forEach(function (d) {
            var tr = el("tr");
            var th = el("th");
            var titleRow = el("div", "deck-title-line");
            var dLink = el("a", "deck-link", d.name);
            dLink.href = "/decks/" + encodeURIComponent(d.slug);
            titleRow.appendChild(dLink);
            titleRow.appendChild(el("span", "muted small", " (" + d.card_count + ")"));
            th.appendChild(titleRow);
            if (d.is_nicknamed && d.canonical_name) {
                th.appendChild(el("div", "muted small", "Canonical: " + d.canonical_name));
            }
            var metaLine = el("div", "deck-meta-line");
            metaLine.appendChild(el("span", "badge", (d.legality && d.legality.format_label) || d.format));
            var statusLabel = "In Arena";
            var statusClass = "deck-status-chip";
            if (d.sync_to_arena_status === "pending") {
                statusLabel = "Queued for Coach";
                statusClass += " queued";
            } else if (d.deck_bucket === "limited") {
                statusLabel = "Limited Event";
            } else if (d.source === "arena" && d.in_arena === false) {
                statusLabel = "Removed from Arena";
                statusClass += " archived";
            } else if (d.source && d.source !== "arena") {
                statusLabel = d.sync_to_arena_status === "synced" ? "Synced to Arena" : "Web Draft";
            }
            metaLine.appendChild(el("span", statusClass, statusLabel));
            th.appendChild(metaLine);
            tr.appendChild(th);

            var tdLeg = el("td");
            tdLeg.dataset.label = "Legality";
            var leg = d.legality || { legal: true, pill_label: "Legal", tone: "good", issues: [] };
            tdLeg.appendChild(el("span", "legality-pill " + legalityToneClass(leg), leg.pill_label || "Legal"));
            if (!leg.legal && leg.issues && leg.issues.length) {
                tdLeg.appendChild(el("div", "muted small", leg.issues[0].message || (leg.issues.length + " issue(s)")));
            }

            var recText = d.games ? (fmtPct(d.win_rate) + " (" + d.wins + "W-" + d.losses + "L)") : "—";
            var tdRec = el("td");
            var recWrap = el("div");
            recWrap.appendChild(el("span", "", recText));
            if (d.recent_form && d.recent_form.length) {
                var dots = el("span", "form-dots");
                dots.setAttribute("aria-label", "Recent form: " + d.recent_form.join(" "));
                d.recent_form.forEach(function (resChar) {
                    var dot = el("span", "form-dot " + (resChar === "W" ? "win" : "loss"));
                    dot.title = resChar === "W" ? "Win" : "Loss";
                    dots.appendChild(dot);
                });
                recWrap.appendChild(dots);
            }
            tdRec.appendChild(recWrap);
            if (d.revision_progression && d.revision_progression.has_progression) {
                tdRec.appendChild(el("div", "muted small", d.revision_progression.summary_text));
            }
            if (d.community_games && d.community_games > d.games) {
                tdRec.appendChild(
                    el(
                        "div",
                        "muted small",
                        "All pilots: " + fmtPct(d.community_win_rate) + " (" + d.community_games + "g, " + (d.community_pilots || 1) + "p)"
                    )
                );
            }
            tdRec.dataset.label = "Record";

            var tdCost = el("td", "", fmtCraftBadge(d.craftability));
            tdCost.dataset.label = "Wildcards";

            var tdAct = el("td");
            tdAct.dataset.label = "Actions";
            var actWrap = el("div", "row-actions compact-actions");

            var modsBtn = el("button", "mini-btn accent", "Modify");
            modsBtn.type = "button";
            modsBtn.addEventListener("click", function () {
                closeAllRowMenus(null);
                if (profileModsCtrl) profileModsCtrl.openForDeck(d, true);
            });

            var sendLabel = d.sync_to_arena_status === "pending" ? "Queued ✓" : "Send to Arena";
            var sendBtn = el("button", "mini-btn", sendLabel);
            sendBtn.type = "button";
            sendBtn.addEventListener("click", function () {
                closeAllRowMenus(null);
                api("/v1/decks/" + encodeURIComponent(d.id) + "/queue-arena", { method: "POST", body: "{}" })
                    .then(function () {
                        showToast("Queued '" + d.name + "' — open Coach Desktop to build or import it in Arena.");
                        loadProfile();
                    })
                    .catch(function (err) { showToast(err.message, true); });
            });

            var menu = el("details", "row-menu");
            var summary = el("summary", "mini-btn row-menu-btn", "⋯");
            summary.setAttribute("aria-label", "More actions for " + d.name);
            summary.setAttribute("aria-haspopup", "menu");
            summary.setAttribute("aria-expanded", "false");
            menu.addEventListener("toggle", function () {
                summary.setAttribute("aria-expanded", menu.open ? "true" : "false");
                if (menu.open) closeAllRowMenus(menu);
            });
            var pop = el("div", "row-menu-pop");
            pop.setAttribute("role", "menu");

            var editBtn = el("button", "row-menu-item", "Edit Cards");
            editBtn.type = "button";
            editBtn.addEventListener("click", function () {
                menu.open = false;
                loadDeckIntoBuilder(d);
                activateTab("builder");
                activateBuilderMode("manual");
            });

            var renameLabel = d.is_canonical_owner ? "Rename" : "Nickname";
            var renameBtn = el("button", "row-menu-item", renameLabel);
            renameBtn.type = "button";
            renameBtn.addEventListener("click", function () {
                menu.open = false;
                openRenameDialog(d.id, d.name, Boolean(d.is_canonical_owner), d.canonical_name || d.name);
            });

            var copyBtn = el("button", "row-menu-item", "Export List");
            copyBtn.type = "button";
            copyBtn.addEventListener("click", function () {
                menu.open = false;
                openExportDialog(d.name, d.export_text || buildNamedExportText(d.name, d));
            });

            pop.append(editBtn, renameBtn, copyBtn);
            if (d.is_public) {
                var shareLink = el("a", "row-menu-item", "Open Share Page");
                shareLink.href = "/decks/" + encodeURIComponent(d.slug);
                pop.appendChild(shareLink);
            }

            var delBtn = el("button", "row-menu-item danger", "Delete");
            delBtn.type = "button";
            delBtn.addEventListener("click", function () {
                menu.open = false;
                if (!deleteDialog) return;
                pendingDeleteId = d.id;
                document.getElementById("delete-dialog-title").textContent = "Delete '" + d.name + "'?";
                deleteDialog.showModal();
            });
            pop.appendChild(delBtn);

            menu.append(summary, pop);
            actWrap.append(modsBtn, sendBtn, menu);
            tdAct.appendChild(actWrap);
            tr.append(tdLeg, tdRec, tdCost, tdAct);
            decksBody.appendChild(tr);
        });
    }

    deckFilterBtns.forEach(function (btn) {
        btn.addEventListener("click", function () {
            activeDeckFilter = btn.dataset.deckFilter || "active";
            renderMyDecksTable();
        });
    });
    if (myDecksSearchInput) {
        myDecksSearchInput.addEventListener("input", function () {
            deckSearchQuery = myDecksSearchInput.value || "";
            renderMyDecksTable();
        });
    }

    function renderProfile(data) {
        profileState = data;
        refreshProfileHero(data);
        var replaySel = document.getElementById("setting-replay-mode");
        if (replaySel && data.profile) {
            replaySel.disabled = !data.profile.is_patron;
            if (data.profile.replay_mode) {
                replaySel.value = data.profile.replay_mode;
            }
        }
        var matchesBody = document.getElementById("recent-matches-body");
        if (matchesBody) {
            clear(matchesBody);
            var matches = data.recent_matches || [];
            if (!matches.length) {
                var tr = el("tr");
                var td = el("td", "muted", "No matches synced yet. Play a game with Coach running!");
                td.colSpan = 7;
                tr.appendChild(td);
                matchesBody.appendChild(tr);
            } else {
                matches.forEach(function (m) {
                    var tr = el("tr");
                    var th = el("th", m.result === "win" ? "good-text" : "");
                    if (m.replay_url) {
                        var resLink = el("a", "deck-link", m.result.toUpperCase());
                        resLink.href = m.replay_url;
                        th.appendChild(resLink);
                    } else {
                        th.textContent = m.result.toUpperCase();
                    }
                    tr.appendChild(th);
                    var tdDeck = el("td");
                    if (m.deck_slug) {
                        var dLink = el("a", "deck-link", m.deck_name || "View deck");
                        dLink.href = "/decks/" + encodeURIComponent(m.deck_slug);
                        tdDeck.appendChild(dLink);
                    } else {
                        tdDeck.textContent = m.deck_name || "—";
                    }
                    tdDeck.dataset.label = "Deck";
                    var tdFmt = el("td", "", m.format_name || m.format_bucket || "—");
                    tdFmt.dataset.label = "Format";
                    var tdMode = el("td", "", m.autopilot === true ? "Autopilot" : (m.autopilot === false ? "Manual" : "—"));
                    tdMode.dataset.label = "Mode";
                    var tdTurns = el("td", "", m.turns ? String(m.turns) : "—");
                    tdTurns.dataset.label = "Turns";
                    var tdDate = el("td", "muted", new Date(m.played_at * 1000).toLocaleDateString());
                    tdDate.dataset.label = "Played";
                    var tdReplay = el("td");
                    tdReplay.dataset.label = "Replay";
                    if (m.replay_url) {
                        var rBtn = el("a", "mini-btn accent", "▶ Watch");
                        rBtn.href = m.replay_url;
                        tdReplay.appendChild(rBtn);
                        if (m.bug_id) {
                            tdReplay.appendChild(document.createTextNode(" "));
                            tdReplay.appendChild(el("span", "badge", m.bug_id));
                        }
                    } else {
                        tdReplay.appendChild(el("span", "muted", "—"));
                    }
                    tr.append(tdDeck, tdFmt, tdMode, tdTurns, tdDate, tdReplay);
                    matchesBody.appendChild(tr);
                });
            }
        }

        renderBanlistBanner(data.banlist_alerts || []);
        renderMyDecksTable();
    }

    function loadSeats() {
        var panel = document.getElementById("seats-panel");
        if (!panel || PAGE !== "profile") return;
        api("/v1/profile/seats").then(renderSeats).catch(function () {
            var b = document.getElementById("seats-tier-badge");
            if (b) b.textContent = "Unavailable";
        });
    }

    function renderSeats(data) {
        var badge = document.getElementById("seats-tier-badge");
        var list = document.getElementById("seats-list");
        var form = document.getElementById("create-seat-form");
        var upg = document.getElementById("seats-upgrade-note");
        if (!badge || !list) return;
        var tier = (data && data.tier_slug) || "free";
        var maxSeats = Number((data && data.max_seats) || 0);
        var isPrimaryCaller = !(data && data.is_primary_caller === false);
        var seats = (data && data.seats) || [];
        var tierLabel = tier === "multi_account"
            ? ("Multi-Account · " + seats.length + "/" + maxSeats + " seats")
            : (tier === "og" ? "OG Tier · 1 seat" : (tier === "patron" ? "Patron · 1 seat" : "Free"));
        badge.textContent = tierLabel;
        clear(list);
        seats.forEach(function (s) {
            var row = el("div", "row-actions seat-row");
            var left = el("div", "");
            var title = "Seat " + s.seat_number + " — " + (s.label || "Coach");
            if (s.expected_arena_account) title += " (locked: " + s.expected_arena_account + ")";
            left.appendChild(el("strong", "", title + " "));
            left.appendChild(el("code", "small muted", s.key_hint || ""));
            row.appendChild(left);
            if (isPrimaryCaller && !s.is_primary) {
                var rev = el("button", "mini-btn", "Revoke");
                rev.type = "button";
                rev.addEventListener("click", function () {
                    rev.disabled = true;
                    api("/v1/profile/seats/" + encodeURIComponent(s.seat_number), { method: "DELETE" })
                        .then(function (res) {
                            showToast("Seat " + s.seat_number + " revoked.");
                            renderSeats(res);
                        })
                        .catch(function (err) { showToast(err.message, true); rev.disabled = false; });
                });
                row.appendChild(rev);
            }
            list.appendChild(row);
        });
        if (form) form.hidden = !(isPrimaryCaller && maxSeats > 1 && seats.length < maxSeats);
        if (upg) upg.hidden = !(isPrimaryCaller && maxSeats <= 1);
    }

    var createSeatForm = document.getElementById("create-seat-form");
    if (createSeatForm) {
        createSeatForm.addEventListener("submit", function (e) {
            e.preventDefault();
            var btn = document.getElementById("create-seat-btn");
            var labelEl = document.getElementById("new-seat-label");
            var arenaEl = document.getElementById("new-seat-arena");
            if (btn) btn.disabled = true;
            api("/v1/profile/seats", {
                method: "POST",
                body: JSON.stringify({
                    label: labelEl ? labelEl.value.trim() : "",
                    expected_arena_account: arenaEl ? arenaEl.value.trim() : "",
                }),
            })
                .then(function (res) {
                    if (labelEl) labelEl.value = "";
                    if (arenaEl) arenaEl.value = "";
                    var box = document.getElementById("new-seat-key-box");
                    var val = document.getElementById("new-seat-key-value");
                    if (box && val && res.license_key) {
                        val.textContent = res.license_key;
                        box.hidden = false;
                    }
                    showToast("Minted Seat " + (res.seat && res.seat.seat_number) + " key!");
                    renderSeats(res);
                })
                .catch(function (err) { showToast(err.message, true); })
                .finally(function () { if (btn) btn.disabled = false; });
        });
    }

    var copySeatBtn = document.getElementById("copy-new-seat-key-btn");
    if (copySeatBtn) {
        copySeatBtn.addEventListener("click", function () {
            var val = document.getElementById("new-seat-key-value");
            if (val && val.textContent && navigator.clipboard) {
                navigator.clipboard.writeText(val.textContent).then(function () {
                    copySeatBtn.textContent = "Copied!";
                });
            }
        });
    }

    function loadProfile() {
        if (PAGE !== "profile") return;
        loadSeats();
        api("/v1/profile/me").then(function (data) {
            renderProfile(data);
            var banner = document.getElementById("discord-optin-banner");
            var btn = document.getElementById("use-discord-handle-btn");
            if (banner && btn && data && data.profile) {
                var dh = (data.profile.discord_handle || "").trim();
                var dn = (data.profile.display_name || "").trim();
                if (dh && dn.toLowerCase() !== dh.toLowerCase()) {
                    btn.dataset.discord = dh;
                    btn.textContent = "Show @" + dh + " on leaderboard";
                    banner.hidden = false;
                } else {
                    banner.hidden = true;
                }
            }
        }).catch(function (err) { showToast(err.message, true); });
    }

    var useDiscordBtn = document.getElementById("use-discord-handle-btn");
    if (useDiscordBtn) {
        useDiscordBtn.addEventListener("click", function () {
            useDiscordBtn.disabled = true;
            api("/v1/profile/settings", {
                method: "PATCH",
                body: JSON.stringify({ use_discord_as_display_name: true, leaderboard_opt_in: true }),
            })
                .then(function (res) {
                    var dn = (res.profile && res.profile.display_name) || useDiscordBtn.dataset.discord || "";
                    var handleEl = document.getElementById("setting-handle");
                    if (handleEl && dn) handleEl.value = dn;
                    var optEl = document.getElementById("setting-opt-in");
                    if (optEl) optEl.checked = true;
                    showToast("Now showing @" + dn + " on the public leaderboard.");
                    loadProfile();
                })
                .catch(function (err) { showToast(err.message, true); })
                .finally(function () { useDiscordBtn.disabled = false; });
        });
    }

    var settingsForm = document.getElementById("settings-form");
    if (settingsForm) {
        settingsForm.addEventListener("submit", function (e) {
            e.preventDefault();
            var payload = {
                display_name: document.getElementById("setting-handle").value.trim(),
                discord_handle: document.getElementById("setting-discord").value.trim(),
                leaderboard_opt_in: document.getElementById("setting-opt-in").checked,
            };
            var replaySel = document.getElementById("setting-replay-mode");
            if (replaySel && !replaySel.disabled) {
                payload.replay_mode = replaySel.value;
            }
            api("/v1/profile/settings", { method: "PATCH", body: JSON.stringify(payload) })
                .then(function (res) {
                    showToast("Profile settings saved.");
                    var h1 = document.getElementById("profile-heading");
                    if (h1 && h1.firstChild) {
                        h1.firstChild.textContent = (res.profile.display_name || "Your Coach Profile") + " ";
                    }
                    loadProfile();
                })
                .catch(function (err) { showToast(err.message, true); });
        });
    }

    // ---- Wildcard Deck Builder -------------------------------------------
    var builderState = {
        id: null,
        piles: { main: [], sideboard: [], commander: [], companion: [] },
    };

    var builderName = document.getElementById("builder-name");
    var builderFormat = document.getElementById("builder-format");
    var builderArch = document.getElementById("builder-archetype");
    var builderPublic = document.getElementById("builder-public");
    var builderListEl = document.getElementById("builder-card-list");
    var builderTotalEl = document.getElementById("builder-total-count");
    var builderCostBanner = document.getElementById("builder-cost-banner");

    function renderBuilder() {
        if (!builderListEl) return;
        clear(builderListEl);
        var total = 0;
        var spend = { common: 0, uncommon: 0, rare: 0, mythic: 0 };
        var unknown = 0;

        ["commander", "companion", "main", "sideboard"].forEach(function (pile) {
            (builderState.piles[pile] || []).forEach(function (card, idx) {
                if (pile === "main" || pile === "commander") total += card.count;
                if (card.rarity && spend[card.rarity] !== undefined) {
                    spend[card.rarity] += card.count;
                } else if (["Plains", "Island", "Swamp", "Mountain", "Forest"].indexOf(card.name) === -1) {
                    unknown += card.count;
                }

                var li = el("li");
                var label = el("span", "", "[" + pile + "] " + card.count + "x " + card.name + (card.rarity ? " (" + card.rarity + ")" : ""));
                var ctrls = el("div", "row-actions");
                var minus = el("button", "mini-btn", "-1");
                minus.type = "button";
                minus.addEventListener("click", function () {
                    card.count -= 1;
                    if (card.count <= 0) builderState.piles[pile].splice(idx, 1);
                    renderBuilder();
                });
                var plus = el("button", "mini-btn", "+1");
                plus.type = "button";
                plus.addEventListener("click", function () {
                    card.count += 1;
                    renderBuilder();
                });
                ctrls.append(minus, plus);
                li.append(label, ctrls);
                builderListEl.appendChild(li);
            });
        });

        if (builderTotalEl) builderTotalEl.textContent = String(total);
        if (builderCostBanner) {
            var wc = (profileState.profile && profileState.profile.wildcards) || { common: 0, uncommon: 0, rare: 0, mythic: 0 };
            builderCostBanner.textContent =
                "List rarity total: " + spend.mythic + "M · " + spend.rare + "R · " + spend.uncommon + "U · " + spend.common + "C" +
                (unknown ? " · " + unknown + " unpriced" : "") +
                "  |  Your wildcards: " + wc.mythic + "M · " + wc.rare + "R · " + wc.uncommon + "U · " + wc.common + "C (exact owned-card discount calculated on save)";
        }
    }

    function addCardToBuilder(pile, card) {
        var arr = builderState.piles[pile] || (builderState.piles[pile] = []);
        var existing = arr.find(function (c) { return c.name.toLowerCase() === card.name.toLowerCase(); });
        if (existing) {
            existing.count += 1;
        } else {
            arr.push({ name: card.name, count: 1, rarity: card.rarity || "", grp_id: card.grp_id || null });
        }
        renderBuilder();
    }

    function loadDeckIntoBuilder(d) {
        builderState.id = d.id || null;
        builderState.piles = {
            main: (d.main || []).map(function (c) { return Object.assign({}, c); }),
            sideboard: (d.sideboard || []).map(function (c) { return Object.assign({}, c); }),
            commander: (d.commander || []).map(function (c) { return Object.assign({}, c); }),
            companion: (d.companion || []).map(function (c) { return Object.assign({}, c); }),
        };
        if (builderName) builderName.value = d.name || "";
        if (builderFormat) builderFormat.value = d.format || "standard";
        if (builderArch) builderArch.value = d.archetype || "";
        if (builderPublic) builderPublic.checked = Boolean(d.is_public);
        renderBuilder();
    }

    var searchInput = document.getElementById("builder-card-search");
    var searchResultsEl = document.getElementById("builder-search-results");
    var searchTimer = null;
    if (searchInput && searchResultsEl) {
        searchInput.addEventListener("input", function () {
            clearTimeout(searchTimer);
            var q = searchInput.value.trim();
            if (q.length < 2) {
                clear(searchResultsEl);
                return;
            }
            searchTimer = setTimeout(function () {
                api("/v1/cards/search?q=" + encodeURIComponent(q) + "&limit=15")
                    .then(function (res) {
                        clear(searchResultsEl);
                        (res.cards || []).forEach(function (card) {
                            var li = el("li");
                            li.appendChild(el("span", "", card.name + (card.rarity ? " · " + card.rarity : "")));
                            var addBtn = el("button", "mini-btn accent", "+ Add");
                            addBtn.type = "button";
                            addBtn.addEventListener("click", function () {
                                var pile = document.getElementById("builder-pile").value || "main";
                                addCardToBuilder(pile, card);
                            });
                            li.appendChild(addBtn);
                            searchResultsEl.appendChild(li);
                        });
                    })
                    .catch(function () {});
            }, 220);
        });
    }

    function saveBuilderDeck(queueForArena) {
        var payload = {
            name: (builderName && builderName.value.trim()) || "New Deck",
            format: (builderFormat && builderFormat.value) || "standard",
            archetype: (builderArch && builderArch.value.trim()) || "",
            is_public: Boolean(builderPublic && builderPublic.checked),
            main: builderState.piles.main,
            sideboard: builderState.piles.sideboard,
            commander: builderState.piles.commander,
            companion: builderState.piles.companion,
            queue_for_arena: Boolean(queueForArena),
        };
        var url = builderState.id ? "/v1/decks/" + encodeURIComponent(builderState.id) : "/v1/decks";
        var method = builderState.id ? "PATCH" : "POST";
        api(url, { method: method, body: JSON.stringify(payload) })
            .then(function (res) {
                if (res.deck) loadDeckIntoBuilder(res.deck);
                var msg = queueForArena
                    ? "Saved and queued '" + payload.name + "' for Coach & Arena!"
                    : "Saved '" + payload.name + "'.";
                showToast(msg);
                loadProfile();
            })
            .catch(function (err) { showToast(err.message, true); });
    }

    var saveBtn = document.getElementById("builder-save-btn");
    if (saveBtn) saveBtn.addEventListener("click", function () { saveBuilderDeck(false); });
    var saveSyncBtn = document.getElementById("builder-save-sync-btn");
    if (saveSyncBtn) saveSyncBtn.addEventListener("click", function () { saveBuilderDeck(true); });

    var importBtn = document.getElementById("builder-import-btn");
    if (importBtn) {
        importBtn.addEventListener("click", function () {
            var text = document.getElementById("builder-import-text").value;
            api("/v1/decks", {
                method: "POST",
                body: JSON.stringify({
                    name: (builderName && builderName.value.trim()) || "Imported Deck",
                    format: (builderFormat && builderFormat.value) || "standard",
                    is_public: Boolean(builderPublic && builderPublic.checked),
                    import_text: text,
                }),
            }).then(function (res) {
                loadDeckIntoBuilder(res.deck);
                showToast("Imported deck list — exact wildcard craftability calculated.");
                loadProfile();
            }).catch(function (err) { showToast(err.message, true); });
        });
    }

    var resetBtn = document.getElementById("builder-reset-btn");
    if (resetBtn) {
        resetBtn.addEventListener("click", function () {
            loadDeckIntoBuilder({ name: "", format: "standard", archetype: "", is_public: false, main: [], sideboard: [], commander: [], companion: [] });
        });
    }

    var jumpBtn = document.getElementById("new-deck-jump");
    if (jumpBtn) {
        jumpBtn.addEventListener("click", function () {
            activateTab("builder");
            activateBuilderMode("manual");
        });
    }
    var refreshDecksBtn = document.getElementById("refresh-decks-btn");
    if (refreshDecksBtn) refreshDecksBtn.addEventListener("click", loadProfile);

    var builderCopyBtn = document.getElementById("builder-copy-btn");
    if (builderCopyBtn) {
        builderCopyBtn.addEventListener("click", function () {
            var dname = (builderName && builderName.value.trim()) || "Deck";
            openExportDialog(dname, buildNamedExportText(dname, builderState.piles));
        });
    }

    function renderFinishBar(container, result, opts) {
        if (!container || !result) return;
        clear(container);
        container.hidden = false;

        var head = el("div", "brew-finish-head");
        var nameWrap = el("div", "brew-finish-name-wrap");
        var nameId = (container.id || "finish") + "-name-input";
        var nameLabel = el("label", "field-label", (opts && opts.titlePrefix) || "Deck Name");
        nameLabel.setAttribute("for", nameId);
        var nameInput = document.createElement("input");
        nameInput.type = "text";
        nameInput.id = nameId;
        nameInput.maxLength = 100;
        nameInput.value = result.name || "New Deck";
        nameWrap.append(nameLabel, nameInput);

        var badges = el("div", "brew-finish-badges");
        if (result.format_label || result.format_key) {
            badges.appendChild(el("span", "badge", result.format_label || result.format_key));
        }
        var leg = result.legality || { pill_label: "Legal", tone: "good" };
        badges.appendChild(el("span", "legality-pill " + legalityToneClass(leg), leg.pill_label || "Legal"));
        var wcDelta = result.wildcard_delta || { total: 0 };
        badges.appendChild(el("span", "badge", fmtWildcardDelta(wcDelta)));
        head.append(nameWrap, badges);
        container.appendChild(head);

        if (result.warnings && result.warnings.length) {
            var warnBox = el("div", "alert-box", result.warnings.join(" "));
            container.appendChild(warnBox);
        }

        if (result.swaps && result.swaps.length) {
            var swapTitle = el("h4", "", "Collection Swaps (" + result.swaps.length + ")");
            var swapList = el("ul", "swap-list");
            result.swaps.forEach(function (sw) {
                var li = el(
                    "li",
                    "",
                    (sw.count || 1) + "x -" + (sw.cut_card || "") + " → +" + (sw.add_card || "") + (sw.reason ? " — " + sw.reason : "")
                );
                swapList.appendChild(li);
            });
            container.append(swapTitle, swapList);
        }

        if (result.curve && typeof result.curve === "object") {
            var curveWrap = el("div", "curve-bars");
            curveWrap.setAttribute("aria-label", "Mana curve");
            Object.keys(result.curve).forEach(function (mv) {
                var slot = el("div", "curve-slot");
                slot.appendChild(el("span", "curve-count", String(result.curve[mv] || 0)));
                slot.appendChild(el("span", "curve-label", mv + " MV"));
                curveWrap.appendChild(slot);
            });
            container.appendChild(curveWrap);
        }

        if (result.role_breakdown && typeof result.role_breakdown === "object") {
            var roleWrap = el("div", "role-pills");
            Object.keys(result.role_breakdown).forEach(function (roleKey) {
                var count = result.role_breakdown[roleKey];
                if (Number(count) > 0) {
                    roleWrap.appendChild(el("span", "ana-chip", roleKey.replace(/_/g, " ") + ": " + count));
                }
            });
            if (roleWrap.childNodes.length) container.appendChild(roleWrap);
        }

        var piles = result.piles || {};
        var totalMain = (piles.main || []).reduce(function (acc, c) { return acc + Number(c.count || 0); }, 0);
        var totalCmd = (piles.commander || []).reduce(function (acc, c) { return acc + Number(c.count || 0); }, 0);
        var summaryText = "Decklist ready: " + (totalCmd ? (totalCmd + " commander + ") : "") + totalMain + " main deck cards";
        container.appendChild(el("p", "muted small", summaryText));

        var previewList = el("ul", "deck-card-list");
        (piles.commander || []).concat(piles.main || []).slice(0, 24).forEach(function (c) {
            var li = el("li");
            li.appendChild(el("span", "", c.count + "x " + c.name));
            if (c.rarity) li.appendChild(el("span", "muted small", c.rarity));
            previewList.appendChild(li);
        });
        container.appendChild(previewList);

        var confirmCheck = null;
        if (Number(wcDelta.total || 0) > 0) {
            var confirmLabel = el("label", "check-row mod-wc-confirm");
            confirmCheck = document.createElement("input");
            confirmCheck.type = "checkbox";
            confirmLabel.appendChild(confirmCheck);
            confirmLabel.appendChild(
                el("span", "", "Confirm saving deck requiring " + fmtWildcardDelta(wcDelta))
            );
            container.appendChild(confirmLabel);
        }

        var actions = el("div", "brew-finish-actions");
        var saveQueueBtn = el("button", "button primary", "Save & Queue for Arena");
        saveQueueBtn.type = "button";
        saveQueueBtn.addEventListener("click", function () {
            if (confirmCheck && !confirmCheck.checked) {
                showToast("Please confirm the wildcard breakdown before saving.", true);
                confirmCheck.focus();
                return;
            }
            var finalName = nameInput.value.trim() || result.name || "New Deck";
            saveQueueBtn.disabled = true;
            api("/v1/decks", {
                method: "POST",
                body: JSON.stringify({
                    name: finalName,
                    format: result.format_key || "standard",
                    main: piles.main || [],
                    sideboard: piles.sideboard || [],
                    commander: piles.commander || [],
                    companion: piles.companion || [],
                    queue_for_arena: true,
                }),
            })
                .then(function () {
                    showToast("Saved '" + finalName + "' and queued for Coach & Arena!");
                    if (PAGE === "profile") loadProfile();
                })
                .catch(function (err) { showToast(err.message, true); })
                .finally(function () { saveQueueBtn.disabled = false; });
        });

        var copyNamedBtn = el("button", "button", "Copy Named Import");
        copyNamedBtn.type = "button";
        copyNamedBtn.addEventListener("click", function () {
            var finalName = nameInput.value.trim() || result.name || "Deck";
            var exportStr = buildNamedExportText(finalName, piles);
            copyTextToClipboard(exportStr, "Copied named Arena import for '" + finalName + "'.");
        });

        actions.append(saveQueueBtn, copyNamedBtn);
        container.appendChild(actions);
        container.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }

    function setupSeedAutocomplete(inputId, resultsId) {
        var inp = document.getElementById(inputId);
        var list = document.getElementById(resultsId);
        if (!inp || !list) return;
        var timer = null;
        inp.addEventListener("input", function () {
            clearTimeout(timer);
            var q = inp.value.trim();
            if (q.length < 2) {
                clear(list);
                list.hidden = true;
                return;
            }
            timer = setTimeout(function () {
                api("/v1/cards/search?q=" + encodeURIComponent(q) + "&limit=10")
                    .then(function (res) {
                        clear(list);
                        var cards = res.cards || [];
                        if (!cards.length) {
                            list.hidden = true;
                            return;
                        }
                        cards.forEach(function (card) {
                            var li = el("li");
                            li.appendChild(el("span", "", card.name + (card.rarity ? " · " + card.rarity : "")));
                            var pickBtn = el("button", "mini-btn accent", "Select");
                            pickBtn.type = "button";
                            pickBtn.addEventListener("click", function () {
                                inp.value = card.name;
                                clear(list);
                                list.hidden = true;
                            });
                            li.appendChild(pickBtn);
                            list.appendChild(li);
                        });
                        list.hidden = false;
                    })
                    .catch(function () { list.hidden = true; });
            }, 220);
        });
    }

    ["1", "2", "3"].forEach(function (n) {
        setupSeedAutocomplete("brew-seed-" + n, "brew-seed-" + n + "-results");
    });

    var brewSubmitBtn = document.getElementById("brew-submit-btn");
    if (brewSubmitBtn) {
        brewSubmitBtn.addEventListener("click", function () {
            var seeds = ["brew-seed-1", "brew-seed-2", "brew-seed-3"]
                .map(function (id) {
                    var node = document.getElementById(id);
                    return node ? node.value.trim() : "";
                })
                .filter(Boolean);
            var fmt = (document.getElementById("brew-format") || {}).value || "standard";
            var budget = (document.getElementById("brew-budget") || {}).value || "owned_only";
            var archHint = (document.getElementById("brew-archetype") || {}).value || "";
            var warnEl = document.getElementById("brew-banned-warning");
            var resEl = document.getElementById("brew-result");
            if (warnEl) warnEl.hidden = true;
            if (resEl) resEl.hidden = true;

            brewSubmitBtn.disabled = true;
            brewSubmitBtn.textContent = "Building…";
            api("/v1/decks/brew", {
                method: "POST",
                body: JSON.stringify({
                    seed_cards: seeds,
                    format: fmt,
                    wildcard_budget: budget,
                    archetype_hint: archHint.trim(),
                }),
            })
                .then(function (res) {
                    if (warnEl) {
                        if (res.warnings && res.warnings.length) {
                            warnEl.textContent = res.warnings.join(" ");
                            warnEl.hidden = false;
                        } else {
                            warnEl.hidden = true;
                        }
                    }
                    renderFinishBar(resEl, res, { titlePrefix: "Brewed Deck Name" });
                })
                .catch(function (err) { showToast(err.message, true); })
                .finally(function () {
                    brewSubmitBtn.disabled = false;
                    brewSubmitBtn.textContent = "Build Deck";
                });
        });
    }

    function cloneDeckAction(deckId, deckName, queueForArena) {
        return api("/v1/decks/" + encodeURIComponent(deckId) + "/clone", {
            method: "POST",
            body: JSON.stringify({ queue_for_arena: Boolean(queueForArena) }),
        }).then(function () {
            showToast(
                queueForArena
                    ? ("Added '" + deckName + "' to your profile & queued for Coach / Arena!")
                    : ("Added '" + deckName + "' to your profile!")
            );
            if (PAGE === "profile") loadProfile();
        }).catch(function (err) { showToast(err.message, true); });
    }

    // ---- Discover Decks --------------------------------------------------
    function loadDiscover() {
        var body = document.getElementById("discover-body");
        if (!body) return;
        var params = new URLSearchParams({
            format: (document.getElementById("discover-format") || {}).value || "all",
            craftability: (document.getElementById("discover-craft") || {}).value || "all",
            sort: (document.getElementById("discover-sort") || {}).value || "winrate",
            q: (document.getElementById("discover-search") || {}).value || "",
        });
        api("/v1/decks/discover?" + params.toString()).then(function (res) {
            clear(body);
            var decks = res.decks || [];
            if (!decks.length) {
                var tr = el("tr");
                var td = el("td", "muted", "No public decks matched these filters yet.");
                td.colSpan = 6;
                tr.appendChild(td);
                body.appendChild(tr);
                return;
            }
            decks.forEach(function (d) {
                var tr = el("tr");
                var th = el("th");
                var link = el("a", "deck-link", d.name);
                link.href = "/decks/" + encodeURIComponent(d.slug);
                th.appendChild(link);
                tr.appendChild(th);

                var tdFmt = el("td", "", d.format);
                tdFmt.dataset.label = "Format";
                var tdAuth = el("td");
                if (d.author_profile_url) {
                    var aLink = el("a", "deck-link", d.author_name || "Player");
                    aLink.href = d.author_profile_url;
                    tdAuth.appendChild(aLink);
                    if (d.author_is_patron) tdAuth.appendChild(document.createTextNode(" ★"));
                } else {
                    tdAuth.textContent = (d.author_name || "Player") + (d.author_is_patron ? " ★" : "");
                }
                tdAuth.dataset.label = "Player";
                var rec = d.games ? (fmtPct(d.win_rate) + " (" + d.wins + "W-" + d.losses + "L)") : "No games yet";
                var tdRec = el("td", "", rec);
                tdRec.dataset.label = "Record";
                var tdCost = el("td", "", res.authenticated ? fmtCraftBadge(d.craftability) : "Sign in to check");
                tdCost.dataset.label = "Wildcards";

                var tdAct = el("td");
                tdAct.dataset.label = "Actions";
                var wrap = el("div", "row-actions");
                var copyBtn = el("button", "mini-btn", "Export");
                copyBtn.type = "button";
                copyBtn.addEventListener("click", function () { openExportDialog(d.name, d.export_text); });
                wrap.appendChild(copyBtn);

                if (res.authenticated) {
                    var adaptBtn = el("button", "mini-btn accent", "Adapt to My Collection (0 WC)");
                    adaptBtn.type = "button";
                    adaptBtn.addEventListener("click", function () {
                        adaptBtn.disabled = true;
                        api("/v1/decks/" + encodeURIComponent(d.id) + "/adapt", {
                            method: "POST",
                            body: JSON.stringify({ format: d.format || "" }),
                        })
                            .then(function (adapted) {
                                var host = document.getElementById("discover-adapt-result");
                                renderFinishBar(host, adapted, { titlePrefix: "Adapted Deck Name" });
                            })
                            .catch(function (err) { showToast(err.message, true); })
                            .finally(function () { adaptBtn.disabled = false; });
                    });
                    var saveBtn = el("button", "mini-btn", "Add to Profile");
                    saveBtn.type = "button";
                    saveBtn.addEventListener("click", function () { cloneDeckAction(d.id, d.name, false); });
                    var cloneBtn = el("button", "mini-btn", "Send to Coach");
                    cloneBtn.type = "button";
                    cloneBtn.addEventListener("click", function () { cloneDeckAction(d.id, d.name, true); });
                    wrap.append(adaptBtn, saveBtn, cloneBtn);
                }
                tdAct.appendChild(wrap);
                tr.append(tdFmt, tdAuth, tdRec, tdCost, tdAct);
                body.appendChild(tr);
            });
        }).catch(function (err) { showToast(err.message, true); });
    }

    ["discover-format", "discover-craft", "discover-sort"].forEach(function (id) {
        var ctrl = document.getElementById(id);
        if (ctrl) ctrl.addEventListener("change", loadDiscover);
    });
    var dSearch = document.getElementById("discover-search");
    if (dSearch) dSearch.addEventListener("input", loadDiscover);

    // ---- Leaderboard -----------------------------------------------------
    function loadLeaderboard() {
        var head = document.getElementById("lb-head");
        var body = document.getElementById("lb-body");
        if (!head || !body) return;

        var tab = (document.getElementById("lb-tab") || {}).value || "rank";
        var params = new URLSearchParams({
            tab: tab,
            format: (document.getElementById("lb-format") || {}).value || "all",
            mode: (document.getElementById("lb-mode") || {}).value || "all",
            window: (document.getElementById("lb-window") || {}).value || "30d",
        });

        api("/v1/leaderboard?" + params.toString()).then(function (res) {
            var standingEl = document.getElementById("lb-my-standing");
            if (standingEl) {
                if (res.my_standing && res.my_standing.position) {
                    standingEl.textContent = "Your standing: #" + res.my_standing.position + " (" + res.my_standing.handle + ")";
                } else if (res.my_standing && !res.my_standing.leaderboard_opt_in) {
                    standingEl.textContent = "Hidden from public leaderboard (enable on Overview to compete).";
                } else {
                    standingEl.textContent = "";
                }
            }

            clear(head);
            clear(body);
            var htr = el("tr");
            var cols = tab === "decks"
                ? ["#", "Deck", "Format", "Player", "Win Rate", "Wildcards", "Actions"]
                : ["#", "Player", "Rank", "Win Rate", "Games", "Top Deck"];
            cols.forEach(function (c) { htr.appendChild(el("th", "", c)); });
            head.appendChild(htr);

            var entries = res.entries || [];
            if (!entries.length) {
                var tr = el("tr");
                var td = el("td", "muted", tab === "winrate"
                    ? "No players with at least " + res.min_winrate_games + " decided games in this filter yet."
                    : "No entries in this leaderboard view yet.");
                td.colSpan = cols.length;
                tr.appendChild(td);
                body.appendChild(tr);
                return;
            }

            entries.forEach(function (item) {
                var tr = el("tr", item.is_me ? "is-me" : "");
                if (tab === "decks") {
                    tr.appendChild(el("th", "", "#" + item.position));
                    var tdName = el("td");
                    tdName.dataset.label = "Deck";
                    var a = el("a", "deck-link", item.name);
                    a.href = "/decks/" + encodeURIComponent(item.slug);
                    tdName.appendChild(a);
                    var tdFmt = el("td", "", item.format);
                    tdFmt.dataset.label = "Format";
                    var tdPl = el("td");
                    if (item.author_profile_url) {
                        var pLink = el("a", "deck-link", item.author_name || "Player");
                        pLink.href = item.author_profile_url;
                        tdPl.appendChild(pLink);
                        if (item.author_is_patron) tdPl.appendChild(document.createTextNode(" ★"));
                    } else {
                        tdPl.textContent = (item.author_name || "Player") + (item.author_is_patron ? " ★" : "");
                    }
                    tdPl.dataset.label = "Player";
                    var tdWr = el("td", "", fmtPct(item.display_win_rate) + " (" + item.display_wins + "W-" + item.display_losses + "L)");
                    tdWr.dataset.label = "Win Rate";
                    var tdWc = el("td", "", item.craftability ? fmtCraftBadge(item.craftability) : "—");
                    tdWc.dataset.label = "Wildcards";
                    var tdAct = el("td");
                    tdAct.dataset.label = "Actions";
                    var dWrap = el("div", "row-actions");
                    var btn = el("button", "mini-btn", "Export");
                    btn.type = "button";
                    btn.addEventListener("click", function () { openExportDialog(item.name, item.export_text); });
                    dWrap.appendChild(btn);
                    if (root.dataset.signedIn === "1" || PAGE === "profile") {
                        var addBtn = el("button", "mini-btn", "Add to Profile");
                        addBtn.type = "button";
                        addBtn.addEventListener("click", function () { cloneDeckAction(item.id, item.name, false); });
                        var coachBtn = el("button", "mini-btn accent", "Send to Coach");
                        coachBtn.type = "button";
                        coachBtn.addEventListener("click", function () { cloneDeckAction(item.id, item.name, true); });
                        dWrap.append(addBtn, coachBtn);
                    }
                    tdAct.appendChild(dWrap);
                    tr.append(tdName, tdFmt, tdPl, tdWr, tdWc, tdAct);
                } else {
                    tr.appendChild(el("th", "", "#" + item.position));
                    var tdH = el("td");
                    if (item.profile_url) {
                        var hLink = el("a", "deck-link", item.handle);
                        hLink.href = item.profile_url;
                        tdH.appendChild(hLink);
                        if (item.is_patron) tdH.appendChild(document.createTextNode(" ★"));
                    } else {
                        tdH.textContent = item.handle + (item.is_patron ? " ★" : "");
                    }
                    tdH.dataset.label = "Player";
                    var tdR = el("td", "", item.rank_label || "Unranked");
                    tdR.dataset.label = "Rank";
                    var tdW = el("td", "", fmtPct(item.win_rate));
                    tdW.dataset.label = "Win Rate";
                    var tdG = el("td", "", item.wins + "W-" + item.losses + "L (" + item.games + ")");
                    tdG.dataset.label = "Games";
                    var tdD = el("td");
                    if (item.top_deck_slug && item.top_deck) {
                        var tLink = el("a", "deck-link", item.top_deck);
                        tLink.href = "/decks/" + encodeURIComponent(item.top_deck_slug);
                        tdD.appendChild(tLink);
                        if (item.top_deck_games && item.top_deck_games >= 5 && item.top_deck_win_rate !== null) {
                            tdD.appendChild(el("span", "muted small", " (" + fmtPct(item.top_deck_win_rate) + ")"));
                        }
                    } else {
                        tdD.textContent = item.top_deck || "—";
                    }
                    tdD.dataset.label = "Top Deck";
                    tr.append(tdH, tdR, tdW, tdG, tdD);
                }
                body.appendChild(tr);
            });
        }).catch(function (err) { showToast(err.message, true); });
    }

    ["lb-tab", "lb-format", "lb-mode", "lb-window"].forEach(function (id) {
        var ctrl = document.getElementById(id);
        if (ctrl) ctrl.addEventListener("change", loadLeaderboard);
    });

    // ---- Rename Deck Dialog & Accessible Validation ----------------------
    if (!("closedBy" in HTMLDialogElement.prototype)) {
        var outsideDialog = function (e, dialog) {
            var r = dialog.getBoundingClientRect();
            return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
        };
        document.querySelectorAll('dialog[closedby="any"]').forEach(function (dlg) {
            var pressedOutside = false;
            dlg.addEventListener("pointerdown", function (e) { pressedOutside = outsideDialog(e, dlg); });
            dlg.addEventListener("pointerup", function (e) {
                if (pressedOutside && outsideDialog(e, dlg)) dlg.close("");
            });
        });
    }

    var renameDialog = document.getElementById("rename-deck-dialog");
    var renameForm = document.getElementById("rename-deck-form");
    var renameTitle = document.getElementById("rename-dialog-title");
    var renameHint = document.getElementById("rename-dialog-hint");
    var renameInput = document.getElementById("rename-deck-input");
    var renameSaveBtn = document.getElementById("rename-save-btn");
    var renameCancelBtn = document.getElementById("rename-cancel-btn");
    var pendingRenameId = null;

    var renameAnnouncer = null;
    var renameAnnounceTimer = null;
    function getAnnouncer() {
        if (!renameAnnouncer) {
            renameAnnouncer = document.createElement("div");
            renameAnnouncer.setAttribute("aria-live", "polite");
            renameAnnouncer.className = "visually-hidden";
            document.body.appendChild(renameAnnouncer);
        }
        return renameAnnouncer;
    }

    function linkFieldError(inputEl, shown) {
        var errId = inputEl && inputEl.dataset ? inputEl.dataset.error : "";
        if (!errId) return;
        var ids = (inputEl.getAttribute("aria-describedby") || "").split(/\s+/).filter(function (id) {
            return id && id !== errId;
        });
        if (shown) ids.push(errId);
        if (ids.length) inputEl.setAttribute("aria-describedby", ids.join(" "));
        else inputEl.removeAttribute("aria-describedby");
    }

    var supportsUserInvalid = typeof CSS !== "undefined" && CSS.supports && CSS.supports("selector(:user-invalid)");
    var renameBlurred = false;

    function syncRenameValidation(announce) {
        if (!renameInput) return true;
        var trimmed = renameInput.value.trim();
        renameInput.setCustomValidity(trimmed.length === 0 ? "Enter a deck name (1–100 characters)." : "");
        var isValid = renameInput.validity.valid;
        var showInvalid = supportsUserInvalid ? renameInput.matches(":user-invalid") : (!isValid && renameBlurred);
        if (!supportsUserInvalid) {
            renameInput.classList.toggle("user-invalid-fallback", showInvalid);
        }
        renameInput.setAttribute("aria-invalid", showInvalid ? "true" : "false");
        linkFieldError(renameInput, showInvalid);
        if (showInvalid && announce) {
            var errEl = document.getElementById(renameInput.dataset.error || "");
            if (errEl) {
                clearTimeout(renameAnnounceTimer);
                var region = getAnnouncer();
                region.textContent = "";
                renameAnnounceTimer = setTimeout(function () {
                    region.textContent = "Deck Name: " + errEl.textContent.replace(/\s+/g, " ").trim();
                }, 500);
            }
        } else if (isValid && renameAnnouncer) {
            clearTimeout(renameAnnounceTimer);
            renameAnnouncer.textContent = "";
        }
        return isValid;
    }

    if (renameCancelBtn && !("commandForElement" in HTMLButtonElement.prototype)) {
        renameCancelBtn.addEventListener("click", function () {
            if (renameDialog) renameDialog.close("cancel");
        });
    }

    if (renameDialog && renameInput) {
        renameDialog.addEventListener("close", function () {
            renameDialog.returnValue = "";
            pendingRenameId = null;
            renameBlurred = false;
            clearTimeout(renameAnnounceTimer);
            if (renameAnnouncer) renameAnnouncer.textContent = "";
        });
        renameInput.addEventListener("input", function () {
            renameInput.setCustomValidity("");
            if (renameInput.getAttribute("aria-invalid") === "true" || renameBlurred) {
                syncRenameValidation(false);
            }
        });
        renameInput.addEventListener("blur", function () {
            renameBlurred = true;
            syncRenameValidation(true);
        });
        renameInput.addEventListener("invalid", function () {
            renameBlurred = true;
            syncRenameValidation(false);
        });
    }

    function openRenameDialog(deckId, currentName, isCanonicalOwner, canonicalName) {
        if (!renameDialog || !renameForm || !renameInput || !deckId) return;
        pendingRenameId = deckId;
        renameBlurred = false;
        renameForm.reset();
        renameInput.setCustomValidity("");
        renameInput.classList.remove("user-invalid-fallback");
        renameInput.setAttribute("aria-invalid", "false");
        linkFieldError(renameInput, false);
        renameInput.value = currentName || "";
        if (renameTitle) {
            renameTitle.textContent = isCanonicalOwner === false ? "Set Personal Nickname" : "Rename Canonical Deck";
        }
        if (renameHint) {
            renameHint.textContent = isCanonicalOwner === false
                ? "Updates only your personal nickname. Canonical name stays \"" + (canonicalName || currentName || "") + "\"."
                : "You own the canonical name for this deck list. Renaming updates it as the deck's canonical name.";
        }
        renameDialog.showModal();
        renameInput.focus();
        renameInput.select();
    }

    if (renameForm && renameInput) {
        renameForm.addEventListener("submit", function (e) {
            e.preventDefault();
            renameBlurred = true;
            if (!syncRenameValidation(false)) {
                renameInput.focus();
                return;
            }
            var targetId = pendingRenameId;
            if (!targetId) return;
            var nextName = " ".concat(renameInput.value).trim().replace(/\s+/g, " ");
            if (renameSaveBtn) renameSaveBtn.disabled = true;
            api("/v1/decks/" + encodeURIComponent(targetId), {
                method: "PATCH",
                body: JSON.stringify({ name: nextName }),
            })
                .then(function (res) {
                    var finalName = (res && res.deck && res.deck.name) ? res.deck.name : nextName;
                    if (renameDialog) renameDialog.close("saved");
                    showToast("Renamed deck to '" + finalName + "'.");
                    if (PAGE === "profile") {
                        loadProfile();
                    } else if (PAGE === "deck_detail") {
                        var h1 = document.getElementById("detail-deck-name");
                        if (h1) h1.textContent = finalName;
                        document.title = finalName + " — mtgacoach";
                        var rBtn = document.getElementById("detail-rename-btn");
                        if (rBtn) {
                            rBtn.dataset.deckName = finalName;
                            if (res && res.deck && res.deck.canonical_name) {
                                rBtn.dataset.canonicalName = res.deck.canonical_name;
                            }
                        }
                        var canonEl = document.getElementById("detail-canonical-name");
                        if (canonEl && res && res.deck && res.deck.canonical_name) {
                            canonEl.textContent = res.deck.canonical_name;
                        }
                    } else {
                        document.querySelectorAll('[data-deck-title-id="' + targetId + '"]').forEach(function (a) {
                            a.textContent = finalName;
                        });
                        document.querySelectorAll('[data-deck-id="' + targetId + '"]').forEach(function (b) {
                            if (b.dataset.deckName !== undefined) b.dataset.deckName = finalName;
                        });
                    }
                })
                .catch(function (err) {
                    showToast(err.message, true);
                    renameInput.focus();
                })
                .finally(function () {
                    if (renameSaveBtn) renameSaveBtn.disabled = false;
                });
        });
    }

    // ---- Deck Detail Actions ---------------------------------------------
    var detailRenameBtn = document.getElementById("detail-rename-btn");
    if (detailRenameBtn) {
        detailRenameBtn.addEventListener("click", function () {
            openRenameDialog(
                detailRenameBtn.dataset.deckId,
                detailRenameBtn.dataset.deckName || "",
                detailRenameBtn.dataset.isCanonicalOwner === "1",
                detailRenameBtn.dataset.canonicalName || detailRenameBtn.dataset.deckName || ""
            );
        });
    }
    var detailCopyBtn = document.getElementById("detail-copy-btn");
    if (detailCopyBtn) {
        detailCopyBtn.addEventListener("click", function () {
            var src = document.getElementById("detail-export-source");
            if (src) {
                navigator.clipboard.writeText(src.value).then(function () {
                    showToast("Copied Arena deck export to clipboard.");
                });
            }
        });
    }
    var detailQueueBtn = document.getElementById("detail-queue-btn");
    if (detailQueueBtn) {
        detailQueueBtn.addEventListener("click", function () {
            api("/v1/decks/" + encodeURIComponent(detailQueueBtn.dataset.deckId) + "/queue-arena", { method: "POST", body: "{}" })
                .then(function () { showToast("Queued for Coach & Arena! Open the Coach desktop app to build/import it."); })
                .catch(function (err) { showToast(err.message, true); });
        });
    }
    var detailSaveBtn = document.getElementById("detail-save-profile-btn");
    if (detailSaveBtn) {
        detailSaveBtn.addEventListener("click", function () {
            var h1 = document.querySelector(".profile-hero h1");
            cloneDeckAction(detailSaveBtn.dataset.deckId, h1 ? h1.textContent.trim() : "Deck", false);
        });
    }
    var detailCloneBtn = document.getElementById("detail-clone-btn");
    if (detailCloneBtn) {
        detailCloneBtn.addEventListener("click", function () {
            var h1 = document.querySelector(".profile-hero h1");
            cloneDeckAction(detailCloneBtn.dataset.deckId, h1 ? h1.textContent.trim() : "Deck", true);
        });
    }

    function renderDetailPiles(deck) {
        var grid = document.getElementById("detail-piles-grid");
        if (!grid || !deck) return;
        clear(grid);
        [
            ["Commander", deck.commander || [], false],
            ["Main Deck", deck.main || [], true],
            ["Sideboard", deck.sideboard || [], true],
        ].forEach(function (spec) {
            var title = spec[0];
            var cards = spec[1];
            var showCount = spec[2];
            if (!cards.length && title !== "Main Deck") return;
            var cardEl = el("article", "panel-card");
            var total = cards.reduce(function (sum, c) { return sum + Number(c.count || 0); }, 0);
            cardEl.appendChild(el("h2", "", showCount ? (title + " (" + total + ")") : title));
            var ul = el("ul", "deck-card-list readonly");
            cards.forEach(function (c) {
                var li = el("li");
                li.appendChild(el("span", "", c.count + " × " + c.name));
                li.appendChild(el("span", "muted small", c.rarity || ""));
                ul.appendChild(li);
            });
            cardEl.appendChild(ul);
            grid.appendChild(cardEl);
        });
    }

    if (PAGE === "deck_detail") {
        var detailDeckId = root.dataset.deckId || "";
        var detailDeckFormat = root.dataset.deckFormat || "";
        var detailModsCtrl = setupModificationsController({
            panelId: "detail-modifications-panel",
            deckNameId: "detail-mod-deck-name",
            legalityPillId: "detail-mod-legality-pill",
            progressionId: "detail-revision-progression",
            goalId: "detail-mod-goal",
            ownedOnlyId: "detail-mod-owned-only",
            runBtnId: "detail-mod-run-btn",
            warningId: "detail-mod-warning",
            diagnosisId: "detail-mod-diagnosis",
            listId: "detail-mod-list",
            wcSummaryId: "detail-mod-wc-summary",
            wcConfirmRowId: "detail-mod-wc-confirm-row",
            wcConfirmId: "detail-mod-wc-confirm",
            wcConfirmLabelId: "detail-mod-wc-confirm-label",
            applyBtnId: "detail-mod-apply-btn",
            initialDeckId: detailDeckId,
            initialFormat: detailDeckFormat,
            onApplied: function (res) {
                if (!res || !res.deck) return;
                var heroPill = document.getElementById("detail-legality-pill");
                if (heroPill && res.deck.legality) {
                    heroPill.className = "legality-pill " + legalityToneClass(res.deck.legality);
                    heroPill.textContent = res.deck.legality.pill_label || "Legal";
                }
                var exportSrc = document.getElementById("detail-export-source");
                if (exportSrc && res.deck.export_text) {
                    exportSrc.value = res.deck.export_text;
                }
                renderDetailPiles(res.deck);
            },
        });
        var detailShowModsBtn = document.getElementById("detail-show-mods-btn");
        if (detailShowModsBtn && detailModsCtrl) {
            detailShowModsBtn.addEventListener("click", function () {
                var panel = document.getElementById("detail-modifications-panel");
                if (panel) panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
                detailModsCtrl.runReview();
            });
        }
        var detailAdaptBtn = document.getElementById("detail-adapt-btn");
        if (detailAdaptBtn) {
            detailAdaptBtn.addEventListener("click", function () {
                detailAdaptBtn.disabled = true;
                detailAdaptBtn.textContent = "Adapting…";
                api("/v1/decks/" + encodeURIComponent(detailDeckId) + "/adapt", {
                    method: "POST",
                    body: JSON.stringify({ format: detailDeckFormat }),
                })
                    .then(function (adapted) {
                        var host = document.getElementById("detail-adapt-result");
                        renderFinishBar(host, adapted, { titlePrefix: "Adapted Deck Name" });
                    })
                    .catch(function (err) { showToast(err.message, true); })
                    .finally(function () {
                        detailAdaptBtn.disabled = false;
                        detailAdaptBtn.textContent = "Adapt to My Collection (0 WC)";
                    });
            });
        }
    }
    // ---- Multi-Arena Account Switcher & Link Dialog ----------------------
    var linkAcctDialog = document.getElementById("link-account-dialog");
    var openLinkAcctBtn = document.getElementById("open-link-account-btn");
    var linkKeyForm = document.getElementById("link-key-form");
    var createArenaForm = document.getElementById("create-arena-profile-form");

    function renderLinkedAccountsDialog(accounts) {
        var host = document.getElementById("linked-accounts-list");
        if (!host) return;
        clear(host);
        (accounts || []).forEach(function (a) {
            var row = el("div", "linked-acct-row");
            var left = el("div");
            left.appendChild(el("strong", "", a.handle));
            if (a.constructed_rank && a.constructed_rank !== "Unranked") {
                left.appendChild(el("span", "muted small", " · " + a.constructed_rank));
            }
            if (a.is_primary) {
                left.appendChild(document.createTextNode(" "));
                left.appendChild(el("span", "badge patron", "Primary"));
            }
            var actions = el("div", "row-actions");
            if (!a.is_active) {
                var swBtn = el("button", "mini-btn accent", "Switch");
                swBtn.type = "button";
                swBtn.addEventListener("click", function () { switchAccount(a.owner); });
                actions.appendChild(swBtn);
            } else {
                actions.appendChild(el("span", "badge", "Active"));
            }
            if (!a.is_primary) {
                var unBtn = el("button", "mini-btn", "Unlink");
                unBtn.type = "button";
                unBtn.addEventListener("click", function () {
                    api("/v1/profile/link-account/" + encodeURIComponent(a.owner), { method: "DELETE" })
                        .then(function () {
                            showToast("Account unlinked.");
                            window.location.reload();
                        })
                        .catch(function (err) { showToast(err.message, true); });
                });
                actions.appendChild(unBtn);
            }
            row.append(left, actions);
            host.appendChild(row);
        });
    }

    function switchAccount(targetOwner) {
        if (!targetOwner) return;
        api("/v1/profile/switch-account", {
            method: "POST",
            body: JSON.stringify({ owner: targetOwner }),
        })
            .then(function () { window.location.reload(); })
            .catch(function (err) { showToast(err.message, true); });
    }

    if (openLinkAcctBtn && linkAcctDialog) {
        openLinkAcctBtn.addEventListener("click", function () {
            renderLinkedAccountsDialog(profileState && profileState.linked_accounts);
            linkAcctDialog.showModal();
        });
    }

    if (linkKeyForm) {
        linkKeyForm.addEventListener("submit", function (e) {
            e.preventDefault();
            var keyInput = document.getElementById("link-acct-key");
            var labelInput = document.getElementById("link-acct-label");
            var rawKey = keyInput ? keyInput.value.trim() : "";
            if (!rawKey) { showToast("Enter a Coach license key to link.", true); return; }
            api("/v1/profile/link-account", {
                method: "POST",
                body: JSON.stringify({
                    license_key: rawKey,
                    label: labelInput ? labelInput.value.trim() : "",
                }),
            })
                .then(function () {
                    showToast("Arena account linked!");
                    window.location.reload();
                })
                .catch(function (err) { showToast(err.message, true); });
        });
    }

    if (createArenaForm) {
        createArenaForm.addEventListener("submit", function (e) {
            e.preventDefault();
            var nameInput = document.getElementById("new-arena-handle");
            var dname = nameInput ? nameInput.value.trim() : "";
            if (!dname) { showToast("Enter a name for the Arena profile.", true); return; }
            api("/v1/profile/link-account", {
                method: "POST",
                body: JSON.stringify({ create_arena_profile: true, display_name: dname }),
            })
                .then(function () {
                    showToast("Created linked Arena profile!");
                    window.location.reload();
                })
                .catch(function (err) { showToast(err.message, true); });
        });
    }

    root.addEventListener("click", function (e) {
        var btn = e.target && e.target.closest ? e.target.closest("button") : null;
        if (!btn) return;
        if (btn.classList.contains("js-switch-account")) {
            if (btn.getAttribute("aria-pressed") === "true") return;
            switchAccount(btn.dataset.owner);
            return;
        }
        if (btn.classList.contains("js-export-deck")) {
            var srcEl = document.getElementById(btn.dataset.exportId || "");
            openExportDialog(btn.dataset.deckName || "Deck", srcEl ? srcEl.value : "");
        } else if (btn.classList.contains("js-add-profile")) {
            cloneDeckAction(btn.dataset.deckId, "Deck", false);
        } else if (btn.classList.contains("js-add-coach")) {
            cloneDeckAction(btn.dataset.deckId, "Deck", true);
        } else if (btn.classList.contains("js-queue-own")) {
            api("/v1/decks/" + encodeURIComponent(btn.dataset.deckId) + "/queue-arena", { method: "POST", body: "{}" })
                .then(function () { showToast("Queued for Coach & Arena! Open the Coach desktop app to build/import it."); })
                .catch(function (err) { showToast(err.message, true); });
        } else if (btn.classList.contains("js-rename-deck")) {
            openRenameDialog(
                btn.dataset.deckId,
                btn.dataset.deckName || "",
                btn.dataset.isCanonicalOwner === "1",
                btn.dataset.canonicalName || btn.dataset.deckName || ""
            );
        }
    });

    // ---- Initial Load ----------------------------------------------------
    if (PAGE === "profile") {
        var initialHash = (window.location.hash || "").replace(/^#/, "");
        if (initialHash === "discover") {
            activateTab("builder");
            activateBuilderMode("meta");
        } else if (initialHash === "brew" || initialHash === "manual") {
            activateTab("builder");
            activateBuilderMode(initialHash);
        } else if (initialHash) {
            activateTab(initialHash);
        }
        loadProfile();
        renderBuilder();
    } else if (PAGE === "leaderboard") {
        loadLeaderboard();
    }
})();
