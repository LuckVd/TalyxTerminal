import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const panel = readFileSync(new URL("./Sources.tsx", import.meta.url), "utf8");

describe("Market's source detail", () => {
  it("asks before deleting a source's local data, as the Library does", () => {
    const button = /title=\{t\("Local data"\)\} actions=\{<TxButton[^>]*onClick=\{([^}]*)\}/.exec(panel);
    expect(button?.[1]).toBe("() => setDeleting(true)");
    expect(panel).toMatch(/<TxDialog open=\{deleting\}[\s\S]*onClick=\{\(\) => \{ setDeleting\(false\); onDelete\(\); \}\}/);
    expect(panel.match(/onDelete\(\)/g)).toHaveLength(1);
  });
  it("shows Baostock request usage below its row and refreshes source data while the tab is open", () => {
    expect(panel).toContain('source.id === "baostock" ? source.requestUsage : undefined');
    expect(panel).toContain("market-source-usage-row");
    expect(panel).toContain("<TxProgress");
    expect(panel).toContain("onRefreshSources");
    expect(panel).toContain("ctx.setInterval");
  });
});
