import { bindings, defineConfig } from "cf/config";
import * as entrypoint from "./src/index.ts" with { type: "cf-worker" };

// The only public part. It holds the webhook secret and can do one thing: hand an
// installation event to the worker. It cannot read any other secret (F9.10).
export default defineConfig({
	worker: {
		name: "guardian-webhook",
		entrypoint,
		compatibilityDate: "2026-12-17",
		workersDev: true,
		previewUrls: false,
		observability: { enabled: true },
		env: {
			JOBS: bindings.worker({ worker: "guardian-worker", exportName: "JobsApi" }),
			GITHUB_WEBHOOK_SECRET: bindings.secret(),
		},
	},
});
