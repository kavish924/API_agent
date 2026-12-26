import {
	DurableObject,
	WorkerEntrypoint,
	WorkflowEntrypoint,
	type WorkflowEvent,
	type WorkflowStep,
} from "cloudflare:workers";
import {
	blobs,
	control,
	type Finished,
	PYPI_HOSTS,
	type Phase,
	pypiAllowed,
	type StartOptions,
	sandbox,
} from "./gateways.ts";
import { createJob, type Job, type JobStatus, runJob } from "./jobs.ts";

const MINUTE = 60_000;
const PORT = 8080;
const CA_FILE = "/etc/cloudflare/certs/cloudflare-containers-ca.crt";

// --- jobs ---------------------------------------------------------------------------------

export class JobsWorkflow extends WorkflowEntrypoint<Env, Job> {
	async run(event: WorkflowEvent<Job>, step: WorkflowStep): Promise<void> {
		const runner = this.ctx.exports.Runner.getByName("runner"); // one runner for everything
		await runJob(
			{
				do: (name, callback) => step.do(name, callback as () => Promise<any>),
				sleep: (name, ms) => step.sleep(name, ms),
			},
			{
				submit: async (job) => await runner.submit(job),
				status: async (id) => await runner.status(id),
				restart: async () => await runner.restart(),
			},
			event.payload,
		);
	}
}

/** What the webhook Worker may call: installation events only. */
export class JobsApi extends WorkerEntrypoint<Env> {
	async enqueueEvent(id: string, payload: object): Promise<string> {
		return createJob(this.env.JOBS, { id, type: "event", payload: { ...payload } });
	}
}

// --- the runner container -----------------------------------------------------------------

export class Runner extends DurableObject<Env> {
	private ready: Promise<void> | undefined;

	constructor(ctx: DurableObjectState, env: Env) {
		super(ctx, env);
		if (ctx.container?.running) void ctx.container.setInactivityTimeout(15 * MINUTE);
	}

	async submit(job: Job): Promise<JobStatus> {
		this.ready ??= this.start().finally(() => {
			this.ready = undefined;
		});
		await this.ready;
		const response = await this.fetchRunner("/jobs", {
			method: "POST",
			headers: { "content-type": "application/json" },
			body: JSON.stringify(job),
		});
		if (!response.ok) throw new Error(`runner refused the job: ${response.status}`);
		return response.json();
	}

	async status(id: string): Promise<JobStatus> {
		if (!this.ctx.container?.running) return { status: "unknown" };
		const response = await this.fetchRunner(`/jobs/${id}`);
		if (!response.ok && response.status !== 404) throw new Error(`runner: ${response.status}`);
		return response.json();
	}

	async restart(): Promise<void> {
		if (this.ctx.container?.running) await this.ctx.container.destroy("a job never ended");
	}

	private fetchRunner(path: string, init?: RequestInit): Promise<Response> {
		return this.ctx.container!.getTcpPort(PORT).fetch(`http://runner${path}`, init);
	}

	private async start(): Promise<void> {
		const container = this.ctx.container!;
		if (!container.running) {
			const { exports } = this.ctx;
			await container.interceptOutboundHttp("blobs.internal", exports.BlobGateway);
			await container.interceptOutboundHttp("control.internal", exports.ControlGateway);
			await container.interceptOutboundHttp("sandbox.internal", exports.SandboxGateway);
			container.start({
				image: container.images.base!,
				instance: "standard-1",
				// GitHub, PyPI, OpenAI, Gemini and the database. No repo code runs in here.
				enableInternet: true,
				env: {
					GUARDIAN_RUNTIME: "cloudflare",
					GUARDIAN_VERIFY_MODE: "cloudflare",
					GUARDIAN_LLM_PROVIDER: this.env.LLM_PROVIDER,
					DATABASE_URL: this.env.DATABASE_URL,
					GUARDIAN_GEMINI_API_KEY: this.env.GEMINI_API_KEY,
					GUARDIAN_GITHUB_APP_ID: this.env.GITHUB_APP_ID,
					GUARDIAN_GITHUB_PRIVATE_KEY: this.env.GITHUB_PRIVATE_KEY,
				},
			});
			await container.setInactivityTimeout(15 * MINUTE);
		}
		// It migrates the database before it listens, so allow for a slow first start.
		const deadline = Date.now() + 3 * MINUTE;
		for (;;) {
			try {
				if ((await this.fetchRunner("/healthz")).ok) return;
			} catch {
				// not listening yet
			}
			if (!container.running) throw new Error("the runner container stopped while starting");
			if (Date.now() > deadline) throw new Error("the runner container did not become ready");
			await scheduler.wait(500);
		}
	}
}

export class BlobGateway extends WorkerEntrypoint<Env> {
	fetch(request: Request): Promise<Response> {
		return blobs(request, this.env.BLOBS);
	}
}

