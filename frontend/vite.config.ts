import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";

export default defineConfig(({ mode }) => {
  const { APP_PORT = "8080" } = loadEnv(mode, "..", "APP_PORT");
  const proxy = { "/api": `http://127.0.0.1:${APP_PORT}` };
  return {
    plugins: [react(), tailwindcss()],
    server: { proxy },
    preview: { proxy },
  };
});
