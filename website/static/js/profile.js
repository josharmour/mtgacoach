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

    // ---- Accessible Tabs -------------------------------------------------
    var tabs = Array.prototype.slice.call(root.querySelectorAll('[role="tab"]'));
    var panels = Array.prototype.slice.call(root.querySelectorAll('[role="tabpanel"]'));

    function activateTab(tabName) {
        if (!tabs.length) return;
        var chosen = tabs.find(function (t) { return t.dataset.tab === tabName; }) || tabs[0];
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
        if (chosen.dataset.tab === "discover") loadDiscover();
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
    var profileState = { profile: null, decks: [] };

    function renderProfile(data) {
        profileState = data;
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

        var decksBody = document.getElementById("my-decks-body");
        if (decksBody) {
            clear(decksBody);
            var decks = data.decks || [];
            if (!decks.length) {
                var emptyTr = el("tr");
                var emptyTd = el("td", "muted", "No decks synced yet. Open Coach with Arena or build a deck in the Deck Builder.");
                emptyTd.colSpan = 6;
                emptyTr.appendChild(emptyTd);
                decksBody.appendChild(emptyTr);
            } else {
                decks.forEach(function (d) {
                    var tr = el("tr");
                    var th = el("th");
                    var dLink = el("a", "deck-link", d.name);
                    dLink.href = "/decks/" + encodeURIComponent(d.slug);
                    th.appendChild(dLink);
                    th.appendChild(el("span", "muted small", " (" + d.card_count + ")"));
                    if (d.is_nicknamed && d.canonical_name) {
                        th.appendChild(el("div", "muted small", "Canonical: " + d.canonical_name));
                    }
                    tr.appendChild(th);

                    var tdFmt = el("td", "", d.format);
                    tdFmt.dataset.label = "Format";
                    var recText = d.games ? (fmtPct(d.win_rate) + " (" + d.wins + "W-" + d.losses + "L)") : "—";
                    var tdRec = el("td");
                    tdRec.appendChild(el("span", "", recText));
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
                    var syncLabel = d.sync_to_arena_status === "pending"
                        ? "Queued for Coach"
                        : (d.sync_to_arena_status === "synced" ? "Synced" : (d.sync_to_arena_status || "Local"));
                    var tdSync = el("td", "", syncLabel);
                    tdSync.dataset.label = "Arena Sync";

                    var tdAct = el("td");
                    tdAct.dataset.label = "Actions";
                    var actWrap = el("div", "row-actions");

                    var sendBtn = el("button", "mini-btn accent", "Send to Arena");
                    sendBtn.type = "button";
                    sendBtn.addEventListener("click", function () {
                        api("/v1/decks/" + encodeURIComponent(d.id) + "/queue-arena", { method: "POST", body: "{}" })
                            .then(function () {
                                showToast("Queued '" + d.name + "' — open Coach Desktop to build or import it in Arena.");
                                loadProfile();
                            })
                            .catch(function (err) { showToast(err.message, true); });
                    });

                    var editBtn = el("button", "mini-btn", "Edit");
                    editBtn.type = "button";
                    editBtn.addEventListener("click", function () {
                        loadDeckIntoBuilder(d);
                        activateTab("builder");
                    });

                    var renameLabel = d.is_canonical_owner ? "Rename" : "Nickname";
                    var renameBtn = el("button", "mini-btn", renameLabel);
                    renameBtn.type = "button";
                    renameBtn.addEventListener("click", function () {
                        openRenameDialog(d.id, d.name, Boolean(d.is_canonical_owner), d.canonical_name || d.name);
                    });

                    var copyBtn = el("button", "mini-btn", "Export");
                    copyBtn.type = "button";
                    copyBtn.addEventListener("click", function () { openExportDialog(d.name, d.export_text); });

                    var delBtn = el("button", "mini-btn", "Delete");
                    delBtn.type = "button";
                    delBtn.addEventListener("click", function () {
                        if (!deleteDialog) return;
                        pendingDeleteId = d.id;
                        document.getElementById("delete-dialog-title").textContent = "Delete '" + d.name + "'?";
                        deleteDialog.showModal();
                    });

                    actWrap.append(sendBtn, editBtn, renameBtn, copyBtn);
                    if (d.is_public) {
                        var shareLink = el("a", "mini-btn", "Share");
                        shareLink.href = "/decks/" + encodeURIComponent(d.slug);
                        actWrap.appendChild(shareLink);
                    }
                    actWrap.appendChild(delBtn);
                    tdAct.appendChild(actWrap);
                    tr.append(tdFmt, tdRec, tdCost, tdSync, tdAct);
                    decksBody.appendChild(tr);
                });
            }
        }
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
        list.innerHTML = "";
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
    if (jumpBtn) jumpBtn.addEventListener("click", function () { activateTab("builder"); });
    var refreshDecksBtn = document.getElementById("refresh-decks-btn");
    if (refreshDecksBtn) refreshDecksBtn.addEventListener("click", loadProfile);

    var builderCopyBtn = document.getElementById("builder-copy-btn");
    if (builderCopyBtn) {
        builderCopyBtn.addEventListener("click", function () {
            var lines = [];
            [["Commander", "commander"], ["Companion", "companion"], ["Deck", "main"], ["Sideboard", "sideboard"]].forEach(function (pair) {
                var arr = builderState.piles[pair[1]] || [];
                if (arr.length) {
                    lines.push(pair[0] + "\n" + arr.map(function (c) { return c.count + " " + c.name; }).join("\n"));
                }
            });
            openExportDialog((builderName && builderName.value) || "Deck", lines.join("\n\n"));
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
                    var saveBtn = el("button", "mini-btn", "Add to Profile");
                    saveBtn.type = "button";
                    saveBtn.addEventListener("click", function () { cloneDeckAction(d.id, d.name, false); });
                    var cloneBtn = el("button", "mini-btn accent", "Send to Coach");
                    cloneBtn.type = "button";
                    cloneBtn.addEventListener("click", function () { cloneDeckAction(d.id, d.name, true); });
                    wrap.append(saveBtn, cloneBtn);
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
        if (initialHash) activateTab(initialHash);
        loadProfile();
        renderBuilder();
    } else if (PAGE === "leaderboard") {
        loadLeaderboard();
    }
})();
