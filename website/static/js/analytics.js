/* mtgacoach.com interactive performance & analytics board */
(function () {
    "use strict";

    var root = document.getElementById("profile-app");
    var board = document.getElementById("analytics-board");
    if (!root || !board) return;

    var PAGE = root.dataset.page || "profile";
    var HANDLE = root.dataset.playerHandle || "";
    if (PAGE !== "profile" && PAGE !== "player_profile") return;

    var SVG_NS = "http://www.w3.org/2000/svg";
    var RING_CIRC = 301.5929; // 2 * pi * 48

    var state = {
        raw: null,
        window: "30d",
        fmt: "all",
        mode: "all",
        deck: "",
        chart: "trend",
        cursorIdx: -1,
    };

    var subtitleEl = document.getElementById("ana-subtitle");
    var formatSel = document.getElementById("ana-format");
    var modeSel = document.getElementById("ana-mode");
    var clearDeckBtn = document.getElementById("ana-clear-deck");

    var ringFill = document.getElementById("ana-ring-fill");
    var ringPct = document.getElementById("ana-ring-pct");
    var ringWl = document.getElementById("ana-ring-wl");
    var streakChip = document.getElementById("ana-streak-chip");
    var peakChip = document.getElementById("ana-peak-chip");
    var gamesNote = document.getElementById("ana-games-note");

    var turnsMeta = document.getElementById("ana-turns-meta");
    var apBar = document.getElementById("ana-ap-bar");
    var apVal = document.getElementById("ana-ap-val");
    var manBar = document.getElementById("ana-man-bar");
    var manVal = document.getElementById("ana-man-val");
    var splitCaption = document.getElementById("ana-split-caption");

    var formSummary = document.getElementById("ana-form-summary");
    var formRibbon = document.getElementById("ana-form-ribbon");
    var fmtBars = document.getElementById("ana-fmt-bars");

    var deckCountEl = document.getElementById("ana-deck-count");
    var deckListEl = document.getElementById("ana-deck-list");
    var readoutEl = document.getElementById("ana-readout");
    var svgHost = document.getElementById("ana-svg-host");
    var chartCaption = document.getElementById("ana-chart-caption");
    var colCard = document.getElementById("ana-collection-card");
    var colTotals = document.getElementById("ana-collection-totals");
    var rarityGrid = document.getElementById("ana-rarity-grid");

    var winButtons = Array.prototype.slice.call(board.querySelectorAll("[data-window]"));
    var chartButtons = Array.prototype.slice.call(board.querySelectorAll("[data-chart]"));

    function el(tag, cls, text) {
        var n = document.createElement(tag);
        if (cls) n.className = cls;
        if (text !== undefined && text !== null) n.textContent = String(text);
        return n;
    }

    function svgEl(tag, attrs, text) {
        var n = document.createElementNS(SVG_NS, tag);
        if (attrs) {
            Object.keys(attrs).forEach(function (k) {
                n.setAttribute(k, String(attrs[k]));
            });
        }
        if (text !== undefined && text !== null) n.textContent = String(text);
        return n;
    }

    function clear(node) {
        while (node && node.firstChild) node.removeChild(node.firstChild);
    }

    function fmtPct(wins, games) {
        if (!games) return "—";
        return Math.round((wins / games) * 1000) / 10 + "%";
    }

    function fmtShortDate(tsSec) {
        if (!tsSec) return "—";
        var d = new Date(tsSec * 1000);
        return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
    }

    function fmtDayKey(tsSec) {
        var d = new Date(tsSec * 1000);
        var y = d.getFullYear();
        var m = String(d.getMonth() + 1).padStart(2, "0");
        var day = String(d.getDate()).padStart(2, "0");
        return y + "-" + m + "-" + day;
    }

    function fmtTitleCase(s) {
        if (!s) return "Other";
        return s.charAt(0).toUpperCase() + s.slice(1);
    }

    function filteredMatches() {
        var all = (state.raw && state.raw.matches) || [];
        var nowSec = Math.floor(Date.now() / 1000);
        var cutoff = 0;
        if (state.window === "7d") cutoff = nowSec - 7 * 86400;
        else if (state.window === "30d") cutoff = nowSec - 30 * 86400;
        else if (state.window === "90d") cutoff = nowSec - 90 * 86400;

        return all.filter(function (m) {
            if (cutoff && m.ts < cutoff) return false;
            if (state.fmt !== "all" && m.fmt !== state.fmt) return false;
            if (state.mode === "autopilot" && m.ap !== 1) return false;
            if (state.mode === "manual" && m.ap !== 0) return false;
            if (state.deck && m.deck !== state.deck) return false;
            return true;
        });
    }

    function renderSummary(matches) {
        var wins = 0;
        var losses = 0;
        var apW = 0;
        var apG = 0;
        var manW = 0;
        var manG = 0;
        var turnSum = 0;
        var turnCnt = 0;
        var fmtMap = {};

        matches.forEach(function (m) {
            if (m.win === 1) wins += 1;
            else losses += 1;
            if (m.ap === 1) {
                apG += 1;
                if (m.win === 1) apW += 1;
            } else if (m.ap === 0) {
                manG += 1;
                if (m.win === 1) manW += 1;
            }
            if (m.turns > 0) {
                turnSum += m.turns;
                turnCnt += 1;
            }
            var fk = m.fmt || "other";
            if (!fmtMap[fk]) fmtMap[fk] = { fmt: fk, wins: 0, games: 0 };
            fmtMap[fk].games += 1;
            if (m.win === 1) fmtMap[fk].wins += 1;
        });

        var games = wins + losses;
        var wrRatio = games > 0 ? wins / games : 0;
        ringPct.textContent = fmtPct(wins, games);
        ringWl.textContent = wins + "W-" + losses + "L";
        ringFill.setAttribute("stroke-dashoffset", String((RING_CIRC * (1 - wrRatio)).toFixed(2)));

        // Current streak from filtered chronological tail
        var stCh = "";
        var stLen = 0;
        for (var i = matches.length - 1; i >= 0; i--) {
            var ch = matches[i].win === 1 ? "W" : "L";
            if (!stCh) {
                stCh = ch;
                stLen = 1;
            } else if (stCh === ch) {
                stLen += 1;
            } else {
                break;
            }
        }
        streakChip.textContent = "Streak: " + (stCh ? stCh + stLen : "—");
        var peakLabel = state.fmt === "limited"
            ? (state.raw && state.raw.peak_limited_rank) || "Unranked"
            : (state.raw && state.raw.peak_constructed_rank) || "Unranked";
        peakChip.textContent = "Peak: " + peakLabel;
        gamesNote.textContent = games + " match" + (games === 1 ? "" : "es") + (state.deck ? " on " + state.deck : " in view");

        // Autoplay vs Manual
        turnsMeta.textContent = turnCnt ? "Avg " + (Math.round((turnSum / turnCnt) * 10) / 10) + " turns" : "Avg — turns";
        apBar.setAttribute("width", String(apG ? Math.round((apW / apG) * 100) : 0));
        apVal.textContent = apG ? fmtPct(apW, apG) + " (" + apW + "-" + (apG - apW) + ")" : "—";
        manBar.setAttribute("width", String(manG ? Math.round((manW / manG) * 100) : 0));
        manVal.textContent = manG ? fmtPct(manW, manG) + " (" + manW + "-" + (manG - manW) + ")" : "—";
        if (apG && manG) {
            splitCaption.textContent = apG + " Autoplay · " + manG + " Manual games";
        } else if (apG) {
            splitCaption.textContent = apG + " Autoplay games in selection";
        } else if (manG) {
            splitCaption.textContent = manG + " Manual games in selection";
        } else {
            splitCaption.textContent = "No mode-tagged games in this window";
        }

        // Last 20 form ribbon
        clear(formRibbon);
        var tail = matches.slice(-20);
        var tailW = tail.filter(function (m) { return m.win === 1; }).length;
        formSummary.textContent = tail.length ? tailW + "W-" + (tail.length - tailW) + "L (" + fmtPct(tailW, tail.length) + ")" : "No games";
        for (var j = 0; j < 20; j++) {
            var pip = el("span", "ana-pip");
            if (j < tail.length) {
                var win = tail[j].win === 1;
                pip.classList.add(win ? "is-win" : "is-loss");
                pip.setAttribute("title", (win ? "Win" : "Loss") + " · " + tail[j].deck + " (" + fmtShortDate(tail[j].ts) + ")");
            }
            formRibbon.appendChild(pip);
        }

        // Format bars (top 4)
        clear(fmtBars);
        var fmts = Object.keys(fmtMap)
            .map(function (k) { return fmtMap[k]; })
            .sort(function (a, b) { return b.games - a.games; })
            .slice(0, 4);
        fmts.forEach(function (f) {
            var row = el("div", "ana-fmt-row");
            row.appendChild(el("span", "ana-fmt-label", fmtTitleCase(f.fmt)));
            var barSvg = svgEl("svg", { class: "ana-hbar", viewBox: "0 0 100 10", preserveAspectRatio: "none", "aria-hidden": "true" });
            barSvg.appendChild(svgEl("rect", { class: "ana-hbar-bg", x: 0, y: 0, width: 100, height: 10, rx: 5 }));
            barSvg.appendChild(svgEl("rect", { class: "ana-fmt-fill", x: 0, y: 0, width: Math.round((f.wins / f.games) * 100), height: 10, rx: 5 }));
            row.appendChild(barSvg);
            row.appendChild(el("span", "ana-split-val", fmtPct(f.wins, f.games) + " · " + f.games));
            fmtBars.appendChild(row);
        });
    }

    function renderDeckRail(matchesForWindow) {
        clear(deckListEl);
        var byDeck = {};
        matchesForWindow.forEach(function (m) {
            var d = m.deck || "Unknown Deck";
            if (!byDeck[d]) byDeck[d] = { name: d, slug: m.slug || "", fmt: m.fmt, wins: 0, losses: 0, ap: 0 };
            if (m.win === 1) byDeck[d].wins += 1;
            else byDeck[d].losses += 1;
            if (m.ap === 1) byDeck[d].ap += 1;
            if (!byDeck[d].slug && m.slug) byDeck[d].slug = m.slug;
        });

        var list = Object.keys(byDeck)
            .map(function (k) { return byDeck[k]; })
            .sort(function (a, b) {
                var ga = a.wins + a.losses;
                var gb = b.wins + b.losses;
                if (gb !== ga) return gb - ga;
                return (b.wins / (gb || 1)) - (a.wins / (ga || 1));
            });

        deckCountEl.textContent = String(list.length);
        if (!list.length) {
            deckListEl.appendChild(el("li", "muted small", "No matches match these filters."));
            return;
        }

        list.slice(0, 25).forEach(function (d) {
            var games = d.wins + d.losses;
            var wr = Math.round((d.wins / games) * 100);
            var li = el("li", "ana-deck-item");
            var btn = el("button", "ana-deck-btn");
            btn.type = "button";
            btn.setAttribute("aria-pressed", state.deck === d.name ? "true" : "false");

            var top = el("span", "ana-deck-top");
            top.appendChild(el("span", "ana-deck-name", d.name));
            top.appendChild(el("span", "ana-deck-wr", fmtPct(d.wins, games)));
            btn.appendChild(top);

            var bar = svgEl("svg", { class: "ana-hbar", viewBox: "0 0 100 10", preserveAspectRatio: "none", "aria-hidden": "true" });
            bar.appendChild(svgEl("rect", { class: "ana-hbar-bg", x: 0, y: 0, width: 100, height: 10, rx: 5 }));
            bar.appendChild(svgEl("rect", { class: "ana-fmt-fill", x: 0, y: 0, width: wr, height: 10, rx: 5 }));
            btn.appendChild(bar);

            var meta = el("span", "ana-deck-meta");
            meta.appendChild(el("span", "", d.wins + "W-" + d.losses + "L · " + fmtTitleCase(d.fmt)));
            meta.appendChild(el("span", "", d.ap ? Math.round((d.ap / games) * 100) + "% AP" : "Manual"));
            btn.appendChild(meta);

            btn.addEventListener("click", function () {
                state.deck = state.deck === d.name ? "" : d.name;
                renderAll();
            });
            li.appendChild(btn);

            if (d.slug) {
                var openLink = el("a", "ana-deck-open", "↗");
                openLink.href = "/decks/" + encodeURIComponent(d.slug);
                openLink.setAttribute("aria-label", "Open deck " + d.name);
                li.appendChild(openLink);
            }
            deckListEl.appendChild(li);
        });
    }

    function renderLineChart(points, opts) {
        var W = 680;
        var H = 240;
        var padL = 44;
        var padR = 16;
        var padT = 16;
        var padB = 28;
        var plotW = W - padL - padR;
        var plotH = H - padT - padB;

        var minY = opts.minY !== undefined ? opts.minY : points[0].y;
        var maxY = opts.maxY !== undefined ? opts.maxY : points[0].y;
        for (var k = 0; k < points.length; k++) {
            if (opts.minY === undefined && points[k].y < minY) minY = points[k].y;
            if (opts.maxY === undefined && points[k].y > maxY) maxY = points[k].y;
        }
        if (opts.baseline !== undefined) {
            if (opts.minY === undefined && opts.baseline < minY) minY = opts.baseline;
            if (opts.maxY === undefined && opts.baseline > maxY) maxY = opts.baseline;
        }
        if (maxY === minY) {
            maxY += 1;
            minY -= 1;
        }
        var rangeY = maxY - minY;

        function xFor(idx) {
            if (points.length === 1) return padL + plotW / 2;
            return padL + (idx / (points.length - 1)) * plotW;
        }
        function yFor(v) {
            return padT + ((maxY - v) / rangeY) * plotH;
        }

        var svg = svgEl("svg", {
            class: "ana-chart-svg",
            viewBox: "0 0 " + W + " " + H,
            role: "img",
            tabindex: "0",
            "aria-label": opts.ariaLabel,
        });

        // Horizontal ticks (min, mid, max)
        [maxY, (maxY + minY) / 2, minY].forEach(function (tickVal) {
            var y = yFor(tickVal);
            svg.appendChild(svgEl("line", { class: "ana-grid-line", x1: padL, y1: y, x2: W - padR, y2: y }));
            svg.appendChild(svgEl("text", { class: "ana-axis-text", x: padL - 6, y: y + 4, "text-anchor": "end" }, opts.formatY(tickVal)));
        });

        if (opts.baseline !== undefined && opts.baseline >= minY && opts.baseline <= maxY) {
            svg.appendChild(svgEl("line", {
                class: "ana-zero-line",
                x1: padL,
                y1: yFor(opts.baseline),
                x2: W - padR,
                y2: yFor(opts.baseline),
            }));
        }

        var coords = points.map(function (p, i) { return [xFor(i), yFor(p.y)]; });
        var lineD = coords.map(function (c, i) { return (i === 0 ? "M" : "L") + c[0].toFixed(1) + "," + c[1].toFixed(1); }).join(" ");
        var baseY = yFor(opts.baseline !== undefined ? Math.max(minY, Math.min(maxY, opts.baseline)) : minY);
        var areaD = lineD + " L" + coords[coords.length - 1][0].toFixed(1) + "," + baseY.toFixed(1) + " L" + coords[0][0].toFixed(1) + "," + baseY.toFixed(1) + " Z";

        svg.appendChild(svgEl("path", { class: opts.areaClass || "ana-area-pos", d: areaD }));
        svg.appendChild(svgEl("path", { class: opts.lineClass || "ana-line-good", d: lineD }));

        // X axis edge labels
        svg.appendChild(svgEl("text", { class: "ana-axis-text", x: padL, y: H - 6, "text-anchor": "start" }, points[0].xLabel));
        if (points.length > 2) {
            var mid = points[Math.floor(points.length / 2)];
            svg.appendChild(svgEl("text", { class: "ana-axis-text", x: padL + plotW / 2, y: H - 6, "text-anchor": "middle" }, mid.xLabel));
        }
        svg.appendChild(svgEl("text", { class: "ana-axis-text", x: W - padR, y: H - 6, "text-anchor": "end" }, points[points.length - 1].xLabel));

        var crosshair = svgEl("line", { class: "ana-crosshair", x1: coords[coords.length - 1][0], y1: padT, x2: coords[coords.length - 1][0], y2: padT + plotH });
        var dot = svgEl("circle", { class: "ana-dot-active", cx: coords[coords.length - 1][0], cy: coords[coords.length - 1][1], r: 5 });
        svg.appendChild(crosshair);
        svg.appendChild(dot);

        function selectIndex(idx) {
            var clamped = Math.max(0, Math.min(points.length - 1, idx));
            state.cursorIdx = clamped;
            var cx = coords[clamped][0];
            var cy = coords[clamped][1];
            crosshair.setAttribute("x1", cx.toFixed(1));
            crosshair.setAttribute("x2", cx.toFixed(1));
            dot.setAttribute("cx", cx.toFixed(1));
            dot.setAttribute("cy", cy.toFixed(1));
            readoutEl.textContent = points[clamped].readout;
        }

        // Hit strip for pointer scrub + keyboard Left/Right
        var hit = svgEl("rect", { class: "ana-hit-rect", x: padL, y: padT, width: plotW, height: plotH });
        svg.appendChild(hit);

        function handlePointer(evt) {
            var rect = svg.getBoundingClientRect();
            if (!rect.width) return;
            var relX = ((evt.clientX - rect.left) / rect.width) * W;
            var ratio = (relX - padL) / plotW;
            var idx = Math.round(ratio * (points.length - 1));
            selectIndex(idx);
        }
        hit.addEventListener("pointermove", handlePointer);
        hit.addEventListener("pointerdown", handlePointer);
        svg.addEventListener("keydown", function (e) {
            if (e.key === "ArrowLeft") {
                e.preventDefault();
                selectIndex((state.cursorIdx >= 0 ? state.cursorIdx : points.length - 1) - 1);
            } else if (e.key === "ArrowRight") {
                e.preventDefault();
                selectIndex((state.cursorIdx >= 0 ? state.cursorIdx : points.length - 1) + 1);
            }
        });

        selectIndex(points.length - 1);
        clear(svgHost);
        svgHost.appendChild(svg);
    }

    function renderDailyBars(matches) {
        var dayMap = {};
        matches.forEach(function (m) {
            var dk = fmtDayKey(m.ts);
            if (!dayMap[dk]) dayMap[dk] = { key: dk, label: fmtShortDate(m.ts), wins: 0, losses: 0 };
            if (m.win === 1) dayMap[dk].wins += 1;
            else dayMap[dk].losses += 1;
        });
        var days = Object.keys(dayMap).sort().map(function (k) { return dayMap[k]; }).slice(-21);
        if (!days.length) {
            clear(svgHost);
            svgHost.appendChild(el("div", "ana-empty-note", "No matches in this filter to plot daily activity."));
            readoutEl.textContent = "No daily data";
            chartCaption.textContent = "Daily wins and losses bar chart.";
            return;
        }

        var W = 680;
        var H = 240;
        var padL = 36;
        var padR = 12;
        var padT = 16;
        var padB = 28;
        var plotW = W - padL - padR;
        var plotH = H - padT - padB;
        var maxG = Math.max.apply(null, days.map(function (d) { return d.wins + d.losses; }).concat([1]));

        var svg = svgEl("svg", {
            class: "ana-chart-svg",
            viewBox: "0 0 " + W + " " + H,
            role: "img",
            tabindex: "0",
            "aria-label": "Daily wins and losses over the last " + days.length + " active days",
        });

        [maxG, Math.ceil(maxG / 2), 0].forEach(function (tv) {
            var y = padT + (1 - tv / maxG) * plotH;
            svg.appendChild(svgEl("line", { class: "ana-grid-line", x1: padL, y1: y, x2: W - padR, y2: y }));
            svg.appendChild(svgEl("text", { class: "ana-axis-text", x: padL - 6, y: y + 4, "text-anchor": "end" }, tv));
        });

        var slotW = plotW / days.length;
        var barW = Math.max(8, Math.min(28, slotW * 0.68));
        var activeIdx = days.length - 1;

        function setDayReadout(idx) {
            var d = days[Math.max(0, Math.min(days.length - 1, idx))];
            var tot = d.wins + d.losses;
            readoutEl.textContent = d.label + ": " + d.wins + "W-" + d.losses + "L (" + fmtPct(d.wins, tot) + ")";
        }

        days.forEach(function (d, idx) {
            var tot = d.wins + d.losses;
            var x = padL + idx * slotW + (slotW - barW) / 2;
            var lossH = (d.losses / maxG) * plotH;
            var winH = (d.wins / maxG) * plotH;
            var yWin = padT + plotH - winH;
            var yLoss = yWin - lossH;

            if (d.wins > 0) {
                svg.appendChild(svgEl("rect", { class: "ana-bar-win", x: x.toFixed(1), y: yWin.toFixed(1), width: barW.toFixed(1), height: winH.toFixed(1), rx: 2 }));
            }
            if (d.losses > 0) {
                svg.appendChild(svgEl("rect", { class: "ana-bar-loss", x: x.toFixed(1), y: yLoss.toFixed(1), width: barW.toFixed(1), height: lossH.toFixed(1), rx: 2 }));
            }
            if (idx === 0 || idx === days.length - 1 || (days.length > 6 && idx === Math.floor(days.length / 2))) {
                svg.appendChild(svgEl("text", { class: "ana-axis-text", x: (x + barW / 2).toFixed(1), y: H - 6, "text-anchor": "middle" }, d.label));
            }
            var hit = svgEl("rect", { class: "ana-hit-rect", x: (padL + idx * slotW).toFixed(1), y: padT, width: slotW.toFixed(1), height: plotH });
            hit.addEventListener("pointerenter", function () { activeIdx = idx; setDayReadout(idx); });
            svg.appendChild(hit);
        });

        svg.addEventListener("keydown", function (e) {
            if (e.key === "ArrowLeft") {
                e.preventDefault();
                activeIdx = Math.max(0, activeIdx - 1);
                setDayReadout(activeIdx);
            } else if (e.key === "ArrowRight") {
                e.preventDefault();
                activeIdx = Math.min(days.length - 1, activeIdx + 1);
                setDayReadout(activeIdx);
            }
        });

        setDayReadout(activeIdx);
        clear(svgHost);
        svgHost.appendChild(svg);
        chartCaption.textContent = "Green = daily wins, terracotta = daily losses across your last " + days.length + " active days.";
    }

    function renderChart(matches) {
        if (!matches.length) {
            clear(svgHost);
            svgHost.appendChild(el("div", "ana-empty-note", "No matches found for this filter combination."));
            readoutEl.textContent = "0 matches";
            chartCaption.textContent = "Adjust timeframe, format, or deck filters above.";
            return;
        }

        if (state.chart === "daily") {
            renderDailyBars(matches);
            return;
        }

        if (state.chart === "rank") {
            var fmtRankFromScore = function (v) {
                if (v > 1100) return "Mythic #" + Math.max(1, Math.round((2000 - v) * 2));
                if (v >= 1000) return "Mythic " + Math.min(100, Math.round(v - 1000)) + "%";
                var tiers = [
                    [500, "Diamond"],
                    [400, "Platinum"],
                    [300, "Gold"],
                    [200, "Silver"],
                    [100, "Bronze"],
                ];
                for (var t = 0; t < tiers.length; t++) {
                    if (v >= tiers[t][0]) {
                        var rem = Math.max(0, Math.min(99, v - tiers[t][0]));
                        var tierNum = Math.max(1, Math.min(4, 4 - Math.floor(rem / 25)));
                        return tiers[t][1] + " " + tierNum;
                    }
                }
                return "Bronze 4";
            };

            var exactRanked = matches.filter(function (m) { return m.rank_score > 0; });
            var rPts = [];
            var estimated = false;
            var anchorLabel = (
                state.fmt === "limited"
                    ? (state.raw && state.raw.limited_rank)
                    : (state.raw && state.raw.constructed_rank)
            ) || "";
            var anchorScore = Number(
                state.fmt === "limited"
                    ? (state.raw && state.raw.limited_rank_score)
                    : (state.raw && state.raw.constructed_rank_score)
            ) || 0;

            if (exactRanked.length >= 2) {
                rPts = exactRanked.map(function (m, idx) {
                    return {
                        y: m.rank_score,
                        xLabel: fmtShortDate(m.ts),
                        readout: fmtShortDate(m.ts) + " · " + (m.rank_label || fmtRankFromScore(m.rank_score)) + " · " + (m.win ? "Win" : "Loss") + " (" + m.deck + ") [Game " + (idx + 1) + "]",
                    };
                });
            } else {
                var rankedPool = matches.filter(function (m) {
                    if (state.fmt === "limited") return m.fmt === "limited";
                    return Boolean(m.ranked) || m.rank_score > 0;
                });
                if (exactRanked.length === 1 && anchorScore <= 0) {
                    anchorScore = exactRanked[0].rank_score;
                    anchorLabel = exactRanked[0].rank_label || fmtRankFromScore(anchorScore);
                }
                if (rankedPool.length >= 2 && anchorScore > 0) {
                    estimated = true;
                    var scores = new Array(rankedPool.length);
                    var cur = anchorScore;
                    for (var i = rankedPool.length - 1; i >= 0; i--) {
                        if (rankedPool[i].rank_score > 0) {
                            cur = rankedPool[i].rank_score;
                        }
                        scores[i] = cur;
                        var step = cur >= 1000 ? 2.0 : 8.0;
                        // Walk backward from the outcome of match i to the rank before match i
                        cur = rankedPool[i].win ? Math.max(100, cur - step) : Math.min(1099, cur + step);
                    }
                    rPts = rankedPool.map(function (m, idx) {
                        var sc = scores[idx];
                        var lbl = m.rank_label || ("~" + fmtRankFromScore(sc));
                        return {
                            y: sc,
                            xLabel: fmtShortDate(m.ts),
                            readout: fmtShortDate(m.ts) + " · " + lbl + " · " + (m.win ? "Win" : "Loss") + " (" + m.deck + ") [Game " + (idx + 1) + "]",
                        };
                    });
                }
            }

            if (rPts.length < 2) {
                clear(svgHost);
                svgHost.appendChild(el("div", "ana-empty-note", "Play 2+ ranked Ladder or Limited matches with Coach synced to view your ladder climb."));
                readoutEl.textContent = anchorLabel || "Unranked";
                chartCaption.textContent = "Ladder rank progression across synced ranked games.";
                return;
            }

            renderLineChart(rPts, {
                areaClass: "ana-area-rank",
                lineClass: "ana-line-main",
                ariaLabel: "Ladder climb chart over " + rPts.length + " ranked matches",
                formatY: function (v) {
                    if (v > 1100) return "Mythic #" + Math.max(1, Math.round((2000 - v) * 2));
                    if (v >= 1000) return "Mythic " + Math.min(100, Math.round(v - 1000)) + "%";
                    if (v >= 500) return "Dia";
                    if (v >= 400) return "Plat";
                    if (v >= 300) return "Gold";
                    if (v >= 200) return "Silv";
                    return "Brz";
                },
            });
            chartCaption.textContent = estimated
                ? ("Estimated ladder climb across " + rPts.length + " ranked matches anchored at " + (anchorLabel || fmtRankFromScore(anchorScore)) + " (exact per-match snapshots record on new ranked games).")
                : ("Ladder rank progression across " + rPts.length + " ranked matches.");
            return;
        }

        // Default: Cumulative Net Wins + Rolling 20-game WR readout
        var net = 0;
        var rollWin = [];
        var tPts = matches.map(function (m, i) {
            net += m.win === 1 ? 1 : -1;
            rollWin.push(m.win);
            if (rollWin.length > 20) rollWin.shift();
            var rSum = rollWin.reduce(function (acc, x) { return acc + x; }, 0);
            var sign = net > 0 ? "+" : "";
            return {
                y: net,
                xLabel: fmtShortDate(m.ts),
                readout: "#" + (i + 1) + " · " + fmtShortDate(m.ts) + " · Net " + sign + net + " · Rolling WR " + fmtPct(rSum, rollWin.length) + " · " + m.deck,
            };
        });
        renderLineChart(tPts, {
            baseline: 0,
            areaClass: "ana-area-pos",
            lineClass: "ana-line-good",
            ariaLabel: "Cumulative net wins trend across " + tPts.length + " matches",
            formatY: function (v) {
                var r = Math.round(v);
                return (r > 0 ? "+" : "") + r;
            },
        });
        chartCaption.textContent = "Cumulative net wins (+wins / -losses above 0 break-even) across " + tPts.length + " filtered matches.";
    }

    function renderCollection(col) {
        if (!col || !col.unique_cards || PAGE !== "profile") {
            colCard.setAttribute("hidden", "");
            return;
        }
        colCard.removeAttribute("hidden");
        colTotals.textContent = col.unique_cards + " unique cards · " + col.total_copies + " copies · " + col.gold + " Gold · " + col.gems + " Gems";
        clear(rarityGrid);
        ["mythic", "rare", "uncommon", "common"].forEach(function (r) {
            var slot = (col.by_rarity && col.by_rarity[r]) || { unique: 0, copies: 0 };
            var wc = (col.wildcards && col.wildcards[r]) || 0;
            var box = el("div", "ana-rarity-item");
            box.appendChild(el("strong", "", fmtTitleCase(r) + " — " + slot.copies + " owned"));
            box.appendChild(el("span", "muted small", slot.unique + " unique · " + wc + " wildcards"));
            rarityGrid.appendChild(box);
        });
    }

    function renderAll() {
        if (!state.raw) return;

        winButtons.forEach(function (b) {
            b.setAttribute("aria-pressed", b.dataset.window === state.window ? "true" : "false");
        });
        chartButtons.forEach(function (b) {
            b.setAttribute("aria-pressed", b.dataset.chart === state.chart ? "true" : "false");
        });
        if (state.deck) {
            clearDeckBtn.removeAttribute("hidden");
            clearDeckBtn.textContent = "Deck: " + state.deck + " ×";
        } else {
            clearDeckBtn.setAttribute("hidden", "");
        }

        // Filter without deck first so Deck Rail shows all decks in selected window/format/mode
        var origDeck = state.deck;
        state.deck = "";
        var windowMatches = filteredMatches();
        state.deck = origDeck;

        var activeMatches = filteredMatches();
        renderSummary(activeMatches);
        renderDeckRail(windowMatches);
        renderChart(activeMatches);
    }

    // Wire filter controls
    winButtons.forEach(function (btn) {
        btn.addEventListener("click", function () {
            state.window = btn.dataset.window || "30d";
            state.cursorIdx = -1;
            renderAll();
        });
    });
    chartButtons.forEach(function (btn) {
        btn.addEventListener("click", function () {
            state.chart = btn.dataset.chart || "trend";
            state.cursorIdx = -1;
            renderAll();
        });
    });
    if (formatSel) {
        formatSel.addEventListener("change", function () {
            state.fmt = formatSel.value || "all";
            state.cursorIdx = -1;
            renderAll();
        });
    }
    if (modeSel) {
        modeSel.addEventListener("change", function () {
            state.mode = modeSel.value || "all";
            state.cursorIdx = -1;
            renderAll();
        });
    }
    if (clearDeckBtn) {
        clearDeckBtn.addEventListener("click", function () {
            state.deck = "";
            state.cursorIdx = -1;
            renderAll();
        });
    }

    var endpoint = PAGE === "profile"
        ? "/v1/profile/analytics"
        : "/v1/players/" + encodeURIComponent(HANDLE) + "/analytics";

    fetch(endpoint, { credentials: "same-origin" })
        .then(function (r) {
            if (!r.ok) throw new Error("HTTP " + r.status);
            return r.json();
        })
        .then(function (data) {
            state.raw = data;
            // Smart default: if 30d has 0 games but All-Time has games, switch cleanly to All
            var nowSec = Math.floor(Date.now() / 1000);
            var has30d = (data.matches || []).some(function (m) { return m.ts >= nowSec - 30 * 86400; });
            if (!has30d && (data.matches || []).length > 0) {
                state.window = "all";
            }
            var total = (data.matches || []).length;
            subtitleEl.textContent = data.handle + " · " + total + " synced match" + (total === 1 ? "" : "es") + " · Click a deck or hover graphs to inspect";
            renderCollection(data.collection_summary);
            renderAll();
        })
        .catch(function () {
            subtitleEl.textContent = "Could not load analytics right now.";
            clear(svgHost);
            svgHost.appendChild(el("div", "ana-empty-note", "Analytics temporarily unavailable."));
        });
})();
