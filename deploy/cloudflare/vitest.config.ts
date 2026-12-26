import { defineConfig } from "vitest/config";

// Plain unit tests: the logic lives in modules that do not import the Workers runtime.
export default defineConfig({ test: { include: ["*/test/*.test.ts"] } });
