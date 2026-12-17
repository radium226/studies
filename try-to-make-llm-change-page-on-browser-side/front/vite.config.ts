import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    // The back serves the AG-UI endpoint: going through Vite keeps the page and the API on one origin.
    proxy: { "/api": process.env.BACK_URL ?? "http://127.0.0.1:8000" },
  },
});
