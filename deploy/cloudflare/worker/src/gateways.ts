// What the runner container can ask the Worker for, over private hostnames that only it
// can resolve. It holds no Cloudflare credentials.

import { type Job, parseJob } from "./jobs.ts";

export interface BlobBucket {
	put(key: string, value: ArrayBuffer): Promise<unknown>;
	get(key: string): Promise<{ body: ReadableStream } | null>;
	head(key: string): Promise<object | null>;
}

export async function blobs(request: Request, bucket: BlobBucket): Promise<Response> {
	const key = decodeURIComponent(new URL(request.url).pathname.slice(1));
	if (!key) return new Response(null, { status: 400 });
	switch (request.method) {
		case "PUT":
			await bucket.put(key, await request.arrayBuffer());
			return new Response(null, { status: 200 });
		case "HEAD":
			return new Response(null, { status: (await bucket.head(key)) ? 200 : 404 });
		case "GET": {
			const object = await bucket.get(key);
			return object ? new Response(object.body) : new Response(null, { status: 404 });
		}
		default:
			return new Response(null, { status: 405 });
	}
}

export async function control(
	request: Request,
	flags: { get(key: string): Promise<string | null> },
	create: (job: Job) => Promise<string>,
): Promise<Response> {
	const { pathname } = new URL(request.url);
	if (request.method === "GET" && pathname === "/paused") {
		const value = await flags.get("paused");
		// Absent or "0" means running; any other value pauses.
		return Response.json({ paused: value !== null && value !== "0" });
	}
	if (request.method === "POST" && pathname === "/jobs") {
		const job = parseJob(await request.json().catch(() => null));
		if (!job) return new Response(null, { status: 400 });
		return Response.json({ result: await create(job) }, { status: 202 });
	}
	return new Response(null, { status: 404 });
}

export type Phase = "install" | "run";

export interface StartOptions {
	command: "install" | "check" | "probe";
	args: string[];
	phase: Phase;
	timeout: number;
	testTimeout: number;
}

export interface Finished {
	stdout?: string;
	stderr?: string;
	exitCode?: number;
	error?: string;
}

export interface Box {
	upload(tar: ArrayBuffer, fresh: boolean): Promise<void>;
	begin(options: StartOptions): Promise<string>;
	/** Null while it is still running. */
	result(op: string): Promise<Finished | null>;
	destroy(): Promise<void>;
}

const BOX = /^gsbx-[a-z0-9-]{1,60}$/;
const seconds = (value: unknown, most: number): number =>
	Math.min(Math.max(Math.trunc(Number(value)) || 1, 1), most);

export async function sandbox(request: Request, open: (name: string) => Box): Promise<Response> {
	const url = new URL(request.url);
	const [name = "", action, op] = url.pathname.slice(1).split("/");
	if (!BOX.test(name)) return new Response(null, { status: 400 });
	const box = open(name);

	if (request.method === "DELETE" && !action) {
		await box.destroy();
		return new Response(null, { status: 200 });
	}
	if (request.method === "PUT" && action === "src") {
		await box.upload(await request.arrayBuffer(), url.searchParams.get("fresh") === "1");
		return new Response(null, { status: 200 });
	}
	if (request.method === "GET" && action === "ops" && op) {
		const finished = await box.result(op);
		return finished ? Response.json(finished) : new Response(null, { status: 202 });
	}
	if (request.method === "POST" && ["install", "check", "probe"].includes(action ?? "")) {
		const body = (await request.json()) as Record<string, unknown>;
		const command = action as StartOptions["command"];
		const options: StartOptions = {
			command,
			args: Array.isArray(body.args) ? body.args.map(String) : [],
			// Repo tests and checks never run with the network open, whatever is asked for.
			phase: command !== "check" && body.phase === "install" ? "install" : "run",
			timeout: seconds(body.timeout, 1800),
			testTimeout: seconds(body.testTimeout, 900),
		};
		return Response.json({ op: await box.begin(options) }, { status: 202 });
	}
	return new Response(null, { status: 404 });
}

export const PYPI_HOSTS = ["pypi.org", "files.pythonhosted.org"];

/** Phase 1's only way out: reading from PyPI (F6.1). */
export function pypiAllowed(request: Request): boolean {
	const url = new URL(request.url);
	return (
		url.protocol === "https:" &&
		PYPI_HOSTS.includes(url.hostname) &&
		(request.method === "GET" || request.method === "HEAD")
	);
}
