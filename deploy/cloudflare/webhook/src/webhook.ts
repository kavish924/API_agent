// The GitHub App webhook (spec 07 F7.3, F7.4). Mirrors guardian/github_app/webhook.py:
// check the signature, hand over an installation event, return at once.

const HANDLED_EVENTS = new Set(["installation", "installation_repositories"]);
const DELIVERY_ID = /^[A-Za-z0-9_][A-Za-z0-9_-]{0,99}$/; // what a Workflow accepts as an ID

export interface EventSink {
	enqueueEvent(id: string, payload: EventJob): Promise<unknown>;
}

export interface EventJob {
	event: string;
	delivery: string;
	payload: TrimmedPayload;
}

export interface TrimmedPayload {
	action: string;
	installation: { id: number } | null;
	repositories: { full_name: string }[];
	repositories_added: { full_name: string }[];
	repositories_removed: { full_name: string }[];
}

export async function validSignature(
	secret: string,
	body: ArrayBuffer,
	header: string | null,
): Promise<boolean> {
	const hex = header?.match(/^sha256=([0-9a-f]{64})$/)?.[1];
	if (!secret || !hex) return false;
	const signature = new Uint8Array(32);
	for (let i = 0; i < 32; i++) signature[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16);
	const key = await crypto.subtle.importKey(
		"raw",
		new TextEncoder().encode(secret),
		{ name: "HMAC", hash: "SHA-256" },
		false,
		["verify"],
	);
	return crypto.subtle.verify("HMAC", key, signature, body); // constant time
}

function names(value: unknown): { full_name: string }[] {
	if (!Array.isArray(value)) return [];
	return value
		.filter((item) => typeof item?.full_name === "string")
		.map((item) => ({ full_name: item.full_name as string }));
}

/** Only what `apply_event` reads: Workflow input is limited to 1 MiB. */
export function trim(body: Record<string, any>): TrimmedPayload {
	const id = Number(body.installation?.id);
	return {
		action: String(body.action ?? ""),
		installation: Number.isSafeInteger(id) ? { id } : null,
		repositories: names(body.repositories),
		repositories_added: names(body.repositories_added),
		repositories_removed: names(body.repositories_removed),
	};
}

export async function handle(request: Request, secret: string, jobs: EventSink): Promise<Response> {
	const { pathname } = new URL(request.url);
	if (request.method === "GET" && pathname === "/healthz") return Response.json({ status: "ok" });
	if (pathname !== "/webhook") return new Response(null, { status: 404 });
	if (request.method !== "POST") return new Response(null, { status: 405 });

	const raw = await request.arrayBuffer();
	if (!(await validSignature(secret, raw, request.headers.get("X-Hub-Signature-256")))) {
		console.warn(JSON.stringify({ message: "webhook rejected: bad signature" }));
		return new Response(null, { status: 401 });
	}
	const event = request.headers.get("X-GitHub-Event") ?? "";
	if (!HANDLED_EVENTS.has(event)) return new Response(null, { status: 202 });

	const delivery = request.headers.get("X-GitHub-Delivery") ?? "";
	let body: unknown;
	try {
		body = JSON.parse(new TextDecoder().decode(raw));
	} catch {
		return new Response(null, { status: 400 });
	}
	if (!DELIVERY_ID.test(delivery) || typeof body !== "object" || body === null) {
		return new Response(null, { status: 400 });
	}
	try {
		await jobs.enqueueEvent(delivery, { event, delivery, payload: trim(body) });
	} catch (error) {
		// GitHub shows the failed delivery, and it can be redelivered from the App settings.
		console.error(JSON.stringify({ message: "event not queued", delivery, error: String(error) }));
		return new Response(null, { status: 503 });
	}
	console.log(JSON.stringify({ message: "webhook accepted", event, delivery }));
	return new Response(null, { status: 202 });
}
