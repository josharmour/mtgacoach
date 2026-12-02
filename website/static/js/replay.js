/* mtgacoach.com — interactive turn-by-turn match replay player */
(function () {
    "use strict";

    var app = document.getElementById("replay-app");
    if (!app) return;

    var SHARE_ID = app.dataset.shareId || "";
    var CAN_DIAG = app.dataset.canDiag === "1";

    var replayData = null;
    var currentIdx = 0;
    var playTimer = null;
    var speed = 1;
    var diagLoaded = false;
    var diagRawLog = [];

    var elLoading = document.getElementById("replay-loading");
    var elError = document.getElementById("replay-error");
    var elErrorMsg = document.getElementById("replay-error-msg");
    var elStage = document.getElementById("replay-stage");
    var elLiveStatus = document.getElementById("replay-live-status");
    var elToast = document.getElementById("toast-region");

    var elScrubber = document.getElementById("step-scrubber");
    var elTurnChips = document.getElementById("turn-chips");
    var elSparkline = document.getElementById("life-sparkline");
    var elPlayLog = document.getElementById("play-log");
    var elLogCount = document.getElementById("log-count");

    var btnFirst = document.getElementById("btn-first");
    var btnPrevTurn = document.getElementById("btn-prev-turn");
    var btnPrev = document.getElementById("btn-prev");
    var btnPlay = document.getElementById("btn-play");
    var btnNext = document.getElementById("btn-next");
    var btnNextTurn = document.getElementById("btn-next-turn");
    var btnLast = document.getElementById("btn-last");
    var btnCopyShare = document.getElementById("copy-share-btn");
    var btnCopyTurn = document.getElementById("copy-turn-btn");

    var cardDialog = document.getElementById("card-inspector-dialog");
    var zoneDialog = document.getElementById("zone-inspector-dialog");

    function el(tag, cls, text) {
        var node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function clear(node) {
        while (node && node.firstChild) node.removeChild(node.firstChild);
    }

    function showToast(msg, isError) {
        if (elLiveStatus) elLiveStatus.textContent = msg;
        if (!elToast) return;
        var item = el("div", "toast" + (isError ? " error" : ""), msg);
        elToast.appendChild(item);
        setTimeout(function () { item.remove(); }, 3200);
    }

    // Light-dismiss fallback for <dialog closedby="any"> when Safari lacks closedBy
    if (!("closedBy" in HTMLDialogElement.prototype)) {
        var isOutside = function (e, dlg) {
            var r = dlg.getBoundingClientRect();
            return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
        };
        document.querySelectorAll('dialog[closedby="any"]').forEach(function (dlg) {
            var pressedOutside = false;
            dlg.addEventListener("pointerdown", function (e) { pressedOutside = isOutside(e, dlg); });
            dlg.addEventListener("pointerup", function (e) {
                if (pressedOutside && isOutside(e, dlg)) dlg.close();
            });
        });
    }

    // Roving-tabindex fallback for focusgroup="toolbar wrap"
    var toolbar = document.querySelector('[role="toolbar"]');
    if (toolbar && !("focusGroup" in HTMLElement.prototype)) {
        var tbItems = Array.prototype.slice.call(toolbar.querySelectorAll("button"));
        tbItems.forEach(function (b, i) { b.tabIndex = i === 0 ? 0 : -1; });
        toolbar.addEventListener("focusin", function (e) {
            if (tbItems.indexOf(e.target) !== -1) {
                tbItems.forEach(function (b) { b.tabIndex = b === e.target ? 0 : -1; });
            }
        });
        toolbar.addEventListener("keydown", function (e) {
            var idx = tbItems.indexOf(document.activeElement);
            if (idx === -1) return;
            var rtl = getComputedStyle(toolbar).direction === "rtl";
            var delta = 0;
            if (e.key === "ArrowRight") delta = rtl ? -1 : 1;
            else if (e.key === "ArrowLeft") delta = rtl ? 1 : -1;
            else if (e.key === "Home") { e.preventDefault(); tbItems[0].focus(); return; }
            else if (e.key === "End") { e.preventDefault(); tbItems[tbItems.length - 1].focus(); return; }
            if (delta !== 0) {
                e.preventDefault();
                var next = (idx + delta + tbItems.length) % tbItems.length;
                tbItems[next].focus();
            }
        });
    }

    function cleanTypeLine(raw) {
        return String(raw || "")
            .replace(/\b(?:CardType|SubType|SuperType)_([A-Za-z0-9_]+)/g, function (_, s) {
                return s.replace(/_/g, " ");
            })
            .trim();
    }

    function fallbackArtLabel(c, gid) {
        if (!c) return "Card";
        var cleaned = cleanTypeLine(c.type);
        if (cleaned) return cleaned;
        if (c.is_token || c.token === true) return "Token";
        return c.name || (gid ? "Card #" + gid : "Card");
    }

    function cardMeta(gid) {
        if (!replayData || !replayData.cards) return { name: "Card", img: "", art: "" };
        var c = replayData.cards[String(gid)];
        if (c) return c;
        return { name: "Card #" + gid, img: "", art: "" };
    }

    function cardArtUrl(c, preferCrop) {
        if (!c) return "";
        if (preferCrop && c.art) return c.art;
        return c.img || c.art || "";
    }

    function showInspectorFallback(imgEl, fbEl, c, gid) {
        if (imgEl) {
            imgEl.onerror = null;
            imgEl.removeAttribute("src");
            imgEl.hidden = true;
        }
        if (fbEl) {
            var label = fallbackArtLabel(c, gid);
            if (c && c.name && label && label !== c.name) {
                fbEl.textContent = c.name + "\n" + label;
            } else {
                fbEl.textContent = (c && c.name) || label;
            }
            fbEl.hidden = false;
        }
    }

    function openCardInspector(gid, perm) {
        if (!cardDialog) return;
        var c = cardMeta(gid);
        document.getElementById("inspector-card-name").textContent = c.name || ("Card #" + gid);
        var metaBits = [];
        if (c.cost) metaBits.push(c.cost);
        var cleanType = cleanTypeLine(c.type);
        if (cleanType) metaBits.push(cleanType);
        if (c.rarity) metaBits.push(c.rarity);
        document.getElementById("inspector-meta").textContent = metaBits.join(" · ");

        var statusEl = document.getElementById("inspector-status");
        var statusBits = [];
        if (perm) {
            if (perm.p !== undefined && perm.p !== null && perm.t !== undefined && perm.t !== null) {
                statusBits.push("P/T: " + perm.p + "/" + perm.t + (perm.dmg ? " (" + perm.dmg + " dmg)" : ""));
            }
            if (perm.tapped) statusBits.push("Tapped");
            if (perm.atk) statusBits.push("Attacking");
            if (perm.blk && perm.blk.length) statusBits.push("Blocking");
            if (perm.ctr) {
                Object.keys(perm.ctr).forEach(function (k) {
                    statusBits.push(k + " ×" + perm.ctr[k]);
                });
            }
        }
        if (statusBits.length) {
            statusEl.textContent = statusBits.join(" · ");
            statusEl.hidden = false;
        } else {
            statusEl.hidden = true;
        }

        document.getElementById("inspector-oracle").textContent = c.text || "Oracle text unavailable.";
        var imgEl = document.getElementById("inspector-img");
        var fbEl = document.getElementById("inspector-art-fallback");
        var url = cardArtUrl(c, false);
        if (url) {
            if (fbEl) fbEl.hidden = true;
            imgEl.hidden = false;
            imgEl.onerror = function () { showInspectorFallback(imgEl, fbEl, c, gid); };
            imgEl.src = url;
            imgEl.alt = c.name || "Card artwork";
        } else {
            showInspectorFallback(imgEl, fbEl, c, gid);
        }
        cardDialog.showModal();
    }

    function openZoneInspector(title, items) {
        if (!zoneDialog) return;
        document.getElementById("zone-dialog-title").textContent = title + " (" + items.length + ")";
        var grid = document.getElementById("zone-dialog-grid");
        clear(grid);
        if (!items.length) {
            grid.appendChild(el("p", "muted small", "No cards in this zone at this step."));
        } else {
            items.forEach(function (item) {
                var c = cardMeta(item.gid);
                var btn = el("button", "zone-card-item");
                btn.type = "button";
                btn.title = c.name || "Card";
                var url = cardArtUrl(c, false);
                if (url) {
                    btn.appendChild(makeCardImg(url, c.name || "Card", true, c.name || "Card"));
                } else {
                    btn.appendChild(el("div", "art-fallback", c.name || "Card"));
                }
                btn.addEventListener("click", function () {
                    zoneDialog.close();
                    openCardInspector(item.gid, null);
                });
                grid.appendChild(btn);
            });
        }
        zoneDialog.showModal();
    }

    function renderColorPips(host, colors) {
        clear(host);
        String(colors || "").split("").forEach(function (c) {
            if ("WUBRG".indexOf(c) !== -1) {
                host.appendChild(el("span", "pip pip-" + c));
            }
        });
    }

    function makeCardImg(url, altText, lazy, fallbackText) {
        var img = document.createElement("img");
        img.src = url || "";
        img.alt = altText || "Card";
        if (lazy) img.loading = "lazy";
        img.addEventListener("error", function () {
            if (!img.parentNode) return;
            var fb = el("div", "art-fallback", fallbackText || altText || "Card");
            img.parentNode.replaceChild(fb, img);
        });
        return img;
    }

    function renderPermanentTile(perm, count) {
        var c = cardMeta(perm.gid);
        var cls = "perm-card";
        if (perm.land) cls += " is-land";
        if (perm.tapped) cls += " is-tapped";
        if (perm.atk) cls += " is-attacking";
        if (perm.blk && perm.blk.length) cls += " is-blocking";

        var btn = el("button", cls);
        btn.type = "button";
        btn.title = (c.name || "Card") + (count > 1 ? " ×" + count : "") + (perm.tapped ? " (tapped)" : "");

        var artWrap = el("div", "perm-art-wrap");
        var url = cardArtUrl(c, true);
        var fbLabel = fallbackArtLabel(c, perm.gid);
        if (url) {
            artWrap.appendChild(makeCardImg(url, c.name || "Card", true, fbLabel));
        } else {
            artWrap.appendChild(el("div", "art-fallback", fbLabel));
        }

        if (count && count > 1) {
            artWrap.appendChild(el("span", "perm-stack-count", "×" + count));
        }

        var tags = el("div", "perm-tag-row");
        if (perm.atk) tags.appendChild(el("span", "perm-tag atk", "ATK"));
        if (perm.blk && perm.blk.length) tags.appendChild(el("span", "perm-tag blk", "BLK"));
        if (perm.ctr) {
            Object.keys(perm.ctr).slice(0, 2).forEach(function (k) {
                tags.appendChild(el("span", "perm-tag ctr", k + " " + perm.ctr[k]));
            });
        }
        if (tags.childNodes.length) artWrap.appendChild(tags);

        if (perm.p !== undefined && perm.p !== null && perm.t !== undefined && perm.t !== null) {
            var ptText = perm.p + "/" + perm.t;
            if (perm.dmg) ptText += " (-" + perm.dmg + ")";
            artWrap.appendChild(el("span", "perm-pt" + (perm.dmg ? " damaged" : ""), ptText));
        }

        btn.appendChild(artWrap);
        btn.appendChild(el("div", "perm-name-bar", c.name || ("Card #" + perm.gid)));
        btn.addEventListener("click", function () { openCardInspector(perm.gid, perm); });
        return btn;
    }

    function permGroupKey(p) {
        var ctrKey = "";
        if (p.ctr) {
            ctrKey = Object.keys(p.ctr).sort().map(function (k) { return k + ":" + p.ctr[k]; }).join(",");
        }
        if (p.land) {
            return "L|" + String(p.gid) + "|" + (p.tapped ? "1" : "0") + "|" + ctrKey;
        }
        var blkKey = (p.blk && p.blk.length) ? p.blk.join(",") : "";
        return [
            "P",
            String(p.gid),
            p.tapped ? "1" : "0",
            p.atk ? "1" : "0",
            p.sick ? "1" : "0",
            p.p !== undefined && p.p !== null ? String(p.p) : "",
            p.t !== undefined && p.t !== null ? String(p.t) : "",
            p.dmg ? String(p.dmg) : "",
            blkKey,
            ctrKey,
        ].join("|");
    }

    function renderBattlefield(perms, permsHost, landsHost) {
        clear(permsHost);
        clear(landsHost);
        var permGroups = {};
        var permOrder = [];
        var landGroups = {};
        var landOrder = [];

        (perms || []).forEach(function (p) {
            var key = permGroupKey(p);
            if (p.land) {
                if (!landGroups[key]) {
                    landGroups[key] = { perm: p, count: 0 };
                    landOrder.push(key);
                }
                landGroups[key].count += 1;
            } else {
                if (!permGroups[key]) {
                    permGroups[key] = { perm: p, count: 0 };
                    permOrder.push(key);
                }
                permGroups[key].count += 1;
            }
        });

        if (!permOrder.length) {
            permsHost.appendChild(el("span", "empty-zone-hint", "No nonland permanents"));
        } else {
            permOrder.forEach(function (k) {
                permsHost.appendChild(renderPermanentTile(permGroups[k].perm, permGroups[k].count));
            });
        }

        if (!landOrder.length) {
            landsHost.appendChild(el("span", "empty-zone-hint", "No lands"));
        } else {
            landOrder.forEach(function (k) {
                landsHost.appendChild(renderPermanentTile(landGroups[k].perm, landGroups[k].count));
            });
        }
    }

    function renderLifeSparkline(steps) {
        clear(elSparkline);
        if (!steps || steps.length < 2) {
            if (elSparkline) elSparkline.hidden = true;
            return;
        }
        if (elSparkline) elSparkline.hidden = false;
        var w = 600, h = 44, pad = 4;
        var maxLife = 20;
        steps.forEach(function (s) {
            if (s.you.life > maxLife) maxLife = s.you.life;
            if (s.opp.life > maxLife) maxLife = s.opp.life;
        });
        maxLife = Math.max(20, maxLife + 2);
        var xAt = function (i) { return pad + (i / (steps.length - 1)) * (w - pad * 2); };
        var yAt = function (v) { return h - pad - (Math.max(0, v) / maxLife) * (h - pad * 2); };

        var youPts = steps.map(function (s, i) { return xAt(i).toFixed(1) + "," + yAt(s.you.life).toFixed(1); }).join(" ");
        var oppPts = steps.map(function (s, i) { return xAt(i).toFixed(1) + "," + yAt(s.opp.life).toFixed(1); }).join(" ");

        var ns = "http://www.w3.org/2000/svg";
        var svg = document.createElementNS(ns, "svg");
        svg.setAttribute("viewBox", "0 0 " + w + " " + h);
        svg.setAttribute("preserveAspectRatio", "none");

        var oppLine = document.createElementNS(ns, "polyline");
        oppLine.setAttribute("fill", "none");
        oppLine.setAttribute("stroke", "#e07668");
        oppLine.setAttribute("stroke-width", "1.8");
        oppLine.setAttribute("points", oppPts);

        var youLine = document.createElementNS(ns, "polyline");
        youLine.setAttribute("fill", "none");
        youLine.setAttribute("stroke", "#7fb069");
        youLine.setAttribute("stroke-width", "2.1");
        youLine.setAttribute("points", youPts);

        var marker = document.createElementNS(ns, "line");
        marker.setAttribute("id", "spark-cursor");
        marker.setAttribute("y1", "0");
        marker.setAttribute("y2", String(h));
        marker.setAttribute("stroke", "#d4a13c");
        marker.setAttribute("stroke-width", "2");

        svg.append(oppLine, youLine, marker);
        elSparkline.appendChild(svg);
    }

    function updateSparkCursor() {
        var cursor = document.getElementById("spark-cursor");
        if (!cursor || !replayData || replayData.steps.length < 2) return;
        var x = 4 + (currentIdx / (replayData.steps.length - 1)) * (600 - 8);
        cursor.setAttribute("x1", x.toFixed(1));
        cursor.setAttribute("x2", x.toFixed(1));
    }

    function buildTurnChips(steps) {
        clear(elTurnChips);
        var seen = {};
        steps.forEach(function (st, idx) {
            if (!seen[st.t]) {
                seen[st.t] = idx;
                var chip = el("button", "turn-chip", "T" + st.t);
                chip.type = "button";
                chip.dataset.turn = String(st.t);
                chip.addEventListener("click", function () {
                    pause();
                    goToStep(idx);
                });
                elTurnChips.appendChild(chip);
            }
        });
    }

    function buildPlayLog(steps) {
        clear(elPlayLog);
        elLogCount.textContent = steps.length + " steps";
        var lastTurn = -1;
        steps.forEach(function (st, idx) {
            if (st.t !== lastTurn) {
                lastTurn = st.t;
                var who = st.active === "you" ? "Your Turn" : "Opponent's Turn";
                elPlayLog.appendChild(el("div", "log-turn-head", "Turn " + st.t + " · " + who));
            }
            var summary = (st.events && st.events.length)
                ? st.events.map(function (e) { return e.text; }).join(" · ")
                : ("Phase: " + st.phase);
            var btn = el("button", "log-entry");
            btn.type = "button";
            btn.dataset.step = String(idx);
            btn.appendChild(el("span", "log-phase", st.phase));
            btn.appendChild(document.createTextNode(summary));
            btn.addEventListener("click", function () {
                pause();
                goToStep(idx);
            });
            elPlayLog.appendChild(btn);
        });
    }

    function setBtnDisabled(btn, isDisabled) {
        if (!btn) return;
        btn.setAttribute("aria-disabled", isDisabled ? "true" : "false");
    }

    function renderStep(idx) {
        if (!replayData || !replayData.steps.length) return;
        idx = Math.max(0, Math.min(idx, replayData.steps.length - 1));
        currentIdx = idx;
        var st = replayData.steps[idx];
        var prev = idx > 0 ? replayData.steps[idx - 1] : null;

        // Header / Turn / Phase
        document.getElementById("turn-badge").textContent = "Turn " + st.t;
        document.getElementById("active-badge").textContent = st.active === "you" ? "Your Turn" : "Opponent's Turn";
        document.getElementById("phase-badge").textContent = st.phase;
        document.getElementById("step-counter").textContent = (idx + 1) + " / " + replayData.steps.length;
        document.getElementById("you-active-dot").hidden = st.active !== "you";
        document.getElementById("opp-active-dot").hidden = st.active !== "opp";

        if (btnCopyTurn) btnCopyTurn.textContent = "Copy Turn " + st.t + " Link";

        document.querySelectorAll("#phase-pips span").forEach(function (sp) {
            sp.classList.toggle("is-current", sp.dataset.p === st.phase_raw);
        });

        // Life totals + deltas
        var youLifeEl = document.getElementById("you-life");
        var oppLifeEl = document.getElementById("opp-life");
        var youDeltaEl = document.getElementById("you-life-delta");
        var oppDeltaEl = document.getElementById("opp-life-delta");
        youLifeEl.textContent = String(st.you.life);
        oppLifeEl.textContent = String(st.opp.life);
        if (youLifeEl.parentElement) youLifeEl.parentElement.classList.toggle("is-dead", Number(st.you.life) <= 0);
        if (oppLifeEl.parentElement) oppLifeEl.parentElement.classList.toggle("is-dead", Number(st.opp.life) <= 0);

        var applyDelta = function (node, cur, old) {
            if (old === null || cur === old) {
                node.hidden = true;
                return;
            }
            var d = cur - old;
            node.textContent = (d > 0 ? "+" : "") + d;
            node.className = "life-delta " + (d > 0 ? "pos" : "neg");
            node.hidden = false;
        };
        applyDelta(youDeltaEl, st.you.life, prev ? prev.you.life : null);
        applyDelta(oppDeltaEl, st.opp.life, prev ? prev.opp.life : null);

        // Zone counts
        document.getElementById("you-lib-n").textContent = String(st.you.lib || 0);
        document.getElementById("you-gy-n").textContent = String((st.you.gy || []).length);
        document.getElementById("you-ex-n").textContent = String((st.you.ex || []).length);
        var youCmdBtn = document.getElementById("you-cmd-btn");
        youCmdBtn.hidden = !(st.you.cmd && st.you.cmd.length);
        document.getElementById("you-cmd-n").textContent = String((st.you.cmd || []).length);

        document.getElementById("opp-lib-n").textContent = String(st.opp.lib || 0);
        document.getElementById("opp-gy-n").textContent = String((st.opp.gy || []).length);
        document.getElementById("opp-ex-n").textContent = String((st.opp.ex || []).length);
        var oppCmdBtn = document.getElementById("opp-cmd-btn");
        oppCmdBtn.hidden = !(st.opp.cmd && st.opp.cmd.length);
        document.getElementById("opp-cmd-n").textContent = String((st.opp.cmd || []).length);

        // Opponent hand fan
        var oppFan = document.getElementById("opp-hand-fan");
        clear(oppFan);
        var rev = st.opp.hand_rev || [];
        var hiddenCount = Math.max(0, (st.opp.hand_n || 0) - rev.length);
        for (var b = 0; b < Math.min(hiddenCount, 10); b++) {
            oppFan.appendChild(el("span", "card-back-mini"));
        }
        rev.forEach(function (rc) {
            var c = cardMeta(rc.gid);
            var chip = el("button", "stack-chip", c.name);
            chip.type = "button";
            chip.addEventListener("click", function () { openCardInspector(rc.gid, null); });
            oppFan.appendChild(chip);
        });
        oppFan.appendChild(el("span", "opp-hand-count", (st.opp.hand_n || 0) + " in hand"));

        // Battlefields
        renderBattlefield(st.opp.bf, document.getElementById("opp-perms"), document.getElementById("opp-lands"));
        renderBattlefield(st.you.bf, document.getElementById("you-perms"), document.getElementById("you-lands"));

        // Stack tray
        var stackTray = document.getElementById("stack-tray");
        var stackItems = document.getElementById("stack-items");
        clear(stackItems);
        if (st.stack && st.stack.length) {
            stackTray.hidden = false;
            st.stack.forEach(function (s) {
                var c = cardMeta(s.gid);
                var chip = el("button", "stack-chip");
                chip.type = "button";
                var stackUrl = cardArtUrl(c, true);
                if (stackUrl) {
                    var img = document.createElement("img");
                    img.onerror = function () { img.remove(); };
                    img.src = stackUrl;
                    img.alt = "";
                    chip.appendChild(img);
                }
                chip.appendChild(document.createTextNode((s.ctrl === "you" ? "You: " : "Opp: ") + (c.name || "Spell")));
                chip.addEventListener("click", function () { openCardInspector(s.gid, null); });
                stackItems.appendChild(chip);
            });
        } else {
            stackTray.hidden = true;
        }

        // Combat tray
        var combatTray = document.getElementById("combat-tray");
        var combatItems = document.getElementById("combat-items");
        clear(combatItems);
        var allPerms = (st.you.bf || []).concat(st.opp.bf || []);
        var attackers = allPerms.filter(function (p) { return p.atk; });
        if (attackers.length) {
            combatTray.hidden = false;
            var blockersByAtk = {};
            allPerms.forEach(function (p) {
                (p.blk || []).forEach(function (aid) {
                    if (!blockersByAtk[aid]) blockersByAtk[aid] = [];
                    blockersByAtk[aid].push(p);
                });
            });
            attackers.forEach(function (a) {
                var ac = cardMeta(a.gid);
                var blks = blockersByAtk[a.iid] || [];
                var label = (ac.name || "Attacker") + (a.p !== undefined && a.p !== null ? " (" + a.p + "/" + a.t + ")" : "");
                if (blks.length) {
                    label += " → blocked by " + blks.map(function (bk) { return cardMeta(bk.gid).name; }).join(", ");
                } else {
                    label += " (unblocked)";
                }
                combatItems.appendChild(el("span", "combat-pair", label));
            });
        } else {
            combatTray.hidden = true;
        }

        // Your hand
        var handHost = document.getElementById("you-hand");
        clear(handHost);
        if (!st.you.hand || !st.you.hand.length) {
            handHost.appendChild(el("span", "empty-zone-hint", "Hand is empty"));
        } else {
            st.you.hand.forEach(function (hc) {
                var c = cardMeta(hc.gid);
                var btn = el("button", "hand-card");
                btn.type = "button";
                btn.title = c.name || "Card";
                var url = cardArtUrl(c, false);
                if (url) {
                    btn.appendChild(makeCardImg(url, c.name || "Card", false));
                } else {
                    btn.appendChild(el("div", "art-fallback", c.name || "Card"));
                }
                btn.addEventListener("click", function () { openCardInspector(hc.gid, null); });
                handHost.appendChild(btn);
            });
        }

        // Coach callout
        var coachCard = document.getElementById("coach-callout");
        if (st.coach && (st.coach.chosen || st.coach.summary)) {
            coachCard.hidden = false;
            document.getElementById("coach-kind").textContent = st.coach.kind || "Decision";
            document.getElementById("coach-chosen").textContent = st.coach.chosen || "";
            document.getElementById("coach-summary").textContent = st.coach.summary || "";
        } else {
            coachCard.hidden = true;
        }

        // Scrubber + turn chips + log highlight
        elScrubber.value = String(idx);
        updateSparkCursor();

        elTurnChips.querySelectorAll(".turn-chip").forEach(function (c) {
            c.classList.toggle("is-active", Number(c.dataset.turn) === st.t);
        });

        var activeEntry = null;
        elPlayLog.querySelectorAll(".log-entry").forEach(function (node) {
            var isCur = Number(node.dataset.step) === idx;
            node.classList.toggle("is-active", isCur);
            if (isCur) activeEntry = node;
        });
        if (activeEntry && elPlayLog) {
            var targetTop = activeEntry.offsetTop - elPlayLog.offsetTop - Math.max(0, (elPlayLog.clientHeight - activeEntry.offsetHeight) / 2);
            elPlayLog.scrollTop = Math.max(0, targetTop);
        }

        var atStart = idx <= 0;
        var atEnd = idx >= replayData.steps.length - 1;
        setBtnDisabled(btnFirst, atStart);
        setBtnDisabled(btnPrevTurn, atStart);
        setBtnDisabled(btnPrev, atStart);
        setBtnDisabled(btnNext, atEnd);
        setBtnDisabled(btnNextTurn, atEnd);
        setBtnDisabled(btnLast, atEnd);
    }

    function goToStep(idx) {
        renderStep(idx);
    }

    function jumpTurn(delta) {
        if (!replayData) return;
        var curTurn = replayData.steps[currentIdx].t;
        var targetTurn = curTurn + delta;
        if (delta > 0) {
            for (var i = currentIdx + 1; i < replayData.steps.length; i++) {
                if (replayData.steps[i].t >= targetTurn) { goToStep(i); return; }
            }
            goToStep(replayData.steps.length - 1);
        } else {
            for (var j = currentIdx - 1; j >= 0; j--) {
                if (replayData.steps[j].t <= targetTurn) {
                    while (j > 0 && replayData.steps[j - 1].t === replayData.steps[j].t) j--;
                    goToStep(j);
                    return;
                }
            }
            goToStep(0);
        }
    }

    function pause() {
        if (playTimer) {
            clearInterval(playTimer);
            playTimer = null;
        }
        if (btnPlay) {
            btnPlay.textContent = "▶ Play";
            btnPlay.setAttribute("aria-label", "Play replay");
        }
    }

    function play() {
        if (!replayData || !replayData.steps.length) return;
        if (currentIdx >= replayData.steps.length - 1) currentIdx = 0;
        pause();
        btnPlay.textContent = "⏸ Pause";
        btnPlay.setAttribute("aria-label", "Pause replay");
        var ms = Math.max(250, Math.round(1400 / speed));
        playTimer = setInterval(function () {
            if (currentIdx >= replayData.steps.length - 1) {
                pause();
                return;
            }
            renderStep(currentIdx + 1);
        }, ms);
    }

    // Bind controls
    btnFirst.addEventListener("click", function () { if (this.getAttribute("aria-disabled") === "true") return; pause(); goToStep(0); });
    btnPrevTurn.addEventListener("click", function () { if (this.getAttribute("aria-disabled") === "true") return; pause(); jumpTurn(-1); });
    btnPrev.addEventListener("click", function () { if (this.getAttribute("aria-disabled") === "true") return; pause(); goToStep(currentIdx - 1); });
    btnPlay.addEventListener("click", function () { if (playTimer) pause(); else play(); });
    btnNext.addEventListener("click", function () { if (this.getAttribute("aria-disabled") === "true") return; pause(); goToStep(currentIdx + 1); });
    btnNextTurn.addEventListener("click", function () { if (this.getAttribute("aria-disabled") === "true") return; pause(); jumpTurn(1); });
    btnLast.addEventListener("click", function () { if (this.getAttribute("aria-disabled") === "true") return; pause(); goToStep(replayData.steps.length - 1); });

    elScrubber.addEventListener("input", function () {
        pause();
        goToStep(Number(this.value));
    });

    document.querySelectorAll(".speed-btn").forEach(function (btn) {
        btn.addEventListener("click", function () {
            speed = Number(btn.dataset.speed) || 1;
            document.querySelectorAll(".speed-btn").forEach(function (b) {
                b.setAttribute("aria-pressed", b === btn ? "true" : "false");
            });
            if (playTimer) play();
        });
    });

    // Zone inspector buttons
    document.getElementById("you-gy-btn").addEventListener("click", function () {
        if (replayData) openZoneInspector("Your Graveyard", replayData.steps[currentIdx].you.gy || []);
    });
    document.getElementById("you-ex-btn").addEventListener("click", function () {
        if (replayData) openZoneInspector("Your Exile", replayData.steps[currentIdx].you.ex || []);
    });
    document.getElementById("you-cmd-btn").addEventListener("click", function () {
        if (replayData) openZoneInspector("Your Command Zone", replayData.steps[currentIdx].you.cmd || []);
    });
    document.getElementById("opp-gy-btn").addEventListener("click", function () {
        if (replayData) openZoneInspector("Opponent's Graveyard", replayData.steps[currentIdx].opp.gy || []);
    });
    document.getElementById("opp-ex-btn").addEventListener("click", function () {
        if (replayData) openZoneInspector("Opponent's Exile", replayData.steps[currentIdx].opp.ex || []);
    });
    document.getElementById("opp-cmd-btn").addEventListener("click", function () {
        if (replayData) openZoneInspector("Opponent's Command Zone", replayData.steps[currentIdx].opp.cmd || []);
    });

    // Share link buttons
    function copyLink(url, label) {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(url)
                .then(function () { showToast(label); })
                .catch(function () { showToast("Copy failed — copy URL from address bar.", true); });
        } else {
            showToast("Copy URL from address bar.", true);
        }
    }

    if (btnCopyShare) {
        btnCopyShare.addEventListener("click", function () {
            var base = window.location.origin + "/matches/" + encodeURIComponent(SHARE_ID);
            copyLink(base, "Share link copied for Discord!");
        });
    }
    if (btnCopyTurn) {
        btnCopyTurn.addEventListener("click", function () {
            var st = replayData && replayData.steps[currentIdx];
            var turnParam = st ? ("?t=" + st.t + "&s=" + currentIdx) : "";
            var url = window.location.origin + "/matches/" + encodeURIComponent(SHARE_ID) + turnParam;
            copyLink(url, "Copied link to Turn " + (st ? st.t : 1) + "!");
        });
    }

    // Keyboard shortcuts
    document.addEventListener("keydown", function (e) {
        if (!replayData) return;
        var tag = (document.activeElement && document.activeElement.tagName || "").toLowerCase();
        if (tag === "input" || tag === "textarea" || tag === "select") return;
        if (cardDialog && cardDialog.open) return;
        if (zoneDialog && zoneDialog.open) return;

        if (e.key === " ") { e.preventDefault(); if (playTimer) pause(); else play(); }
        else if (e.key === "ArrowRight" && e.shiftKey) { e.preventDefault(); pause(); jumpTurn(1); }
        else if (e.key === "ArrowLeft" && e.shiftKey) { e.preventDefault(); pause(); jumpTurn(-1); }
        else if (e.key === "ArrowRight") { e.preventDefault(); pause(); goToStep(currentIdx + 1); }
        else if (e.key === "ArrowLeft") { e.preventDefault(); pause(); goToStep(currentIdx - 1); }
        else if (e.key === "Home") { e.preventDefault(); pause(); goToStep(0); }
        else if (e.key === "End") { e.preventDefault(); pause(); goToStep(replayData.steps.length - 1); }
    });

    // Private Full Bug Diagnostics (owner & admins only)
    var diagBtn = document.getElementById("open-diag-btn");
    var diagDrawer = document.getElementById("diag-drawer");
    var closeDiagBtn = document.getElementById("close-diag-btn");
    var diagFilter = document.getElementById("diag-log-filter");

    function renderDiagLog(query) {
        var pre = document.getElementById("diag-log");
        if (!pre) return;
        var q = String(query || "").trim().toLowerCase();
        var lines = q
            ? diagRawLog.filter(function (ln) { return ln.toLowerCase().indexOf(q) !== -1; })
            : diagRawLog;
        pre.textContent = lines.length ? lines.join("\n") : "(No matching log lines)";
    }

    function loadDiagnostics() {
        if (diagLoaded || !CAN_DIAG) return;
        diagLoaded = true;
        fetch("/v1/replays/" + encodeURIComponent(SHARE_ID) + "/diagnostics", { credentials: "same-origin" })
            .then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
            })
            .then(function (d) {
                document.getElementById("diag-title").textContent = "[" + (d.bug_id || "BUG") + "] " + (d.title || "Bug Report");
                document.getElementById("diag-meta").textContent = [d.category, d.app_version, d.platform].filter(Boolean).join(" · ");
                document.getElementById("diag-note").textContent = d.note || "";
                var tLink = document.getElementById("diag-thread-link");
                if (tLink && d.thread_url) {
                    tLink.href = d.thread_url;
                    tLink.hidden = false;
                }

                var shotsHost = document.getElementById("diag-shots");
                clear(shotsHost);
                if (d.screenshots && d.screenshots.length) {
                    shotsHost.hidden = false;
                    d.screenshots.forEach(function (s) {
                        var a = el("a", "diag-shot-link");
                        a.href = s.url;
                        a.target = "_blank";
                        a.rel = "noopener noreferrer";
                        var img = document.createElement("img");
                        img.src = s.url;
                        img.alt = s.name || "Bug screenshot";
                        img.loading = "lazy";
                        a.appendChild(img);
                        shotsHost.appendChild(a);
                    });
                }

                var decs = d.decisions || [];
                document.getElementById("diag-dec-count").textContent = String(decs.length);
                var decHost = document.getElementById("diag-decisions");
                clear(decHost);
                if (!decs.length) {
                    decHost.appendChild(el("p", "muted small", "No decision packet entries captured."));
                } else {
                    decs.forEach(function (dec, i) {
                        var box = el("div", "diag-dec-item");
                        var tNum = (dec.turn && typeof dec.turn === "object") ? dec.turn.turn_number : dec.turn;
                        var dKind = dec.decision_type || dec.type || (dec.pending_decision && dec.pending_decision.request_type) || "";
                        var dChosen = dec.chosen || dec.chosen_action || (dec.explanation ? String(dec.explanation).slice(0, 120) : "");
                        var head = el("strong", "", "#" + (i + 1) + " · T" + (tNum || "?") + " " + dKind + " — " + dChosen);
                        box.appendChild(head);
                        var detail = Object.assign({}, dec);
                        delete detail.state_snapshot;
                        delete detail.snapshot;
                        box.appendChild(el("pre", "", JSON.stringify(detail, null, 2)));
                        decHost.appendChild(box);
                    });
                }

                diagRawLog = d.coach_log || [];
                renderDiagLog("");
            })
            .catch(function (err) {
                document.getElementById("diag-title").textContent = "Could not load private diagnostics (" + err.message + ")";
            });
    }

    if (diagBtn && diagDrawer) {
        diagBtn.addEventListener("click", function () {
            var opening = diagDrawer.hidden;
            diagDrawer.hidden = !opening;
            diagBtn.setAttribute("aria-expanded", opening ? "true" : "false");
            if (opening) {
                loadDiagnostics();
                diagDrawer.scrollIntoView({ behavior: "smooth", block: "start" });
            }
        });
    }
    if (closeDiagBtn && diagDrawer) {
        closeDiagBtn.addEventListener("click", function () {
            diagDrawer.hidden = true;
            if (diagBtn) diagBtn.setAttribute("aria-expanded", "false");
        });
    }
    if (diagFilter) {
        diagFilter.addEventListener("input", function () { renderDiagLog(this.value); });
    }

    // Resolve deep-link ?s=N or ?t=N from Discord shared URLs
    function initialStepIndex(steps) {
        var params = new URLSearchParams(window.location.search);
        var sParam = params.get("s");
        if (sParam !== null && /^\d+$/.test(sParam)) {
            return Math.max(0, Math.min(Number(sParam), steps.length - 1));
        }
        var tParam = params.get("t");
        if (tParam !== null && /^\d+$/.test(tParam)) {
            var wantTurn = Number(tParam);
            for (var i = 0; i < steps.length; i++) {
                if (steps[i].t >= wantTurn) return i;
            }
        }
        return 0;
    }

    // Boot: fetch lightweight replay JSON
    fetch("/v1/replays/" + encodeURIComponent(SHARE_ID), { credentials: "same-origin" })
        .then(function (resp) {
            if (!resp.ok) throw new Error("HTTP " + resp.status);
            return resp.json();
        })
        .then(function (data) {
            replayData = data;
            if (!data.steps || !data.steps.length) {
                throw new Error("Replay contains no steps.");
            }
            elScrubber.max = String(data.steps.length - 1);
            renderColorPips(document.getElementById("you-colors"), data.meta && data.meta.deck_colors);
            renderColorPips(document.getElementById("opp-colors"), data.meta && data.meta.opponent_colors);
            renderLifeSparkline(data.steps);
            buildTurnChips(data.steps);
            buildPlayLog(data.steps);
            elLoading.hidden = true;
            elStage.hidden = false;
            renderStep(initialStepIndex(data.steps));
        })
        .catch(function (err) {
            elLoading.hidden = true;
            elErrorMsg.textContent = err.message || "Replay unavailable.";
            elError.hidden = false;
        });
})();