export class ControlGateway extends WorkerEntrypoint<Env> {
	fetch(request: Request): Promise<Response> {
		return control(request, this.env.CONTROL, (job) => createJob(this.env.JOBS, job));
	}
}

export class SandboxGateway extends WorkerEntrypoint<Env> {
	fetch(request: Request): Promise<Response> {
		return sandbox(request, (name) => {
			const box = this.ctx.exports.SandboxBox.getByName(name);
			return {
				upload: async (tar, fresh) => await box.upload(tar, fresh),
				begin: async (options) => await box.begin(options),
				result: async (op) => await box.result(op),
				destroy: async () => await box.destroy(),
			};
		});
	}
}

// --- the sandbox containers ---------------------------------------------------------------

export class PypiEgress extends WorkerEntrypoint<Env> {
	fetch(request: Request): Promise<Response> | Response {
		if (!pypiAllowed(request)) return new Response("Forbidden", { status: 403 });
		return fetch(new Request(request, { redirect: "manual" }));
	}
}

export class NoEgress extends WorkerEntrypoint<Env> {
	fetch(): Response {
		return new Response("Forbidden", { status: 403 });
	}
}

/** One environment of the two-phase sandbox (spec 06). It is given no secrets. */
export class SandboxBox extends DurableObject<Env> {
	private readonly ops = new Map<string, Promise<Finished>>();

	constructor(ctx: DurableObjectState, env: Env) {
		super(ctx, env);
		if (ctx.container?.running) void ctx.container.setInactivityTimeout(5 * MINUTE);
	}

	async upload(tar: ArrayBuffer, fresh: boolean): Promise<void> {
		if (fresh) await this.destroy();
		await this.start();
		const script = "find /src -mindepth 1 -delete && tar -xz --no-same-owner -C /src";
		const process = await this.ctx.container!.exec(["sh", "-c", script], {
			user: "0",
			stdin: new Response(tar).body!,
		});
		const output = await process.output();
		if (output.exitCode !== 0) {
			throw new Error(`upload failed: ${new TextDecoder().decode(output.stderr).slice(-500)}`);
		}
	}

	async begin(options: StartOptions): Promise<string> {
		await this.start();
		await this.egress(options.phase);
		const op = crypto.randomUUID();
		this.ops.set(
			op,
			this.execute(options)
				// PyPI is shut off again before the result is handed out.
				.finally(() => (options.phase === "install" ? this.egress("run") : undefined))
				.catch((error) => ({ error: String(error) })),
		);
		return op;
	}

	async result(op: string): Promise<Finished | null> {
		const running = this.ops.get(op);
		if (!running) return { error: "the sandbox restarted and lost this operation" };
		// Wait a little here, so the caller polls less often.
		return Promise.race([running, scheduler.wait(10_000).then(() => null)]);
	}

	async destroy(): Promise<void> {
		if (this.ctx.container?.running) await this.ctx.container.destroy();
	}

	private async start(): Promise<void> {
		const container = this.ctx.container!;
		if (container.running) return;
		await this.egress("run");
		container.start({
			image: container.images.base!,
			instance: "standard-2",
			entrypoint: ["sleep", "infinity"],
			enableInternet: false,
		});
		await container.setInactivityTimeout(5 * MINUTE);
	}

	private async egress(phase: Phase): Promise<void> {
		const { NoEgress, PypiEgress } = this.ctx.exports;
		const handler = phase === "install" ? PypiEgress : NoEgress;
		for (const host of PYPI_HOSTS) {
			await this.ctx.container!.interceptOutboundHttps(host, handler);
		}
	}

	private async execute(options: StartOptions): Promise<Finished> {
		const runner = ["python", "/opt/guardian/runner.py", options.command, ...options.args];
		const process = await this.ctx.container!.exec(
			["timeout", "--kill-after=5", String(options.timeout), ...runner],
			{
				user: "10001",
				cwd: "/w",
				// `exec` passes on nothing else, so nothing from the Worker can leak in.
				env: {
					HOME: "/tmp",
					TEST_TIMEOUT: String(options.testTimeout),
					PYTHONDONTWRITEBYTECODE: "1",
					PIP_NO_CACHE_DIR: "1",
					PIP_CERT: CA_FILE,
					SSL_CERT_FILE: CA_FILE,
				},
			},
		);
		const { stdout, stderr, exitCode } = await process.output();
		const text = new TextDecoder();
		return { stdout: text.decode(stdout), stderr: text.decode(stderr).slice(-4000), exitCode };
	}
}

// --- entry points -------------------------------------------------------------------------

export default {
	fetch() {
		return new Response(null, { status: 404 });
	},
	async scheduled(controller, env) {
		// The ID is the scheduled minute, so a repeated trigger is the same job (F9.17).
		const minute = new Date(controller.scheduledTime).toISOString().slice(0, 16).replace(":", "-");
		await createJob(env.JOBS, { id: `poll-${minute}`, type: "poll", payload: {} });
	},
} satisfies ExportedHandler<Env>;
