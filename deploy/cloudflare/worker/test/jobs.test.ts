import { describe, expect, it, vi } from "vitest";
import {
	createJob,
	type Job,
	type JobStatus,
	MAX_RUNNING_POLLS,
	parseJob,
	type RunnerApi,
	runJob,
	type Steps,
} from "../src/jobs.ts";

const JOB: Job = { id: "j1", type: "poll", payload: {} };

function setup(statuses: JobStatus[]) {
	const names: string[] = [];
	const steps: Steps = {
		do: (name, callback) => {
			names.push(name);
			return callback();
		},
		sleep: async (name) => void names.push(name),
	};
	const runner = {
		submit: vi.fn<RunnerApi["submit"]>(async () => ({ status: "queued" })),
		status: vi.fn<RunnerApi["status"]>(
			async () => (statuses.length > 1 ? statuses.shift() : statuses[0]) as JobStatus,
		),
		restart: vi.fn<RunnerApi["restart"]>(async () => {}),
	};
	return { steps, runner, names };
}

const s = (status: JobStatus["status"], error?: string): JobStatus => ({ status, error });

describe("runJob", () => {
	it("submits once and polls until the job is done", async () => {
		const { steps, runner, names } = setup([s("queued"), s("running"), s("done")]);
		await runJob(steps, runner, JOB);
		expect(runner.submit).toHaveBeenCalledTimes(1);
		expect(runner.status).toHaveBeenCalledTimes(3);
		expect(new Set(names).size).toBe(names.length); // Workflows cache a step by name
	});

	it("retries a failed job and succeeds", async () => {
		const { steps, runner } = setup([s("failed", "boom"), s("done")]);
		await runJob(steps, runner, JOB);
		expect(runner.submit).toHaveBeenCalledTimes(2);
	});

	it("gives up after three failures, so the instance ends as errored", async () => {
		const { steps, runner } = setup([s("failed", "boom")]);
		await expect(runJob(steps, runner, JOB)).rejects.toThrow("failed 3 times: boom");
		expect(runner.submit).toHaveBeenCalledTimes(3);
	});

	it("counts a container lost during the job as an attempt", async () => {
		const lost = [s("running"), s("unknown")];
		const { steps, runner } = setup([...lost, ...lost, ...lost]);
		await expect(runJob(steps, runner, JOB)).rejects.toThrow("the runner stopped during the job");
		expect(runner.submit).toHaveBeenCalledTimes(3);
	});

	it("does not blame a job that was only waiting when the container was lost", async () => {
		const waits = Array.from({ length: 5 }, () => [s("queued"), s("unknown")]).flat();
		const { steps, runner } = setup([...waits, s("done")]);
		await runJob(steps, runner, JOB);
		expect(runner.submit).toHaveBeenCalledTimes(6);
	});

	it("restarts the runner when a job never ends", async () => {
		const { steps, runner } = setup([
			...Array.from({ length: MAX_RUNNING_POLLS + 1 }, () => s("running")),
			s("done"),
		]);
		await runJob(steps, runner, JOB);
		expect(runner.restart).toHaveBeenCalledTimes(1);
	});
});

describe("createJob", () => {
	it("ignores a job that already exists, and reports other failures", async () => {
		const duplicate = { create: () => Promise.reject(new Error("(instance.already_exists)")) };
		const broken = { create: () => Promise.reject(new Error("(rate_limited)")) };
		expect(await createJob({ create: async () => ({}) }, JOB)).toBe("created");
		expect(await createJob(duplicate, JOB)).toBe("duplicate");
		await expect(createJob(broken, JOB)).rejects.toThrow("rate_limited");
	});
});

describe("parseJob", () => {
	it.each([null, "x", {}, { ...JOB, type: "shell" }, { ...JOB, id: "../x" }, { ...JOB, payload: 1 }])(
		"refuses %j",
		(value) => expect(parseJob(value)).toBeNull(),
	);
	it("keeps only the known fields", () => {
		expect(parseJob({ ...JOB, extra: 1 })).toEqual(JOB);
	});
});
