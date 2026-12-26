import { describe, expect, it, vi } from "vitest";
import { type Box, blobs, control, pypiAllowed, sandbox } from "../src/gateways.ts";

const request = (url: string, init?: RequestInit) => new Request(url, init);

describe("blobs", () => {
	it("stores, reads and reports missing objects", async () => {
		const stored = new Map<string, ArrayBuffer>();
		const bucket = {
			put: async (key: string, value: ArrayBuffer) => void stored.set(key, value),
			get: async (key: string) =>
				stored.has(key) ? { body: new Response(stored.get(key)).body! } : null,
			head: async (key: string) => (stored.has(key) ? {} : null),
		};
		const url = "http://blobs.internal/patches/run%201.diff";
		expect((await blobs(request(url, { method: "PUT", body: "x" }), bucket)).status).toBe(200);
		expect([...stored.keys()]).toEqual(["patches/run 1.diff"]);
		expect(await (await blobs(request(url), bucket)).text()).toBe("x");
		expect((await blobs(request(`${url}2`), bucket)).status).toBe(404);
		expect((await blobs(request(`${url}2`, { method: "HEAD" }), bucket)).status).toBe(404);
		expect((await blobs(request(url, { method: "DELETE" }), bucket)).status).toBe(405);
	});
});

describe("control", () => {
	it.each([
		[null, false],
		["0", false],
		["1", true],
		["on", true],
	])("reads the pause flag %j as %s", async (value, paused) => {
		const response = await control(
			request("http://control.internal/paused"),
			{ get: async () => value },
			async () => "",
		);
		expect(await response.json()).toEqual({ paused });
	});

	it("starts valid jobs only", async () => {
		const create = vi.fn(async () => "created");
		const post = (body: string) =>
			control(
				request("http://control.internal/jobs", { method: "POST", body }),
				{ get: async () => null },
				create,
			);
		expect((await post('{"id":"a","type":"run","payload":{}}')).status).toBe(202);
		expect((await post('{"id":"a","type":"shell","payload":{}}')).status).toBe(400);
		expect((await post("{")).status).toBe(400);
		expect(create).toHaveBeenCalledTimes(1);
	});
});

describe("sandbox", () => {
	const box = () => ({
		upload: vi.fn<Box["upload"]>(async () => {}),
		begin: vi.fn<Box["begin"]>(async () => "op1"),
		result: vi.fn<Box["result"]>(async () => null),
		destroy: vi.fn<Box["destroy"]>(async () => {}),
	});
	const start = (command: string, body: object, target: Box) =>
		sandbox(
			request(`http://sandbox.internal/gsbx-1/${command}`, {
				method: "POST",
				body: JSON.stringify(body),
			}),
			() => target,
		);

	it("opens the network for an install, and never for a check", async () => {
		const target = box();
		await start("install", { phase: "install", args: ["--pin", "a==1"], timeout: 9e9 }, target);
		await start("check", { phase: "install", args: ["a.py"], timeout: 5 }, target);
		await start("probe", { args: [] }, target);
		const calls = target.begin.mock.calls.map(([options]) => options);
		expect(calls.map((o) => o.phase)).toEqual(["install", "run", "run"]);
		expect(calls[0]).toMatchObject({ args: ["--pin", "a==1"], timeout: 1800 });
	});

	it("reports an operation as pending, then finished", async () => {
		const target = box();
		const poll = () => sandbox(request("http://sandbox.internal/gsbx-1/ops/op1"), () => target);
		expect((await poll()).status).toBe(202);
		target.result.mockResolvedValue({ stdout: "{}", exitCode: 0 });
		expect(await (await poll()).json()).toEqual({ stdout: "{}", exitCode: 0 });
	});

	it("starts an install in a fresh container and destroys it on request", async () => {
		const target = box();
		const call = (path: string, init: RequestInit) =>
			sandbox(request(`http://sandbox.internal/${path}`, init), () => target);
		await call("gsbx-1/src?fresh=1", { method: "PUT", body: "tar" });
		await call("gsbx-1/src", { method: "PUT", body: "tar" });
		expect(target.upload.mock.calls.map(([, fresh]) => fresh)).toEqual([true, false]);
		await call("gsbx-1", { method: "DELETE" });
		expect(target.destroy).toHaveBeenCalledTimes(1);
		expect((await call("other", { method: "DELETE" })).status).toBe(400);
		expect((await call("gsbx-1/shell", { method: "POST", body: "{}" })).status).toBe(404);
	});
});

describe("PyPI egress", () => {
	it.each([
		["https://pypi.org/simple/six/", "GET", true],
		["https://files.pythonhosted.org/a.whl", "GET", true],
		["https://pypi.org/legacy/", "POST", false],
		["http://pypi.org/simple/", "GET", false],
		["https://example.com/", "GET", false],
		["https://pypi.org.example.com/", "GET", false],
	])("%s %s -> %s", (url, method, allowed) => {
		expect(pypiAllowed(request(url, { method }))).toBe(allowed);
	});
});
