import { createRoot } from "react-dom/client";
import { ModuleContextProvider, TxRoot, type Json, type ModuleContext } from "@talyx/sdk";
import { RecommendationPanel, readSavedState, type SavedPanelState } from "./RecommendationPanel";
import { recommendationStyles } from "./styles";

export function activate(ctx: ModuleContext): void {
  ctx.panels.provide("main", (element, panel) => {
    const root = createRoot(element);
    element.style.height = "100%";
    element.style.overflow = "hidden";
    const stateRef: { current: SavedPanelState } = { current: readSavedState(panel.initialState) };
    root.render(
      <ModuleContextProvider.Provider value={panel}>
        <TxRoot overlay={panel.overlayRoot} style={{ height: "100%", minHeight: 0, overflow: "hidden" }}>
          <style>{recommendationStyles}</style>
          <RecommendationPanel ctx={panel} stateRef={stateRef} />
        </TxRoot>
      </ModuleContextProvider.Provider>,
    );
    return {
      captureState: () => stateRef.current as unknown as Json,
      dispose: () => root.unmount(),
    };
  });
}
