/**
 * Day Trades Modal Controller
 * Displays Round-Trip Trades (grouped fills) and Raw Executions
 * Follows the authentic Interactive Brokers (IBKR) design language.
 */
const DayModal = {
    backdrop: null,
    currentData: null,
    currentDate: null,
    activeView: 'executions', // Default to raw executions
    timezoneMode: 'local', // 'local' (CET/CEST - Europe/Madrid) | 'market' (EST/EDT - US/Eastern)
    expandedTradeIds: new Set(),

    loadSettings() {
        if (typeof SettingsManager !== 'undefined') {
            this.timezoneMode = String(SettingsManager.get('app_timezone', 'local'));
        }
    },

    setTimezone(mode, broadcast = true) {
        if (this.timezoneMode === mode) return;
        this.timezoneMode = mode;
        if (typeof SettingsManager !== 'undefined') {
            SettingsManager.set('app_timezone', mode);
        }
        if (broadcast) {
            window.dispatchEvent(new CustomEvent('appTimezoneChanged', { detail: { timezone: mode } }));
        }
        this.render();
    },

    formatTime(timeStr, dateStr = null) {
        if (!timeStr || timeStr === '--:--') return '--:--';
        const cleanTime = timeStr.trim();
        if (this.timezoneMode === 'market') return cleanTime;
        const dStr = dateStr || this.currentDate || new Date().toISOString().split('T')[0];
        try {
            const dt = new Date(dStr + "T" + cleanTime + "Z");
            const nyDate = new Date(dt.toLocaleString("en-US", { timeZone: "America/New_York" }));
            const utcDate = new Date(dt.toLocaleString("en-US", { timeZone: "UTC" }));
            const nyOffsetHours = Math.round((utcDate - nyDate) / (1000 * 60 * 60));

            const sign = nyOffsetHours >= 0 ? "-" : "+";
            const offsetStr = sign + String(Math.abs(nyOffsetHours)).padStart(2, "0") + ":00";
            const realDate = new Date(dStr + "T" + cleanTime + offsetStr);
            return realDate.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
        } catch (e) {
            return cleanTime;
        }
    },

    getTimeTooltip(timeStr, dateStr = null) {
        if (!timeStr || timeStr === '--:--') return '';
        const cleanTime = timeStr.trim();
        const dStr = dateStr || this.currentDate || new Date().toISOString().split('T')[0];
        try {
            const dt = new Date(dStr + "T" + cleanTime + "Z");
            const nyDate = new Date(dt.toLocaleString("en-US", { timeZone: "America/New_York" }));
            const utcDate = new Date(dt.toLocaleString("en-US", { timeZone: "UTC" }));
            const nyOffsetHours = Math.round((utcDate - nyDate) / (1000 * 60 * 60));

            const sign = nyOffsetHours >= 0 ? "-" : "+";
            const offsetStr = sign + String(Math.abs(nyOffsetHours)).padStart(2, "0") + ":00";
            const realDate = new Date(dStr + "T" + cleanTime + offsetStr);

            const localTime = realDate.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
            const localTz = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Local';
            return `Local: ${localTime} (${localTz}) · Market: ${cleanTime} (US/Eastern)`;
        } catch (e) {
            return `Market: ${cleanTime} (US/Eastern)`;
        }
    },

    calculateDuration(openTime, closeTime) {
        if (!openTime || !closeTime || openTime === '--:--' || closeTime === '--:--') return null;
        try {
            const parseSecs = (t) => {
                const parts = t.trim().split(':').map(Number);
                if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
                if (parts.length === 2) return parts[0] * 60 + parts[1];
                return null;
            };
            const s1 = parseSecs(openTime);
            const s2 = parseSecs(closeTime);
            if (s1 === null || s2 === null) return null;
            let diff = s2 - s1;
            if (diff < 0) diff += 86400;
            const hrs = Math.floor(diff / 3600);
            const mins = Math.floor((diff % 3600) / 60);
            const secs = diff % 60;
            if (hrs > 0) return `${hrs}h ${mins}m`;
            if (mins > 0) return `${mins}m ${secs}s`;
            return `${secs}s`;
        } catch (e) {
            return null;
        }
    },

    init() {
        this.loadSettings();
        this.backdrop = document.getElementById('day-modal-backdrop');
        const closeBtn = document.getElementById('modal-close-btn');
        const footerCloseBtn = document.getElementById('modal-footer-close-btn');

        if (closeBtn) closeBtn.addEventListener('click', () => this.close());
        if (footerCloseBtn) footerCloseBtn.addEventListener('click', () => this.close());
        if (this.backdrop) {
            this.backdrop.addEventListener('click', (e) => {
                if (e.target === this.backdrop) this.close();
            });
        }

        // Close on ESC
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && this.backdrop && this.backdrop.classList.contains('open')) {
                this.close();
            }
        });

        // Sync with global timezone switches
        window.addEventListener('appTimezoneChanged', (e) => {
            const newTz = e.detail?.timezone;
            if (newTz && this.timezoneMode !== newTz) {
                this.setTimezone(newTz, false);
            }
        });
    },

    async open(dateStr) {
        this.loadSettings();
        if (!this.backdrop) this.init();

        this.currentDate = dateStr;
        this.activeView = 'executions'; // Rule 1: Always default to raw executions
        this.expandedTradeIds.clear();

        const titleEl = document.getElementById('modal-date-title');
        const bodyEl = document.getElementById('modal-body-content');

        if (titleEl) titleEl.textContent = `${STRINGS.modal?.dayDetailsTitle || 'Trading details for'} ${dateStr}`;
        if (bodyEl) bodyEl.innerHTML = `<div style="text-align:center; padding: 40px; color: var(--text-muted);">${STRINGS.common?.loading || 'Loading trades...'}</div>`;

        this.backdrop.classList.add('open');

        try {
            const data = await API.fetchDayTrades(dateStr);
            this.currentData = data;

            // Rule 2: Pre-expand all grouped trades by default
            const grouped = this.getGroupedTrades(data);
            grouped.forEach((_, idx) => this.expandedTradeIds.add(idx));

            this.render();
        } catch (err) {
            console.error("Error loading day trades:", err);
            if (bodyEl) bodyEl.innerHTML = `<div style="color: var(--color-loss); padding: 24px; text-align: center;">${STRINGS.common?.errorLoading || 'Failed to load trade data.'}</div>`;
        }
    },

    close() {
        if (this.backdrop) this.backdrop.classList.remove('open');
    },

    setView(view) {
        if (this.activeView === view) return;
        this.activeView = view;
        // Rule 2: When switching to grouped, expand all by default
        if (view === 'grouped') {
            const grouped = this.getGroupedTrades(this.currentData);
            grouped.forEach((_, idx) => this.expandedTradeIds.add(idx));
        }
        this.render();
    },

    toggleTrade(idx) {
        if (this.expandedTradeIds.has(idx)) {
            this.expandedTradeIds.delete(idx);
        } else {
            this.expandedTradeIds.add(idx);
        }
        this.render();
    },

    expandAll() {
        const grouped = this.getGroupedTrades(this.currentData);
        grouped.forEach((_, idx) => this.expandedTradeIds.add(idx));
        this.render();
    },

    collapseAll() {
        this.expandedTradeIds.clear();
        this.render();
    },

    detectOptionType(symbol, assetCategory = '') {
        const sym = (symbol || '').trim().toUpperCase();
        const cat = (assetCategory || '').trim().toUpperCase();
        if (cat !== 'OPT' && cat !== 'FOP' && !sym.includes(' C') && !sym.includes(' P') && !sym.includes('CALL') && !sym.includes('PUT')) {
            return null;
        }
        if (sym.endsWith(' C') || sym.includes(' C ') || sym.endsWith(' CALL') || sym.includes(' CALL ')) return 'CALL';
        if (sym.endsWith(' P') || sym.includes(' P ') || sym.endsWith(' PUT') || sym.includes(' PUT ')) return 'PUT';
        const osiMatch = sym.match(/\d{6}([CP])\d{8}/);
        if (osiMatch) return osiMatch[1] === 'C' ? 'CALL' : 'PUT';
        return null;
    },

    getTradeDirection(assetCategory, symbol, isBuy) {
        const cat = (assetCategory || '').trim().toUpperCase();
        const sym = (symbol || '').trim().toUpperCase();
        if (cat === 'CASH' || cat === 'FX' || (sym.includes('.') && sym.split('.').length === 2 && sym.split('.')[0].length === 3 && sym.split('.')[1].length === 3)) {
            return 'EXCHANGE';
        }
        const optType = this.detectOptionType(sym, cat);
        if (optType) {
            return isBuy ? `BUY ${optType}` : `SELL ${optType}`;
        }
        return isBuy ? 'LONG' : 'SHORT';
    },

    getDirectionBadgeInfo(direction) {
        const raw = (direction || '').toUpperCase();
        if (raw === 'BUY CALL') return { badgeClass: 'badge-buy-call', label: STRINGS.modal?.buyCall || 'BUY CALL' };
        if (raw === 'SELL CALL') return { badgeClass: 'badge-sell-call', label: STRINGS.modal?.sellCall || 'SELL CALL' };
        if (raw === 'BUY PUT') return { badgeClass: 'badge-buy-put', label: STRINGS.modal?.buyPut || 'BUY PUT' };
        if (raw === 'SELL PUT') return { badgeClass: 'badge-sell-put', label: STRINGS.modal?.sellPut || 'SELL PUT' };
        if (raw === 'EXCHANGE') return { badgeClass: 'badge-exchange', label: STRINGS.modal?.exchange || 'EXCHANGE' };
        if (raw === 'BUY') return { badgeClass: 'badge-buy', label: STRINGS.modal?.buy || 'BUY' };
        if (raw === 'SELL') return { badgeClass: 'badge-sell', label: STRINGS.modal?.sell || 'SELL' };
        if (raw === 'SHORT') return { badgeClass: 'badge-short', label: STRINGS.modal?.short || 'SHORT' };
        return { badgeClass: 'badge-long', label: STRINGS.modal?.long || 'LONG' };
    },

    getGroupedTrades(data) {
        let grouped = [];
        if (data && Array.isArray(data.grouped_trades) && data.grouped_trades.length > 0) {
            grouped = [...data.grouped_trades];
            // Enrich backend grouped trades with duration, roi_pct (Net ROI), and fill annotations if not set
            grouped.forEach(t => {
                if (!t.duration && t.open_time && t.close_time) {
                    t.duration = this.calculateDuration(t.open_time, t.close_time);
                }
                const mult = (t.asset_category || '').toUpperCase() === 'OPT' ? 100 : 1;
                const fx = parseFloat(t.fx_rate_to_base || 1);
                const investedCap = (t.entry_val ? t.entry_val * mult * fx : (parseFloat(t.avg_entry_price || 0) * (t.entry_qty || t.quantity || 0) * mult * fx));
                if (t.avg_entry_price > 0 && t.avg_exit_price > 0) {
                    const pDiff = t.is_initial_buy 
                        ? (t.avg_exit_price - t.avg_entry_price) 
                        : (t.avg_entry_price - t.avg_exit_price);
                    t.gross_roi_pct = (pDiff / t.avg_entry_price) * 100;
                } else {
                    t.gross_roi_pct = 0.0;
                }
                if (t.roi_pct === undefined || t.net_roi_pct === undefined) {
                    t.roi_pct = investedCap > 0 ? (t.net_pnl / investedCap) * 100 : t.gross_roi_pct;
                    t.net_roi_pct = t.roi_pct;
                }
                if (Array.isArray(t.fills)) {
                    t.fills.forEach(f => {
                        if (f._gross_pnl === undefined || f._gross_roi_pct === undefined) {
                            const pnl = parseFloat(f.realized_pnl || 0);
                            const comm = parseFloat(f.ib_commission || 0);
                            const ind = (f.open_close_indicator || '').toUpperCase();
                            const isCash = (f.asset_category || '').toUpperCase() === 'CASH' || (f.asset_category || '').toUpperCase() === 'FX';
                            const isOpen = !isCash && (ind === 'O' || ind.startsWith('O;') || ind.includes('O')) && (pnl === 0);
                            if (isOpen) {
                                f._is_entry = true;
                                f._gross_pnl = 0.0;
                                f._gross_roi_pct = null;
                                f._roi_pct = null;
                            } else {
                                f._is_entry = false;
                                f._gross_pnl = pnl + comm;
                                const entryP = t.avg_entry_price || parseFloat(f.trade_price || 0);
                                const fillPrice = parseFloat(f.trade_price || 0);
                                const pDiff = t.is_initial_buy ? (fillPrice - entryP) : (entryP - fillPrice);
                                f._gross_roi_pct = entryP > 0 ? (pDiff / entryP) * 100 : 0.0;
                                const fillNotional = entryP * Math.abs(f.quantity || 0) * mult * fx;
                                f._roi_pct = fillNotional > 0 ? (pnl / fillNotional) * 100 : f._gross_roi_pct;
                                f._net_roi_pct = f._roi_pct;
                            }
                        }
                    });
                }
            });
        } else {
            const rawTrades = (data && data.trades) ? data.trades : [];
            grouped = this.clientGroupTrades(rawTrades);
        }

        // Sort grouped trades descending by open_time (most recent first)
        grouped.sort((a, b) => {
            const timeA = a.open_time || '00:00:00';
            const timeB = b.open_time || '00:00:00';
            if (timeA !== timeB) return timeB.localeCompare(timeA);
            return (a.symbol || '').localeCompare(b.symbol || '');
        });

        // Ensure child fills inside each grouped trade are also sorted descending (most recent first)
        grouped.forEach(t => {
            if (Array.isArray(t.fills)) {
                t.fills.sort((a, b) => {
                    const timeA = a.trade_time || '00:00:00';
                    const timeB = b.trade_time || '00:00:00';
                    if (timeA !== timeB) return timeB.localeCompare(timeA);
                    return (b.id || 0) - (a.id || 0);
                });
            }
        });

        return grouped;
    },

    clientGroupTrades(trades) {
        if (!trades || trades.length === 0) return [];
        const bySymbol = {};
        trades.forEach(t => {
            const sym = t.symbol || 'UNKNOWN';
            if (!bySymbol[sym]) bySymbol[sym] = [];
            bySymbol[sym].push(t);
        });

        const allGrouped = [];
        Object.entries(bySymbol).forEach(([symbol, fills]) => {
            // Sort fills ascending
            fills.sort((a, b) => (a.trade_time || '00:00:00').localeCompare(b.trade_time || '00:00:00'));

            let pos = 0.0;
            let openComm = 0.0;
            let current = null;
            let tradeIdx = 1;

            fills.forEach(fill => {
                const qty = parseFloat(fill.quantity || 0);
                const bs = (fill.buy_sell || '').toUpperCase();
                const price = parseFloat(fill.trade_price || 0);
                const comm = parseFloat(fill.ib_commission || 0);
                const pnl = parseFloat(fill.realized_pnl || 0);
                const timeStr = fill.trade_time || '--:--';
                const fillCat = fill.asset_category || 'STK';

                const ind = (fill.open_close_indicator || '').toUpperCase();
                const isBuy = bs === 'BUY' || qty > 0;
                const hasPnl = Math.abs(pnl) > 1e-6;

                if (!current) {
                    let isInitialBuy = isBuy;
                    let isEntry = true;
                    if (ind === 'C' && hasPnl) {
                        isInitialBuy = !isBuy;
                        isEntry = false;
                    }

                    current = {
                        trade_id: `tr_${fill.trade_date || ''}_${symbol}_${tradeIdx++}`,
                        symbol: symbol,
                        asset_category: fillCat,
                        direction: this.getTradeDirection(fillCat, symbol, isInitialBuy),
                        is_initial_buy: isInitialBuy,
                        currency: fill.raw_currency || fill.currency || 'EUR',
                        raw_currency: fill.raw_currency || fill.currency || 'EUR',
                        base_currency: fill.base_currency || 'EUR',
                        fx_rate_to_base: parseFloat(fill.fx_rate_to_base || 1),
                        open_time: timeStr,
                        close_time: null,
                        duration: null,
                        entry_qty: 0,
                        entry_val: 0,
                        exit_qty: 0,
                        exit_val: 0,
                        net_pnl: 0,
                        gross_pnl: 0,
                        commission: 0,
                        fills: []
                    };
                }

                const isEntry = current.is_initial_buy ? isBuy : !isBuy;
                const absQty = Math.abs(qty);

                current.fills.push(fill);
                current.commission += comm;
                current.net_pnl += pnl;

                if (isEntry) {
                    current.entry_qty += absQty;
                    current.entry_val += absQty * price;
                    pos += absQty;
                    openComm += comm;
                    fill._is_entry = true;
                    fill._gross_pnl = 0.0;
                    fill._roi_pct = null;
                } else {
                    current.exit_qty += absQty;
                    current.exit_val += absQty * price;
                    current.close_time = timeStr;
                    fill._is_entry = false;
                    const prevEntryPrice = current.entry_qty > 0 ? (current.entry_val / current.entry_qty) : price;
                    fill._entry_price = prevEntryPrice;
                    const mult = current.asset_category === 'OPT' ? 100 : 1;
                    const fx = fill.fx_rate_to_base || current.fx_rate_to_base || 1;
                    const priceDiff = current.is_initial_buy ? (price - prevEntryPrice) : (prevEntryPrice - price);
                    fill._gross_roi_pct = prevEntryPrice > 0 ? (priceDiff / prevEntryPrice) * 100 : 0.0;
                    const entryCommShare = pos > 1e-6 ? (Math.min(absQty, pos) / pos) * openComm : 0.0;
                    openComm = Math.max(0.0, openComm - entryCommShare);
                    fill._gross_pnl = (fill.realized_pnl !== 0 && fill.realized_pnl !== null && fill.realized_pnl !== undefined)
                        ? (fill.realized_pnl + (fill.ib_commission || 0) + entryCommShare)
                        : (priceDiff * absQty * mult * fx);
                    const fillNotional = prevEntryPrice * absQty * mult * fx;
                    const fillNetPnl = (fill.realized_pnl !== 0 && fill.realized_pnl !== null && fill.realized_pnl !== undefined)
                        ? fill.realized_pnl
                        : (fill._gross_pnl - comm - entryCommShare);
                    fill._roi_pct = fillNotional > 0 ? (fillNetPnl / fillNotional) * 100 : fill._gross_roi_pct;
                    fill._net_roi_pct = fill._roi_pct;
                    if (pos <= 0) {
                        pos = 0.0;
                        openComm = 0.0;
                    } else {
                        pos -= absQty;
                        if (pos <= 1e-6) {
                            pos = 0.0;
                            openComm = 0.0;
                        }
                    }
                }

                if (Math.abs(pos) < 1e-6) {
                    current.status = 'CLOSED';
                    const multiplier = current.asset_category === 'OPT' ? 100 : 1;
                    if (Math.abs(current.net_pnl) < 1e-6 && (current.entry_val > 0 || current.exit_val > 0)) {
                        const rawCalc = current.is_initial_buy
                            ? (current.exit_val - current.entry_val) * multiplier
                            : (current.entry_val - current.exit_val) * multiplier;
                        current.raw_gross_pnl = rawCalc;
                        current.gross_pnl = rawCalc * (current.fx_rate_to_base || 1);
                        current.net_pnl = current.gross_pnl - current.commission;
                    } else {
                        current.gross_pnl = current.net_pnl + current.commission;
                    }
                    current.avg_entry_price = current.entry_qty > 0 ? (current.entry_val / current.entry_qty) : 0;
                    current.avg_exit_price = current.exit_qty > 0 ? (current.exit_val / current.exit_qty) : 0;
                    current.quantity = Math.max(current.entry_qty, current.exit_qty);
                    current.result = current.net_pnl > 0.005 ? 'WIN' : (current.net_pnl < -0.005 ? 'LOSS' : 'BREAKEVEN');
                    current.duration = this.calculateDuration(current.open_time, current.close_time);
                    const investedCap = current.entry_val * multiplier * (current.fx_rate_to_base || 1);
                    if (current.avg_entry_price > 0 && current.avg_exit_price > 0) {
                        const pDiff = current.is_initial_buy 
                            ? (current.avg_exit_price - current.avg_entry_price) 
                            : (current.avg_entry_price - current.avg_exit_price);
                        current.gross_roi_pct = (pDiff / current.avg_entry_price) * 100;
                    } else {
                        current.gross_roi_pct = 0.0;
                    }
                    current.roi_pct = investedCap > 0 ? (current.net_pnl / investedCap) * 100 : current.gross_roi_pct;
                    current.net_roi_pct = current.roi_pct;
                    allGrouped.push(current);
                    current = null;
                    pos = 0.0;
                }
            });

            if (current) {
                const hasRealizedPnl = Math.abs(current.net_pnl) > 1e-6;
                const isCloseIndicator = (current.fills || []).some(f => (f.open_close_indicator || '').toUpperCase() === 'C');
                current.avg_entry_price = current.entry_qty > 0 ? (current.entry_val / current.entry_qty) : 0;
                current.avg_exit_price = current.exit_qty > 0 ? (current.exit_val / current.exit_qty) : 0;
                current.quantity = Math.max(current.entry_qty, current.exit_qty);
                current.duration = this.calculateDuration(current.open_time, current.close_time);
                const multiplier = current.asset_category === 'OPT' ? 100 : 1;
                const investedCap = current.entry_val * multiplier * (current.fx_rate_to_base || 1);
                if (current.avg_entry_price > 0 && current.avg_exit_price > 0) {
                    const pDiff = current.is_initial_buy 
                        ? (current.avg_exit_price - current.avg_entry_price) 
                        : (current.avg_entry_price - current.avg_exit_price);
                    current.gross_roi_pct = (pDiff / current.avg_entry_price) * 100;
                } else {
                    current.gross_roi_pct = 0.0;
                }
                current.roi_pct = investedCap > 0 ? (current.net_pnl / investedCap) * 100 : current.gross_roi_pct;
                current.net_roi_pct = current.roi_pct;
                if (isCloseIndicator || hasRealizedPnl) {
                    current.status = 'CLOSED';
                    current.gross_pnl = current.net_pnl + current.commission;
                    current.result = current.net_pnl > 0.005 ? 'WIN' : (current.net_pnl < -0.005 ? 'LOSS' : 'BREAKEVEN');
                    allGrouped.push(current);
                } else {
                    current.status = 'OPEN';
                    current.gross_pnl = current.net_pnl + current.commission;
                    current.result = 'OPEN';
                    allGrouped.push(current);
                }
            }
        });

        allGrouped.sort((a, b) => (b.open_time || '').localeCompare(a.open_time || ''));
        return allGrouped;
    },

    render() {
        const bodyEl = document.getElementById('modal-body-content');
        if (!bodyEl || !this.currentData) return;

        // Raw executions sorted descending by time (most recent first)
        const rawTrades = [...(this.currentData.trades || [])].sort((a, b) => {
            const timeA = a.trade_time || '00:00:00';
            const timeB = b.trade_time || '00:00:00';
            if (timeA !== timeB) return timeB.localeCompare(timeA);
            return (b.id || 0) - (a.id || 0);
        });

        const groupedTrades = this.getGroupedTrades(this.currentData);

        if (rawTrades.length === 0) {
            bodyEl.innerHTML = `
                <div class="modal-empty-state">
                    <p class="modal-empty-message">${STRINGS.modal?.noTradesFound || 'No trade executions recorded on this date.'}</p>
                </div>
            `;
            return;
        }

        // Totals calculation
        const tradingRawTrades = rawTrades.filter(t => (t.asset_category || '').toUpperCase() !== 'CASH' && (t.asset_category || '').toUpperCase() !== 'FX');
        const closedRawTrades = tradingRawTrades.filter(t => (t.open_close_indicator || '').toUpperCase() === 'C' || (t.realized_pnl !== 0 && t.realized_pnl !== null && t.realized_pnl !== undefined));
        const tradingGrouped = groupedTrades.filter(g => (g.asset_category || '').toUpperCase() !== 'CASH' && (g.asset_category || '').toUpperCase() !== 'FX' && g.direction !== 'EXCHANGE');
        const closedGrouped = tradingGrouped.filter(g => g.status === 'CLOSED');

        let netPnl = closedRawTrades.reduce((acc, t) => acc + (t.realized_pnl || 0), 0);
        if (Math.abs(netPnl) < 1e-6 && closedGrouped.length > 0) {
            netPnl = closedGrouped.reduce((acc, g) => acc + (g.net_pnl || 0), 0);
        }
        const closedComm = closedGrouped.length > 0
            ? closedGrouped.reduce((acc, g) => acc + (g.commission || 0), 0)
            : closedRawTrades.reduce((acc, t) => acc + (t.ib_commission || 0), 0);
        const totalComm = rawTrades.reduce((acc, t) => acc + (t.ib_commission || 0), 0);
        const hasClosedTrades = closedRawTrades.length > 0 || closedGrouped.length > 0;
        const grossPnl = hasClosedTrades ? (netPnl + closedComm) : 0;

        // Grouped metrics
        const winCount = closedGrouped.filter(g => (g.net_pnl || 0) > 0).length;
        const lossCount = closedGrouped.filter(g => (g.net_pnl || 0) < 0).length;
        const winRate = closedGrouped.length > 0 ? ((winCount / closedGrouped.length) * 100).toFixed(0) : '--';

        const netPnlClass = State.getPnlClass(netPnl);
        const grossPnlClass = State.getPnlClass(grossPnl);

        const isGroupedView = this.activeView === 'grouped';
        const allExpanded = groupedTrades.length > 0 && this.expandedTradeIds.size === groupedTrades.length;

        bodyEl.innerHTML = `
            <!-- Top Summary KPI Banner -->
            <div class="modal-summary-banner">
                <div class="modal-kpi-card primary">
                    <span class="modal-kpi-label">${STRINGS.modal?.summaryPnl || 'Net Realized P&L'}</span>
                    <span class="modal-kpi-val mono ${netPnlClass}">${State.formatCurrency(netPnl)}</span>
                </div>
                <div class="modal-kpi-card">
                    <span class="modal-kpi-label">${STRINGS.modal?.summaryGross || 'Gross P&L'}</span>
                    <span class="modal-kpi-val mono ${grossPnlClass}">${State.formatCurrency(grossPnl)}</span>
                </div>
                <div class="modal-kpi-card">
                    <span class="modal-kpi-label">${STRINGS.modal?.summaryCommissions || 'Commissions'}</span>
                    <span class="modal-kpi-val mono">${State.currency}${totalComm.toFixed(2)}</span>
                </div>
                <div class="modal-kpi-card">
                    <span class="modal-kpi-label">${STRINGS.modal?.summaryCount || 'Round-Trip Trades'}</span>
                    <span class="modal-kpi-val mono">${closedGrouped.length} <span class="modal-kpi-sub">(${tradingRawTrades.length} fills)</span></span>
                </div>
                <div class="modal-kpi-card">
                    <span class="modal-kpi-label">${STRINGS.modal?.summaryWinRate || 'Win Rate'}</span>
                    <span class="modal-kpi-val mono ${winCount > lossCount ? 'pnl-positive' : (lossCount > winCount ? 'pnl-negative' : '')}">${winRate}% <span class="modal-kpi-sub">(${winCount}W / ${lossCount}L)</span></span>
                </div>
            </div>

            <!-- Modal Toolbar / View Switcher -->
            <div class="day-modal-toolbar">
                <div class="segmented-control">
                    <button class="segmented-btn ${!isGroupedView ? 'active' : ''}" id="btn-view-executions">
                        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/><line x1="9" y1="21" x2="9" y2="9"/></svg>
                        <span>${STRINGS.modal?.viewExecutions || 'Raw Executions'}</span>
                        <span class="badge-count">${rawTrades.length}</span>
                    </button>
                    <button class="segmented-btn ${isGroupedView ? 'active' : ''}" id="btn-view-grouped">
                        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 6h16M4 12h16M4 18h16"/></svg>
                        <span>${STRINGS.modal?.viewGrouped || 'Grouped Trades'}</span>
                        <span class="badge-count">${tradingGrouped.length > 0 && tradingGrouped.length !== groupedTrades.length ? `${tradingGrouped.length} + ${groupedTrades.length - tradingGrouped.length} FX` : groupedTrades.length}</span>
                    </button>
                </div>

                <div style="display: flex; align-items: center; gap: 8px;">
                    <!-- Timezone Switcher -->
                    <div class="segmented-control" id="modal-timezone-control">
                        <button class="segmented-btn ${this.timezoneMode === 'local' ? 'active' : ''}" data-tz="local" title="Local Time (Europe/Madrid / Browser)">
                            <span>${STRINGS.modal?.tzLocal || 'Local (CET)'}</span>
                        </button>
                        <button class="segmented-btn ${this.timezoneMode === 'market' ? 'active' : ''}" data-tz="market" title="US Market Time (Wall Street EST/EDT)">
                            <span>${STRINGS.modal?.tzMarket || 'Market (EST)'}</span>
                        </button>
                    </div>

                    ${isGroupedView && groupedTrades.length > 1 ? `
                        <button class="btn-pill" id="btn-toggle-all-trades">
                            ${allExpanded ? (STRINGS.modal?.collapseAll || 'Collapse All') : (STRINGS.modal?.expandAll || 'Expand All')}
                        </button>
                    ` : ''}
                </div>
            </div>

            <!-- Content Area: Grouped Trades or Raw Executions Table -->
            <div class="day-modal-content-area">
                ${isGroupedView ? this.renderGroupedTradesHtml(groupedTrades) : this.renderRawExecutionsHtml(rawTrades)}
            </div>
        `;

        // Bind interactive events
        const btnGrouped = document.getElementById('btn-view-grouped');
        const btnExec = document.getElementById('btn-view-executions');
        const btnToggleAll = document.getElementById('btn-toggle-all-trades');

        if (btnGrouped) btnGrouped.addEventListener('click', () => this.setView('grouped'));
        if (btnExec) btnExec.addEventListener('click', () => this.setView('executions'));
        if (btnToggleAll) {
            btnToggleAll.addEventListener('click', () => {
                if (allExpanded) this.collapseAll();
                else this.expandAll();
            });
        }

        // Timezone switcher events
        document.querySelectorAll('#modal-timezone-control [data-tz]').forEach(btn => {
            btn.addEventListener('click', () => {
                const tz = btn.getAttribute('data-tz');
                if (tz) this.setTimezone(tz);
            });
        });

        // Accordion headers
        if (isGroupedView) {
            const cardHeaders = bodyEl.querySelectorAll('.trade-card-header');
            cardHeaders.forEach(header => {
                header.addEventListener('click', () => {
                    const idx = parseInt(header.getAttribute('data-trade-idx'), 10);
                    if (!isNaN(idx)) this.toggleTrade(idx);
                });
            });
        }
    },

    renderGroupedTradesHtml(groupedTrades) {
        let tradingIndex = groupedTrades.filter(g => (g.asset_category || '').toUpperCase() !== 'CASH' && (g.asset_category || '').toUpperCase() !== 'FX' && g.direction !== 'EXCHANGE').length;

        return `
            <div class="grouped-trades-container">
                ${groupedTrades.map((t, idx) => {
                    const isExpanded = this.expandedTradeIds.has(idx);
                    const dirInfo = this.getDirectionBadgeInfo(t.direction);
                    const isCash = (t.asset_category || '').toUpperCase() === 'CASH' || (t.asset_category || '').toUpperCase() === 'FX' || t.direction === 'EXCHANGE';
                    const isWin = !isCash && t.result === 'WIN';
                    const isLoss = !isCash && t.result === 'LOSS';
                    const isOpen = !isCash && (t.status === 'OPEN' || t.result === 'OPEN');
                    const tradeNumber = isCash ? 'FX' : `#${tradingIndex--}`;

                    let roiStr = '';
                    let roiTitle = '';
                    if (!isCash && !isOpen && t.roi_pct !== undefined && t.roi_pct !== null) {
                        const sign = t.roi_pct > 0 ? '+' : '';
                        const grossSign = (t.gross_roi_pct || 0) > 0 ? '+' : '';
                        roiStr = ` <span class="badge-roi-sub">${sign}${t.roi_pct.toFixed(1)}%</span>`;
                        roiTitle = `Net ROI: ${sign}${t.roi_pct.toFixed(2)}% | Gross Price Return: ${grossSign}${(t.gross_roi_pct || 0).toFixed(2)}%`;
                    }

                    const resultBadgeClass = isCash ? 'badge-res-be' : (isOpen ? 'badge-res-open' : (isWin ? 'badge-res-win' : (isLoss ? 'badge-res-loss' : 'badge-res-be')));
                    const baseLabel = isCash ? (STRINGS.modal?.converted || 'CONVERTED') : (isOpen ? (STRINGS.modal?.open || 'OPEN') : (isWin ? (STRINGS.modal?.win || 'WIN') : (isLoss ? (STRINGS.modal?.loss || 'LOSS') : (STRINGS.modal?.breakeven || 'BE'))));
                    const resultLabel = `${baseLabel}${roiStr}`;

                    const pnlVal = t.net_pnl || 0;
                    const pnlClass = isCash ? (pnlVal !== 0 ? State.getPnlClass(pnlVal) : 'pnl-neutral') : (isOpen ? 'pnl-neutral' : State.getPnlClass(pnlVal));
                    const pnlDisplay = isCash ? (pnlVal !== 0 ? State.formatCurrency(pnlVal) : '<span style="color: var(--text-muted); font-size: 11px;">--</span>') : (isOpen && pnlVal === 0 ? '<span style="color: var(--text-muted); font-size: 11px;">(Open)</span>' : State.formatCurrency(pnlVal));

                    const curr = t.raw_currency || t.currency || '';
                    const currSym = curr === 'USD' ? '$' : (curr === 'EUR' ? '€' : (curr === 'GBP' ? '£' : (curr ? `${curr} ` : '')));

                    const entryPrice = typeof t.avg_entry_price === 'number' ? t.avg_entry_price : parseFloat(t.avg_entry_price || 0);
                    const entryPriceStr = entryPrice > 0 ? `${currSym}${entryPrice.toFixed(2)}` : '--';
                    const exitPrice = typeof t.avg_exit_price === 'number' ? t.avg_exit_price : parseFloat(t.avg_exit_price || 0);
                    const exitPriceStr = exitPrice > 0 ? `${currSym}${exitPrice.toFixed(2)}` : (isOpen ? 'Active' : '--');

                    const openTime = this.formatTime(t.open_time, this.currentDate);
                    const closeTime = t.close_time ? this.formatTime(t.close_time, this.currentDate) : null;
                    const tzSuffix = this.timezoneMode === 'local' ? 'CET' : 'EST';

                    const toShortTime = (timeStr) => {
                        if (!timeStr || timeStr === '--:--') return timeStr;
                        const p = timeStr.split(':');
                        return p.length >= 2 ? `${p[0]}:${p[1]}` : timeStr;
                    };
                    const openShort = toShortTime(openTime);
                    const closeShort = closeTime ? toShortTime(closeTime) : null;

                    let timeLineStr = '';
                    let timeTooltip = '';
                    if (isCash) {
                        timeLineStr = `${openShort} · ${STRINGS.modal?.instant || 'Instant'}`;
                        timeTooltip = `${openTime} (${tzSuffix})`;
                    } else if (closeShort) {
                        const durText = t.duration ? ` · ${t.duration}` : '';
                        timeLineStr = `${openShort} → ${closeShort}${durText}`;
                        timeTooltip = `${openTime} → ${closeTime} (${tzSuffix})`;
                    } else {
                        timeLineStr = `${openShort} · ${STRINGS.modal?.open || 'Active'}`;
                        timeTooltip = `${openTime} (${tzSuffix})`;
                    }

                    const fillsCount = (t.fills || []).length;
                    const fillsLabel = fillsCount === 1 ? `1 ${STRINGS.modal?.fillSingle || 'fill'}` : `${fillsCount} ${STRINGS.modal?.fills || 'fills'}`;

                    let feeDragText = '';
                    if (Math.abs(t.gross_pnl || 0) > 0.01 && (t.commission || 0) > 0) {
                        const dragPct = ((t.commission || 0) / Math.abs(t.gross_pnl)) * 100;
                        if (dragPct >= 10) {
                            feeDragText = ` (${dragPct.toFixed(0)}% drag)`;
                        }
                    }

                    // Price flow without boxes
                    let priceFlowHtml = '';
                    if (isCash) {
                        priceFlowHtml = `<span class="price-flow-val mono">${entryPriceStr}</span>`;
                    } else if (exitPriceStr !== '--' && exitPriceStr !== 'Active') {
                        priceFlowHtml = `<span class="price-flow-val mono">${entryPriceStr} → ${exitPriceStr}</span>`;
                    } else {
                        priceFlowHtml = `<span class="price-flow-val mono">${entryPriceStr}</span>`;
                    }

                    // Net ROI subline
                    let roiSubHtml = '';
                    if (!isCash && !isOpen && t.roi_pct !== undefined && t.roi_pct !== null) {
                        const sign = t.roi_pct > 0 ? '+' : '';
                        const grossSign = (t.gross_roi_pct || 0) > 0 ? '+' : '';
                        const rClass = State.getPnlClass(t.roi_pct);
                        const roiTooltip = `Net ROI: ${sign}${t.roi_pct.toFixed(2)}% | Gross Price Return: ${grossSign}${(t.gross_roi_pct || 0).toFixed(2)}%`;
                        roiSubHtml = `<span class="roi-sub-line ${rClass}" title="${roiTooltip}">${sign}${t.roi_pct.toFixed(2)}% Net ROI</span>`;
                    } else if (isOpen) {
                        roiSubHtml = `<span class="roi-sub-line pnl-neutral">${STRINGS.modal?.open || 'Active'}</span>`;
                    } else {
                        roiSubHtml = `<span class="roi-sub-line pnl-neutral">--</span>`;
                    }

                    // Sub-table of fills (numbered from bottom to top)
                    const fillsRowsHtml = (t.fills || []).map((f, fIdx) => {
                        const isBuy = (f.buy_sell || '').toUpperCase() === 'BUY';
                        const isCashFill = (f.asset_category || t.asset_category || '').toUpperCase() === 'CASH' || (f.asset_category || t.asset_category || '').toUpperCase() === 'FX';
                        const fInd = (f.open_close_indicator || '').toUpperCase();
                        const fIsOpen = !isCashFill && (fInd === 'O' || fInd.startsWith('O;') || fInd.includes('O')) && (!f.realized_pnl);
                        const fPnl = f.realized_pnl || 0;
                        const fPnlClass = fIsOpen ? 'pnl-neutral' : State.getPnlClass(fPnl);
                        const fPnlDisplay = isCashFill
                            ? (fPnl !== 0 ? State.formatCurrency(fPnl) : '<span style="color: var(--text-muted); font-size: 11px;">--</span>')
                            : (fIsOpen ? '<span style="color: var(--text-muted); font-size: 11px;">(Entry)</span>' : State.formatCurrency(fPnl));

                        let fGrossPnl = f._gross_pnl;
                        if (fGrossPnl === undefined) {
                            fGrossPnl = (!fIsOpen && f.realized_pnl) ? (f.realized_pnl + (f.ib_commission || 0)) : 0;
                        }
                        const fGrossClass = fIsOpen ? 'pnl-neutral' : State.getPnlClass(fGrossPnl);
                        const fGrossDisplay = isCashFill
                            ? (fGrossPnl !== 0 ? State.formatCurrency(fGrossPnl) : '<span style="color: var(--text-muted); font-size: 11px;">--</span>')
                            : (fIsOpen ? '<span style="color: var(--text-muted); font-size: 11px;">--</span>' : State.formatCurrency(fGrossPnl));

                        let fRoiDisplay = '<span style="color: var(--text-muted); font-size: 11px;">--</span>';
                        if (!fIsOpen && !isCashFill && f._roi_pct !== undefined && f._roi_pct !== null) {
                            const sign = f._roi_pct > 0 ? '+' : '';
                            const grossSign = (f._gross_roi_pct || 0) > 0 ? '+' : '';
                            const rClass = State.getPnlClass(f._roi_pct);
                            const fillRoiTooltip = `Net ROI: ${sign}${f._roi_pct.toFixed(2)}% (Gross Price Return: ${grossSign}${(f._gross_roi_pct || 0).toFixed(2)}%)`;
                            fRoiDisplay = `<span class="badge-roi ${rClass}" title="${fillRoiTooltip}">${sign}${f._roi_pct.toFixed(1)}%</span>`;
                        }

                        const fPrice = currSym ? `${currSym}${parseFloat(f.trade_price).toFixed(2)}` : parseFloat(f.trade_price).toFixed(2);
                        const fillNumber = fillsCount - fIdx;
                        const fillTimeStr = this.formatTime(f.trade_time, f.trade_date);
                        const fillTimeTooltip = this.getTimeTooltip(f.trade_time, f.trade_date);

                        const sideBadgeHtml = isCashFill
                            ? `<span class="badge-side badge-exchange">${STRINGS.modal?.exchange || 'EXCHANGE'}</span>`
                            : `<span class="badge-side ${isBuy ? 'badge-buy' : 'badge-sell'}">${f.buy_sell}</span>`;

                        return `
                            <tr>
                                <td class="mono col-hide-mobile" style="font-size: 11px; color: var(--text-muted); width: 28px; white-space: nowrap;">#${fillNumber}</td>
                                <td class="mono" style="white-space: nowrap;" ${fillTimeTooltip ? `title="${fillTimeTooltip}"` : ''}>${fillTimeStr}</td>
                                <td style="white-space: nowrap;">${sideBadgeHtml}</td>
                                <td class="mono" style="white-space: nowrap;">${Math.abs(f.quantity)}</td>
                                <td class="mono" style="white-space: nowrap;">${fPrice}</td>
                                <td class="mono ${fGrossClass}" style="font-weight: 600; white-space: nowrap;">${fGrossDisplay}</td>
                                <td class="mono" style="color: var(--text-muted); white-space: nowrap;">${State.currency}${parseFloat(f.ib_commission || 0).toFixed(2)}</td>
                                <td class="mono ${fPnlClass}" style="font-weight: 700; white-space: nowrap;">${fPnlDisplay}</td>
                                <td class="mono" style="text-align: right; white-space: nowrap;">${fRoiDisplay}</td>
                                <td class="col-hide-mobile" style="text-align: center; white-space: nowrap;"><span class="badge-indicator" style="white-space: nowrap;">${f.open_close_indicator || 'C'}</span></td>
                            </tr>
                        `;
                    }).join('');

                    return `
                        <div class="trade-card ${isExpanded ? 'expanded' : ''}">
                            <div class="trade-card-header" data-trade-idx="${idx}">
                                <!-- Row 1: Ticker, Badges, Net ROI & P&L Hero -->
                                <div class="trade-card-top">
                                    <div class="trade-card-top-left">
                                        <span class="mono card-idx-text">${tradeNumber}</span>
                                        <span class="badge-direction ${dirInfo.badgeClass}">${dirInfo.label}</span>
                                        <span class="card-ticker-text">${t.symbol}</span>
                                        <span class="badge-category">${t.asset_category || 'STK'}</span>
                                    </div>
                                    <div class="trade-card-top-right">
                                        ${roiSubHtml}
                                        <span class="card-pnl-hero mono ${pnlClass}">${pnlDisplay}</span>
                                        <div class="chevron-icon ${isExpanded ? 'rotated' : ''}">
                                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 12 15 18 9"/></svg>
                                        </div>
                                    </div>
                                </div>

                                <!-- Row 2: Metadata Sub-bar (Volume/fills prioritized, prices, time, fees) -->
                                <div class="trade-card-bottom">
                                    <div class="trade-card-bottom-left">
                                        <div class="meta-item-vol">
                                            <span class="meta-vol-qty mono">${Math.abs(t.quantity || 0)} qty</span>
                                            <span class="meta-vol-fills">(${fillsLabel})</span>
                                        </div>
                                        <span class="meta-sep">·</span>
                                        <div class="meta-item-price mono">${priceFlowHtml}</div>
                                        <span class="meta-sep">·</span>
                                        <div class="meta-item-time mono" ${timeTooltip ? `title="${timeTooltip}"` : ''}>${timeLineStr}</div>
                                    </div>
                                    <div class="meta-item-fees mono">Gross ${State.formatCurrency(t.gross_pnl || 0)} · Comm ${State.currency}${(t.commission || 0).toFixed(2)}${feeDragText}</div>
                                </div>
                            </div>

                            <!-- Expandable Body: Child Executions Fills -->
                            ${isExpanded ? `
                                <div class="trade-card-body">
                                    <div class="trade-fills-header">
                                        <span class="fills-title">${STRINGS.modal?.fills || 'Execution Fills'} (${fillsCount})</span>
                                    </div>
                                    <div class="trade-fills-table-wrap">
                                        <table class="trade-fills-table">
                                            <thead>
                                                <tr>
                                                    <th class="col-hide-mobile" style="white-space: nowrap;">#</th>
                                                    <th style="white-space: nowrap;">${this.timezoneMode === 'local' ? (STRINGS.modal?.tableTimeLocal || 'Time (CET)') : (STRINGS.modal?.tableTimeMarket || 'Time (EST)')}</th>
                                                    <th style="white-space: nowrap;">${STRINGS.modal?.tableSide || 'Side'}</th>
                                                    <th style="white-space: nowrap;">${STRINGS.modal?.tableQty || 'Volume'}</th>
                                                    <th style="white-space: nowrap;">${STRINGS.modal?.tablePrice || 'Price'}</th>
                                                    <th style="white-space: nowrap;">${STRINGS.modal?.tableGrossPnl || 'Gross P&L'}</th>
                                                    <th style="white-space: nowrap;">${STRINGS.modal?.tableCommission || 'Comm'}</th>
                                                    <th style="white-space: nowrap;">${STRINGS.modal?.tablePnl || 'Net P&L'}</th>
                                                    <th style="text-align: right; white-space: nowrap;" title="Net Return on Investment after commissions (hover value to view gross price return)">${STRINGS.modal?.tableRoi || '% Net ROI'}</th>
                                                    <th class="col-hide-mobile" style="text-align: center; white-space: nowrap;">Code</th>
                                                </tr>
                                            </thead>
                                            <tbody>
                                                ${fillsRowsHtml}
                                            </tbody>
                                        </table>
                                    </div>
                                </div>
                            ` : ''}
                        </div>
                    `;
                }).join('')}
            </div>
        `;
    },

    renderRawExecutionsHtml(rawTrades) {
        const timeHeader = this.timezoneMode === 'local' ? (STRINGS.modal?.tableTimeLocal || 'Time (CET)') : (STRINGS.modal?.tableTimeMarket || 'Time (EST)');
        const rowsHtml = rawTrades.map((t, idx) => {
            const isBuy = (t.buy_sell || '').toUpperCase() === 'BUY';
            const isCash = (t.asset_category || '').toUpperCase() === 'CASH' || (t.asset_category || '').toUpperCase() === 'FX';
            const ind = (t.open_close_indicator || '').toUpperCase();
            const isOpen = !isCash && (ind === 'O' || ind.startsWith('O;') || ind.includes('O')) && (t.realized_pnl === 0 || t.realized_pnl === null);
            const pnl = t.realized_pnl || 0;
            const pnlClass = isOpen ? 'pnl-neutral' : State.getPnlClass(pnl);
            const pnlDisplay = isCash
                ? (pnl !== 0 ? State.formatCurrency(pnl) : '<span style="color: var(--text-muted); font-size: 11px;">--</span>')
                : (isOpen
                    ? `<span style="color: var(--text-muted); font-size: 11px;">(Open)</span>`
                    : State.formatCurrency(pnl));
            const timeStr = this.formatTime(t.trade_time, t.trade_date);
            const timeTooltip = this.getTimeTooltip(t.trade_time, t.trade_date);

            const curr = t.raw_currency || t.currency || '';
            const currSym = curr === 'USD' ? '$' : (curr === 'EUR' ? '€' : (curr === 'GBP' ? '£' : ''));
            const priceDisplay = currSym ? `${currSym}${parseFloat(t.trade_price).toFixed(2)}` : (curr ? `${parseFloat(t.trade_price).toFixed(2)} ${curr}` : parseFloat(t.trade_price).toFixed(2));

            let commTitle = '';
            if (t.raw_currency && t.base_currency && t.raw_currency !== t.base_currency && t.raw_commission) {
                commTitle = `Original: ${parseFloat(t.raw_commission).toFixed(2)} ${t.raw_currency} (FX ${t.fx_rate_to_base || 1})`;
            }

            let pnlTitle = '';
            if (t.raw_currency && t.base_currency && t.raw_currency !== t.base_currency && t.raw_realized_pnl !== undefined && t.raw_realized_pnl !== null) {
                const rawVal = parseFloat(t.raw_realized_pnl);
                pnlTitle = `Original: ${rawVal >= 0 ? '+' : ''}${rawVal.toFixed(2)} ${t.raw_currency} (FX ${t.fx_rate_to_base || 1})`;
            }

            const sideBadgeHtml = isCash
                ? `<span class="badge-side badge-exchange">${STRINGS.modal?.exchange || 'EXCHANGE'}</span>`
                : `<span class="badge-side ${isBuy ? 'badge-buy' : 'badge-sell'}">${t.buy_sell}</span>`;

            // Gross P&L & Net ROI calculation for this raw execution
            const grossPnl = t._gross_pnl !== undefined ? t._gross_pnl : (pnl + (parseFloat(t.ib_commission) || 0));
            const grossClass = isOpen ? 'pnl-neutral' : State.getPnlClass(grossPnl);
            const grossDisplay = isCash
                ? (pnl !== 0 ? State.formatCurrency(pnl) : '<span style="color: var(--text-muted); font-size: 11px;">--</span>')
                : (isOpen
                    ? `<span style="color: var(--text-muted); font-size: 11px;">(Open)</span>`
                    : State.formatCurrency(grossPnl));

            let roiBadgeHtml = '<span style="color: var(--text-muted); font-size: 11px;">--</span>';
            if (!isOpen && !isCash) {
                let netRoiVal = t._roi_pct;
                let grossRoiVal = t._gross_roi_pct;
                const price = parseFloat(t.trade_price || 0);
                const qty = Math.abs(parseFloat(t.quantity || 0));
                const mult = (t.asset_category || '').toUpperCase() === 'OPT' ? 100 : 1;
                const fx = parseFloat(t.fx_rate_to_base || 1);
                const notional = price * qty * mult * fx;

                if (grossRoiVal === undefined || grossRoiVal === null) {
                    grossRoiVal = (notional > 0 && Math.abs(grossPnl) > 0) ? ((grossPnl / notional) * 100) : 0.0;
                }
                if (netRoiVal === undefined || netRoiVal === null) {
                    netRoiVal = (notional > 0 && Math.abs(pnl) > 0) ? ((pnl / notional) * 100) : grossRoiVal;
                }
                if (netRoiVal !== undefined && netRoiVal !== null && !isNaN(netRoiVal)) {
                    const roiClass = State.getPnlClass(netRoiVal);
                    const netSign = netRoiVal > 0 ? '+' : '';
                    const grossSign = (grossRoiVal || 0) > 0 ? '+' : '';
                    const roiTooltip = `Net ROI: ${netSign}${netRoiVal.toFixed(2)}% (Gross Price Return: ${grossSign}${(grossRoiVal || 0).toFixed(2)}%)`;
                    roiBadgeHtml = `<span class="badge-roi ${roiClass}" title="${roiTooltip}">${netSign}${netRoiVal.toFixed(2)}%</span>`;
                }
            }

            return `
                <tr>
                    <td class="mono col-hide-mobile" style="font-size: 11px; color: var(--text-muted); width: 32px; white-space: nowrap;">#${rawTrades.length - idx}</td>
                    <td class="mono" style="white-space: nowrap;" ${timeTooltip ? `title="${timeTooltip}"` : ''}>${timeStr}</td>
                    <td style="white-space: nowrap;">
                        <span style="display: inline-flex; align-items: center; gap: 5px; white-space: nowrap;">
                            <strong style="white-space: nowrap;">${t.symbol}</strong>
                            <span class="badge-category" style="font-size: 9px; padding: 1px 4px; white-space: nowrap;">${t.asset_category}</span>
                        </span>
                    </td>
                    <td style="white-space: nowrap;">${sideBadgeHtml}</td>
                    <td class="mono" style="white-space: nowrap;">${Math.abs(t.quantity)}</td>
                    <td class="mono" style="white-space: nowrap;" title="${curr ? `Currency: ${curr}` : ''}">${priceDisplay}</td>
                    <td class="mono ${grossClass}" style="font-weight: 600; white-space: nowrap;">${grossDisplay}</td>
                    <td class="mono" ${commTitle ? `title="${commTitle}"` : ''} style="color: var(--text-muted); white-space: nowrap;">${State.currency}${parseFloat(t.ib_commission || 0).toFixed(2)}</td>
                    <td class="mono ${pnlClass}" style="font-weight: 700; white-space: nowrap;" ${pnlTitle ? `title="${pnlTitle}"` : ''}>${pnlDisplay}</td>
                    <td class="mono" style="text-align: right; white-space: nowrap;">${roiBadgeHtml}</td>
                    <td class="col-hide-mobile" style="text-align: center; white-space: nowrap;"><span class="badge-indicator" style="white-space: nowrap;">${t.open_close_indicator || 'C'}</span></td>
                </tr>
            `;
        }).join('');

        return `
            <div class="trades-table-wrapper">
                <table class="trades-table">
                    <thead>
                        <tr>
                            <th class="col-hide-mobile" style="white-space: nowrap;">#</th>
                            <th style="white-space: nowrap;">${timeHeader}</th>
                            <th style="white-space: nowrap;">${STRINGS.modal?.tableSymbol || 'Symbol'}</th>
                            <th style="white-space: nowrap;">${STRINGS.modal?.tableSide || 'Side'}</th>
                            <th style="white-space: nowrap;">${STRINGS.modal?.tableQty || 'Volume'}</th>
                            <th style="white-space: nowrap;">${STRINGS.modal?.tablePrice || 'Price'}</th>
                            <th style="white-space: nowrap;">${STRINGS.modal?.tableGrossPnl || 'Gross P&L'}</th>
                            <th style="white-space: nowrap;">${STRINGS.modal?.tableCommission || 'Comm'}</th>
                            <th style="white-space: nowrap;">${STRINGS.modal?.tablePnl || 'Net P&L'}</th>
                            <th style="text-align: right; white-space: nowrap;" title="Net Return on Investment after commissions (hover value to view gross price return)">${STRINGS.modal?.tableRoi || '% Net ROI'}</th>
                            <th class="col-hide-mobile" style="text-align: center; white-space: nowrap;">Code</th>
                        </tr>
                    </thead>
                    <tbody>
                        ${rowsHtml}
                    </tbody>
                </table>
            </div>
        `;
    }
};

window.DayModal = DayModal;
