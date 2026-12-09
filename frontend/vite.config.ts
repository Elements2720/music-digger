import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, ".", "VITE_");
  const allowedHostsRaw = env.VITE_ALLOWED_HOSTS?.trim();
  const allowedHosts = allowedHostsRaw
    ? allowedHostsRaw
        .split(",")
        .map((host: string) => host.trim())
        .filter(Boolean)
    : undefined;

  return {
    plugins: [react(), tailwindcss()],
    server: {
      host: env.VITE_HOST || "127.0.0.1",
      ...(allowedHosts && allowedHosts.length > 0 ? { allowedHosts } : {}),
      strictPort: false,
      proxy: {
        "/api": env.VITE_API_TARGET || "http://127.0.0.1:8000",
      },
    },
    build: {
      outDir: "dist",
      chunkSizeWarningLimit: 900,
    },
  };
});
