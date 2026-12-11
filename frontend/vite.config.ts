import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev server on 127.0.0.1:5173 (an allowed origin on the backend). API calls go to :8000 directly.
export default defineConfig({ plugins: [react()], server: { host: "127.0.0.1", port: 5173 } });
