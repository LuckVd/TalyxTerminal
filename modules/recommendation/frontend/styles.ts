export const recommendationStyles = `
.rec-root {
  --rec-select: var(--tx-series-1);
  --rec-select-wash: color-mix(in srgb, var(--tx-series-1) 12%, var(--tx-clear));
  --rec-select-hover: color-mix(in srgb, var(--tx-series-1) 7%, var(--tx-clear));
  --rec-select-line: color-mix(in srgb, var(--tx-series-1) 40%, var(--tx-clear));
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  min-width: 0;
  overflow: hidden;
  background: var(--tx-bg);
  color: var(--tx-text);
  font-family: var(--tx-font);
}

/* Top panel navigation bar */
.rec-nav {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--tx-space-2);
  padding: 0 var(--tx-space-3);
  border-bottom: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-panel);
  min-width: 0;
}
.rec-nav-end {
  display: flex;
  align-items: center;
  gap: var(--tx-space-2);
  flex: none;
}

/* Main scrolling surfaces */
.rec-body {
  flex: 1 1 auto;
  min-height: 0;
  min-width: 0;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.rec-scroll {
  flex: 1 1 auto;
  min-height: 0;
  min-width: 0;
  overflow: auto;
}
.rec-pad {
  padding: var(--tx-space-3) var(--tx-space-4);
  display: flex;
  flex-direction: column;
  gap: var(--tx-space-3);
  min-width: 0;
}
.rec-center {
  flex: 1 1 auto;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--tx-space-6) var(--tx-space-4);
}
.rec-skeleton-wrap {
  display: flex;
  flex-direction: column;
  gap: var(--tx-space-3);
  padding: var(--tx-space-4);
  max-width: 960px;
}

/* Compact strategy switcher: short names, a status dot and latest snapshot date in one line */
.rec-roster {
  flex: none;
  border-bottom: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-panel);
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--tx-space-1);
  padding: var(--tx-space-1) var(--tx-space-3);
}
.rec-roster-row {
  display: inline-flex;
  align-items: center;
  gap: var(--tx-space-1-half);
  padding: 2px var(--tx-space-2);
  border: var(--tx-hairline) solid transparent;
  border-radius: var(--tx-radius-pill);
  min-width: 0;
  cursor: pointer;
  transition: background var(--tx-row-time) var(--tx-ease);
}
.rec-roster-row:hover { background: var(--tx-hover); }
.rec-roster-row[data-active="true"] {
  background: var(--rec-select-wash);
  border-color: var(--rec-select-line);
}
.rec-roster-dot {
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: var(--tx-radius-pill);
  background: var(--tx-text-3);
}
.rec-roster-dot[data-tone="live"] { background: var(--rec-select); }
.rec-roster-dot[data-tone="replay"] { background: var(--tx-watch); }
.rec-roster-dot[data-tone="warn"] { background: var(--tx-watch); }
.rec-roster-dot[data-tone="busy"] { background: var(--tx-text-2); }
.rec-roster-name {
  font-weight: var(--tx-weight-strong);
  color: var(--tx-text);
  font-size: var(--tx-size-sm);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rec-roster-row[data-active="true"] .rec-roster-name {
  color: var(--rec-select);
}
.rec-roster-date {
  color: var(--tx-text-3);
  font-size: var(--tx-size-xs);
  white-space: nowrap;
}
.rec-roster-row[data-active="true"] .rec-roster-date {
  color: var(--tx-text-2);
}

/* Control bar */
.rec-controls {
  flex: none;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--tx-space-2);
  padding: var(--tx-space-2) var(--tx-space-3);
  border-bottom: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-panel);
  min-width: 0;
}
.rec-control-group {
  display: inline-flex;
  align-items: center;
  gap: var(--tx-space-1-half);
  min-width: 0;
}
.rec-select-date { width: min(195px, 100%); min-width: 140px; }
.rec-select-compact { width: auto; min-width: 112px; }
.rec-date-input { width: 136px; }
.rec-query-input { width: min(220px, 100%); min-width: 130px; }

/* Semantic status pills: full border + subtle tint, zero one-sided bars, zero buy/sell colors */
.rec-badge {
  display: inline-flex;
  align-items: center;
  gap: var(--tx-space-1);
  padding: 2px var(--tx-space-2);
  border-radius: var(--tx-radius-pill);
  border: var(--tx-hairline) solid var(--tx-line-2);
  background: var(--tx-white-035);
  color: var(--tx-text-2);
  font-size: var(--tx-size-xs);
  font-weight: var(--tx-weight-medium);
  line-height: 1.4;
  white-space: nowrap;
}
.rec-badge[data-tone="live"] {
  border-color: var(--rec-select-line);
  background: var(--rec-select-wash);
  color: var(--rec-select);
}
.rec-badge[data-tone="replay"] {
  border-color: var(--tx-watch-line);
  background: var(--tx-watch-wash);
  color: var(--tx-watch);
}
.rec-badge[data-tone="warn"] {
  border-color: var(--tx-watch-line);
  background: var(--tx-watch-wash);
  color: var(--tx-watch);
}
.rec-badge[data-tone="fix"] {
  border-color: var(--tx-ember-line);
  background: var(--tx-ember-wash);
  color: var(--tx-ember-text);
}
.rec-badge[data-tone="select"] {
  border-color: var(--rec-select-line);
  background: var(--rec-select-wash);
  color: var(--rec-select);
}
.rec-badge[data-tone="muted"] {
  border-color: var(--tx-line);
  background: transparent;
  color: var(--tx-text-3);
}
.rec-badge .tx-icon { width: 12px; height: 12px; }

/* Quiet single-line operational metadata strip (no big metric cards) */
.rec-meta-strip {
  flex: none;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--tx-space-1-half) var(--tx-space-4);
  padding: var(--tx-space-1-half) var(--tx-space-3);
  border-bottom: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-card);
  font-size: var(--tx-size-xs);
  color: var(--tx-text-2);
}
.rec-meta-item {
  display: inline-flex;
  align-items: baseline;
  gap: var(--tx-space-1);
  white-space: nowrap;
}
.rec-meta-label { color: var(--tx-text-3); }
.rec-meta-value { color: var(--tx-text); font-weight: var(--tx-weight-medium); }
.rec-meta-warn { color: var(--tx-watch); font-weight: var(--tx-weight-medium); }
.rec-meta-note { margin-left: auto; color: var(--tx-text-3); }

/* Alert container */
.rec-banner {
  flex: none;
  padding: var(--tx-space-2) var(--tx-space-3);
  border-bottom: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-bg);
}

/* Split layout helpers */
.rec-split-host {
  flex: 1 1 auto;
  min-height: 0;
  min-width: 0;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.rec-stacked {
  flex: 1 1 auto;
  min-height: 0;
  min-width: 0;
  overflow: auto;
  display: flex;
  flex-direction: column;
}
.rec-stacked-evidence {
  border-top: var(--tx-hairline) solid var(--tx-line-2);
  background: var(--tx-panel);
}

/* Main left pane */
.rec-main-pane {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  min-width: 0;
  overflow: hidden;
}
.rec-subbar {
  flex: none;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--tx-space-2);
  padding: var(--tx-space-2) var(--tx-space-3);
  border-bottom: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-bg);
}
.rec-table-wrap {
  width: 100%;
  overflow-x: auto;
}
.rec-watch-table th:nth-child(1),
.rec-watch-table td:nth-child(1) {
  width: 4.25rem;
}
.rec-watch-table th:nth-child(2),
.rec-watch-table td:nth-child(2) {
  width: 15rem;
}
.rec-watch-table th:nth-child(3),
.rec-watch-table td:nth-child(3) {
  width: 6.5rem;
}
.rec-watch-table .rec-col-metric {
  width: 8rem;
  padding-right: var(--tx-space-5);
}
.rec-watch-table .rec-col-industry {
  padding-left: var(--tx-space-2);
}
.rec-watch-table th:last-child,
.rec-watch-table td:last-child {
  width: 6.5rem;
}
.rec-table-scroll {
  flex: 1 1 auto;
  min-height: 0;
  overflow: auto;
  outline: none;
}

/* Row selection in terminal selected blue (never orange/red/green buy-sell) */
.rec-row {
  cursor: pointer;
}
.rec-row:hover td {
  background: var(--rec-select-hover);
}
.rec-row[data-picked="true"] td {
  background: var(--rec-select-wash);
}
.rec-row[data-picked="true"] .rec-code {
  color: var(--rec-select);
  font-weight: var(--tx-weight-strong);
}

.rec-code {
  font-family: var(--tx-font-mono);
  font-variant-numeric: tabular-nums;
  color: var(--tx-text);
}
.rec-name {
  color: var(--tx-text);
  font-weight: var(--tx-weight-medium);
}
.rec-sub {
  color: var(--tx-text-3);
  font-size: var(--tx-size-xs);
}
.rec-delta {
  font-family: var(--tx-font-mono);
  font-variant-numeric: tabular-nums;
  color: var(--tx-text-2);
}
.rec-delta[data-kind="up"] {
  color: var(--tx-text);
  font-weight: var(--tx-weight-strong);
}
.rec-delta[data-kind="down"] {
  color: var(--tx-text-2);
}
.rec-delta[data-kind="first"],
.rec-delta[data-kind="unknown"],
.rec-delta[data-kind="flat"] {
  color: var(--tx-text-3);
}

/* Secondary blocks below main ranking table: Exited list & Exclusions */
.rec-subblock {
  border-top: var(--tx-hairline) solid var(--tx-line-2);
  padding: var(--tx-space-3);
  display: flex;
  flex-direction: column;
  gap: var(--tx-space-2);
}
.rec-subblock-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--tx-space-2);
}
.rec-subblock-title {
  font-size: var(--tx-size-sm);
  font-weight: var(--tx-weight-strong);
  color: var(--tx-text);
}
.rec-empty-inline {
  font-size: var(--tx-size-xs);
  color: var(--tx-text-3);
  padding: var(--tx-space-1) 0;
}

/* Evidence inspector key-value facts */
.rec-kv {
  display: grid;
  grid-template-columns: minmax(92px, auto) minmax(0, 1fr);
  gap: var(--tx-space-1-half) var(--tx-space-3);
  margin: 0;
  font-size: var(--tx-size-sm);
}
.rec-kv dt {
  color: var(--tx-text-3);
  white-space: nowrap;
}
.rec-kv dd {
  margin: 0;
  color: var(--tx-text);
  min-width: 0;
  overflow-wrap: anywhere;
  text-align: right;
}
.rec-kv dd[data-align="left"] {
  text-align: left;
}
.rec-meaning {
  font-size: var(--tx-size-xs);
  line-height: var(--tx-leading-note);
  color: var(--tx-text-2);
  padding: var(--tx-space-2);
  border-radius: var(--tx-radius-sm);
  border: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-card);
}
.rec-inspector-title {
  display: flex;
  align-items: baseline;
  gap: var(--tx-space-2);
  min-width: 0;
  overflow: hidden;
}
.rec-inspector-name {
  color: var(--tx-text);
  font-weight: var(--tx-weight-strong);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rec-chips {
  display: flex;
  flex-wrap: wrap;
  gap: var(--tx-space-1);
}
.rec-chip {
  display: inline-flex;
  align-items: center;
  padding: 1px var(--tx-space-1-half);
  border-radius: var(--tx-radius-xs);
  border: var(--tx-hairline) solid var(--tx-line-2);
  background: var(--tx-white-035);
  font-family: var(--tx-font-mono);
  font-size: var(--tx-size-xs);
  color: var(--tx-text-2);
}
.rec-chip[data-tone="warn"] {
  border-color: var(--tx-watch-line);
  background: var(--tx-watch-wash);
  color: var(--tx-watch);
}

/* Popover form for Run Now */
.rec-run-pop {
  display: flex;
  flex-direction: column;
  gap: var(--tx-space-3);
  width: min(300px, 84vw);
}
.rec-run-pop-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--tx-space-2);
}

/* Manage page layout */
.rec-manage-wrap {
  max-width: 1080px;
  margin: 0 auto;
  padding: var(--tx-space-4);
  width: 100%;
}
.rec-reason-list {
  display: flex;
  flex-direction: column;
}
.rec-reason-item {
  padding: var(--tx-space-2-half) var(--tx-pad);
  display: flex;
  flex-direction: column;
  gap: var(--tx-space-1);
}
.rec-reason-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--tx-space-2);
}
.rec-reason-msg {
  font-size: var(--tx-size-sm);
  color: var(--tx-text);
  line-height: var(--tx-leading);
}
.rec-reason-next {
  font-size: var(--tx-size-xs);
  color: var(--tx-text-2);
  line-height: var(--tx-leading);
}
.rec-reason-ev {
  font-family: var(--tx-font-mono);
  font-size: var(--tx-size-xs);
  color: var(--tx-text-3);
}
.rec-action-row {
  display: inline-flex;
  align-items: center;
  gap: var(--tx-space-1-half);
  flex-wrap: wrap;
}
/* A strategy binding: its copy takes the room it needs; the actions wrap below it on narrow screens. */
.rec-binding-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--tx-space-2) var(--tx-space-4);
  padding: var(--tx-space-2-half) 0;
  border-bottom: var(--tx-hairline) solid var(--tx-line);
}
.rec-binding-row:last-child {
  border-bottom: 0;
}
.rec-binding-copy {
  flex: 1 1 16rem;
  min-width: 0;
}
.rec-binding-name {
  font-size: var(--tx-size);
  font-weight: var(--tx-weight-medium);
  overflow-wrap: anywhere;
}
.rec-binding-detail {
  margin-top: var(--tx-hairline);
  font-size: var(--tx-size-xs);
  color: var(--tx-text-3);
}
.rec-json {
  margin: 0;
  padding: var(--tx-space-2-half);
  border-radius: var(--tx-radius-sm);
  border: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-card);
  font-family: var(--tx-font-mono);
  font-size: var(--tx-size-xs);
  line-height: var(--tx-leading-code);
  color: var(--tx-text-2);
  overflow: auto;
  max-height: 360px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

/* History split / inline viewer */
.rec-filter-bar {
  display: flex;
  align-items: flex-end;
  flex-wrap: wrap;
  gap: var(--tx-space-2);
  padding: var(--tx-space-2) var(--tx-space-3);
  border-bottom: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-panel);
}
.rec-note-list {
  display: flex;
  flex-direction: column;
  gap: var(--tx-space-1);
  margin: 0;
  padding-left: var(--tx-space-4);
  font-size: var(--tx-size-xs);
  color: var(--tx-text-2);
  line-height: var(--tx-leading-note);
}

@media (max-width: 760px) {
  .rec-nav {
    padding: 0 var(--tx-space-2);
  }
  .rec-controls {
    padding: var(--tx-space-2);
  }
  .rec-meta-note {
    margin-left: 0;
    flex-basis: 100%;
  }
  .rec-select-date {
    width: 100%;
  }
  .rec-manage-wrap {
    padding: var(--tx-space-3) var(--tx-space-2);
  }
  .rec-binding-copy {
    flex-basis: 100%;
  }
}

@media (prefers-reduced-motion: reduce) {
  .rec-roster-row,
  .rec-row td {
    transition: none;
  }
}

/* Unified single-row workbench bar & collapsible notice strip (3-layer layout) */
.rec-bar {
  flex: none;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--tx-space-2) var(--tx-space-3);
  padding: var(--tx-space-2) var(--tx-space-3);
  border-bottom: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-panel);
  min-width: 0;
}
.rec-bar-main {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--tx-space-2);
  min-width: 0;
}
.rec-bar-title {
  margin: 0;
  font-size: var(--tx-size);
  font-weight: var(--tx-weight-strong);
  color: var(--tx-text);
  white-space: nowrap;
}
.rec-bar-sep {
  width: var(--tx-hairline);
  height: 16px;
  background: var(--tx-line-2);
  flex: none;
}
.rec-bar-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--tx-space-2-half);
  margin-left: auto;
}
.rec-bar-meta {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--tx-space-1) var(--tx-space-3);
  font-size: var(--tx-size-xs);
  color: var(--tx-text-2);
}
.rec-auto-switch { display: inline-flex; align-items: center; gap: var(--tx-space-1-half); }

/* Single collapsible notice strip: quiet 1-line summary by default, expands on demand */
.rec-notice {
  flex: none;
  border-bottom: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-card);
  color: var(--tx-text-2);
  font-size: var(--tx-size-xs);
}
.rec-notice[data-tone="watch"] {
  border-bottom-color: var(--tx-watch-line);
  background: var(--tx-watch-wash);
}
.rec-notice[data-tone="failed"] {
  border-bottom-color: var(--tx-ember-line);
  background: var(--tx-ember-wash);
}
.rec-notice-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--tx-space-2);
  padding: var(--tx-space-1-half) var(--tx-space-3);
}
.rec-notice-details {
  width: 100%;
}
.rec-notice-summary {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--tx-space-1-half);
  padding: var(--tx-space-1-half) var(--tx-space-3);
  cursor: pointer;
  list-style: none;
  user-select: none;
}
.rec-notice-summary::-webkit-details-marker {
  display: none;
}
.rec-notice-summary > .tx-icon {
  width: 14px;
  height: 14px;
  flex: none;
  color: var(--tx-text-3);
}
.rec-notice[data-tone="watch"] .rec-notice-summary > .tx-icon { color: var(--tx-watch); }
.rec-notice[data-tone="failed"] .rec-notice-summary > .tx-icon { color: var(--tx-ember); }
.rec-notice-title {
  font-weight: var(--tx-weight-medium);
  color: var(--tx-text);
}
.rec-notice-toggle {
  color: var(--tx-text-3);
  font-weight: var(--tx-weight-medium);
}
.rec-notice-body {
  display: flex;
  flex-direction: column;
  gap: var(--tx-space-1-half);
  padding: 0 var(--tx-space-3) var(--tx-space-2-half) var(--tx-space-3);
}
.rec-notice-line {
  line-height: var(--tx-leading);
  color: var(--tx-text-2);
}
.rec-inspector-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--tx-space-2);
  width: 100%;
  flex-wrap: wrap;
}
.rec-inspector-note {
  font-size: var(--tx-size-xs);
  color: var(--tx-text-3);
}
.rec-missing-list { display: flex; flex-wrap: wrap; gap: var(--tx-space-1); }
.rec-revision-note {
  flex: none;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--tx-space-2);
  padding: var(--tx-space-1-half) var(--tx-space-3);
  border-bottom: var(--tx-hairline) solid var(--tx-line);
  background: var(--tx-card);
}
.rec-stock-name { margin-left: var(--tx-space-1); }
.rec-match-score { font-family: var(--tx-font-mono); font-variant-numeric: tabular-nums; font-weight: var(--tx-weight-strong); color: var(--tx-text); }
.rec-reason { font-size: var(--tx-size-xs); color: var(--tx-text-2); max-width: 22rem; white-space: normal; }

/* Strategy management */
.rec-strategy-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--tx-space-2) var(--tx-space-4);
  padding: var(--tx-space-3) 0;
  border-bottom: var(--tx-hairline) solid var(--tx-line);
}
.rec-strategy-row:last-child { border-bottom: 0; }
.rec-strategy-row .rec-binding-name { display: flex; align-items: center; gap: var(--tx-space-1-half); flex-wrap: wrap; }
.rec-editor { display: flex; flex-direction: column; gap: var(--tx-space-3); width: 100%; min-width: 0; }
.rec-editor-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--tx-space-2) var(--tx-space-3); }
.rec-preview { display: flex; flex-direction: column; gap: var(--tx-space-2); border-top: var(--tx-hairline) solid var(--tx-line); padding-top: var(--tx-space-2); min-width: 0; }
.rec-preview .rec-table-wrap { width: 100%; max-width: 100%; overflow-x: auto; }
.rec-preview .tx-table { table-layout: fixed; }
.rec-preview .tx-table th:nth-child(1), .rec-preview .tx-table td:nth-child(1) { width: 4.25rem; }
.rec-preview .tx-table th:nth-child(2), .rec-preview .tx-table td:nth-child(2) { width: 12.5rem; }
.rec-preview .tx-table th:nth-child(3), .rec-preview .tx-table td:nth-child(3) { width: 6.5rem; }
.rec-preview .tx-table td { height: auto; padding-top: 7px; padding-bottom: 7px; white-space: normal; vertical-align: top; line-height: 1.5; }
.rec-preview-stock { white-space: normal; }
.rec-preview-reason { white-space: normal; overflow-wrap: anywhere; color: var(--tx-text-2); }
@media (max-width: 760px) {
  .rec-bar { padding: var(--tx-space-2); }
  .rec-bar-actions { width: 100%; justify-content: space-between; }
  .rec-editor-grid { grid-template-columns: 1fr; }
  .rec-reason { max-width: 12rem; }
  .rec-preview .tx-table { table-layout: auto; }
  .rec-preview .tx-table, .rec-preview .tx-table tbody, .rec-preview .tx-table tr, .rec-preview .tx-table td { display: block; width: auto; }
  .rec-preview .tx-table thead { display: none; }
  .rec-preview .tx-table tr { padding: var(--tx-space-2) 0; border-bottom: var(--tx-hairline) solid var(--tx-line); }
  .rec-preview .tx-table tbody tr:last-child { border-bottom: 0; }
  .rec-preview .tx-table td { border: 0; padding: 2px 0; height: auto; }
  .rec-preview .tx-table td:first-child, .rec-preview .tx-table td:last-child { padding-left: 0; padding-right: 0; }
  .rec-preview .tx-table td:nth-child(1) { display: inline-block; margin-right: var(--tx-space-1-half); color: var(--tx-text-3); font-variant-numeric: tabular-nums; }
  .rec-preview .tx-table td:nth-child(2) { display: inline; }
  .rec-preview .tx-table td:nth-child(3) { display: inline-block; margin-left: var(--tx-space-2); color: var(--tx-text-2); }
  .rec-preview .tx-table td:nth-child(4) { margin-top: var(--tx-space-1); }
}
`;
