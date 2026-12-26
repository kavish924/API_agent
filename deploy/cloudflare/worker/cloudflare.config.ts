import { bindings, defineConfig, defineContainer, defineWorker, exports, triggers } from "cf/config";
import * as entrypoint from "./src/index.ts" with { type: "cf-worker" };

const runner = defineContainer({
	name: "guardian-runner",
	schedulingPolicy: "durable-object",
	images: { base: { dockerfile: "../runner.Dockerfile", buildContext: "../../.." } },
});

const sandbox = defineContainer({
	name: "guardian-sandbox",
	schedulingPolicy: "durable-object",
	images: { base: { dockerfile: "../../../guardian/sandbox/Dockerfile" } },
});

const worker = defineWorker({
	name: "guardian-worker",
	entrypoint,
	compatibilityDate: "2026-12-17",
	// No public address: it is reached by cron, by the webhook Worker's service binding
	// and by its own containers.
	workersDev: false,
	previewUrls: false,
	observability: { enabled: true },
	triggers: [triggers.scheduled({ schedule: "17 6 * * *" })],
	env: {
		BLOBS: bindings.r2({ name: "guardian-blobs" }),
		CONTROL: bindings.kv(),
		JOBS: bindings.workflow({
			name: "guardian-jobs",
			worker: "guardian-worker",
			exportName: "JobsWorkflow",
		}),
		LLM_PROVIDER: bindings.text("gemini"),
		DATABASE_URL: bindings.secret(),
		GEMINI_API_KEY: bindings.secret(),
		GITHUB_APP_ID: bindings.secret(),
		GITHUB_PRIVATE_KEY: bindings.secret(),
	},
	exports: {
		JobsWorkflow: exports.workflow({ name: "guardian-jobs" }),
		Runner: exports.durableObject({ storage: "sqlite", container: runner }),
		SandboxBox: exports.durableObject({ storage: "sqlite", container: sandbox }),
	},
});

export default defineConfig({ worker, containers: [runner, sandbox] });
