import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

/** Recharts plus the dependencies nothing else in the app imports. */
const RECHARTS_ONLY = [
  "recharts",
  "@reduxjs/toolkit",
  "decimal.js-light",
  "eventemitter3",
  "immer",
  "react-redux",
  "redux",
  "redux-thunk",
  "reselect",
  "tiny-invariant",
  "victory-vendor",
];

export default defineConfig({
  plugins: [react()],
  server: {
    host: "0.0.0.0",
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8765",
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: true,
    rollupOptions: {
      output: {
        // Vendor chunks, none of which the entry modulepreloads except React:
        //  - react: React + react-dom, cached across app releases. It must be
        //    named here; otherwise Rollup folds React into the first manual
        //    chunk that imports it (the old `{ recharts: ["recharts"] }` put
        //    React in the Recharts chunk, forcing all ~480 kB of it onto
        //    first paint).
        //  - recharts: Recharts and the packages only it uses; loads with the
        //    first chart.
        //  - chart-deps: d3 modules and es-toolkit, shared by Recharts and
        //    Mermaid, so a Mermaid diagram does not pull in Recharts.
        manualChunks(id) {
          const match = /node_modules[\\/]((?:@[^\\/]+[\\/])?[^\\/]+)/.exec(id);
          if (!match) return undefined;
          const pkg = match[1].replace("\\", "/");
          if (["react", "react-dom", "scheduler"].indexOf(pkg) >= 0) return "react";
          if (RECHARTS_ONLY.indexOf(pkg) >= 0) return "recharts";
          if (/^d3-/.test(pkg) || pkg === "internmap" || pkg === "es-toolkit") return "chart-deps";
          return undefined;
        },
      },
    },
  },
});
