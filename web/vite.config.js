import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8000",
      "/healthz": "http://127.0.0.1:8000",
      "/ws": { target: "ws://127.0.0.1:8000", ws: true },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes("node_modules")) return undefined;
          if (/node_modules\/(react|react-dom|react-router|scheduler)\//.test(id)) return "react";
          if (id.includes("node_modules/echarts/lib/chart/")) return "echarts-charts";
          if (id.includes("node_modules/echarts/lib/component/")) return "echarts-components";
          if (/node_modules\/(echarts|zrender)\//.test(id)) return "echarts-core";
          if (id.includes("node_modules/klinecharts/")) return "klinecharts";
          return undefined;
        },
      },
    },
  },
});
