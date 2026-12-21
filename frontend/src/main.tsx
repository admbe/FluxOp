import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import App from "./App";
import { installPreloadErrorReload } from "./chunkReload";
import { ContextEnvelopeProvider } from "./context";
import "./tokens.css";
import "./styles.css";

installPreloadErrorReload();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    {/* The envelope provider sits above App because App itself consumes it:
        useIntelligenceConversation runs in App's body, and a provider
        rendered in App's own JSX would leave it reading the empty default. */}
    <ContextEnvelopeProvider>
      <App />
    </ContextEnvelopeProvider>
  </StrictMode>,
);
