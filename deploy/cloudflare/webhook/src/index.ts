import { type EventSink, handle } from "./webhook.ts";

// `JOBS` is the worker's `JobsApi`, whose only method is `enqueueEvent`.
export default {
	fetch(request, env) {
		return handle(request, env.GITHUB_WEBHOOK_SECRET, env.JOBS as unknown as EventSink);
	},
} satisfies ExportedHandler<Env>;
