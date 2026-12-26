import { createHmac } from "node:crypto";
import { describe, expect, it, vi } from "vitest";
import { type EventSink, handle } from "../src/webhook.ts";

const SECRET = "it's a secret";
const INSTALLED = {
	action: "created",
	installation: { id: 7, account: { login: "octo" } },
	repositories: [{ id: 1, full_name: "octo/app", private: true }],
	sender: { login: "octo" },
};

function post(body: unknown, headers: Record<string, string> = {}): Request {
	const raw = typeof body === "string" ? body : JSON.stringify(body);
	const signature = createHmac("sha256", SECRET).update(raw).digest("hex");
	return new Request("https://hook.test/webhook", {
		method: "POST",
		body: raw,
		headers: {
			"X-Hub-Signature-256": `sha256=${signature}`,
			"X-GitHub-Event": "installation",
			"X-GitHub-Delivery": "72d3162e-cc78-11e3-81ab-4c9367dc0958",
			...headers,
		},
	});
}

function sink() {
	return { enqueueEvent: vi.fn<EventSink["enqueueEvent"]>(async () => "created") };
}

describe("webhook", () => {
	it("queues a signed installation event under its delivery ID, trimmed", async () => {
		const jobs = sink();
		expect((await handle(post(INSTALLED), SECRET, jobs)).status).toBe(202);
		const delivery = "72d3162e-cc78-11e3-81ab-4c9367dc0958";
		expect(jobs.enqueueEvent).toHaveBeenCalledExactlyOnceWith(delivery, {
			event: "installation",
			delivery,
			payload: {
				action: "created",
				installation: { id: 7 },
				repositories: [{ full_name: "octo/app" }],
				repositories_added: [],
				repositories_removed: [],
			},
		});
	});

	it.each([
		["a wrong signature", `sha256=${"0".repeat(64)}`],
		["a malformed one", "sha256=zz"],
		["the old SHA-1 form", `sha1=${"0".repeat(40)}`],
		["an empty one", ""],
	])("refuses %s", async (_name, signature) => {
		const jobs = sink();
		const request = post(INSTALLED, { "X-Hub-Signature-256": signature });
		expect((await handle(request, SECRET, jobs)).status).toBe(401);
		expect(jobs.enqueueEvent).not.toHaveBeenCalled();
	});

	it("refuses everything when no secret is set", async () => {
		expect((await handle(post(INSTALLED), "", sink())).status).toBe(401);
	});

	it("accepts and ignores events it does not act on", async () => {
		const jobs = sink();
		const request = post({ zen: "x" }, { "X-GitHub-Event": "push" });
		expect((await handle(request, SECRET, jobs)).status).toBe(202);
		expect(jobs.enqueueEvent).not.toHaveBeenCalled();
	});

	it("rejects bad JSON and unusable delivery IDs", async () => {
		expect((await handle(post("{"), SECRET, sink())).status).toBe(400);
		expect((await handle(post("null"), SECRET, sink())).status).toBe(400);
		const request = post(INSTALLED, { "X-GitHub-Delivery": "a b" });
		expect((await handle(request, SECRET, sink())).status).toBe(400);
	});

	it("answers 503 when the job cannot be queued, so the delivery can be resent", async () => {
		const jobs = sink();
		jobs.enqueueEvent.mockRejectedValue(new Error("down"));
		expect((await handle(post(INSTALLED), SECRET, jobs)).status).toBe(503);
	});

	it("serves a health check and nothing else", async () => {
		const get = (path: string) => handle(new Request(`https://hook.test${path}`), SECRET, sink());
		expect((await get("/healthz")).status).toBe(200);
		expect((await get("/webhook")).status).toBe(405);
		expect((await get("/")).status).toBe(404);
	});
});
