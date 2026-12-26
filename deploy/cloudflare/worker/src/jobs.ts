// One Workflow instance per job (spec 09 F9.2-F9.5): submit it to the runner container,
// then poll in short steps until it is finished, retrying a lost or failed attempt.

export const JOB_TYPES = ["poll", "run", "event"] as const;

export interface Job {
	id: string;
	type: (typeof JOB_TYPES)[number];
	payload: Record<string, unknown>;
}

export interface JobStatus {
	status: "queued" | "running" | "done" | "failed" | "unknown";
	error?: string;
}

export interface RunnerApi {
	submit(job: Job): Promise<JobStatus>;
	status(id: string): Promise<JobStatus>;
	/** Destroy a container whose job never ends, so the next one can start. */
	restart(): Promise<void>;
}

export interface Steps {
	do<T>(name: string, callback: () => Promise<T>): Promise<T>;
	sleep(name: string, duration: number): Promise<void>;
}

export const ATTEMPTS = 3;
export const POLL_MS = 20_000;
export const MAX_POLLS = 2_000; // about 11 hours, most of it waiting behind other jobs
export const MAX_RUNNING_POLLS = 270; // 90 minutes for one attempt

export async function runJob(steps: Steps, runner: RunnerApi, job: Job): Promise<void> {
	let polls = 0;
	let error = "";
	for (let attempt = 1; attempt <= ATTEMPTS; attempt++) {
		await steps.do(`submit ${attempt}`, () => runner.submit(job));
		let started = false;
		let running = 0;
		for (;;) {
			if (++polls > MAX_POLLS) throw new Error(`job ${job.id} did not finish in time`);
			await steps.sleep(`wait ${polls}`, POLL_MS);
			const now = await steps.do(`status ${polls}`, () => runner.status(job.id));
			if (now.status === "done") return;
			if (now.status === "failed") {
				error = now.error ?? "failed";
				break;
			}
			if (now.status === "running") {
				started = true;
				if (++running > MAX_RUNNING_POLLS) {
					await steps.do(`restart ${polls}`, () => runner.restart());
					error = "the attempt never ended";
					break;
				}
			} else if (now.status === "unknown") {
				// The container was replaced. A job that had started used up an attempt; one
				// still waiting in line did nothing wrong.
				if (started) {
					error = "the runner stopped during the job";
					break;
				}
				await steps.do(`resubmit ${polls}`, () => runner.submit(job));
			}
		}
		console.warn(JSON.stringify({ message: "job attempt failed", job: job.id, attempt, error }));
	}
	throw new Error(`job ${job.id} failed ${ATTEMPTS} times: ${error}`);
}

const JOB_ID = /^[A-Za-z0-9_][A-Za-z0-9_-]{0,99}$/;

export function parseJob(value: unknown): Job | null {
	const job = value as Partial<Job> | null;
	if (typeof job !== "object" || job === null) return null;
	if (typeof job.id !== "string" || !JOB_ID.test(job.id)) return null;
	if (!JOB_TYPES.includes(job.type as Job["type"])) return null;
	if (typeof job.payload !== "object" || job.payload === null) return null;
	return { id: job.id, type: job.type as Job["type"], payload: job.payload };
}

export interface JobStore {
	create(options: { id: string; params: Job }): Promise<unknown>;
}

/** Start a job. An ID that already exists is a redelivery, and is ignored (F9.5). */
export async function createJob(store: JobStore, job: Job): Promise<"created" | "duplicate"> {
	try {
		await store.create({ id: job.id, params: job });
		return "created";
	} catch (error) {
		if (String(error).includes("instance.already_exists")) return "duplicate";
		throw error;
	}
}
