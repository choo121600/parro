import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { resolve } from "node:path";

// Multi-page app: three separate role clients (browser-first, responsive SPA).
// admin/speaker/audience are distinct entry points (fact-client-form).
export default defineConfig({
  plugins: [
    react(),
    {
      name: "parro-root-redirect",
      configureServer(server) {
        server.middlewares.use((req, res, next) => {
          if (req.url === "/") {
            res.writeHead(302, { Location: "/organizer/" });
            res.end();
            return;
          }
          next();
        });
      },
    },
  ],
  server: {
    host: true,
    port: 5173,
    proxy: {
      "/api": {
        target: process.env.PARRO_API_UPSTREAM ?? "http://127.0.0.1:8000",
        ws: true,
      },
    },
  },
  build: {
    rollupOptions: {
      input: {
        organizer: resolve(__dirname, "organizer/index.html"),
        speaker: resolve(__dirname, "speaker/index.html"),
        audience: resolve(__dirname, "audience/index.html"),
      },
    },
  },
});
