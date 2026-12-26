import { cloudflare } from "@cloudflare/vite-plugin";
import { defineConfig } from "vite";

// No debugger port: the two Workers run side by side in local development.
export default defineConfig({ plugins: [cloudflare({ inspectorPort: false })] });
